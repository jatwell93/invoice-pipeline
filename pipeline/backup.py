"""Guarded backup attempts: validated config, single-run locks, status record."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from hmac import compare_digest
from pathlib import Path
from typing import Literal

from . import evidence, ingest
from .archive import ArchiveError, ArchiveWriter
from .ledger import Ledger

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
    except (OSError, ValueError, RuntimeError, OverflowError):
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


@dataclass(frozen=True)
class Capture:
    ledger_sha256: str
    row_counts: dict[str, int]
    objects: tuple[str, ...]
    complete: bool


def _copy_ledger(source: Path, destination: Path) -> dict[str, int]:
    with closing(sqlite3.connect(source.as_uri() + "?mode=rw", uri=True)) as live:
        destination.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(destination)) as db:
            live.backup(db)
            return _checked_counts(db)


def _checked_counts(db: sqlite3.Connection) -> dict[str, int]:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise BackupError("backup_failed")
    tables = db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    )
    counts = {}
    for (name,) in tables:
        quoted = name.replace('"', '""')
        counts[name] = db.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]
    return counts


@contextmanager
def _directory(root: Path, *parts: str, create: bool = False) -> Iterator[int]:
    """Pin each archive directory so a swapped symlink cannot redirect an operation."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(root, flags)
        stack.callback(os.close, fd)
        for part in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                    os.fsync(fd)
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _verified(fd: int, digest: str, *, temporary: str | None = None) -> bytes:
    data = _read_regular(temporary or digest, dir_fd=fd)
    if sha256(data).hexdigest() != digest:
        raise ArchiveError("archive_integrity_failed")
    return data


def _publish_object(fd: int, digest: str, data: bytes) -> None:
    temporary = ".invoice-backup-" + secrets.token_hex(16)
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(handle)
        _verified(fd, digest, temporary=temporary)
        os.link(temporary, digest, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=fd)
        os.fsync(fd)


class _Inventory(ArchiveWriter):
    """Read verified backup objects, including older copies of damaged sources."""

    def __init__(self, root: Path, source: Path | None = None):
        super().__init__(root / "archive")
        self.source = source
        self.verified: set[str] = set()
        self.complete = True

    def read(self, reference: str) -> bytes:
        digest = reference.rsplit("/", 1)[-1] if isinstance(reference, str) else ""
        if not re.fullmatch("[0-9a-f]{64}", digest) or reference != self.reference_for(digest):
            raise ArchiveError("invalid_archive_reference")
        if self.source is None:
            if digest not in self.verified:
                raise ArchiveError("archive_integrity_failed")
            with _directory(self.root.parent, "archive", "objects", digest[:2]) as folder:
                return _verified(folder, digest)
        data = None
        if digest not in self.verified:
            try:
                with _directory(self.source, "objects", digest[:2]) as src:
                    data = _verified(src, digest)
            except (OSError, ValueError, ArchiveError):
                self.complete = False
        with _directory(self.root.parent, "archive", "objects", digest[:2], create=True) as dst:
            try:
                result = _verified(dst, digest)
            except FileNotFoundError:
                if data is None:
                    raise
                _publish_object(dst, digest, data)
                result = data
            self.verified.add(digest)
            return result

    def include(self, reference: str, *, identity: str | None = None) -> None:
        try:
            data = self.read(reference)
            if identity is not None:
                evidence.read_manifest(self, identity, data)
        except (OSError, ValueError, ArchiveError):
            self.complete = False

    def scan(self) -> None:
        if self.source is None:
            raise ValueError("missing source")
        try:
            with ExitStack() as stack:
                try:
                    objects = stack.enter_context(_directory(self.source, "objects"))
                except FileNotFoundError:
                    return
                shards = os.listdir(objects)
        except OSError:
            self.complete = False
            return
        for shard in shards:
            if not re.fullmatch("[0-9a-f]{2}", shard):
                self.complete = False
                continue
            try:
                with _directory(self.source, "objects", shard) as folder:
                    names = os.listdir(folder)
            except OSError:
                self.complete = False
                continue
            for name in names:
                if not name.startswith("."):
                    self.include(f"objects/{shard}/{name}")

    def check_references(self, db: sqlite3.Connection) -> None:
        covered = {self.reference_for(digest) for digest in self.verified}
        for table in ("Processing", "Invoices", "Statements", "Payments", "Exceptions"):
            for (ref,) in db.execute(
                f"SELECT DISTINCT archive_reference FROM {table} WHERE archive_reference IS NOT NULL"
            ):
                if ref not in covered:
                    self.include(ref)
        for ref, identity in db.execute(
            "SELECT archive_reference, source_identity FROM Processing "
            "WHERE kind='payment_evidence' AND archive_reference IS NOT NULL"
        ):
            if not isinstance(identity, str):
                self.complete = False
            else:
                self.include(ref, identity=identity)


