"""Generate one store's monthly pay-run workbook from the ledger."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from .bank import _write
from .ledger import Ledger, _now
from .payrun_lines import PayRunLine, read_lines, supplier_statement_notes
from .payrun_rules import DEFAULT_GRACE_DAYS, window_end
from .payrun_sheet import PayRunSheet, render
from .vendors import load_packs, payment_terms


@dataclass(frozen=True)
class PayRunOutput:
    run_id: str
    revision: int
    path: Path


def record_file(connection: Connection, run_id: str, revision: int, file_sha256: str) -> None:
    connection.execute(
        "INSERT INTO PayRunFiles(run_id, revision, file_sha256, recorded_at) VALUES (?, ?, ?, ?)",
        (run_id, revision, file_sha256, _now()),
    )


def _open_run(connection: Connection, entity_id: str, run_month: str) -> str:
    """Return the month's open run, or start one and supersede the last."""
    latest = connection.execute(
        "SELECT id, run_month, state FROM PayRuns WHERE entity_id = ? ORDER BY run_month DESC, rowid DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    if latest and latest["run_month"] > run_month:
        raise ValueError("payrun_month_superseded")
    if latest and latest["state"] == "open":
        if latest["run_month"] == run_month:
            return latest["id"]
        connection.execute(
            "UPDATE PayRuns SET state = 'superseded', updated_at = ? WHERE id = ?", (_now(), latest["id"]),
        )
    run_id = str(uuid.uuid4())
    connection.execute(
        "INSERT INTO PayRuns(id, entity_id, run_month, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (run_id, entity_id, run_month, _now(), _now()),
    )
    return run_id


def _add_revision(
    connection: Connection, run_id: str, run_date: date, grace_days: int, last_due: date,
    lines: list[PayRunLine],
) -> int:
    revision = connection.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 FROM PayRunRevisions WHERE run_id = ?", (run_id,),
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO PayRunRevisions(run_id, revision, run_date, grace_days, window_end, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (run_id, revision, run_date.isoformat(), grace_days, last_due.isoformat(), _now()),
    )
    connection.executemany(
        "INSERT INTO PayRunLines VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (run_id, revision, line.invoice_id, line.placement.block, line.due.isoformat() if line.due else None,
             line.outstanding_cents, line.answer, line.notes)
            for line in lines
        ],
    )
    return revision


def _store_name(connection: Connection, entity_id: str) -> str:
    row = connection.execute(
        "SELECT entity_name FROM Invoices WHERE entity_id = ? AND entity_name <> '' ORDER BY rowid DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    return row["entity_name"] if row else entity_id


def _free_path(folder: Path, entity_id: str, run_month: str, run_id: str, revision: int) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", entity_id.lower()).strip("-")[:60] or "store"
    stem = f"payrun_{slug}_{run_month}_{run_id[:8]}_r{revision}"
    path, copy = folder / f"{stem}.xlsx", 2
    while path.exists():
        path, copy = folder / f"{stem}-{copy}.xlsx", copy + 1
    return path


def _import_open_run(ledger: Ledger, entity_id: str, run_month: str, override: bool) -> None:
    """Read the owner's answers from an earlier month's open workbook before it is superseded.

    Without this, answers typed into last month's file but never imported would
    become stale and be lost. A missing, unreadable or refused file stops the run
    unless ``override`` is set; the refusal stays recorded as an Exception.
    """
    # payrun_import imports this module, so import it here.
    from .payrun_import import IMPORTED, import_payrun

    issued = ledger.connection.execute(
        """SELECT r.id, v.workbook_path FROM PayRuns r JOIN PayRunRevisions v ON v.run_id = r.id
           WHERE r.entity_id = ? AND r.state = 'open' AND r.run_month < ?
           ORDER BY v.revision DESC LIMIT 1""",
        (entity_id, run_month),
    ).fetchone()
    if issued is None:
        return
    try:
        data = Path(issued["workbook_path"] or "").read_bytes()
    except OSError:
        data = None
    if data is not None:
        known = {row[0] for row in ledger.connection.execute(
            "SELECT file_sha256 FROM PayRunFiles WHERE run_id = ?", (issued["id"],),
        )}
        # Bytes already issued or imported hold no answer that is not stored.
        if hashlib.sha256(data).hexdigest() in known:
            return
        if import_payrun(ledger, issued["workbook_path"]).status == IMPORTED:
            return
    if not override:
        raise ValueError("payrun_previous_not_imported")


def generate_payrun(
    ledger: Ledger, entity_id: str, output_dir: str | Path, *,
    run_date: date, grace_days: int = DEFAULT_GRACE_DAYS, packs: list[dict[str, Any]] | None = None,
    override: bool = False,
) -> PayRunOutput:
    """Write a new workbook. An open run of the same month keeps its ID.

    A new month first imports the open run's newest workbook from where it was
    written (see ``_import_open_run``).
    """
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise ValueError("payrun_entity_required")
    if isinstance(run_date, datetime):
        run_date = run_date.date()
    last_due = window_end(run_date, grace_days)
    terms = {pack["id"]: payment_terms(pack) for pack in (load_packs() if packs is None else packs)}
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    run_month = f"{run_date:%Y-%m}"
    _import_open_run(ledger, entity_id, run_month, override)

    handle, name = tempfile.mkstemp(dir=folder, prefix=".payrun-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream, _write(ledger) as connection:
            run_id = _open_run(connection, entity_id, run_month)
            lines = read_lines(connection, entity_id, terms, run_id=run_id, run_date=run_date, last_due=last_due)
            revision = _add_revision(connection, run_id, run_date, grace_days, last_due, lines)
            data = render(PayRunSheet(
                run_id=run_id, revision=revision, store=_store_name(connection, entity_id), run_date=run_date,
                window_end=last_due, lines=lines, terms=terms,
                statement_notes=supplier_statement_notes(connection, entity_id),
            ))
            record_file(connection, run_id, revision, hashlib.sha256(data).hexdigest())
            stream.write(data)
            stream.flush()
            path = _free_path(folder, entity_id, run_month, run_id, revision)
            connection.execute(
                "UPDATE PayRunRevisions SET workbook_path = ? WHERE run_id = ? AND revision = ?",
                (str(path.resolve()), run_id, revision),
            )
        # A crash here loses only this file: the next run writes a new revision.
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return PayRunOutput(run_id, revision, path)
