"""Deterministic Fred month-end comparison using integer cents."""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any

from .statements import normalize_reference


class FredReason(str, Enum):
    POSSIBLE_DUPLICATE = "possible_duplicate"
    SUPPLIER_MISMATCH = "supplier_mismatch"
    CREDIT_MISMATCH = "credit_mismatch"
    AMOUNT_MISMATCH = "amount_mismatch"
    NOT_YET_RECEIVED = "not_yet_received"
    SPLIT_LINE = "split_-n_line"
    MISSING_INVOICE = "missing_invoice"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class FredVariance:
    reason: FredReason | None
    fred_line_ids: tuple[str, ...] = ()
    invoice_ids: tuple[str, ...] = ()
    supplier_id: str | None = None
    normalized_reference: str | None = None
    fred_cents: int | None = None
    ledger_cents: int | None = None


def strip_trailing_split_suffix(value: Any) -> str:
    return re.sub(r"-\d+$", "", str(value or ""))


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def compare_fred(
    fred_lines: Iterable[dict[str, Any]],
    invoices: Iterable[dict[str, Any]],
    *,
    year: int,
    month: int,
    report_run_date: date,
) -> tuple[FredVariance, ...]:
    """Compare Fred rows without guessing across ambiguous candidates."""
    start, end = month_bounds(year, month)
    fred = [dict(row) for row in fred_lines]
    all_invoices = [dict(row) for row in invoices]
    ledger: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for row in all_invoices:
        invoice_date = _date(row.get("invoice_date"))
        if invoice_date is None:
            invalid.append(row)
        elif start <= invoice_date <= end:
            row["_invoice_date"] = invoice_date
            ledger.append(row)
    for row in fred:
        row["_reference"] = normalize_reference(row.get("invoice_number") or row.get("reference"))
        row["_base"] = normalize_reference(strip_trailing_split_suffix(row.get("invoice_number") or row.get("reference")))
    for row in ledger:
        row["_reference"] = normalize_reference(row.get("normalized_invoice_number") or row.get("invoice_number"))
        row["_base"] = normalize_reference(strip_trailing_split_suffix(row.get("invoice_number") or row.get("normalized_invoice_number")))

    results: list[FredVariance] = []
    consumed: set[str] = set()
    handled_lines: set[str] = set()

    # Invalid invoice dates cannot silently fall back to received/due dates.
    for row in invalid:
        results.append(FredVariance(FredReason.UNRESOLVED, invoice_ids=(str(row.get("id")),), supplier_id=str(row.get("supplier_id")) if row.get("supplier_id") is not None else None, ledger_cents=row.get("total_cents")))

    # Exact identifiers always win.
    for line in fred:
        line_id = str(line.get("id"))
        supplier = str(line.get("supplier_id"))
        exact = [row for row in ledger if str(row.get("supplier_id")) == supplier and row["_reference"] == line["_reference"] and str(row.get("id")) not in consumed]
        if len(exact) > 1:
            results.append(FredVariance(FredReason.POSSIBLE_DUPLICATE, (line_id,), tuple(str(row["id"]) for row in exact), supplier, line["_reference"], line.get("amount_cents")))
            handled_lines.add(line_id)
            continue
        if len(exact) == 1:
            row = exact[0]
            invoice_id = str(row["id"])
            handled_lines.add(line_id)
            consumed.add(invoice_id)
            received = _date(row.get("received_date"))
            fred_credit = line.get("role") == "credit" or (isinstance(line.get("amount_cents"), int) and line["amount_cents"] < 0)
            ledger_credit = row.get("document_type") == "credit_note" or (isinstance(row.get("total_cents"), int) and row["total_cents"] < 0)
            reason: FredReason | None
            if received and received > report_run_date:
                reason = FredReason.NOT_YET_RECEIVED
            elif fred_credit != ledger_credit:
                reason = FredReason.CREDIT_MISMATCH
            elif line.get("amount_cents") != row.get("total_cents"):
                reason = FredReason.AMOUNT_MISMATCH
            else:
                reason = None
            results.append(FredVariance(reason, (line_id,), (invoice_id,), supplier, line["_reference"], line.get("amount_cents"), row.get("total_cents")))

    # Group remaining final numeric -N lines by supplier/base and compare sums.
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for line in fred:
        if str(line.get("id")) in handled_lines:
            continue
        original = str(line.get("invoice_number") or line.get("reference") or "")
        if strip_trailing_split_suffix(original) != original:
            groups.setdefault((str(line.get("supplier_id")), line["_base"]), []).append(line)
    for (supplier, base), lines in groups.items():
        candidates = [row for row in ledger if str(row.get("supplier_id")) == supplier and row["_reference"] == base and str(row.get("id")) not in consumed]
        line_ids = tuple(str(line.get("id")) for line in lines)
        total = sum(int(line.get("amount_cents", 0)) for line in lines)
        if len(candidates) > 1:
            results.append(FredVariance(FredReason.POSSIBLE_DUPLICATE, line_ids, tuple(str(row["id"]) for row in candidates), supplier, base, total))
        elif len(candidates) == 1:
            row = candidates[0]
            invoice_id = str(row["id"])
            consumed.add(invoice_id)
            reason = FredReason.SPLIT_LINE if total == row.get("total_cents") else FredReason.AMOUNT_MISMATCH
            results.append(FredVariance(reason, line_ids, (invoice_id,), supplier, base, total, row.get("total_cents")))
        else:
            other_supplier = [row for row in ledger if row["_reference"] == base]
            reason = FredReason.SUPPLIER_MISMATCH if other_supplier else FredReason.MISSING_INVOICE
            results.append(FredVariance(reason, line_ids, (), supplier, base, total))
        handled_lines.update(line_ids)

    for line in fred:
        line_id = str(line.get("id"))
        if line_id in handled_lines:
            continue
        supplier = str(line.get("supplier_id"))
        other_supplier = [row for row in ledger if row["_reference"] == line["_reference"]]
        reason = FredReason.SUPPLIER_MISMATCH if other_supplier else FredReason.MISSING_INVOICE
        results.append(FredVariance(reason, (line_id,), (), supplier, line["_reference"], line.get("amount_cents")))

    for row in ledger:
        invoice_id = str(row.get("id"))
        if invoice_id not in consumed:
            results.append(FredVariance(FredReason.UNRESOLVED, invoice_ids=(invoice_id,), supplier_id=str(row.get("supplier_id")), normalized_reference=row["_reference"], ledger_cents=row.get("total_cents")))
    return tuple(results)
