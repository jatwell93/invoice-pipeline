"""SQLite source of truth for the Step 2 ledger slice.

This module intentionally consumes :class:`ExtractionResult`; it does not
parse documents or alter the extraction/vendor-pack contract.  SQLite stores
money as integer cents.  Decimal is used at the boundary when values are
validated and converted, and is never converted through ``float``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import tempfile
import uuid
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .archive import ArchiveError, ArchiveWriter
from .documents import ExceptionResult, ExtractionResult
from .evidence import Evidence, read_manifest, resolve_evidence
from .fred import compare_fred
from .money import parse_money
from .statements import reconcile, statement_balance
from .validation import business_key

LOGGER = logging.getLogger(__name__)

TERMINAL_STATES = frozenset({"ledgered", "non_ledger", "exception"})
ACTIVE_STATES = frozenset({"discovered", "archived", "retryable_failure"})
STATES = TERMINAL_STATES | ACTIVE_STATES


SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS Processing (
    document_id TEXT PRIMARY KEY,
    source_identity TEXT NOT NULL UNIQUE,
    content_hash TEXT NOT NULL UNIQUE,
    archive_reference TEXT,
    original_name TEXT,
    kind TEXT,
    accepted INTEGER NOT NULL DEFAULT 0,
    fields_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    exceptions_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('discovered','archived','ledgered','non_ledger','exception','retryable_failure')),
    error_category TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ProcessingEvents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES Processing(document_id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK (state IN ('discovered','archived','ledgered','non_ledger','exception','retryable_failure')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS Invoices (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL UNIQUE REFERENCES Processing(document_id),
    entity_id TEXT NOT NULL,
    entity_name TEXT,
    supplier_id TEXT NOT NULL,
    supplier_name TEXT,
    normalized_invoice_number TEXT NOT NULL,
    business_key TEXT NOT NULL UNIQUE,
    invoice_number TEXT NOT NULL,
    document_type TEXT NOT NULL CHECK (document_type IN ('invoice','credit_note')),
    invoice_date TEXT,
    due_date TEXT,
    subtotal_cents INTEGER,
    gst_cents INTEGER,
    total_cents INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'AUD',
    source_identity TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    archive_reference TEXT NOT NULL,
    extraction_method TEXT,
    text_source TEXT NOT NULL DEFAULT 'native' CHECK (text_source IN ('native','ocr')),
    ocr_engine TEXT,
    ocr_engine_version TEXT,
    pack_id TEXT,
    pack_version TEXT,
    provenance_json TEXT NOT NULL DEFAULT '{}',
    confidence INTEGER,
    confidence_band TEXT,
    confidence_reasons TEXT,
    review_state TEXT NOT NULL DEFAULT 'unreviewed',
    processing_state TEXT NOT NULL DEFAULT 'ledgered',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS Statements (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL UNIQUE REFERENCES Processing(document_id),
    entity_id TEXT,
    entity_name TEXT,
    supplier_id TEXT,
    supplier_name TEXT,
    statement_number TEXT,
    statement_date TEXT,
    period_start TEXT,
    period_end TEXT,
    opening_balance_cents INTEGER,
    new_charges_cents INTEGER,
    credits_cents INTEGER,
    payments_cents INTEGER,
    closing_balance_cents INTEGER,
    source_identity TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    archive_reference TEXT NOT NULL,
    processing_state TEXT NOT NULL DEFAULT 'non_ledger',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS StatementLines (
    id TEXT PRIMARY KEY,
    statement_id TEXT NOT NULL REFERENCES Statements(id) ON DELETE CASCADE,
    line_order INTEGER NOT NULL,
    line_date TEXT,
    reference TEXT,
    description TEXT,
    normalized_reference TEXT,
    role TEXT NOT NULL DEFAULT 'debit' CHECK (role IN ('debit','credit','payment')),
    amount_cents INTEGER,
    source_amount_cents INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(statement_id, line_order)
);
CREATE TABLE IF NOT EXISTS StatementBalanceResults (
    statement_id TEXT PRIMARY KEY REFERENCES Statements(id) ON DELETE CASCADE,
    calculated_closing_cents INTEGER,
    stated_closing_cents INTEGER,
    difference_cents INTEGER,
    balanced INTEGER,
    reason_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS StatementReconciliations (
    id TEXT PRIMARY KEY,
    statement_id TEXT NOT NULL REFERENCES Statements(id) ON DELETE CASCADE,
    statement_line_id TEXT REFERENCES StatementLines(id) ON DELETE CASCADE,
    invoice_id TEXT REFERENCES Invoices(id) ON DELETE RESTRICT,
    flag TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    normalized_reference TEXT,
    statement_amount_cents INTEGER,
    invoice_amount_cents INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(statement_id, statement_line_id, invoice_id, flag)
);
CREATE TABLE IF NOT EXISTS FredRuns (
    id TEXT PRIMARY KEY,
    run_identity TEXT NOT NULL UNIQUE,
    report_year INTEGER NOT NULL,
    report_month INTEGER NOT NULL,
    report_run_date TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS FredVariances (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES FredRuns(id) ON DELETE CASCADE,
    reason_code TEXT,
    fred_line_ids_json TEXT NOT NULL,
    invoice_ids_json TEXT NOT NULL,
    supplier_id TEXT,
    normalized_reference TEXT,
    fred_cents INTEGER,
    ledger_cents INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(run_id, fred_line_ids_json, invoice_ids_json, reason_code)
);
CREATE TABLE IF NOT EXISTS Payments (
    id TEXT PRIMARY KEY,
    payment_identity TEXT NOT NULL UNIQUE,
    amount_cents INTEGER NOT NULL,
    payment_date TEXT,
    reference TEXT,
    source_identity TEXT,
    content_hash TEXT,
    archive_reference TEXT,
    payment_state TEXT NOT NULL DEFAULT 'unpaid',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS PaymentAllocations (
    id TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL REFERENCES Payments(id) ON DELETE CASCADE,
    invoice_id TEXT NOT NULL REFERENCES Invoices(id) ON DELETE RESTRICT,
    amount_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(payment_id, invoice_id)
);
CREATE TABLE IF NOT EXISTS BankAccounts (
    account_alias TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS BankTransactions (
    id TEXT PRIMARY KEY,
    account_alias TEXT NOT NULL REFERENCES BankAccounts(account_alias),
    posted_date TEXT NOT NULL,
    signed_cents INTEGER NOT NULL,
    reference TEXT NOT NULL,
    occurrence INTEGER NOT NULL CHECK (occurrence >= 1),
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    mode_conflict INTEGER NOT NULL DEFAULT 0,
    payment_id TEXT UNIQUE REFERENCES Payments(id),
    UNIQUE(account_alias, posted_date, signed_cents, reference, occurrence)
);
CREATE TABLE IF NOT EXISTS Exceptions (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL UNIQUE REFERENCES Processing(document_id),
    source_identity TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    archive_reference TEXT,
    category TEXT NOT NULL,
    detail TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    retryable INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_processing_hash ON Processing(content_hash);
CREATE INDEX IF NOT EXISTS idx_processing_state ON Processing(state);
CREATE INDEX IF NOT EXISTS idx_invoice_source ON Invoices(source_identity);
CREATE INDEX IF NOT EXISTS idx_invoice_hash ON Invoices(content_hash);
CREATE INDEX IF NOT EXISTS idx_invoice_business_key ON Invoices(business_key);
CREATE INDEX IF NOT EXISTS idx_statement_source ON Statements(source_identity);
CREATE INDEX IF NOT EXISTS idx_statement_lines_statement ON StatementLines(statement_id);
CREATE INDEX IF NOT EXISTS idx_statement_reconciliation_statement ON StatementReconciliations(statement_id);
CREATE INDEX IF NOT EXISTS idx_fred_variance_run ON FredVariances(run_id);
CREATE INDEX IF NOT EXISTS idx_payment_source ON Payments(source_identity);
CREATE INDEX IF NOT EXISTS idx_allocations_payment ON PaymentAllocations(payment_id);
CREATE INDEX IF NOT EXISTS idx_allocations_invoice ON PaymentAllocations(invoice_id);
CREATE INDEX IF NOT EXISTS idx_exception_state ON Exceptions(state);
CREATE TABLE IF NOT EXISTS IngestRuns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    folder TEXT,
    status TEXT NOT NULL CHECK (status IN ('running','completed','pending_work','observed','failed')),
    mode TEXT NOT NULL DEFAULT 'producing' CHECK (mode IN ('producing','observe')),
    error_category TEXT,
    uidvalidity INTEGER,
    cursor_before INTEGER,
    cursor_after INTEGER,
    event_watermark INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    counts_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS IngestMailboxes (
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account, folder)
);
CREATE TABLE IF NOT EXISTS IngestMessages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    from_address TEXT,
    header_message_id TEXT,
    internal_date TEXT,
    first_run_id INTEGER NOT NULL REFERENCES IngestRuns(id),
    fetched_at TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','fetched','unavailable')),
    UNIQUE(account, folder, uidvalidity, uid)
);
CREATE TABLE IF NOT EXISTS IngestAttachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_row_id INTEGER NOT NULL REFERENCES IngestMessages(id) ON DELETE CASCADE,
    part_path TEXT NOT NULL,
    suffix TEXT,
    content_hash TEXT,
    document_id TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ledgered','non_ledger','exception','retryable_failure')),
    category TEXT,
    settled INTEGER NOT NULL DEFAULT 0 CHECK (settled IN (0,1)),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_run_id INTEGER NOT NULL REFERENCES IngestRuns(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(message_row_id, part_path)
);
CREATE INDEX IF NOT EXISTS idx_ingest_run_status ON IngestRuns(status, id);
CREATE INDEX IF NOT EXISTS idx_ingest_attachment_open ON IngestAttachments(settled, state);
CREATE TABLE IF NOT EXISTS PayRuns (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    run_month TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','finished','superseded')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_payrun_open ON PayRuns(entity_id) WHERE state = 'open';
CREATE TABLE IF NOT EXISTS PayRunRevisions (
    run_id TEXT NOT NULL REFERENCES PayRuns(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    run_date TEXT NOT NULL,
    grace_days INTEGER NOT NULL,
    window_end TEXT NOT NULL,
    created_at TEXT NOT NULL,
    workbook_path TEXT,
    PRIMARY KEY (run_id, revision)
);
CREATE TABLE IF NOT EXISTS PayRunLines (
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    invoice_id TEXT NOT NULL REFERENCES Invoices(id),
    block TEXT NOT NULL CHECK (block IN ('recommended','not_due','check_first','awaiting_bank')),
    due_date TEXT,
    amount_cents INTEGER NOT NULL,
    seen_answer TEXT,
    seen_notes TEXT,
    PRIMARY KEY (run_id, revision, invoice_id),
    FOREIGN KEY (run_id, revision) REFERENCES PayRunRevisions(run_id, revision)
);
CREATE TABLE IF NOT EXISTS PayRunFiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    file_sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (run_id, revision, file_sha256),
    FOREIGN KEY (run_id, revision) REFERENCES PayRunRevisions(run_id, revision)
);
CREATE TABLE IF NOT EXISTS PayRunDecisions (
    business_key TEXT PRIMARY KEY,
    answer TEXT CHECK (answer IN ('Y','N')),
    notes TEXT,
    run_id TEXT NOT NULL REFERENCES PayRuns(id),
    run_month TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Disposition:
    document_id: str
    state: str
    archive_reference: str | None = None
    category: str | None = None

    @property
    def disposition(self) -> str:
        return self.state


class CrashSimulation(RuntimeError):
    """Testable crash boundary after archive or during terminal persistence."""


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _json_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return {"__decimal__": str(value)}
    if isinstance(value, bytes):
        return {"__bytes__": value.hex()}
    raise TypeError(f"unsupported metadata value: {type(value).__name__}")


def _json_hook(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"__decimal__"}:
        return Decimal(value["__decimal__"])
    if isinstance(value, dict) and set(value) == {"__bytes__"}:
        return bytes.fromhex(value["__bytes__"])
    return value


def _safe_metadata(value: Any, *, key: str = "") -> Any:
    """Remove obvious document-content fields before metadata persistence."""
    blocked = {"text", "markdown", "content", "source_bytes", "raw", "document"}
    if key.casefold() in blocked:
        return None
    if isinstance(value, dict):
        return {str(k): _safe_metadata(v, key=str(k)) for k, v in value.items() if str(k).casefold() not in blocked}
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value]
    if isinstance(value, (str, int, bool, float, Decimal, date, datetime)) or value is None:
        # Float values can occur in an extractor's confidence metadata.  They
        # are not used for money and are serialized only as metadata strings.
        return str(value) if isinstance(value, float) else value
    return str(value)


def _metadata_json(value: Any) -> str:
    return json.dumps(_safe_metadata(value), default=_json_default, sort_keys=True, separators=(",", ":"))


def _load_json(value: str, default: Any) -> Any:
    try:
        return json.loads(value, object_hook=_json_hook)
    except (TypeError, ValueError):
        return default


def _date_value(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _cents(value: Any, *, required: bool = False) -> int | None:
    parsed = parse_money(value)
    if parsed is None:
        if required:
            raise ValueError("money_missing")
        return None
    return int(parsed * Decimal(100))


def _field_cents(fields: dict[str, Any], cents_name: str, money_name: str) -> int | None:
    """Read an already-cent value or convert an ExtractionResult money value."""
    if cents_name in fields and fields[cents_name] is not None:
        value = fields[cents_name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("invalid_money_cents")
        return value
    return _cents(fields.get(money_name))


def _line_cents(line: dict[str, Any]) -> int | None:
    return _field_cents(line, "amount_cents", "amount")


def _safe_category(code: Any, fallback: str) -> str:
    # Extraction exception codes are categories, not diagnostic details.  A
    # deliberately small character set prevents accidental text propagation.
    value = str(code or fallback).casefold()
    value = re.sub(r"[^a-z0-9_.:-]", "_", value)
    return value[:80] or fallback


class Ledger:
    """SQLite ledger and transactional processing adapter."""

    def __init__(
        self,
        database: str | Path | sqlite3.Connection = ":memory:",
        archive: ArchiveWriter | str | Path | None = None,
        *,
        archive_dir: str | Path | None = None,
    ):
        if isinstance(database, sqlite3.Connection):
            self.connection = database
            self._owns_connection = False
        else:
            target = str(database)
            self.connection = sqlite3.connect(target)
            self._owns_connection = True
        self.connection.row_factory = sqlite3.Row
        create_schema(self.connection)
        archive = archive if archive is not None else archive_dir
        if archive is None:
            # A caller that needs restart durability supplies an explicit
            # archive directory.  The convenience default is isolated from
            # the repository so synthetic callers cannot create product data
            # beside their tests.
            archive = tempfile.mkdtemp(prefix="invoice-ledger-archive-")
        self.archive = archive if isinstance(archive, ArchiveWriter) else ArchiveWriter(archive)

    @classmethod
    def connect(cls, database: str | Path = ":memory:", archive: ArchiveWriter | str | Path | None = None) -> Ledger:
        return cls(database, archive)

    def close(self) -> None:
        if self._owns_connection:
            self.connection.close()

    def _record_state(self, document_id: str, state: str, *, commit: bool = False) -> None:
        timestamp = _now()
        self.connection.execute(
            "INSERT INTO ProcessingEvents(document_id, state, created_at) VALUES (?, ?, ?)",
            (document_id, state, timestamp),
        )
        if commit:
            self.connection.commit()

    def state_history(self, document_id: str) -> list[str]:
        rows = self.connection.execute(
            "SELECT state FROM ProcessingEvents WHERE document_id = ? ORDER BY id", (document_id,)
        ).fetchall()
        return [row[0] for row in rows]

    def _find_existing(self, source_identity: str, content_hash: str, document_id: str) -> sqlite3.Row | None:
        return self.connection.execute(
            """SELECT * FROM Processing
               WHERE source_identity = ? OR content_hash = ?
                  OR (document_id = ? AND content_hash NOT LIKE 'retired:%')
               ORDER BY created_at LIMIT 1""",
            (source_identity, content_hash, document_id),
        ).fetchone()

    def _disposition_from_row(self, row: sqlite3.Row) -> Disposition:
        return Disposition(row["document_id"], row["state"], row["archive_reference"], row["error_category"])

    def process(
        self,
        result: ExtractionResult,
        source_bytes: bytes | bytearray | memoryview,
        *,
        source_identity: str | None = None,
        document_id: str | None = None,
        original_name: str | None = None,
        simulate_crash_after_archive: bool = False,
        fail_terminal_write: bool = False,
    ) -> Disposition:
        """Archive and ledger one existing Step 1 ``ExtractionResult``.

        ``source_identity`` is the stable message/attachment identity when one
        exists.  For folder-only use the content hash is a deterministic
        identity.  Replays return the prior disposition and never duplicate a
        business row.  A record that was never archived (a failed archive
        write, or a crash before it) is archived from the replayed bytes.
        """
        if not isinstance(source_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("source_bytes must be bytes-like")
        data = bytes(source_bytes)
        content_hash = hashlib.sha256(data).hexdigest()
        identity = str(source_identity or document_id or f"sha256:{content_hash}")
        safe_document_id = str(document_id or f"doc-{content_hash[:24]}")
        existing = self._find_existing(identity, content_hash, safe_document_id)
        if existing is not None:
            if existing["state"] in TERMINAL_STATES:
                return self._disposition_from_row(existing)
            if existing["archive_reference"]:
                if simulate_crash_after_archive:
                    return self._disposition_from_row(existing)
            else:
                # Recovery can only resume from an archive object, so a record
                # that was never archived (a failed archive write, or a crash
                # before it) is completed from the bytes in hand.
                # A source identity is immutable: different bytes are rejected
                # rather than archived in place of the original content.
                if existing["content_hash"] != content_hash:
                    return self._mark_safe_exception(existing["document_id"], "source_identity_changed")
                failed = self._archive_document(
                    existing["document_id"], data, original_name,
                    simulate_crash_after_archive=simulate_crash_after_archive,
                )
                if failed is not None:
                    return failed
            return self._finish(existing["document_id"], fail_terminal_write=fail_terminal_write)

        # A retired row keeps its primary key and event history, but does not
        # own the live replay identity. Choose a free key for the new row.
        base_id = safe_document_id
        suffix = 0
        while self.connection.execute(
            "SELECT 1 FROM Processing WHERE document_id = ?", (safe_document_id,),
        ).fetchone() is not None:
            suffix += 1
            safe_document_id = f"{base_id}-{suffix}"

        timestamp = _now()
        # Rejected OCR extractions keep their provenance but not unverified field values.
        fields = result.fields if result.accepted or result.provenance.get("text_source") != "ocr" else {}
        fields_json = _metadata_json(fields)
        provenance_json = _metadata_json(result.provenance)
        exceptions_json = _metadata_json([exception.code for exception in result.exceptions])
        self.connection.execute(
            """INSERT INTO Processing(document_id, source_identity, content_hash,
               original_name, kind, accepted, fields_json, provenance_json,
               exceptions_json, state, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?, ?)""",
            (safe_document_id, identity, content_hash, original_name, result.kind,
             int(bool(result.accepted)), fields_json, provenance_json,
             exceptions_json, timestamp, timestamp),
        )
        self._record_state(safe_document_id, "discovered")
        self.connection.commit()

        failed = self._archive_document(
            safe_document_id, data, original_name,
            simulate_crash_after_archive=simulate_crash_after_archive,
        )
        if failed is not None:
            return failed
        return self._finish(safe_document_id, fail_terminal_write=fail_terminal_write)

    # A named adapter is useful to callers that want to make the Step 1/Step 2
    # seam explicit.
    process_extraction = process
    ingest = process

    def process_batch(self, records: Iterable[Any]) -> dict[str, Any]:
        """Process records and return deterministic counts plus safe IDs.

        Each record may be ``(ExtractionResult, bytes)`` or a mapping with
        ``result``/``extraction`` and ``source_bytes``/``bytes`` keys.  Optional
        keyword arguments are read only from a mapping's ``options`` value;
        this keeps the batch adapter independent of any mailbox implementation.
        """
        results: list[Disposition] = []
        counts = {state: 0 for state in ("ledgered", "non_ledger", "exception", "retryable_failure")}
        for record in records:
            options: dict[str, Any] = {}
            if isinstance(record, dict):
                result = record.get("result", record.get("extraction"))
                source_bytes = record.get("source_bytes", record.get("bytes"))
                options = dict(record.get("options", {}))
                for key in ("source_identity", "document_id", "original_name"):
                    if key in record:
                        options[key] = record[key]
            else:
                result, source_bytes = record[:2]
            disposition = self.process(result, source_bytes, **options)
            results.append(disposition)
            counts[disposition.state] = counts.get(disposition.state, 0) + 1
        return {
            "counts": counts,
            "document_ids": [item.document_id for item in results],
            "dispositions": results,
        }

    process_many = process_batch

    def _archive_document(
        self,
        document_id: str,
        data: bytes,
        original_name: str | None,
        *,
        simulate_crash_after_archive: bool = False,
    ) -> Disposition | None:
        """Write the archive object and move the record to ``archived``.

        Returns a retryable disposition when the write fails.  Raises
        :class:`CrashSimulation` after the write when asked to.
        """
        try:
            entry = self.archive.write(data, source_name=original_name)
        except ArchiveError:
            return self._set_retryable(document_id, "archive_write_failed")
        self._link_archive(document_id, entry.content_hash, entry.reference)
        if simulate_crash_after_archive:
            raise CrashSimulation("crash_after_archive")
        return None

    def _link_archive(self, document_id: str, content_hash: str, reference: str) -> None:
        with self.connection:
            updated = self.connection.execute(
                "UPDATE Processing SET archive_reference = ?, state = 'archived', updated_at = ? "
                "WHERE document_id = ? AND content_hash = ? AND archive_reference IS NULL "
                "AND state IN ('discovered','retryable_failure')",
                (reference, _now(), document_id, content_hash),
            )
            if updated.rowcount:
                self._record_state(document_id, "archived")

    def _set_retryable(self, document_id: str, category: str) -> Disposition:
        timestamp = _now()
        updated = self.connection.execute(
            "UPDATE Processing SET state = 'retryable_failure', error_category = ?, attempts = attempts + 1, "
            "updated_at = ? WHERE document_id = ? AND state IN ('discovered','archived','retryable_failure')",
            (_safe_category(category, "retryable_failure"), timestamp, document_id),
        )
        if not updated.rowcount:
            self.connection.commit()
            return self._disposition_from_row(self.connection.execute(
                "SELECT * FROM Processing WHERE document_id = ?", (document_id,),
            ).fetchone())
        self._record_state(document_id, "retryable_failure")
        self.connection.commit()
        LOGGER.warning("ledger retryable failure document_id=%s category=%s", document_id, _safe_category(category, "retryable_failure"))
        return Disposition(document_id, "retryable_failure", self._archive_ref(document_id), _safe_category(category, "retryable_failure"))

    def _archive_ref(self, document_id: str) -> str | None:
        row = self.connection.execute("SELECT archive_reference FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
        return row[0] if row else None

    def _finish(self, document_id: str, *, fail_terminal_write: bool = False) -> Disposition:
        row = self.connection.execute("SELECT * FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        if row["state"] in TERMINAL_STATES:
            return self._disposition_from_row(row)
        if not row["archive_reference"]:
            return self._set_retryable(document_id, "archive_missing")
        outcome = None
        try:
            data = self.archive.read(row["archive_reference"])
            if row["kind"] == "payment_evidence":
                if row["archive_reference"] != self.archive.reference_for(row["content_hash"]):
                    raise ArchiveError("archive_integrity_failed")
                outcome = read_manifest(self.archive, row["source_identity"], data)
        except ArchiveError:
            return self._set_retryable(document_id, "archive_integrity_failed")

        try:
            with self.connection:
                if outcome is not None:
                    self.connection.execute("BEGIN IMMEDIATE")
                    current = self.connection.execute(
                        "SELECT * FROM Processing WHERE document_id = ?", (document_id,),
                    ).fetchone()
                    if current["state"] in TERMINAL_STATES:
                        return self._disposition_from_row(current)
                    self.connection.execute("SAVEPOINT evidence_effects")
                    try:
                        if any(current[key] != row[key] for key in ("source_identity", "content_hash", "archive_reference", "kind")):
                            raise ValueError("evidence_source_changed")
                        disposition = self._write_evidence(current, outcome)
                    except (ValueError, TypeError):
                        self.connection.execute("ROLLBACK TO evidence_effects")
                        category = "evidence_invalid_data"
                        self._insert_exception(current, category, retryable=False)
                        disposition = Disposition(document_id, "exception", current["archive_reference"], category)
                    self.connection.execute("RELEASE evidence_effects")
                else:
                    result = ExtractionResult(
                        bool(row["accepted"]), row["kind"] or "other",
                        _load_json(row["fields_json"], {}),
                        _load_json(row["provenance_json"], {}),
                        exceptions=[ExceptionResult(code) for code in _load_json(row["exceptions_json"], [])],
                    )
                    disposition = self._write_terminal(row, result)
                if fail_terminal_write:
                    raise CrashSimulation("terminal_write_failure")
                self.connection.execute(
                    "UPDATE Processing SET state = ?, updated_at = ?, error_category = ? WHERE document_id = ?",
                    (disposition.state, _now(), disposition.category, document_id),
                )
                self._record_state(document_id, disposition.state)
                return disposition
        except CrashSimulation:
            # The context manager rolls back all ledger/exception writes.  The
            # archived state is intentionally retained for restart recovery.
            self.connection.rollback()
            raise
        except (sqlite3.Error, ValueError, TypeError) as exc:
            self.connection.rollback()
            category = "terminal_write_failed" if outcome is not None else _safe_category(str(exc), "terminal_write_failed")
            return self._set_retryable(document_id, category)

    def _write_evidence(self, row: sqlite3.Row, outcome: Evidence | str) -> Disposition:
        if isinstance(outcome, str):
            category = outcome
        else:
            resolution = resolve_evidence(self.connection, outcome)
            category = resolution.rejection
            disputed = resolution.dispute_ids
            if resolution.allocations or disputed:
                payment_id = self.create_payment(
                    payment_identity=row["source_identity"], amount_cents=outcome.total_cents,
                    payment_date=outcome.paid_on, reference=outcome.ref,
                    source_identity=row["source_identity"], content_hash=row["content_hash"],
                    archive_reference=row["archive_reference"],
                    payment_state="disputed" if disputed else "owner-evidenced", commit=False,
                )
                for invoice_id, cents in resolution.allocations:
                    self.allocate_payment(payment_id, invoice_id, amount_cents=cents, commit=False)
                for invoice_id in disputed:
                    self.allocate_payment(
                        payment_id, invoice_id, amount_cents=outcome.total_cents if len(disputed) == 1 else 0,
                        commit=False,
                    )
        if category:
            self._insert_exception(row, category, retryable=False)
            return Disposition(row["document_id"], "exception", row["archive_reference"], category)
        return Disposition(row["document_id"], "non_ledger", row["archive_reference"])

    def _write_terminal(self, row: sqlite3.Row, result: ExtractionResult) -> Disposition:
        if not result.accepted:
            exception = result.exception
            category = _safe_category(exception.code if exception else "invalid_extraction", "invalid_extraction")
            self._insert_exception(row, category, retryable=False)
            return Disposition(row["document_id"], "exception", row["archive_reference"], category)

        if result.kind in {"invoice", "credit_note"}:
            try:
                self._insert_invoice(row, result)
            except ValueError as exc:
                category = _safe_category(str(exc), "invalid_extraction")
                self._insert_exception(row, category, retryable=False)
                return Disposition(row["document_id"], "exception", row["archive_reference"], category)
            return Disposition(row["document_id"], "ledgered", row["archive_reference"])

        if result.kind == "statement":
            try:
                self._insert_statement(row, result)
            except ValueError as exc:
                category = _safe_category(str(exc), "invalid_statement")
                self._insert_exception(row, category, retryable=False)
                return Disposition(row["document_id"], "exception", row["archive_reference"], category)
        elif result.kind not in {"remittance", "reminder", "proforma", "other", "fred_report"}:
            category = _safe_category("unsupported_document", "unsupported_document")
            self._insert_exception(row, category, retryable=False)
            return Disposition(row["document_id"], "exception", row["archive_reference"], category)
        return Disposition(row["document_id"], "non_ledger", row["archive_reference"])

    def _insert_invoice(self, row: sqlite3.Row, result: ExtractionResult) -> str:
        fields = result.fields
        entity_id = fields.get("entity_id") or fields.get("entity")
        supplier_id = fields.get("supplier_id") or fields.get("supplier")
        number = fields.get("invoice_number")
        if not entity_id or not supplier_id or not number:
            raise ValueError("required_invoice_identity")
        ex = _field_cents(fields, "subtotal_cents", "ex_gst")
        gst = _field_cents(fields, "gst_cents", "gst")
        total = _field_cents(fields, "total_cents", "inc_gst")
        if total is None:
            raise ValueError("money_missing")
        key_parts = business_key(entity_id, supplier_id, number)
        if not all(key_parts):
            raise ValueError("invalid_business_key")
        key = "|".join(key_parts)
        existing = self.connection.execute("SELECT id, total_cents FROM Invoices WHERE business_key = ?", (key,)).fetchone()
        if existing is not None:
            if existing["total_cents"] != total:
                raise ValueError("business_key_total_changed")
            return existing["id"]
        text_source = result.provenance.get("text_source", "native")
        if text_source not in ("native", "ocr"):
            raise ValueError("invalid_text_source")
        ocr_engine = ocr_engine_version = None
        if text_source == "ocr":
            ocr_engine = result.provenance.get("ocr_engine")
            ocr_engine_version = result.provenance.get("ocr_engine_version")
            if not all(isinstance(value, str) and value.strip() for value in (ocr_engine, ocr_engine_version)):
                raise ValueError("missing_ocr_engine_metadata")
        timestamp = _now()
        invoice_id = str(uuid.uuid4())
        self.connection.execute(
            """INSERT INTO Invoices(
              id, document_id, entity_id, entity_name, supplier_id, supplier_name,
              normalized_invoice_number, business_key, invoice_number, document_type,
              invoice_date, due_date, subtotal_cents, gst_cents, total_cents,
              currency, source_identity, content_hash, archive_reference,
              extraction_method, text_source, ocr_engine, ocr_engine_version,
              pack_id, pack_version, provenance_json,
              confidence, confidence_band, confidence_reasons, review_state,
              processing_state, created_at, updated_at)
              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (invoice_id, row["document_id"], str(entity_id), fields.get("entity"), str(supplier_id), fields.get("supplier"),
             key_parts[2], key, str(number), result.kind, _date_value(fields.get("invoice_date")),
             _date_value(fields.get("due_date")), ex, gst, total, str(fields.get("currency", "AUD")),
             row["source_identity"], row["content_hash"], row["archive_reference"],
             fields.get("extraction_method") or result.provenance.get("extraction_method"),
             text_source, ocr_engine, ocr_engine_version,
             fields.get("pack_id"), str(fields["pack_version"]) if fields.get("pack_version") is not None else None,
             _metadata_json(result.provenance), fields.get("confidence"), fields.get("confidence_band"),
             fields.get("confidence_reasons"), fields.get("review_state", "unreviewed"), "ledgered", timestamp, timestamp),
        )
        return invoice_id

    def _insert_statement(self, row: sqlite3.Row, result: ExtractionResult) -> str:
        fields = result.fields
        entity_id = fields.get("entity_id") or fields.get("entity")
        supplier_id = fields.get("supplier_id") or fields.get("supplier")
        period_start = _date_value(fields.get("period_start"))
        period_end = _date_value(fields.get("period_end"))
        if not entity_id or not supplier_id or not period_start or not period_end:
            raise ValueError("insufficient_statement_scope")
        lines = fields.get("lines")
        if not isinstance(lines, (list, tuple)) or not lines:
            raise ValueError("missing_statement_lines")
        balances = (
            _field_cents(fields, "opening_balance_cents", "opening_balance"),
            _field_cents(fields, "new_charges_cents", "new_charges"),
            _field_cents(fields, "credits_cents", "credits"),
            _field_cents(fields, "payments_cents", "payments"),
            _field_cents(fields, "closing_balance_cents", "closing_balance"),
        )
        statement_id = str(uuid.uuid4())
        line_rows = []
        for line_order, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValueError("invalid_statement_line")
            reference = line.get("reference") or line.get("invoice_number")
            if not reference:
                raise ValueError("missing_statement_line_reference")
            role = str(line.get("role", "debit")).casefold()
            if role not in {"debit", "credit", "payment"}:
                raise ValueError("invalid_statement_line_role")
            source_cents = _line_cents(line)
            if source_cents is None:
                raise ValueError("money_missing")
            amount_cents = abs(source_cents) if role in {"credit", "payment"} else source_cents
            line_rows.append(
                (str(uuid.uuid4()), statement_id, line_order, _date_value(line.get("date") or line.get("line_date")),
                 reference, line.get("description"), business_key("x", "x", reference)[2], role, amount_cents, source_cents)
            )

        # Validation ends here: a ValueError raised after the first INSERT
        # would leave a partial statement behind an exception disposition.
        timestamp = _now()
        self.connection.execute(
            """INSERT INTO Statements(
              id, document_id, entity_id, entity_name, supplier_id, supplier_name,
              statement_number, statement_date, period_start, period_end,
              opening_balance_cents, new_charges_cents, credits_cents,
              payments_cents, closing_balance_cents, source_identity,
              content_hash, archive_reference, processing_state, created_at, updated_at)
              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'non_ledger', ?, ?)""",
            (statement_id, row["document_id"], str(entity_id), fields.get("entity"),
             str(supplier_id), fields.get("supplier"), fields.get("statement_number"),
             _date_value(fields.get("statement_date")), period_start, period_end,
             *balances, row["source_identity"], row["content_hash"], row["archive_reference"], timestamp, timestamp),
        )
        for values in line_rows:
            self.connection.execute(
                """INSERT INTO StatementLines(
                   id, statement_id, line_order, line_date, reference, description,
                   normalized_reference, role, amount_cents, source_amount_cents, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*values, timestamp),
            )
        balance = statement_balance(*balances)
        self.connection.execute(
            """INSERT INTO StatementBalanceResults(statement_id, calculated_closing_cents,
               stated_closing_cents, difference_cents, balanced, reason_code, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (statement_id, balance.calculated_closing_cents, balance.stated_closing_cents,
             balance.difference_cents, None if balance.balanced is None else int(balance.balanced),
             balance.reason_code, timestamp, timestamp),
        )
        line_rows = [dict(item) for item in self.connection.execute(
            "SELECT * FROM StatementLines WHERE statement_id = ? ORDER BY line_order", (statement_id,)
        ).fetchall()]
        invoice_rows = [dict(item) for item in self.connection.execute(
            "SELECT * FROM Invoices WHERE entity_id = ? AND supplier_id = ?", (str(entity_id), str(supplier_id))
        ).fetchall()]
        for item in reconcile(line_rows, invoice_rows, entity_id=str(entity_id), supplier_id=str(supplier_id), period_start=period_start, period_end=period_end):
            self.connection.execute(
                """INSERT INTO StatementReconciliations(id, statement_id, statement_line_id,
                   invoice_id, flag, reason_code, normalized_reference, statement_amount_cents,
                   invoice_amount_cents, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), statement_id, item.statement_line_id, item.invoice_id,
                 item.flag.value, item.reason_code, item.normalized_reference,
                 item.statement_amount_cents, item.invoice_amount_cents, timestamp),
            )
        return statement_id

    def _insert_exception(self, row: sqlite3.Row, category: str, *, retryable: bool) -> None:
        self.connection.execute(
            """INSERT INTO Exceptions(
               id, document_id, source_identity, content_hash, archive_reference,
               category, detail, state, retryable, attempts, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)""",
            (str(uuid.uuid4()), row["document_id"], row["source_identity"], row["content_hash"], row["archive_reference"],
             category, f"category:{category}", int(retryable), row["attempts"], _now(), _now()),
        )

    def _mark_safe_exception(self, document_id: str, category: str) -> Disposition:
        row = self.connection.execute("SELECT * FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        if row["state"] in TERMINAL_STATES:
            return self._disposition_from_row(row)
        with self.connection:
            self._insert_exception(row, _safe_category(category, "processing_error"), retryable=False)
            self.connection.execute("UPDATE Processing SET state = 'exception', error_category = ?, updated_at = ? WHERE document_id = ?", (category, _now(), document_id))
            self._record_state(document_id, "exception")
        return Disposition(document_id, "exception", row["archive_reference"], category)

    def retire_unarchived_retryable(
        self, document_id: str, *, source_identity: str, commit: bool = True, record_exception: bool = True,
    ) -> None:
        """Retire an unarchived retryable row so its bytes can never replay.

        Keep the row and events for audit. Ingest uses ``commit=False`` to own
        the transaction and ``record_exception=False`` when its separate
        occurrence record already provides the owner-visible exception.
        """
        row = self.connection.execute("SELECT * FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        if row["state"] != "retryable_failure" or row["archive_reference"] is not None:
            raise ValueError("retire_requires_unarchived_retryable")
        with (self.connection if commit else nullcontext()):
            self.connection.execute(
                """UPDATE Processing
                   SET source_identity = ?, content_hash = ?, state = 'exception',
                       error_category = 'source_unavailable', updated_at = ?
                   WHERE document_id = ?""",
                (source_identity + ":retired", f"retired:{document_id}", _now(), document_id),
            )
            self._record_state(document_id, "exception")
            if record_exception:
                retired = self.connection.execute(
                    "SELECT * FROM Processing WHERE document_id = ?", (document_id,),
                ).fetchone()
                self._insert_exception(retired, "source_unavailable", retryable=False)

    def record_unarchived_source(
        self, source_identity: str, *, category: str, commit: bool = True,
    ) -> Disposition:
        """Record a terminal, owner-visible exception for unarchived bytes.

        No archive object is written, so a later real delivery of the same
        content still ledgers under its own identity. With ``commit=False``,
        the caller owns the transaction and must commit or roll back.
        """
        existing = self._find_existing(source_identity, "", "")
        if existing is not None:
            return self._disposition_from_row(existing)
        safe_category = _safe_category(category, "source_unavailable")
        content_hash = hashlib.sha256(b"unarchived-source\x00" + source_identity.encode("utf-8")).hexdigest()
        document_id = f"doc-{content_hash[:24]}"
        timestamp = _now()
        with (self.connection if commit else nullcontext()):
            self.connection.execute(
                """INSERT INTO Processing(document_id, source_identity, content_hash,
                   original_name, kind, accepted, fields_json, provenance_json,
                   exceptions_json, state, error_category, created_at, updated_at)
                   VALUES (?, ?, ?, NULL, NULL, 0, '{}', '{}', ?, 'exception', ?, ?, ?)""",
                (document_id, source_identity, content_hash,
                 _metadata_json([safe_category]), safe_category, timestamp, timestamp),
            )
            row = self.connection.execute("SELECT * FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
            self._record_state(document_id, "exception")
            self._insert_exception(row, safe_category, retryable=False)
        return Disposition(document_id, "exception", None, safe_category)

    def _adopt_unlinked_objects(self) -> None:
        """Link unarchived rows to objects already present in the archive.

        Only a verified 64-character lowercase SHA-256 hash matching an
        unsettled document occurrence is adopted; a missing object leaves the
        row untouched for byte re-fetch, and any other archive failure
        surfaces to the caller (rows stay open) so the recovery run can be
        reported as ``archive_recovery_failed``.
        """
        rows = self.connection.execute(
            """SELECT document_id, content_hash FROM Processing
               WHERE state IN ('discovered','retryable_failure') AND archive_reference IS NULL
                 AND EXISTS (
                     SELECT 1 FROM IngestAttachments
                     WHERE IngestAttachments.content_hash = Processing.content_hash
                       AND IngestAttachments.settled = 0
                 )
               ORDER BY created_at, document_id"""
        ).fetchall()
        for row in rows:
            content_hash = row["content_hash"]
            if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
                continue
            reference = self.archive.reference_for(content_hash)
            try:
                self.archive.read(reference)
            except ArchiveError as exc:
                if isinstance(getattr(exc, "__cause__", None), FileNotFoundError):
                    continue
                raise
            self._link_archive(row["document_id"], content_hash, reference)

    def recover(self, *, archived_only: bool = False, adopt_unlinked: bool = False) -> list[Disposition]:
        """Resume archived/retryable work using only archive references."""
        if adopt_unlinked:
            self._adopt_unlinked_objects()
        query = "SELECT document_id FROM Processing WHERE state IN ('archived','retryable_failure')"
        if archived_only:
            query += " AND archive_reference IS NOT NULL"
        rows = self.connection.execute(query + " ORDER BY created_at, document_id").fetchall()
        return [self._finish(row[0]) for row in rows]

    recover_pending = recover

    def transition(self, document_id: str, target: str) -> Disposition:
        """Expose guarded state transitions for operational integrations."""
        if target not in STATES:
            raise ValueError("invalid_processing_state")
        row = self.connection.execute("SELECT * FROM Processing WHERE document_id = ?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        allowed = {"discovered": {"archived", "retryable_failure"}, "archived": TERMINAL_STATES | {"retryable_failure"}, "retryable_failure": {"archived", *TERMINAL_STATES}}
        if target not in allowed.get(row["state"], set()):
            raise ValueError("invalid_state_transition")
        with self.connection:
            self.connection.execute("UPDATE Processing SET state = ?, updated_at = ? WHERE document_id = ?", (target, _now(), document_id))
            self._record_state(document_id, target)
        return Disposition(document_id, target, row["archive_reference"])

    def create_payment(
        self,
        amount: Any = None,
        *,
        payment_identity: str,
        amount_cents: int | None = None,
        payment_date: Any = None,
        reference: str | None = None,
        source_identity: str | None = None,
        content_hash: str | None = None,
        archive_reference: str | None = None,
        payment_state: str = "unpaid",
        commit: bool = True,
    ) -> str:
        if amount_cents is not None:
            if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
                raise ValueError("invalid_money_cents")
            cents = amount_cents
        else:
            cents = _cents(amount, required=True)
        payment_id = str(uuid.uuid4())
        timestamp = _now()
        with (self.connection if commit else nullcontext()):
            self.connection.execute(
                """INSERT INTO Payments(id, payment_identity, amount_cents, payment_date,
                   reference, source_identity, content_hash, archive_reference,
                   payment_state, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (payment_id, payment_identity, cents, _date_value(payment_date), reference, source_identity,
                 content_hash, archive_reference, payment_state, timestamp, timestamp),
            )
        return payment_id

    add_payment = create_payment

    def record_fred_comparison(
        self,
        *,
        run_identity: str,
        year: int,
        month: int,
        report_run_date: date,
        fred_lines: Iterable[dict[str, Any]],
    ) -> str:
        """Persist one idempotent Fred comparison and its audit evidence."""
        existing = self.connection.execute(
            "SELECT id FROM FredRuns WHERE run_identity = ?", (run_identity,)
        ).fetchone()
        if existing is not None:
            return str(existing["id"])
        invoice_rows = [dict(row) for row in self.connection.execute("SELECT * FROM Invoices").fetchall()]
        variances = compare_fred(
            fred_lines, invoice_rows, year=year, month=month, report_run_date=report_run_date
        )
        run_id = str(uuid.uuid4())
        timestamp = _now()
        with self.connection:
            self.connection.execute(
                "INSERT INTO FredRuns(id, run_identity, report_year, report_month, report_run_date, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, run_identity, year, month, report_run_date.isoformat(), timestamp),
            )
            for variance in variances:
                self.connection.execute(
                    """INSERT INTO FredVariances(id, run_id, reason_code, fred_line_ids_json,
                       invoice_ids_json, supplier_id, normalized_reference, fred_cents,
                       ledger_cents, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), run_id, variance.reason.value if variance.reason else None,
                     json.dumps(variance.fred_line_ids), json.dumps(variance.invoice_ids),
                     variance.supplier_id, variance.normalized_reference, variance.fred_cents,
                     variance.ledger_cents, timestamp),
                )
        return run_id

    compare_fred = record_fred_comparison

    def allocate_payment(
        self,
        payment_id: str,
        invoice_id: str,
        amount: Any = None,
        *,
        amount_cents: int | None = None,
        commit: bool = True,
    ) -> str:
        if amount_cents is not None:
            if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
                raise ValueError("invalid_money_cents")
            cents = amount_cents
        else:
            cents = _cents(amount, required=True)
        allocation_id = str(uuid.uuid4())
        with (self.connection if commit else nullcontext()):
            self.connection.execute(
                "INSERT INTO PaymentAllocations(id, payment_id, invoice_id, amount_cents, created_at) VALUES (?, ?, ?, ?, ?)",
                (allocation_id, payment_id, invoice_id, cents, _now()),
            )
        return allocation_id

    add_payment_allocation = allocate_payment

    def table_rows(self, table: str) -> list[sqlite3.Row]:
        queries = {
            "Invoices": "SELECT * FROM Invoices ORDER BY rowid",
            "Statements": "SELECT * FROM Statements ORDER BY rowid",
            "StatementLines": "SELECT * FROM StatementLines ORDER BY rowid",
            "StatementBalanceResults": "SELECT * FROM StatementBalanceResults ORDER BY rowid",
            "StatementReconciliations": "SELECT * FROM StatementReconciliations ORDER BY rowid",
            "FredRuns": "SELECT * FROM FredRuns ORDER BY rowid",
            "FredVariances": "SELECT * FROM FredVariances ORDER BY rowid",
            "Payments": "SELECT * FROM Payments ORDER BY rowid",
            "PaymentAllocations": "SELECT * FROM PaymentAllocations ORDER BY rowid",
            "Exceptions": "SELECT * FROM Exceptions ORDER BY rowid",
        }
        if table not in queries:
            raise ValueError("unsupported_view_table")
        return self.connection.execute(queries[table]).fetchall()


def initialize(database: str | Path | sqlite3.Connection = ":memory:", archive: ArchiveWriter | str | Path | None = None) -> Ledger:
    return Ledger(database, archive)


def create_schema(connection: sqlite3.Connection) -> sqlite3.Connection:
    """Initialize an externally managed SQLite connection."""
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    connection.commit()
    columns = {row[1] for row in connection.execute("PRAGMA table_info(Invoices)")}
    if not {"text_source", "ocr_engine", "ocr_engine_version"} <= columns:
        # A managed sqlite3 connection (autocommit=False) opens a fresh empty
        # transaction right after commit(); step out of it, migrate under an
        # explicit BEGIN IMMEDIATE, then restore the ambient transaction.
        resume_transaction = connection.in_transaction
        if resume_transaction:
            connection.execute("COMMIT")
        try:
            connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(Invoices)")}
            for name, sql in (
                ("text_source", "ALTER TABLE Invoices ADD COLUMN text_source TEXT NOT NULL DEFAULT 'native' CHECK (text_source IN ('native','ocr'))"),
                ("ocr_engine", "ALTER TABLE Invoices ADD COLUMN ocr_engine TEXT"),
                ("ocr_engine_version", "ALTER TABLE Invoices ADD COLUMN ocr_engine_version TEXT"),
            ):
                if name not in columns:
                    connection.execute(sql)
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            if resume_transaction:
                connection.execute("BEGIN")
    return connection


LedgerRepository = Ledger


def process_extraction(
    database: str | Path | sqlite3.Connection,
    archive: ArchiveWriter | str | Path,
    result: ExtractionResult,
    source_bytes: bytes,
    **kwargs: Any,
) -> Disposition:
    return Ledger(database, archive).process(result, source_bytes, **kwargs)
