"""Import the owner's Y/N and notes from a returned pay-run workbook.

Each issued workbook left a snapshot of what its cells showed. A cell that
still matches its snapshot is an old value, not an answer, so an old copy
cannot undo something the owner typed later.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Any

from . import payrun_sheet
from .bank import _write
from .ledger import Ledger, _now
from .payrun import record_file
from .payrun_sheet import InvalidAnswer, ReturnedRow, Unreadable
from .statements import normalize_reference

IMPORTED = "imported"
_SOURCE = "payrun:import:"


@dataclass(frozen=True)
class PayRunImport:
    """``lines`` holds the sheet rows to fix, or the rows that kept a newer answer."""

    status: str
    run_id: str | None
    applied: int = 0
    conflicts: int = 0
    finished: bool = False
    lines: tuple[int, ...] = ()


class _Refused(Exception):
    def __init__(self, reason: str, lines: Iterable[int] = ()):
        super().__init__(reason)
        self.reason = reason
        self.lines = tuple(lines)


@dataclass(frozen=True)
class _Answers:
    row: ReturnedRow
    answer: str | None
    notes: str | None


def _read_file(path: str | Path) -> bytes:
    """Read at most one byte past the limit. A file we cannot open is empty."""
    try:
        with Path(path).open("rb") as stream:
            return stream.read(payrun_sheet.MAX_FILE_BYTES + 1)
    except OSError:
        return b""


def _find_run(connection: Connection, run_id: Any) -> Row | None:
    if not isinstance(run_id, str):
        return None
    return connection.execute("SELECT * FROM PayRuns WHERE id = ?", (run_id,)).fetchone()


def _refuse_rows(rows: Iterable[ReturnedRow], reason: str, wrong: Callable[[ReturnedRow], bool]) -> None:
    if numbers := [row.number for row in rows if wrong(row)]:
        raise _Refused(reason, numbers)


def _is_invalid(parse: Callable[[Any], Any], value: Any) -> bool:
    try:
        parse(value)
    except InvalidAnswer:
        return True
    return False


def _is_filled(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def _check_rows(rows: list[ReturnedRow], lines: dict[str, Row]) -> list[_Answers]:
    """Refuse the whole file unless every answer belongs to exactly one line."""
    placed = [row for row in rows if row.line_id]
    counts = Counter(row.line_id for row in placed)
    _refuse_rows(placed, "payrun_unknown_line", lambda row: row.line_id not in lines)
    _refuse_rows(placed, "payrun_duplicate_line", lambda row: counts[row.line_id] > 1)
    _refuse_rows(
        placed, "payrun_line_mismatch",
        lambda row: normalize_reference(row.invoice_number) != lines[row.line_id]["normalized_invoice_number"],
    )
    _refuse_rows(
        rows, "payrun_unplaced_answer",
        lambda row: not row.line_id and (_is_filled(row.answer) or _is_filled(row.notes)),
    )
    _refuse_rows(
        placed, "payrun_invalid_answer",
        lambda row: _is_invalid(payrun_sheet.parse_answer, row.answer)
        or _is_invalid(payrun_sheet.parse_notes, row.notes),
    )
    return [
        _Answers(row, payrun_sheet.parse_answer(row.answer), payrun_sheet.parse_notes(row.notes)) for row in placed
    ]


def _merge(cell: str | None, seen: str | None, stored: str | None) -> str:
    """Say whether a cell is ``unchanged``, newly typed (``apply``) or a ``conflict``."""
    if cell is None or cell == seen:
        return "unchanged"
    return "apply" if stored in (cell, seen) else "conflict"


def _apply_line(connection: Connection, run: Row, revision: int, line: Row, typed: _Answers) -> Counter:
    # An answer given in another run shows as blank here, so it counts as blank.
    current = line["answer"] if line["answer_run_id"] == run["id"] else None
    answer = _merge(typed.answer, line["seen_answer"], current)
    notes = _merge(typed.notes, line["seen_notes"], line["notes"])
    outcome = Counter((answer, notes))
    if not outcome["apply"]:
        return outcome
    new_answer, answer_run, answer_month = line["answer"], line["answer_run_id"], line["answer_month"]
    if answer == "apply" or answer_run is None:
        # A note alone must not move last month's answer into this run.
        new_answer = typed.answer if answer == "apply" else None
        answer_run, answer_month = run["id"], run["run_month"]
    connection.execute(
        """INSERT INTO PayRunDecisions(business_key, answer, notes, run_id, run_month, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(business_key) DO UPDATE SET answer = excluded.answer, notes = excluded.notes,
               run_id = excluded.run_id, run_month = excluded.run_month, updated_at = excluded.updated_at""",
        (line["business_key"], new_answer, typed.notes if notes == "apply" else line["notes"],
         answer_run, answer_month, _now()),
    )
    connection.execute(
        "UPDATE PayRunLines SET seen_answer = ?, seen_notes = ? WHERE run_id = ? AND revision = ? AND invoice_id = ?",
        (typed.answer if answer == "apply" else line["seen_answer"],
         typed.notes if notes == "apply" else line["seen_notes"], run["id"], revision, line["invoice_id"]),
    )
    return outcome


def _import_into(connection: Connection, run: Row, identity: tuple[Any, Any], book: Any, file_hash: str) -> PayRunImport:
    revision, layout = identity
    revisions = [row["revision"] for row in connection.execute(
        "SELECT revision FROM PayRunRevisions WHERE run_id = ? ORDER BY revision", (run["id"],),
    )]
    if revision not in revisions:
        raise _Refused("payrun_unknown_run")
    if run["state"] != "open":
        raise _Refused("payrun_stale")
    files = [row["file_sha256"] for row in connection.execute(
        "SELECT file_sha256 FROM PayRunFiles WHERE run_id = ? AND revision = ? ORDER BY id", (run["id"], revision),
    )]
    if file_hash in files[:-1]:
        raise _Refused("payrun_old_copy")
    if file_hash == files[-1]:
        return PayRunImport(IMPORTED, run["id"])

    sheet = payrun_sheet.read_answers(book, layout)
    lines = {row["invoice_id"]: row for row in connection.execute(
        """SELECT l.invoice_id, l.seen_answer, l.seen_notes, i.business_key, i.normalized_invoice_number,
                  d.answer, d.notes, d.run_id AS answer_run_id, d.run_month AS answer_month
           FROM PayRunLines l JOIN Invoices i ON i.id = l.invoice_id
           LEFT JOIN PayRunDecisions d ON d.business_key = i.business_key
           WHERE l.run_id = ? AND l.revision = ?""",
        (run["id"], revision),
    )}
    typed = _check_rows(sheet.rows, lines)
    try:
        finish = payrun_sheet.parse_answer(sheet.finished) == "Y"
    except InvalidAnswer as exc:
        raise _Refused("payrun_invalid_answer", [sheet.finished_row]) from exc

    # Everything above only reads, so a refusal has nothing to undo.
    total: Counter = Counter()
    kept_newer = []
    for item in typed:
        outcome = _apply_line(connection, run, revision, lines[item.row.line_id], item)
        total += outcome
        if outcome["conflict"]:
            kept_newer.append(item.row.number)
    record_file(connection, run["id"], revision, file_hash)
    finished = finish and not kept_newer and revision == revisions[-1]
    if finished:
        connection.execute(
            "UPDATE PayRuns SET state = 'finished', updated_at = ? WHERE id = ?", (_now(), run["id"]),
        )
    return PayRunImport(
        IMPORTED, run["id"], applied=total["apply"], conflicts=total["conflict"],
        finished=finished, lines=tuple(kept_newer),
    )


def _record_refusal(ledger: Ledger, run_id: str | None, file_hash: str, reason: str) -> None:
    source = f"{_SOURCE}{run_id or 'unknown'}:{file_hash}"
    ledger.record_unarchived_source(source, category=reason, commit=False)
    # A file refused before keeps its first record, which may be resolved by now.
    ledger.connection.execute(
        """UPDATE Exceptions SET state = 'open', resolved_at = NULL, category = ?, detail = ?, updated_at = ?
           WHERE source_identity = ?""",
        (reason, f"category:{reason}", _now(), source),
    )


def _resolve_refusals(connection: Connection, entity_id: str) -> None:
    connection.execute(
        """UPDATE Exceptions SET state = 'resolved', resolved_at = ?, updated_at = ?
           WHERE state = 'open' AND (source_identity GLOB ? OR EXISTS (
               SELECT 1 FROM PayRuns WHERE entity_id = ? AND source_identity GLOB ? || id || ':*'))""",
        (_now(), _now(), f"{_SOURCE}unknown:*", entity_id, _SOURCE),
    )


def import_payrun(ledger: Ledger, path: str | Path) -> PayRunImport:
    """Apply a returned workbook as a whole, or refuse it and change no answer."""
    data = _read_file(path)
    file_hash = hashlib.sha256(data).hexdigest()
    with _write(ledger) as connection:
        run = None
        try:
            book = payrun_sheet.open_workbook(data)
            run_id, *identity = payrun_sheet.read_identity(book)
            run = _find_run(connection, run_id)
            if run is None:
                raise _Refused("payrun_unknown_run")
            result = _import_into(connection, run, tuple(identity), book, file_hash)
        except (_Refused, Unreadable) as exc:
            reason, lines = (exc.reason, exc.lines) if isinstance(exc, _Refused) else ("payrun_unreadable", ())
            known = run["id"] if run else None
            _record_refusal(ledger, known, file_hash, reason)
            return PayRunImport(reason, known, lines=lines)
        _resolve_refusals(connection, run["entity_id"])
        return result
