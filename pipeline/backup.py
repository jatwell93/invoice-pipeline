"""Guarded backup attempts: validated config, single-run locks, status record."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from . import ingest

MARKER_NAME = ".invoice-backup-target"
_BACKUP_KEYS = frozenset({"ingest_config", "backup_dir", "status_file"})
_OPERATIONS = frozenset({"run", "restore"})
_RECORD_KEYS = frozenset({"last_attempt", "last_success", "category"})
_FAILURES = frozenset(
    {"backup_target_missing", "backup_target_same_disk", "backup_ledger_missing", "backup_failed"}
)
_ERROR_CATEGORIES = _FAILURES | {"backup_status_failed", "backup_already_running"}
_PERSISTED_CATEGORIES = _FAILURES | {"success"}


class BackupError(Exception):
    """A backup failure reduced to a safe category."""

    def __init__(self, category: str) -> None:
        if category not in _ERROR_CATEGORIES:
            raise ValueError("unknown backup category")
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class BackupConfig:
    ingest_config: Path
    backup_dir: Path
    status_file: Path
    ledger_db: Path
    archive_dir: Path
    ingest_bytes: bytes = field(repr=False)


def _absolute_path(value: object) -> Path:
    path = ingest._absolute(value)
    if path != path.resolve():
        raise ingest.ConfigError(ingest.CONFIG_INVALID)
    return path


def _read_regular(path: Path | str, *, dir_fd: int | None = None) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid input file")
        return source.read()


def _overlaps(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _single_link_regular(path: Path) -> None:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise ValueError("hard-linked input")


def load_config(path: str | Path) -> BackupConfig:
    try:
        config_path = _absolute_path(str(Path(path).absolute()))
        data = json.loads(_read_regular(config_path).decode("utf-8"))
        if not isinstance(data, dict) or set(data) != _BACKUP_KEYS:
            raise ingest.ConfigError(ingest.CONFIG_INVALID)
        backup_dir = _absolute_path(data["backup_dir"])
        status_file = _absolute_path(data["status_file"])
        ingest_path = _absolute_path(data["ingest_config"])
        ingest_raw = _read_regular(ingest_path)
        ingest_data = json.loads(ingest_raw.decode("utf-8"))
        if not isinstance(ingest_data, dict):
            raise ingest.ConfigError(ingest.CONFIG_INVALID)
        ledger_db = _absolute_path(ingest_data.get("ledger_db"))
        archive_dir = _absolute_path(ingest_data.get("archive_dir"))

        inputs = [config_path, ingest_path]
        if "secrets_file" in ingest_data:
            secrets_path = _absolute_path(ingest_data["secrets_file"])
            inputs.append(secrets_path)
            for other in (ledger_db, archive_dir, config_path, ingest_path):
                if _overlaps(secrets_path, other):
                    raise ingest.ConfigError(ingest.CONFIG_INVALID)
        for candidate in (backup_dir, status_file):
            if ingest._checkout_root(candidate) is not None:
                raise ingest.ConfigError(ingest.CONFIG_INVALID)
        _single_link_regular(ledger_db)
        _single_link_regular(status_file)
        if any(_overlaps(backup_dir, p) for p in (ledger_db.parent, archive_dir, *inputs)):
            raise ingest.ConfigError(ingest.CONFIG_INVALID)
        if any(
            _overlaps(status_file, p)
            for p in (
                backup_dir,
                archive_dir,
                *inputs,
                ledger_db,
                Path(f"{ledger_db}-journal"),
                Path(f"{ledger_db}-shm"),
                Path(f"{ledger_db}-wal"),
                Path(f"{ledger_db}.lock"),
            )
        ):
            raise ingest.ConfigError(ingest.CONFIG_INVALID)
    except (OSError, ValueError, RuntimeError):
        raise ingest.ConfigError(ingest.CONFIG_INVALID) from None
    return BackupConfig(
        ingest_config=ingest_path,
        backup_dir=backup_dir,
        status_file=status_file,
        ledger_db=ledger_db,
        archive_dir=archive_dir,
        ingest_bytes=ingest_raw,
    )


def _is_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.isoformat() == value and parsed.utcoffset() == timedelta(0)


def _validate_status(data: object) -> dict:
    if not isinstance(data, dict) or not data or not set(data) <= _OPERATIONS:
        raise BackupError("backup_status_failed")
    for record in data.values():
        if (
            not isinstance(record, dict)
            or set(record) != _RECORD_KEYS
            or not _is_timestamp(record["last_attempt"])
            or (record["last_success"] is not None and not _is_timestamp(record["last_success"]))
            or not isinstance(record["category"], str)
            or record["category"] not in _PERSISTED_CATEGORIES
        ):
            raise BackupError("backup_status_failed")
    return data


def _read_status(dir_fd: int, name: str) -> dict:
    try:
        raw = _read_regular(name, dir_fd=dir_fd)
        return _validate_status(json.loads(raw.decode("utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        raise BackupError("backup_status_failed") from None


def _publish_status(
    dir_fd: int, name: str, operation: str, stamp: str, category: str, previous: dict
) -> None:
    prior = previous.get(operation) or {}
    previous[operation] = {
        "last_attempt": stamp,
        "last_success": stamp if category == "success" else prior.get("last_success"),
        "category": category,
    }
    temp = f".backup-status-{secrets.token_hex(12)}"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(previous, out, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError:
            os.unlink(temp, dir_fd=dir_fd)
            raise
        os.fsync(dir_fd)
    except OSError:
        raise BackupError("backup_status_failed") from None


def _same_device(target: os.stat_result, ledger: os.stat_result) -> bool:
    return target.st_dev == ledger.st_dev


def _lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise BackupError("backup_already_running") from None


def _acquire_target(config: BackupConfig, operation: str, stack: ExitStack) -> None:
    try:
        fd = os.open(config.backup_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise BackupError("backup_target_missing") from None
    stack.callback(os.close, fd)
    try:
        marker = os.stat(MARKER_NAME, dir_fd=fd, follow_symlinks=False)
    except OSError:
        raise BackupError("backup_target_missing") from None
    if not stat.S_ISREG(marker.st_mode):
        raise BackupError("backup_target_missing")
    if operation == "run":
        try:
            ledger = config.ledger_db.lstat()
        except OSError:
            raise BackupError("backup_ledger_missing") from None
        if not stat.S_ISREG(ledger.st_mode) or ledger.st_nlink != 1:
            raise BackupError("backup_ledger_missing")
        if _same_device(os.fstat(fd), ledger):
            raise BackupError("backup_target_same_disk")
    _lock(fd)


@contextmanager
def attempt(path: str | Path, operation: Literal["run", "restore"]) -> Iterator[BackupConfig]:
    """Hold the local status lock and the checked target lock for one operation.

    Exiting the block normally records success; an exception records a safe
    failure category before propagating.
    """
    if operation not in _OPERATIONS:
        raise ValueError("unknown backup operation")
    config = load_config(path)
    with ExitStack() as stack:
        try:
            dir_fd = os.open(
                config.status_file.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
        except OSError:
            raise BackupError("backup_status_failed") from None
        stack.callback(os.close, dir_fd)
        try:
            _lock(dir_fd)
        except OSError:
            raise BackupError("backup_status_failed") from None
        previous = _read_status(dir_fd, config.status_file.name)
        stamp = datetime.now(UTC).isoformat()
        category = None
        try:
            _acquire_target(config, operation, stack)
            yield config
        except BackupError as exc:
            category = exc.category
            raise
        except Exception:
            category = "backup_failed"
            raise BackupError(category) from None
        else:
            category = "success"
        finally:
            if category in _PERSISTED_CATEGORIES:
                _publish_status(
                    dir_fd, config.status_file.name, operation, stamp, category, previous
                )
