"""Configure and run a read-only IMAP-to-ledger poll."""

# The approved slice keeps configuration, poll and its store in this module.

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import math
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final, Literal, Protocol

from . import extract
from .archive import ArchiveError
from .attachments import (
    AttachmentCandidate,
    header_message_id,
    scan_message,
    sender_address,
)
from .documents import ExceptionResult, ExtractionResult
from .entities import valid_abn
from .evidence import EvidenceError, manifest_bytes, parse_evidence
from .ledger import TERMINAL_STATES, CrashSimulation, Disposition, Ledger
from .mailbox import FetchedMessage, ImapMailbox, MailboxError
from .mailbox import Mailbox as MailboxTransport
from .ocr import OCRBackend
from .vendors import load_packs

LOGGER = logging.getLogger(__name__)

CONFIG_INVALID = "config_invalid"
SECRETS_MISSING = "secrets_missing"
SECRETS_UNSAFE = "secrets_unsafe"


class ConfigError(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class IngestConfig:
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    folder: str | None = None
    timeout_seconds: float = 60.0
    since_date: date = date.min
    ledger_db: Path = Path()
    archive_dir: Path = Path()
    entities: tuple[dict[str, Any], ...] = ()
    owner_allowlist: tuple[str, ...] = field(default=(), repr=False)
    authserv_id: str | None = None

    @property
    def account(self) -> str:
        return self.username.casefold()

    @property
    def account_tag(self) -> str:
        return sha256(self.account.encode("utf-8")).hexdigest()[:8]


def _checkout_root(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def load_secrets(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        raise ConfigError(SECRETS_UNSAFE) from None
    if not resolved.exists():
        raise ConfigError(SECRETS_MISSING)
    checkouts = [
        root
        for root in (
            _checkout_root(Path(__file__).resolve()),
            _checkout_root(Path.cwd().resolve()),
        )
        if root is not None
    ]
    supplied = path.absolute()
    if (
        any(supplied.is_relative_to(root) for root in checkouts)
        or _checkout_root(supplied) is not None
        or _checkout_root(resolved) is not None
    ):
        raise ConfigError(SECRETS_UNSAFE)
    try:
        fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ConfigError(SECRETS_UNSAFE) from None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise ConfigError(SECRETS_UNSAFE) from None
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or stat.S_IMODE(st.st_mode) != 0o600
    ):
        os.close(fd)
        raise ConfigError(SECRETS_UNSAFE)
    try:
        with os.fdopen(fd, encoding="utf-8", closefd=False) as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise ConfigError(CONFIG_INVALID) from None
    finally:
        os.close(fd)
    if not isinstance(data, dict) or not isinstance(data.get("app_password"), str) or not data["app_password"]:
        raise ConfigError(CONFIG_INVALID)
    return data["app_password"]


def _absolute(value: Any) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ConfigError(CONFIG_INVALID)
    return Path(value)


def _entities(value: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list):
        raise ConfigError(CONFIG_INVALID)
    for entity in value:
        if (
            not isinstance(entity, dict)
            or not isinstance(entity.get("id"), str)
            or not entity["id"]
            or not isinstance(entity.get("name"), str)
            or not entity["name"]
        ):
            raise ConfigError(CONFIG_INVALID)
        if "abn" in entity and not valid_abn(str(entity["abn"])):
            raise ConfigError(CONFIG_INVALID)
    return tuple(value)


def load_config(path: str | Path) -> IngestConfig:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise ConfigError(CONFIG_INVALID) from None
    if not isinstance(data, dict):
        raise ConfigError(CONFIG_INVALID)

    username = data.get("username")
    if not isinstance(username, str) or not username:
        raise ConfigError(CONFIG_INVALID)
    secrets_file = _absolute(data.get("secrets_file"))
    ledger_db = _absolute(data.get("ledger_db"))
    archive_dir = _absolute(data.get("archive_dir"))
    since_raw = data.get("since_date")
    try:
        since = date.fromisoformat(since_raw) if isinstance(since_raw, str) else None
    except ValueError:
        since = None
    if since is None:
        raise ConfigError(CONFIG_INVALID)
    entities = _entities(data.get("entities"))
    owners = data.get("owner_allowlist", [])
    provider = data.get("authserv_id")
    if not isinstance(owners, list) or any(
        not isinstance(owner, str) or not re.fullmatch(r"[^@\s<>,;]+@[a-zA-Z0-9.-]+", owner)
        for owner in owners
    ):
        raise ConfigError(CONFIG_INVALID)
    if provider is not None and (
        not isinstance(provider, str) or not re.fullmatch(r"[a-zA-Z0-9.-]+", provider)
    ):
        raise ConfigError(CONFIG_INVALID)

    host = data.get("host", "imap.gmail.com")
    if not isinstance(host, str) or not host:
        raise ConfigError(CONFIG_INVALID)
    port = data.get("port", 993)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError(CONFIG_INVALID)
    folder = data.get("folder")
    if folder is not None and (
        not isinstance(folder, str)
        or not folder.isascii()
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in folder)
    ):
        raise ConfigError(CONFIG_INVALID)
    timeout = data.get("timeout_seconds", 60.0)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        raise ConfigError(CONFIG_INVALID)
    try:
        timeout_value = float(timeout)
    except OverflowError:
        raise ConfigError(CONFIG_INVALID) from None
    if not math.isfinite(timeout_value) or timeout_value <= 0:
        raise ConfigError(CONFIG_INVALID)

    password = load_secrets(secrets_file)
    return IngestConfig(
        host=host,
        port=port,
        username=username,
        password=password,
        folder=folder,
        timeout_seconds=timeout_value,
        since_date=since,
        ledger_db=ledger_db,
        archive_dir=archive_dir,
        entities=entities,
        owner_allowlist=tuple(owners),
        authserv_id=provider,
    )


COUNT_KEYS: Final = (
    "messages_seen", "eligible_attachments", "malformed_messages", "messages_unavailable",
    "documents_archived", "ledgered", "non_ledger", "exceptions", "retryable_failures",
    "recovered", "pending_after_run",
)
CRASH_WINDOWS: Final = ("after_fetch", "after_record", "after_image", "after_ledger", "after_settle")
EVIDENCE_PART = "evidence"
_DISPOSITION_COUNT: Final = {
    "ledgered": "ledgered", "non_ledger": "non_ledger",
    "exception": "exceptions", "retryable_failure": "retryable_failures",
}


class CountInvariantError(Exception):
    """A checkpointed count pair does not partition into dispositions."""

    def __init__(self, partition: tuple[int, int]) -> None:
        super().__init__(partition)
        self.partition = partition


def _assert_count_invariant(counts: dict[str, int]) -> None:
    """Require every checkpointed occurrence to have one checkpointed disposition."""
    occurrences = counts["eligible_attachments"] + counts["malformed_messages"] + counts["messages_unavailable"]
    dispositions = counts["ledgered"] + counts["non_ledger"] + counts["exceptions"] + counts["retryable_failures"]
    if occurrences != dispositions:
        raise CountInvariantError((occurrences, dispositions))
_PollStatus = Literal["completed", "pending_work", "observed", "failed"]
_Item = tuple[str, str | None, str | None]  # part path, suffix, content hash


class Mailbox(MailboxTransport, Protocol):
    """The transport plus its resolved, selected folder (not the config override)."""

    @property
    def selected_folder(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class PollReport:
    run_id: int | None
    status: _PollStatus
    error_category: str | None
    messages_seen: int
    eligible_attachments: int
    malformed_messages: int
    messages_unavailable: int
    documents_archived: int
    ledgered: int
    non_ledger: int
    exceptions: int
    retryable_failures: int
    recovered: int
    pending_after_run: int
    cursor_uidvalidity: int | None
    cursor_last_uid: int | None

    def to_dict(self) -> dict[str, int | str | None]:
        return asdict(self)


def source_identity(account_tag: str, folder: str, uidvalidity: int, uid: int, part_path: str) -> str:
    return f"imap:{account_tag}:{folder}:{uidvalidity}:{uid}:{part_path}"


class IngestStore:
    """Own the run, discovery and occurrence writes on the ledger connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def max_event_id(self) -> int:
        return self.connection.execute("SELECT COALESCE(MAX(id), 0) FROM ProcessingEvents").fetchone()[0]

    def start_run(self, account: str, event_watermark: int, started_at: str, mode: str = "producing") -> int:
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO IngestRuns(account, status, mode, event_watermark, started_at, counts_json)
                   VALUES (?, 'running', ?, ?, ?, ?) RETURNING id""",
                (account, mode, event_watermark, started_at, json.dumps(dict.fromkeys(COUNT_KEYS, 0))),
            ).fetchone()
        return row[0]

    def select_run(self, run_id: int, epoch: _Epoch, cursor_before: int | None) -> None:
        with self.connection:
            self.connection.execute(
                """UPDATE IngestRuns SET folder = ?, uidvalidity = ?, cursor_before = ?, cursor_after = ?
                   WHERE id = ?""",
                (epoch.folder, epoch.uidvalidity, cursor_before, cursor_before, run_id),
            )

    def run_checkpoint(self, run_id: int) -> tuple[dict[str, int], int | None]:
        row = self.connection.execute(
            "SELECT counts_json, cursor_after FROM IngestRuns WHERE id = ?", (run_id,),
        ).fetchone()
        return json.loads(row[0]), row[1]

    def run_epoch(self, run_id: int) -> _Epoch | None:
        row = self.connection.execute(
            "SELECT account, folder, uidvalidity FROM IngestRuns WHERE id = ?", (run_id,),
        ).fetchone()
        return _Epoch(*row) if row[1] is not None else None

    def checkpoint_run(self, run_id: int, *, counts: dict[str, int], cursor_after: int | None) -> None:
        """Join the caller's transaction; do not commit a partial checkpoint."""
        self.connection.execute(
            "UPDATE IngestRuns SET counts_json = ?, cursor_after = ? WHERE id = ?",
            (json.dumps(counts), cursor_after, run_id),
        )

    def finish_run(
        self, run_id: int, *, observing: bool, error_category: str | None,
        counts: dict[str, int], finished_at: str,
    ) -> tuple[_PollStatus, str | None]:
        """Finalize and log the durable checkpoint, keeping the counts on an invariant failure."""
        if not observing:
            try:
                _assert_count_invariant(counts)
            except CountInvariantError:
                error_category = "count_invariant_violated"

        status: _PollStatus
        if error_category is not None:
            status = "failed"
        elif observing:
            status = "observed"
        elif counts["pending_after_run"]:
            status = "pending_work"
        else:
            status = "completed"

        with self.connection:
            self.connection.execute(
                """UPDATE IngestRuns SET status = ?, error_category = ?, counts_json = ?, finished_at = ?
                   WHERE id = ?""",
                (status, error_category, json.dumps(counts), finished_at, run_id),
            )
        if error_category is not None:
            LOGGER.warning("ingest poll failed run_id=%d category=%s", run_id, error_category)
        LOGGER.info(
            "ingest poll run_id=%d status=%s messages_seen=%d eligible_attachments=%d malformed_messages=%d "
            "documents_archived=%d ledgered=%d non_ledger=%d exceptions=%d retryable_failures=%d recovered=%d",
            run_id, status, counts["messages_seen"], counts["eligible_attachments"], counts["malformed_messages"],
            counts["documents_archived"], counts["ledgered"], counts["non_ledger"], counts["exceptions"],
            counts["retryable_failures"], counts["recovered"],
        )
        return status, error_category

    def fail_stale_runs(self, started_at: str, watermark: int) -> None:
        rows = self.connection.execute(
            "SELECT id, counts_json, event_watermark, mode FROM IngestRuns WHERE status = 'running' ORDER BY id",
        ).fetchall()
        for run_id, counts_json, event_watermark, mode in rows:
            counts: dict[str, int] = json.loads(counts_json)
            counts["documents_archived"] = self.documents_archived_since(event_watermark, through=watermark)
            self.finish_run(
                run_id, observing=mode == "observe", error_category="interrupted",
                counts=counts, finished_at=started_at,
            )

    def load_cursor(self, account: str, folder: str) -> tuple[int, int] | None:
        row = self.connection.execute(
            "SELECT uidvalidity, last_uid FROM IngestMailboxes WHERE account = ? AND folder = ?",
            (account, folder),
        ).fetchone()
        return (row[0], row[1]) if row is not None else None

    def recorded_uids(self, account: str, folder: str, uidvalidity: int) -> set[int]:
        return {row[0] for row in self.connection.execute(
            """SELECT uid FROM IngestMessages
               WHERE account = ? AND folder = ? AND uidvalidity = ? AND state != 'pending'""",
            (account, folder, uidvalidity),
        )}

    def unsettled_identities(self, account: str, folder: str) -> list[tuple[int, int]]:
        return [(row[0], row[1]) for row in self.connection.execute(
            """SELECT DISTINCT m.uidvalidity, m.uid FROM IngestAttachments a
               JOIN IngestMessages m ON m.id = a.message_row_id
               LEFT JOIN Processing p ON p.document_id = a.document_id
               WHERE m.account = ? AND m.folder = ? AND a.settled = 0
                 AND a.part_path != 'message' AND p.archive_reference IS NULL
               ORDER BY m.uidvalidity, m.uid""",
            (account, folder),
        )]

    def pending_uids(self, epoch: _Epoch) -> set[int]:
        return {row[0] for row in self.connection.execute(
            """SELECT uid FROM IngestMessages
               WHERE account = ? AND folder = ? AND uidvalidity = ? AND state = 'pending'""",
            (epoch.account, epoch.folder, epoch.uidvalidity),
        )}

    def old_pending_markers(self, epoch: _Epoch) -> list[tuple[int, int]]:
        return [(row[0], row[1]) for row in self.connection.execute(
            """SELECT uidvalidity, uid FROM IngestMessages
               WHERE account = ? AND folder = ? AND uidvalidity != ? AND state = 'pending'
               ORDER BY uidvalidity, uid""",
            (epoch.account, epoch.folder, epoch.uidvalidity),
        )]

    def mark_unavailable(self, epoch: _Epoch, uid: int, run_id: int) -> None:
        """Finalize an unfetched message and its counter pair in the caller's transaction."""
        self.connection.execute(
            """UPDATE IngestMessages SET state = 'unavailable'
               WHERE account = ? AND folder = ? AND uidvalidity = ? AND uid = ? AND state = 'pending'""",
            (epoch.account, epoch.folder, epoch.uidvalidity, uid),
        )
        counts, cursor = self.run_checkpoint(run_id)
        counts["messages_unavailable"] += 1
        counts["exceptions"] += 1
        self.checkpoint_run(run_id, counts=counts, cursor_after=cursor)

    def mark_discovered_batch(
        self, account: str, folder: str, uidvalidity: int, uids: Iterable[int], run_id: int, now: str,
    ) -> None:
        """Durably register the whole discovery batch without updating the cursor."""
        with self.connection:
            self.connection.executemany(
                """INSERT INTO IngestMessages(account, folder, uidvalidity, uid, first_run_id, state)
                   VALUES (?, ?, ?, ?, ?, 'pending') ON CONFLICT(account, folder, uidvalidity, uid) DO NOTHING""",
                ((account, folder, uidvalidity, uid, run_id) for uid in uids),
            )

    def record_message(
        self, *, account: str, folder: str, uidvalidity: int, uid: int, from_address: str | None,
        header_message_id: str | None, internal_date: str | None, items: Iterable[_Item],
        run_id: int, now: str,
    ) -> int:
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO IngestMessages(account, folder, uidvalidity, uid, from_address, header_message_id,
                   internal_date, first_run_id, fetched_at, state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'fetched')
                   ON CONFLICT(account, folder, uidvalidity, uid) DO UPDATE SET
                       fetched_at = excluded.fetched_at, state = 'fetched',
                       from_address = COALESCE(excluded.from_address, from_address),
                       header_message_id = COALESCE(excluded.header_message_id, header_message_id),
                       internal_date = COALESCE(excluded.internal_date, internal_date)
                   RETURNING id""",
                (account, folder, uidvalidity, uid, from_address, header_message_id, internal_date, run_id, now),
            ).fetchone()
            message_id: int = row[0]
            self.connection.executemany(
                """INSERT INTO IngestAttachments(message_row_id, part_path, suffix, content_hash,
                   last_run_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(message_row_id, part_path) DO NOTHING""",
                ((message_id, path, suffix, content_hash, run_id, now, now) for path, suffix, content_hash in items),
            )
            self.connection.execute(
                """INSERT INTO IngestMailboxes(account, folder, uidvalidity, last_uid, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(account, folder) DO UPDATE SET
                       uidvalidity = excluded.uidvalidity, last_uid = excluded.last_uid, updated_at = excluded.updated_at
                   WHERE excluded.uidvalidity != IngestMailboxes.uidvalidity OR excluded.last_uid > IngestMailboxes.last_uid""",
                (account, folder, uidvalidity, uid, now),
            )
            cursor_after = self.connection.execute(
                "SELECT last_uid FROM IngestMailboxes WHERE account = ? AND folder = ? AND uidvalidity = ?",
                (account, folder, uidvalidity),
            ).fetchone()[0]
            counts, _ = self.run_checkpoint(run_id)
            counts["messages_seen"] += 1
            self.checkpoint_run(run_id, counts=counts, cursor_after=cursor_after)
        return message_id

    def attachment_states(self, message_row_id: int) -> dict[str, tuple[int, bool, str, str | None]]:
        return {row[0]: (row[1], bool(row[2]), row[3], row[4]) for row in self.connection.execute(
            "SELECT part_path, id, settled, state, content_hash FROM IngestAttachments WHERE message_row_id = ?",
            (message_row_id,),
        )}

    def previous_epoch_payment(self, epoch: _Epoch, message_hash: str) -> bool:
        rows = self.connection.execute(
            "SELECT p.provenance_json FROM IngestMessages m "
            "JOIN IngestAttachments a ON a.message_row_id = m.id "
            "JOIN Processing p ON p.content_hash = a.content_hash "
            "WHERE m.account = ? AND m.folder = ? AND m.uidvalidity != ? "
            "AND a.part_path = ? AND p.kind = 'payment_evidence' AND p.state = 'non_ledger'",
            (epoch.account, epoch.folder, epoch.uidvalidity, EVIDENCE_PART),
        )
        return any(json.loads(row[0]).get("message_hash") == message_hash for row in rows)

    def image_write_failed(self, attachment_id: int, *, run_id: int, now: str) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE IngestAttachments SET state = 'retryable_failure', category = 'archive_write_failed', "
                "attempts = attempts + 1, updated_at = ?, last_run_id = ? WHERE id = ?",
                (now, run_id, attachment_id),
            )
            self.count_disposition(run_id, EVIDENCE_PART, "retryable_failure")

    def open_occurrences(self, epoch: _Epoch, *, uid: int | None = None) -> list[_Occurrence]:
        """Resolve open occurrences to live canonical documents, preferring the recorded ID."""
        rows = self.connection.execute(
            """SELECT a.id, m.uidvalidity, m.uid, a.part_path, p.document_id,
                      p.state, p.archive_reference, p.error_category, p.source_identity
               FROM IngestAttachments a JOIN IngestMessages m ON m.id = a.message_row_id
               LEFT JOIN Processing linked ON linked.document_id = a.document_id
                 AND linked.content_hash NOT LIKE 'retired:%'
               LEFT JOIN Processing p ON
                 (linked.document_id IS NOT NULL AND p.document_id = linked.document_id)
                 OR (linked.document_id IS NULL AND p.content_hash = a.content_hash)
               WHERE a.settled = 0 AND m.account = ? AND m.folder = ?
                 AND (? IS NULL OR (m.uidvalidity = ? AND m.uid = ?))
               ORDER BY m.uidvalidity, m.uid, a.part_path""",
            (epoch.account, epoch.folder, uid, epoch.uidvalidity, uid),
        )
        return [
            _Occurrence(
                row[0], row[1], row[2], row[3],
                _Canonical(Disposition(row[4], row[5], row[6], row[7]), row[8]) if row[4] is not None else None,
            )
            for row in rows
        ]

    def settle_attachment(
        self, attachment_id: int, disposition: Disposition, *, run_id: int, now: str,
        content_hash: str | None = None,
    ) -> None:
        """Mirror the disposition and checkpoint its counters in the caller's transaction."""
        row = self.connection.execute(
            """UPDATE IngestAttachments SET content_hash = COALESCE(?, content_hash), document_id = ?,
               state = ?, category = ?, settled = ?, attempts = attempts + 1, last_run_id = ?, updated_at = ?
               WHERE id = ? RETURNING part_path""",
            (content_hash, disposition.document_id, disposition.state, disposition.category,
             disposition.state in TERMINAL_STATES, run_id, now, attachment_id),
        ).fetchone()
        self.count_disposition(run_id, row[0], disposition.state)

    def count_disposition(self, run_id: int, part_path: str, state: str) -> None:
        """Checkpoint both sides of the occurrence partition, in the caller's transaction."""
        counts, cursor = self.run_checkpoint(run_id)
        counts["malformed_messages" if part_path == "message" else "eligible_attachments"] += 1
        counts[_DISPOSITION_COUNT[state]] += 1
        self.checkpoint_run(run_id, counts=counts, cursor_after=cursor)

    def documents_archived_since(self, event_watermark: int, *, through: int | None = None) -> int:
        return self.connection.execute(
            """SELECT COUNT(DISTINCT document_id) FROM ProcessingEvents
               WHERE state = 'archived' AND id > ? AND (? IS NULL OR id <= ?)""",
            (event_watermark, through, through),
        ).fetchone()[0]

    def pending_work_count(self, account: str, folder: str) -> int:
        return self.connection.execute(
            """SELECT
                   (SELECT COUNT(*) FROM IngestMessages
                    WHERE account = ? AND folder = ? AND state = 'pending')
                 + (SELECT COUNT(*) FROM IngestAttachments a
                    JOIN IngestMessages m ON m.id = a.message_row_id
                     WHERE m.account = ? AND m.folder = ? AND a.settled = 0)""",
            (account, folder, account, folder),
        ).fetchone()[0]


@dataclass(frozen=True, slots=True)
class _Epoch:
    account: str
    folder: str
    uidvalidity: int


@dataclass(frozen=True, slots=True)
class _Canonical:
    disposition: Disposition
    identity: str


@dataclass(frozen=True, slots=True)
class _Occurrence:
    id: int
    uidvalidity: int
    uid: int
    part_path: str
    document: _Canonical | None = None


@dataclass(frozen=True, slots=True)
class _Run:
    run_id: int
    clock: Callable[[], datetime]
    crash: Callable[[str], None] | None
    store: IngestStore
    watermark: int

    def now(self) -> str:
        return _timestamp(self.clock())

    def fire(self, window: str) -> None:
        if self.crash is not None:
            self.crash(window)


@dataclass(frozen=True, slots=True)
class _Producing:
    config: IngestConfig
    ledger: Ledger
    store: IngestStore
    epoch: _Epoch
    run: _Run
    packs: list[dict[str, Any]]
    ocr_backend: OCRBackend | None
    counted: set[int] = field(default_factory=set)
    retired: set[str] = field(default_factory=set)

    def handle_message(self, message: FetchedMessage) -> None:
        scan = scan_message(message.raw)
        headers = scan.message
        candidates = scan.items
        images = scan.evidence_images
        message_hash = None
        if images is not None:
            message_hash = sha256(message.raw).hexdigest()
            identity = self.identity(message.uid, EVIDENCE_PART)
            try:
                outcome = parse_evidence(headers, self.config.owner_allowlist, self.config.authserv_id, self.packs)
            except EvidenceError as exc:
                outcome = str(exc)
            except RecursionError:
                outcome = "evidence_auth"
            if scan.malformed or outcome is None:
                outcome = "evidence_subject"
            if isinstance(outcome, str):
                if scan.ignored_documents:
                    outcome += "_documents_ignored"
            elif self.store.previous_epoch_payment(self.epoch, message_hash):
                outcome = "evidence_duplicate"
            data = manifest_bytes(identity, outcome, images)
            candidates = (AttachmentCandidate(EVIDENCE_PART, ".json", data),)
            headers = None
        hashes = {item.part_path: sha256(item.data).hexdigest() for item in candidates}
        items: list[_Item] = [(item.part_path, item.suffix, hashes[item.part_path]) for item in candidates]
        if scan.malformed and images is None:
            items.append(("message", None, None))
        message_id = self.store.record_message(
            account=self.epoch.account, folder=self.epoch.folder, uidvalidity=self.epoch.uidvalidity, uid=message.uid,
            from_address=sender_address(headers) if headers is not None else None,
            header_message_id=header_message_id(headers) if headers is not None else None,
            internal_date=message.internal_date,
            items=items,
            run_id=self.run.run_id, now=self.run.now(),
        )
        self.run.fire("after_record")
        states = self.store.attachment_states(message_id)
        for item in candidates:
            attachment_id, settled, state, recorded_hash = states[item.part_path]
            if attachment_id in self.counted:
                continue
            if settled:
                with self.store.connection:
                    self.store.count_disposition(self.run.run_id, item.part_path, state)
                continue
            if images is not None and recorded_hash != hashes[item.part_path]:
                occurrence = next(
                    entry for entry in self.store.open_occurrences(self.epoch, uid=message.uid)
                    if entry.id == attachment_id
                )
                self._metadata_exception(occurrence, changed=True)
            else:
                self.settle_item(message.uid, item, attachment_id, hashes[item.part_path], images, message_hash)
            self.run.fire("after_settle")
        if scan.malformed and images is None:
            attachment_id, settled, state, _ = states["message"]
            if attachment_id not in self.counted:
                if settled:
                    with self.store.connection:
                        self.store.count_disposition(self.run.run_id, "message", state)
                else:
                    self._metadata_exception(_Occurrence(attachment_id, self.epoch.uidvalidity, message.uid, "message"))
                    self.run.fire("after_settle")

    def identity(self, uid: int, part_path: str) -> str:
        return source_identity(self.config.account_tag, self.epoch.folder, self.epoch.uidvalidity, uid, part_path)

    def settle_item(
        self, uid: int, item: AttachmentCandidate, attachment_id: int, content_hash: str,
        images: tuple[bytes, ...] | None, message_hash: str | None,
    ) -> None:
        identity = self.identity(uid, item.part_path)
        if images is None:
            result = _extraction_for(item, self.packs, self.config.entities, ocr_backend=self.ocr_backend)
            if not result.accepted and result.provenance.get("text_source") == "ocr":
                # Preserve the disposition and provenance, not rejected OCR values.
                result = replace(result, fields={})
        else:
            try:
                for image in images:
                    self.ledger.archive.write(image)
                    self.run.fire("after_image")
            except ArchiveError:
                self.store.image_write_failed(attachment_id, run_id=self.run.run_id, now=self.run.now())
                self.counted.add(attachment_id)
                return
            result = ExtractionResult(True, "payment_evidence", provenance={"message_hash": message_hash})
        # Ledger.process commits internally. Never wrap it in the occurrence transaction.
        disposition = self.ledger.process(result, item.data, source_identity=identity)
        self.run.fire("after_ledger")
        with self.store.connection:
            self.store.settle_attachment(
                attachment_id, disposition, content_hash=content_hash, run_id=self.run.run_id, now=self.run.now(),
            )
        self.counted.add(attachment_id)

    def reconcile(self, *, finalize_old: bool = False) -> None:
        """Mirror canonical outcomes and finish metadata-only mail, without a FETCH."""
        for occurrence in self.store.open_occurrences(self.epoch):
            if occurrence.part_path == "message" or (
                not self._mirror_local(occurrence) and finalize_old and occurrence.uidvalidity != self.epoch.uidvalidity
            ):
                self._metadata_exception(occurrence)

    def finalize_vanished_documents(self, uid: int) -> None:
        for occurrence in self.store.open_occurrences(self.epoch, uid=uid):
            if not self._mirror_local(occurrence):
                self._metadata_exception(occurrence)

    def _mirror_local(self, occurrence: _Occurrence) -> bool:
        """Return whether this occurrence is already handled or does not need bytes."""
        if occurrence.id in self.counted:
            return True
        if occurrence.document is None:
            return False
        disposition = occurrence.document.disposition
        if disposition.state not in TERMINAL_STATES and disposition.archive_reference is None:
            return False
        with self.store.connection:
            self.store.settle_attachment(occurrence.id, disposition, run_id=self.run.run_id, now=self.run.now())
        self.counted.add(occurrence.id)
        return True

    def _metadata_exception(self, occurrence: _Occurrence, *, changed: bool = False) -> None:
        identity = source_identity(
            self.config.account_tag, self.epoch.folder, occurrence.uidvalidity, occurrence.uid, occurrence.part_path,
        )
        malformed = occurrence.part_path == "message"
        category = "message_malformed" if malformed else "source_unavailable"
        if changed:
            category = "source_identity_changed"
        retired_id: str | None = None
        with self.store.connection:
            disposition = self.ledger.record_unarchived_source(
                identity if malformed else identity + ":unavailable", category=category, commit=False,
            )
            document = occurrence.document
            if (
                document is not None
                and document.disposition.state == "retryable_failure"
                and document.disposition.document_id not in self.retired
            ):
                # The query may already have returned another occurrence of
                # this document. Retire the shared canonical row only once.
                retired_id = document.disposition.document_id
                self.ledger.retire_unarchived_retryable(
                    retired_id, source_identity=document.identity, commit=False, record_exception=False,
                )
            self.store.settle_attachment(occurrence.id, disposition, run_id=self.run.run_id, now=self.run.now())
        if retired_id is not None:
            self.retired.add(retired_id)
        self.counted.add(occurrence.id)
        if not malformed:
            LOGGER.warning("ingest unavailable document_id=%s category=%s", disposition.document_id, category)

    def finalize_vanished_marker(self, uidvalidity: int, uid: int) -> None:
        identity = source_identity(self.config.account_tag, self.epoch.folder, uidvalidity, uid, "message")
        with self.store.connection:
            disposition = self.ledger.record_unarchived_source(
                identity + ":unavailable", category="message_unavailable", commit=False,
            )
            self.store.mark_unavailable(_Epoch(self.epoch.account, self.epoch.folder, uidvalidity), uid, self.run.run_id)
        LOGGER.warning("ingest unavailable document_id=%s category=%s", disposition.document_id, disposition.category)


def _extraction_for(
    item: AttachmentCandidate, packs: list[dict[str, Any]], entities: tuple[dict[str, Any], ...],
    *, ocr_backend: OCRBackend | None = None,
) -> ExtractionResult:
    with TemporaryDirectory(prefix="invoice-ingest-") as staging:
        path = Path(staging) / f"source{item.suffix}"
        path.write_bytes(item.data)
        try:
            return extract.process(path, packs=packs, entities=list(entities), ocr_backend=ocr_backend)
        except (OSError, sqlite3.Error, CrashSimulation):
            raise
        # Isolate document-local extractor failures without leaking their text.
        except Exception as exc:
            LOGGER.warning("ingest extraction error_type=%s", type(exc).__name__)
            return ExtractionResult(False, "other", {}, {}, exceptions=[ExceptionResult("ingest_internal_error")])


def _system_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(instant: datetime) -> str:
    return instant.replace(microsecond=0).isoformat()


class _PollRefused(Exception):
    """The poll cannot safely acquire a ledger lease."""

    def __init__(self, category: Literal["poll_already_running", "poll_database_unsupported"]) -> None:
        super().__init__(category)
        self.category = category


class _RunFailed(MailboxError):
    """An ingest-stage failure reduced to a safe run category."""


@contextmanager
def _poll_lock(connection: sqlite3.Connection) -> Iterator[None]:
    # SQLite's open filename, not the config that may have been used to open it.
    filename: str = connection.execute("PRAGMA main.database_list").fetchone()["file"]
    if not filename:
        raise _PollRefused("poll_database_unsupported")
    ledger_db = Path(filename).resolve(strict=True)
    # Hard links share data but give SQLite distinct journal/WAL filenames.
    if ledger_db.stat().st_nlink != 1:
        raise _PollRefused("poll_database_unsupported")
    fd = os.open(Path(f"{ledger_db}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _PollRefused("poll_already_running") from None
        yield
    finally:
        os.close(fd)


def poll(
    config: IngestConfig, ledger: Ledger, mailbox: Mailbox, *,
    clock: Callable[[], datetime] = _system_now, crash: Callable[[str], None] | None = None,
    ocr_backend: OCRBackend | None = None,
) -> PollReport:
    """Run one scan on a caller-owned, file-backed ledger and mailbox."""
    try:
        with _poll_lock(ledger.connection):
            return _poll_locked(config, ledger, mailbox, clock=clock, crash=crash, ocr_backend=ocr_backend)
    except _PollRefused as exc:
        return PollReport(
            run_id=None, status="failed", error_category=exc.category,
            cursor_uidvalidity=None, cursor_last_uid=None, **dict.fromkeys(COUNT_KEYS, 0),
        )


def _poll_locked(
    config: IngestConfig, ledger: Ledger, mailbox: Mailbox, *,
    clock: Callable[[], datetime], crash: Callable[[str], None] | None, ocr_backend: OCRBackend | None,
) -> PollReport:
    started = _timestamp(clock())
    store = IngestStore(ledger.connection)
    watermark = store.max_event_id()
    store.fail_stale_runs(started, watermark)
    observing = not config.entities
    run_id = store.start_run(config.account, watermark, started, "observe" if observing else "producing")
    run = _Run(run_id, clock, crash, store, watermark)

    try:
        try:
            _scan_mailbox(config, ledger, mailbox, run, ocr_backend=ocr_backend)
        except CountInvariantError:
            error_category = "count_invariant_violated"
        except MailboxError as exc:
            error_category = exc.category
        else:
            error_category = None
        return _finish_poll(run, observing, error_category)
    except (sqlite3.Error, OSError):
        try:
            store.connection.rollback()
            _finish_poll(run, observing, "storage_error")
        except (sqlite3.Error, OSError):
            LOGGER.warning("ingest storage finalization failed run_id=%d category=storage_error", run_id)
        raise


def _scan_mailbox(
    config: IngestConfig, ledger: Ledger, mailbox: Mailbox, run: _Run, *, ocr_backend: OCRBackend | None,
) -> None:
    store = run.store
    packs: list[dict[str, Any]] = []
    if config.entities:
        try:
            packs = load_packs()
        except ValueError:
            raise _RunFailed("vendor_pack_invalid") from None
        try:
            recovered = ledger.recover(archived_only=True, adopt_unlinked=True)
        except ArchiveError:
            raise _RunFailed("archive_recovery_failed") from None
        with store.connection:
            counts, cursor = store.run_checkpoint(run.run_id)
            counts["recovered"] = sum(item.state in TERMINAL_STATES for item in recovered)
            store.checkpoint_run(run.run_id, counts=counts, cursor_after=cursor)

    uidvalidity = mailbox.select()
    folder = mailbox.selected_folder
    if folder is None:
        raise MailboxError("response_invalid")
    epoch = _Epoch(config.account, folder, uidvalidity)
    current = store.load_cursor(epoch.account, folder)
    cursor_before = current[1] if current is not None and current[0] == uidvalidity else None
    store.select_run(run.run_id, epoch, cursor_before)
    candidates = set(
        mailbox.search_since(config.since_date) if cursor_before is None
        else (uid for uid in mailbox.search_from(cursor_before + 1) if uid > cursor_before)
    )
    if config.entities:
        _scan_producing(_Producing(config, ledger, store, epoch, run, packs, ocr_backend), mailbox, candidates)
    else:
        for uid in sorted(candidates):
            message = next((message for message in mailbox.fetch([uid]) if message.uid == uid), None)
            if message is not None:
                scan = scan_message(message.raw)
                with store.connection:
                    counts, cursor = store.run_checkpoint(run.run_id)
                    counts["messages_seen"] += 1
                    counts["eligible_attachments"] += scan.eligible_count
                    counts["malformed_messages"] += int(scan.malformed and scan.evidence_images is None)
                    store.checkpoint_run(run.run_id, counts=counts, cursor_after=cursor)
            run.fire("after_fetch")
            if message is None and mailbox.uid_exists(uid):
                raise MailboxError("fetch_incomplete")


def _scan_producing(producer: _Producing, mailbox: Mailbox, candidates: set[int]) -> None:
    store, epoch, run = producer.store, producer.epoch, producer.run
    producer.reconcile()
    recorded = store.recorded_uids(epoch.account, epoch.folder, epoch.uidvalidity)
    markers = store.pending_uids(epoch)
    pending = {
        uid for validity, uid in store.unsettled_identities(epoch.account, epoch.folder) if validity == epoch.uidvalidity
    }
    targets = sorted((candidates - recorded) | markers | pending)
    if targets:
        store.mark_discovered_batch(epoch.account, epoch.folder, epoch.uidvalidity, targets, run.run_id, run.now())

    for uid in targets:
        # A durable discovery marker missing from the range search may have
        # been expunged. Prove it with an exact search before skipping FETCH.
        if uid in markers and uid not in candidates and not mailbox.uid_exists(uid):
            producer.finalize_vanished_marker(epoch.uidvalidity, uid)
            continue
        fetched = mailbox.fetch([uid])
        run.fire("after_fetch")
        message = next((message for message in fetched if message.uid == uid), None)
        if message is not None:
            producer.handle_message(message)
        elif mailbox.uid_exists(uid):
            if uid not in recorded:
                raise MailboxError("fetch_incomplete")
        elif uid in recorded:
            producer.finalize_vanished_documents(uid)
        else:
            producer.finalize_vanished_marker(epoch.uidvalidity, uid)

    # A rescan may have delivered the very bytes an older epoch was missing.
    producer.reconcile(finalize_old=True)
    for uidvalidity, uid in store.old_pending_markers(epoch):
        producer.finalize_vanished_marker(uidvalidity, uid)


def _finish_poll(run: _Run, observing: bool, error_category: str | None) -> PollReport:
    store = run.store
    counts, cursor_after = store.run_checkpoint(run.run_id)
    epoch = store.run_epoch(run.run_id)
    if not observing:
        counts["documents_archived"] = store.documents_archived_since(run.watermark)
        if epoch is not None:
            counts["pending_after_run"] = store.pending_work_count(epoch.account, epoch.folder)
    status, error_category = store.finish_run(
        run.run_id, observing=observing, error_category=error_category, counts=counts, finished_at=run.now(),
    )
    return PollReport(
        run_id=run.run_id, status=status, error_category=error_category,
        cursor_uidvalidity=epoch.uidvalidity if epoch is not None else None,
        cursor_last_uid=cursor_after, **counts,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="invoice-ingest", description=__doc__,
    )
    parser.add_argument("--config", required=True, metavar="FILE", help="ingest configuration JSON")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(json.dumps({"status": "failed", "error_category": exc.category}, sort_keys=True))
        return 3
    try:
        with closing(Ledger(config.ledger_db, config.archive_dir)) as ledger, closing(ImapMailbox(
            config.host, config.username, config.password,
            folder=config.folder, port=config.port, timeout=config.timeout_seconds,
        )) as mailbox:
            report = poll(config, ledger, mailbox)
    except (sqlite3.Error, OSError):
        print(json.dumps({"status": "failed", "error_category": "storage_error"}, sort_keys=True))
        return 2
    print(json.dumps(report.to_dict(), sort_keys=True))
    return 0 if report.status != "failed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
