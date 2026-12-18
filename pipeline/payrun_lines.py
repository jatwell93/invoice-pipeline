"""Read one store's unpaid invoices and their stored evidence from the ledger."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from sqlite3 import Connection, Row

from .payrun_rules import (
    OMITTED,
    InvoiceFacts,
    Placement,
    classify,
    due_date,
    normalize_state,
)
from .statements import StatementFlag

# A statement without its own date is ordered by the period it covers.
_STATEMENT_ORDER = "COALESCE(s.statement_date, s.period_end), s.rowid"


@dataclass(frozen=True)
class PayRunLine:
    invoice_id: str
    invoice_number: str
    supplier_id: str
    supplier_name: str
    invoice_date: date | None
    due: date | None
    printed_due: date | str | None
    outstanding_cents: int
    currency: str
    score: int | None
    text_source: str
    placement: Placement
    why: str
    statement_flag: str | None
    answer: str | None
    last_answer: str | None
    notes: str | None


@dataclass
class _Evidence:
    settled_cents: int = 0
    owner_evidenced: bool = False
    disputed: bool = False


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _payment_evidence(connection: Connection, entity_id: str) -> dict[str, _Evidence]:
    evidence: dict[str, _Evidence] = {}
    for row in connection.execute(
        """SELECT a.invoice_id, a.amount_cents, p.payment_state
           FROM PaymentAllocations a
           JOIN Payments p ON p.id = a.payment_id
           JOIN Invoices i ON i.id = a.invoice_id
           WHERE i.entity_id = ?""",
        (entity_id,),
    ):
        found = evidence.setdefault(row["invoice_id"], _Evidence())
        state = normalize_state(row["payment_state"])
        if state == "owner-evidenced":
            found.owner_evidenced = True
        elif state == "disputed":
            found.disputed = True
        else:
            found.settled_cents += row["amount_cents"]
    return evidence


def _statement_flags(connection: Connection, entity_id: str) -> dict[str, str]:
    """Flag from the newest statement that names each invoice."""
    rows = connection.execute(
        f"""SELECT r.invoice_id, r.flag FROM StatementReconciliations r
            JOIN Statements s ON s.id = r.statement_id
            WHERE s.entity_id = ? AND r.invoice_id IS NOT NULL
            ORDER BY {_STATEMENT_ORDER}""",
        (entity_id,),
    )
    return {row["invoice_id"]: row["flag"] for row in rows}


def _amount_mismatches(connection: Connection, entity_id: str) -> set[tuple[str, str]]:
    """(supplier, reference) pairs whose newest statement shows a different amount."""
    newest = {
        row["supplier_id"]: row["id"]
        for row in connection.execute(
            f"SELECT s.id, s.supplier_id FROM Statements s WHERE s.entity_id = ? ORDER BY {_STATEMENT_ORDER}",
            (entity_id,),
        )
    }
    return {
        (supplier_id, row["normalized_reference"])
        for supplier_id, statement_id in newest.items()
        for row in connection.execute(
            """SELECT normalized_reference FROM StatementReconciliations
               WHERE statement_id = ? AND reason_code = 'amount_mismatch' AND normalized_reference IS NOT NULL""",
            (statement_id,),
        )
    }


def _fred_duplicates(connection: Connection) -> set[str]:
    """Invoices called a possible duplicate by the newest Fred run naming them."""
    newest: dict[str, tuple[str, bool]] = {}
    for row in connection.execute(
        """SELECT f.id AS run_id, v.reason_code, named.value AS invoice_id
           FROM FredRuns f JOIN FredVariances v ON v.run_id = f.id, json_each(v.invoice_ids_json) named
           ORDER BY f.report_run_date, f.rowid""",
    ):
        run_id, duplicate = newest.get(row["invoice_id"], (row["run_id"], False))
        duplicate = duplicate and run_id == row["run_id"]
        newest[row["invoice_id"]] = (row["run_id"], duplicate or row["reason_code"] == "possible_duplicate")
    return {invoice_id for invoice_id, (_, duplicate) in newest.items() if duplicate}


def supplier_statement_notes(connection: Connection, entity_id: str) -> dict[str, str]:
    """Count what each supplier's newest statement lists but the ledger lacks."""
    newest = {
        row["supplier_id"]: row["id"]
        for row in connection.execute(
            f"SELECT s.id, s.supplier_id FROM Statements s WHERE s.entity_id = ? ORDER BY {_STATEMENT_ORDER}",
            (entity_id,),
        )
    }
    notes = {}
    for supplier_id, statement_id in newest.items():
        counts = Counter(row["flag"] for row in connection.execute(
            "SELECT flag FROM StatementReconciliations WHERE statement_id = ?", (statement_id,),
        ))
        labels = ((StatementFlag.MISSING, "missing invoice"), (StatementFlag.CREDIT, "possible credit"))
        notes[supplier_id] = "; ".join(
            f"{counts[flag.value]} {label}{'s' if counts[flag.value] > 1 else ''}"
            for flag, label in labels if counts[flag.value]
        )
    return notes


