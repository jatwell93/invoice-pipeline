"""Statement balance validation and deterministic invoice reconciliation."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .validation import business_key


class StatementFlag(str, Enum):
    RECONCILED = "Reconciled to Statement"
    DIRECT = "Invoice Direct from Supplier"
    MISSING = "Missing Invoice"
    CREDIT = "Possible Credit"
    DUPLICATE = "Possible Duplicate"


@dataclass(frozen=True)
class BalanceResult:
    calculated_closing_cents: int | None
    stated_closing_cents: int | None
    difference_cents: int | None
    balanced: bool | None
    reason_code: str | None = None


@dataclass(frozen=True)
class ReconciliationItem:
    flag: StatementFlag
    reason_code: str
    statement_line_id: str | None = None
    invoice_id: str | None = None
    normalized_reference: str | None = None
    statement_amount_cents: int | None = None
    invoice_amount_cents: int | None = None


def normalize_reference(value: Any) -> str:
    """Use the existing authoritative invoice-number normalization."""
    return business_key("x", "x", value)[2]


def statement_balance(
    opening_balance_cents: int | None,
    new_charges_cents: int | None,
    credits_cents: int | None,
    payments_cents: int | None,
    closing_balance_cents: int | None,
) -> BalanceResult:
    values = (opening_balance_cents, new_charges_cents, credits_cents, payments_cents, closing_balance_cents)
    if any(value is None for value in values):
        return BalanceResult(None, closing_balance_cents, None, None, "missing_balance_component")
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        return BalanceResult(None, closing_balance_cents, None, None, "invalid_balance_component")
    if new_charges_cents < 0 or credits_cents < 0 or payments_cents < 0:
        return BalanceResult(None, closing_balance_cents, None, None, "invalid_balance_magnitude")
    calculated = opening_balance_cents + new_charges_cents - credits_cents - payments_cents
    difference = calculated - closing_balance_cents
    return BalanceResult(calculated, closing_balance_cents, difference, abs(difference) <= 1)


def reconcile(
    statement_lines: Iterable[dict[str, Any]],
    invoices: Iterable[dict[str, Any]],
    *,
    entity_id: str | None,
    supplier_id: str | None,
    period_start: str | None,
    period_end: str | None,
) -> tuple[ReconciliationItem, ...]:
    """Classify both sides with exactly one primary flag per in-scope item."""
    if not entity_id or not supplier_id or not period_start or not period_end:
        raise ValueError("insufficient_statement_scope")

    lines = [dict(line) for line in statement_lines]
    rows = [dict(invoice) for invoice in invoices]
    for line in lines:
        line["_reference"] = normalize_reference(line.get("normalized_reference") or line.get("reference"))
    scoped: list[dict[str, Any]] = []
    for row in rows:
        invoice_date = row.get("invoice_date")
        if str(row.get("entity_id")) != str(entity_id) or str(row.get("supplier_id")) != str(supplier_id):
            continue
        if not invoice_date or not (period_start <= str(invoice_date) <= period_end):
            continue
        row["_reference"] = normalize_reference(row.get("normalized_invoice_number") or row.get("invoice_number"))
        scoped.append(row)

    # Candidates are grouped by reference, comparable amount and side.  The
    # ledger stores a credit line as a magnitude (the role carries the sign)
    # and a credit note as a negative total, so credit-side amounts compare
    # by magnitude.  The side keeps a credit from competing with an invoice
    # that shares its reference and amount.
    line_groups: dict[tuple[str, int, bool], list[dict[str, Any]]] = {}
    invoice_groups: dict[tuple[str, int, bool], list[dict[str, Any]]] = {}
    for line in lines:
        amount = line.get("amount_cents")
        role = line.get("role", "debit")
        credit = role == "credit" or (isinstance(amount, int) and amount < 0)
        line["_key"] = (line["_reference"], abs(amount) if credit and isinstance(amount, int) else amount, credit)
        if role != "payment":
            line_groups.setdefault(line["_key"], []).append(line)
    for row in scoped:
        total = row.get("total_cents")
        credit = row.get("document_type") == "credit_note"
        row["_key"] = (row["_reference"], abs(total) if credit and isinstance(total, int) else total, credit)
        invoice_groups.setdefault(row["_key"], []).append(row)

    results: list[ReconciliationItem] = []
    consumed: set[str] = set()
    for line in lines:
        reference, amount, credit = line["_key"]
        if line.get("role", "debit") == "payment":
            continue
        line_id = str(line.get("id"))
        exact = invoice_groups.get(line["_key"], [])
        duplicate = len(line_groups.get(line["_key"], [])) > 1 or len(exact) > 1
        if duplicate:
            results.append(ReconciliationItem(StatementFlag.DUPLICATE, "ambiguous_candidates", line_id, normalized_reference=reference, statement_amount_cents=amount))
            continue
        if credit and len(exact) != 1:
            results.append(ReconciliationItem(StatementFlag.CREDIT, "credit_without_unique_match", line_id, normalized_reference=reference, statement_amount_cents=amount))
        elif len(exact) == 1:
            row = exact[0]
            invoice_id = str(row["id"])
            consumed.add(invoice_id)
            results.append(ReconciliationItem(StatementFlag.RECONCILED, "unique_exact_match", line_id, invoice_id, reference, amount, row.get("total_cents")))
        else:
            same_reference = [row for row in scoped if row["_reference"] == reference]
            reason = "amount_mismatch" if same_reference else "no_invoice_candidate"
            invoice_amount = same_reference[0].get("total_cents") if len(same_reference) == 1 else None
            results.append(ReconciliationItem(StatementFlag.MISSING, reason, line_id, normalized_reference=reference, statement_amount_cents=amount, invoice_amount_cents=invoice_amount))

    for row in scoped:
        invoice_id = str(row["id"])
        if invoice_id in consumed:
            continue
        key = row["_key"]
        reason = "ambiguous_candidates" if len(invoice_groups.get(key, [])) > 1 or len(line_groups.get(key, [])) > 1 else "no_statement_line"
        flag = StatementFlag.DUPLICATE if reason == "ambiguous_candidates" else StatementFlag.DIRECT
        results.append(ReconciliationItem(flag, reason, invoice_id=invoice_id, normalized_reference=row["_reference"], invoice_amount_cents=row.get("total_cents")))
    return tuple(results)
