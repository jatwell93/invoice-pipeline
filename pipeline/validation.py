"""Validation rails for typed extraction values."""

import re
from datetime import date
from decimal import Decimal
from typing import Any

from .documents import ValidationResult, Verdict
from .entities import valid_abn
from .money import money_equal, parse_money

GST_TOLERANCE = Decimal("0.03")
TOTAL_TOLERANCE = Decimal("0.02")


def business_key(entity: Any, supplier: Any, number: Any) -> tuple[str, str, str]:
    def normalize(value: Any) -> str:
        return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()

    return normalize(entity), normalize(supplier), normalize(number)


def _verdict(code: str, ok: bool, detail: str, **evidence: Any) -> Verdict:
    return Verdict(code, ok, detail, evidence)


def simple_gst(ex: Decimal, gst: Decimal, total: Decimal) -> bool:
    return ex == total if gst == 0 else abs(gst - ex * Decimal("0.10")) <= GST_TOLERANCE


def validation_rail(kind: str, fields: dict[str, Any], *, gst_items: bool = False) -> ValidationResult:
    verdicts: list[Verdict] = []
    supplier_abn = fields.get("supplier_abn")
    verdicts.append(_verdict("abn", valid_abn(supplier_abn), "supplier ABN checksum", value=supplier_abn))

    required = ("supplier", "entity", "invoice_number", "invoice_date", "ex_gst", "gst", "inc_gst")
    for name in required:
        verdicts.append(_verdict(f"required:{name}", fields.get(name) not in (None, ""), f"required field {name}"))

    ex = fields.get("ex_gst")
    gst = fields.get("gst")
    total = fields.get("inc_gst")
    if not all(isinstance(value, Decimal) for value in (ex, gst, total)):
        verdicts.append(_verdict("money", False, "all money fields must be Decimal"))
    else:
        gst_ok = simple_gst(ex, gst, total) or (kind == "invoice" and gst > 0 and gst_items)
        verdicts.append(_verdict(
            "gst", gst_ok, "GST is approximately 10%, zero with equal subtotal and total, or proven by items",
            ex=str(ex), gst=str(gst),
        ))
        verdicts.append(_verdict("total", money_equal(total, ex + gst, TOTAL_TOLERANCE), "ex-GST plus GST equals total", expected=str(ex + gst), actual=str(total)))

        if kind == "invoice":
            verdicts.append(_verdict("invoice_sign", total > 0, "invoice total is positive", total=str(total)))
        elif kind == "credit_note":
            verdicts.append(_verdict("credit_sign", total < 0, "credit total is negative", total=str(total)))
            verdicts.append(_verdict("credit_reference", bool(fields.get("ref_invoice")), "credit references source invoice"))

    invoice_date = fields.get("invoice_date")
    due_date = fields.get("due_date")
    verdicts.append(_verdict("invoice_date", isinstance(invoice_date, date), "invoice date is parsed"))
    if due_date is not None:
        verdicts.append(_verdict("due_date", isinstance(due_date, date), "due date is parsed"))
        if isinstance(invoice_date, date) and isinstance(due_date, date):
            verdicts.append(_verdict("due_after_invoice", due_date >= invoice_date, "due date is not before invoice date"))

    key = business_key(fields.get("entity_id") or fields.get("entity"), fields.get("supplier_id") or fields.get("supplier"), fields.get("invoice_number"))
    verdicts.append(_verdict("business_key", all(key), "normalized business key", key=key))
    return ValidationResult(not any(not verdict.ok for verdict in verdicts), tuple(verdicts), key)


def validate(kind: str, fields: dict[str, Any], abn: str | None = None) -> list[str]:
    """Compatibility helper returning only failed rail codes.

    New code should use :func:`validation_rail` to retain typed evidence.
    """

    values = dict(fields)
    if abn is not None:
        values["supplier_abn"] = abn
    return [verdict.code for verdict in validation_rail(kind, values).verdicts if not verdict.ok]


def parse_and_validate(kind: str, fields: dict[str, Any], abn: str | None = None) -> ValidationResult:
    """Convert money strings for callers using the original spike shape."""

    converted = dict(fields)
    if abn is not None:
        converted["supplier_abn"] = abn
    for name in ("ex_gst", "gst", "inc_gst"):
        converted[name] = parse_money(converted.get(name))
    return validation_rail(kind, converted)