def _capture(config: BackupConfig, stage: Path) -> Capture:
    stage.mkdir(mode=0o700)
    ledger = stage / "ledger.db"
    counts = _copy_ledger(config.ledger_db, ledger)
    with ledger.open("rb") as stream:
        os.fsync(stream.fileno())
        digest = file_digest(stream, "sha256").hexdigest()
    inventory = _Inventory(config.backup_dir, config.archive_dir)
    inventory.scan()
    with closing(sqlite3.connect(ledger.as_uri() + "?immutable=1", uri=True)) as db:
        inventory.check_references(db)
    return Capture(digest, counts, tuple(sorted(inventory.verified)), inventory.complete)


_SNAPSHOT_FILES = {"ledger.db", "ingest.json", "manifest.json"}
_STAGE_FILES = _SNAPSHOT_FILES | {"ledger.db-journal", "ledger.db-wal", "ledger.db-shm"}
_TEMP_NAME = re.compile(r"\.invoice-backup-[0-9a-f]{32}")
_TIME_FORMAT = "%Y%m%dT%H%M%SZ"


def _snapshot_name() -> str:
    return datetime.now(UTC).strftime(_TIME_FORMAT)


def _valid_name(name: str) -> bool:
    if not re.fullmatch("[0-9]{8}T[0-9]{6}Z", name):
        return False
    try:
        datetime.strptime(name, _TIME_FORMAT)
    except ValueError:
        return False
    return True


def _write_snapshot_file(path: Path, data: bytes, *, dir_fd: int | None = None) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)


def _regular_at(fd: int, name: str) -> bool:
    return stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)


def _remove_stage(parent: Path, fd: int, name: str) -> None:
    if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
        return
    with _directory(parent, name) as stage:
        files = set(os.listdir(stage))
        if not files <= _STAGE_FILES or not all(_regular_at(stage, f) for f in files):
            return
        for filename in files:
            os.unlink(filename, dir_fd=stage)
        os.fsync(stage)
    os.rmdir(name, dir_fd=fd)
    os.fsync(fd)


def _clean_object_temps(root: Path) -> None:
    with (
        suppress(FileNotFoundError, NotADirectoryError),
        _directory(root, "archive", "objects") as objects,
    ):
        for shard in os.listdir(objects):
            if not re.fullmatch("[0-9a-f]{2}", shard):
                continue
            if not stat.S_ISDIR(os.stat(shard, dir_fd=objects, follow_symlinks=False).st_mode):
                continue
            with _directory(root, "archive", "objects", shard) as folder:
                for name in os.listdir(folder):
                    if _TEMP_NAME.fullmatch(name) and _regular_at(folder, name):
                        os.unlink(name, dir_fd=folder)
                        os.fsync(folder)


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read_manifest(parent: Path, name: str) -> dict:
    if not _valid_name(name):
        raise ValueError
    with _directory(parent, name) as folder:
        if set(os.listdir(folder)) != _SNAPSHOT_FILES or not all(
            _regular_at(folder, f) for f in _SNAPSHOT_FILES
        ):
            raise ValueError
        data = json.loads(_read_regular("manifest.json", dir_fd=folder), object_pairs_hook=_unique_keys)
    if not isinstance(data, dict) or set(data) != {
        "version", "time", "complete", "ledger_sha256", "ingest_sha256", "row_counts", "objects"
    }:
        raise ValueError
    counts, objects = data["row_counts"], data["objects"]
    if not (
        type(data["version"]) is int and data["version"] == 1
        and data["time"] == name and isinstance(data["complete"], bool)
        and _is_digest(data["ledger_sha256"]) and _is_digest(data["ingest_sha256"])
        and isinstance(counts, dict) and counts
        and all(type(n) is int and n >= 0 for n in counts.values())
        and isinstance(objects, list) and all(map(_is_digest, objects))
        and objects == sorted(set(objects))
    ):
        raise ValueError
    return data