def month_label(run_month: str) -> str:
    return f"{date.fromisoformat(run_month + '-01'):%b %Y}"


def _line(
    row: Row, evidence: _Evidence, flag: str | None, fred_duplicate: bool, amount_mismatch: bool,
    terms: str, run_id: str, run_date: date, last_due: date,
) -> PayRunLine:
    invoiced = _parse_date(row["invoice_date"])
    try:
        due = due_date(invoiced, terms) if invoiced else None
    except OverflowError:
        due = None
    printed = _parse_date(row["due_date"])
    outstanding = row["total_cents"] - evidence.settled_cents
    placement = classify(
        InvoiceFacts(
            outstanding_cents=outstanding, due=due, band=row["confidence_band"], score=row["confidence"],
            currency=row["currency"], review_state=row["review_state"],
            owner_evidenced=evidence.owner_evidenced, disputed=evidence.disputed,
            duplicate=fred_duplicate or flag == StatementFlag.DUPLICATE.value,
            credit=row["document_type"] == "credit_note", amount_mismatch=amount_mismatch,
        ),
        run_date, last_due,
    )
    # An answer belongs to the run it was given in. Any other run starts blank.
    current = row["answer_run_id"] == run_id
    earlier = row["answer"] if not current else None
    why = list(placement.reasons)
    if printed and due and printed < due:
        why.append("Printed due date is earlier")
    if row["confidence_reasons"]:
        why.append(str(row["confidence_reasons"]))
    if earlier == "Y":
        why.append("You said Y in an earlier run; not yet seen in the bank")
    return PayRunLine(
        invoice_id=row["id"], invoice_number=row["invoice_number"],
        supplier_id=row["supplier_id"], supplier_name=row["supplier_name"] or row["supplier_id"],
        invoice_date=invoiced, due=due, printed_due=printed or row["due_date"],
        outstanding_cents=outstanding, currency=row["currency"], score=row["confidence"],
        text_source=row["text_source"],
        placement=placement, why="; ".join(why), statement_flag=flag,
        answer=row["answer"] if current else None,
        last_answer=f"{earlier} ({month_label(row['answer_month'])})" if earlier else None,
        notes=row["notes"],
    )


def read_lines(
    connection: Connection, entity_id: str, terms: Mapping[str, str], *,
    run_id: str, run_date: date, last_due: date,
) -> list[PayRunLine]:
    """Return every invoice that still has something to pay, oldest due first."""
    evidence = _payment_evidence(connection, entity_id)
    flags = _statement_flags(connection, entity_id)
    duplicates = _fred_duplicates(connection)
    mismatches = _amount_mismatches(connection, entity_id)
    rows = connection.execute(
        """SELECT i.*, d.answer, d.notes, d.run_id AS answer_run_id, d.run_month AS answer_month
           FROM Invoices i LEFT JOIN PayRunDecisions d ON d.business_key = i.business_key
           WHERE i.entity_id = ? AND i.processing_state = 'ledgered'""",
        (entity_id,),
    )
    lines = [
        _line(
            row, evidence.get(row["id"], _Evidence()), flags.get(row["id"]), row["id"] in duplicates,
            (row["supplier_id"], row["normalized_invoice_number"]) in mismatches,
            terms.get(row["supplier_id"], "eom30"), run_id, run_date, last_due,
        )
        for row in rows
    ]
    return sorted(
        (line for line in lines if line.placement.block != OMITTED),
        key=lambda line: (line.due or date.min, line.invoice_number, line.invoice_id),
    )