def _retain(parent: Path, fd: int) -> None:
    complete = []
    for name in sorted(os.listdir(fd)):
        try:
            if _read_manifest(parent, name)["complete"]:
                complete.append(name)
        except (ValueError, OSError, RecursionError):
            continue
    monthly = {name[:6]: name for name in complete}
    keep = set(complete[-30:]) | set(monthly.values())
    for name in complete:
        if name not in keep:
            temporary = ".invoice-backup-" + secrets.token_hex(16)
            os.rename(name, temporary, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            _remove_stage(parent, fd, temporary)


def run(path: str | Path) -> str:
    with attempt(path, "run") as config:
        name = _snapshot_name()
        parent = config.backup_dir / "snapshots"
        with _directory(config.backup_dir, "snapshots", create=True) as fd:
            if name in os.listdir(fd):
                raise BackupError("backup_failed")
            for entry in os.listdir(fd):
                if _TEMP_NAME.fullmatch(entry):
                    _remove_stage(parent, fd, entry)
            _clean_object_temps(config.backup_dir)
            stage = parent / (".invoice-backup-" + secrets.token_hex(16))
            result = _capture(config, stage)
            _write_snapshot_file(stage / "ingest.json", config.ingest_bytes)
            manifest = {
                "version": 1, "time": name, "complete": result.complete,
                "ledger_sha256": result.ledger_sha256,
                "ingest_sha256": sha256(config.ingest_bytes).hexdigest(),
                "row_counts": result.row_counts, "objects": result.objects,
            }
            _write_snapshot_file(stage / "manifest.json", json.dumps(manifest).encode())
            with _directory(stage) as folder:
                os.fsync(folder)
            if name in os.listdir(fd):
                raise BackupError("backup_failed")
            os.rename(stage.name, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
            if not result.complete:
                raise BackupError("backup_failed")
            _retain(parent, fd)
            return name


def _select_snapshot(parent: Path, requested: str | None) -> dict:
    with _directory(parent) as fd:
        if requested is not None:
            return _read_manifest(parent, requested)
        for name in sorted(os.listdir(fd), reverse=True):
            try:
                manifest = _read_manifest(parent, name)
            except (OSError, ValueError, RecursionError):
                continue
            if manifest["complete"]:
                return manifest
    raise BackupError("backup_failed")


@contextmanager
def _destination(config: BackupConfig, out: Path) -> Iterator[int]:
    if out != out.resolve() or any(_overlaps(out, protected) for protected in (
        config.backup_dir, config.ledger_db.parent, config.archive_dir, config.status_file,
        config.ingest_config,
    )):
        raise BackupError("backup_failed")
    with _directory(out.parent, out.name, create=True) as fd:
        if os.listdir(fd):
            raise BackupError("backup_failed")
        yield fd


def _restore_file(source: int, target: int, name: str, expected: str) -> None:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BackupError("backup_failed")
        dest = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=target)
        with os.fdopen(dest, "w+b") as copy:
            while block := stream.read(1024 * 1024):
                copy.write(block)
            copy.seek(0)
            if not compare_digest(file_digest(copy, "sha256").hexdigest(), expected):
                raise BackupError("backup_failed")


def restore(path: str | Path, to: str | Path, snapshot: str | None = None) -> str:
    with attempt(path, "restore") as config:
        parent = config.backup_dir / "snapshots"
        manifest = _select_snapshot(parent, snapshot)
        name = manifest["time"]
        out = Path(to).absolute()
        with _destination(config, out) as target, _directory(parent, name) as source:
            _restore_file(source, target, "ledger.db", manifest["ledger_sha256"])
            _restore_file(source, target, "ingest.json", manifest["ingest_sha256"])
            inventory = _Inventory(out)
            with _directory(out, "archive", "objects", create=True):
                for digest in manifest["objects"]:
                    try:
                        with _directory(config.backup_dir, "archive", "objects", digest[:2]) as src:
                            data = _verified(src, digest)
                        with _directory(out, "archive", "objects", digest[:2], create=True) as dst:
                            _write_snapshot_file(Path(digest), data, dir_fd=dst)
                            _verified(dst, digest)
                            inventory.verified.add(digest)
                    except (OSError, ValueError, ArchiveError):
                        inventory.complete = False
            ledger = out / "ledger.db"
            with closing(sqlite3.connect(ledger.as_uri() + "?immutable=1", uri=True)) as db:
                if _checked_counts(db) != manifest["row_counts"]:
                    raise BackupError("backup_failed")
                inventory.check_references(db)
            if not manifest["complete"] or not inventory.complete:
                raise BackupError("backup_failed")
            with closing(Ledger(ledger, out / "archive")) as restored:
                restored.connection.execute("SELECT count(*) FROM Processing").fetchone()
            return name


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ingest.ConfigError(ingest.CONFIG_INVALID)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="invoice-backup", allow_abbrev=False)
    parser.add_argument("--config", required=True, metavar="FILE")
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("run")
    recovery = commands.add_parser("restore", allow_abbrev=False)
    recovery.add_argument("--to", required=True, metavar="DIR")
    recovery.add_argument("--snapshot", metavar="NAME")
    try:
        args = parser.parse_args(argv)
        if args.operation == "run":
            name = run(args.config)
        else:
            name = restore(args.config, args.to, args.snapshot)
    except (ingest.ConfigError, BackupError) as exc:
        print(json.dumps({"status": "failed", "error_category": exc.category}))
        return 3 if isinstance(exc, ingest.ConfigError) else 2
    print(json.dumps({"status": "success", "snapshot": name}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
