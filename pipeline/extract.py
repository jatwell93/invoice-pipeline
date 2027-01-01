"""The single Step 1 watched-folder extraction path."""

import argparse
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .classify import classify
from .documents import ExceptionResult, ExtractionResult, Verdict
from .entities import find_abn, find_ocr_supplier_abn, match_entity_evidence
from .item_gst import check_items
from .llm import Fallback
from .money import parse_money
from .ocr import OCR_KEY_LINE_THRESHOLD, OCRBackend
from .sources import SourceError, read_source
from .validation import simple_gst, validation_rail
from .vendors import (
    apply_field,
    extract_field_captures,
    extract_fields,
    load_packs,
    match_vendor_evidence,
)

DATE_FORMATS = ("%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d")
FRED_SUPPLIER = re.compile(r"^Supplier Name:\s*(.+)$", re.IGNORECASE)
FRED_DATE = re.compile(r"^Invoice Date:\s*(\d{1,2}/\d{1,2}/\d{4})$", re.IGNORECASE)
FRED_INVOICE = re.compile(r"^\d{4,}[\w/-]*$")
FRED_MONEY = re.compile(r"^\$?-?[\d,]+\.\d{2}$")
_OCR_KEY_FIELDS = ("invoice_number", "invoice_date", "ex_gst", "gst", "inc_gst")


def parse_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if not value:
        return None
    text = str(value).strip().rstrip(".")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _exception(code: str, detail: str = "", **evidence: Any) -> ExceptionResult:
    return ExceptionResult(code, detail, evidence)


def _failure(kind: str, provenance: dict[str, Any], *errors: ExceptionResult, verdicts: list[Verdict] | None = None, fields: dict[str, Any] | None = None) -> ExtractionResult:
    return ExtractionResult(False, kind, fields or {}, provenance, verdicts or [], list(errors))


def _fred_money(value: str) -> Decimal | None:
    return parse_money(value) if value and FRED_MONEY.fullmatch(value.strip()) else None


def parse_fred(rows: tuple[tuple[str, ...], ...] | list[tuple[str, ...]]) -> dict[str, Any]:
    suppliers: list[dict[str, Any]] = []
    current_supplier: dict[str, Any] | None = None
    current_group: dict[str, Any] | None = None
    bare_totals: list[dict[str, Decimal | None]] = []
    for row in rows:
        values = [cell.strip() for cell in row if cell and cell.strip()]
        if not values:
            continue
        supplier_match = FRED_SUPPLIER.match(values[0])
        if supplier_match:
            current_supplier = {"name": supplier_match.group(1).strip(), "total": _fred_money(values[1] if len(values) > 1 else ""), "tax": _fred_money(values[2] if len(values) > 2 else ""), "groups": []}
            suppliers.append(current_supplier)
            current_group = None
            continue
        date_match = FRED_DATE.match(values[0])
        if date_match and current_supplier is not None:
            current_group = {"date": parse_date(date_match.group(1)), "total": _fred_money(values[1] if len(values) > 1 else ""), "tax": _fred_money(values[2] if len(values) > 2 else ""), "invoices": []}
            current_supplier["groups"].append(current_group)
            continue
        if FRED_INVOICE.fullmatch(values[0]) and current_group is not None:
            current_group["invoices"].append({"number": values[0], "total": _fred_money(values[1] if len(values) > 1 else ""), "tax": _fred_money(values[2] if len(values) > 2 else "")})
            continue
        if FRED_MONEY.fullmatch(values[0]):
            bare_totals.append({"total": _fred_money(values[0]), "tax": _fred_money(values[1] if len(values) > 1 else "")})

    generated = None
    for row in rows:
        for cell in row:
            parsed = parse_date(cell)
            if parsed is None:
                match = FRED_DATE.match(cell.strip())
                parsed = parse_date(match.group(1)) if match else None
            if parsed is not None:
                generated = parsed
    return {"suppliers": suppliers, "grand": bare_totals[-1] if bare_totals else None, "generated": generated}


def validate_fred(report: dict[str, Any]) -> list[Verdict]:
    verdicts: list[Verdict] = []
    supplier_bad: list[str] = []
    group_bad = 0
    all_supplier_totals: list[Decimal] = []
    seen: set[tuple[str, str]] = set()
    duplicates: list[str] = []
    for supplier in report["suppliers"]:
        groups = [group["total"] for group in supplier["groups"] if isinstance(group.get("total"), Decimal)]
        total = supplier.get("total")
        if not isinstance(total, Decimal) or not isinstance(sum(groups, Decimal(0)), Decimal) or abs(total - sum(groups, Decimal(0))) > Decimal("0.02"):
            supplier_bad.append(supplier["name"])
        elif total is not None:
            all_supplier_totals.append(total)
        for group in supplier["groups"]:
            invoice_totals = [item["total"] for item in group["invoices"] if isinstance(item.get("total"), Decimal)]
            if not isinstance(group.get("total"), Decimal) or abs(group["total"] - sum(invoice_totals, Decimal(0))) > Decimal("0.02"):
                group_bad += 1
            for item in group["invoices"]:
                key = (supplier["name"].casefold(), item["number"].upper())
                if key in seen:
                    duplicates.append(item["number"])
                seen.add(key)
    grand = report.get("grand", {}).get("total") if report.get("grand") else None
    verdicts.append(Verdict("fred_supplier_totals", not supplier_bad, "supplier groups reconcile", {"bad": supplier_bad}))
    verdicts.append(Verdict("fred_group_totals", group_bad == 0, "invoice lines reconcile", {"bad_groups": group_bad}))
    verdicts.append(Verdict("fred_grand_total", isinstance(grand, Decimal) and abs(grand - sum(all_supplier_totals, Decimal(0))) <= Decimal("0.02"), "grand total reconciles", {"grand": str(grand) if grand is not None else None}))
    verdicts.append(Verdict("fred_duplicates", not duplicates, "supplier invoice numbers are unique", {"duplicates": duplicates}))
    verdicts.append(Verdict("fred_generated_date", isinstance(report.get("generated"), date), "generated date is present"))
    return verdicts


def _normalize_fields(
    raw: dict[str, Any], pack: dict[str, Any], entity: dict[str, Any], supplier_abn: str | None,
) -> dict[str, Any]:
    invoice_date = parse_date(raw.get("invoice_date"))
    due_date = parse_date(raw.get("due_date"))
    terms = raw.get("terms_days")
    if due_date is None and invoice_date is not None and terms:
        try:
            due_date = invoice_date + timedelta(days=int(terms))
            due_source = f"terms+{int(terms)}d"
        except (TypeError, ValueError):
            due_source = None
    else:
        due_source = "printed" if due_date else None
    return {
        "supplier": pack["name"],
        "supplier_id": pack["id"],
        "supplier_abn": supplier_abn,
        "entity": entity["name"],
        "entity_id": entity.get("id", entity["name"]),
        "invoice_number": raw.get("invoice_number"),
        "ref_invoice": raw.get("ref_invoice"),
        "invoice_date": invoice_date,
        "due_date": due_date,
        "due_source": due_source,
        "ex_gst": parse_money(raw.get("ex_gst")),
        "gst": parse_money(raw.get("gst")),
        "inc_gst": parse_money(raw.get("inc_gst")),
        "currency": pack.get("currency", "AUD"),
        "pack_id": pack["id"],
        "pack_version": pack["schema_version"],
    }


def process(
    path: str | Path, packs: list[dict[str, Any]] | None = None, entities: list[dict[str, Any]] | None = None,
    fallback: Fallback | None = None, *, ocr_backend: OCRBackend | None = None,
) -> ExtractionResult:
    path = Path(path)
    try:
        source = read_source(path, ocr_backend=ocr_backend)
    except SourceError as exc:
        if exc.code.startswith("ocr_"):
            return _failure("exception", {"text_source": "ocr"}, _exception(exc.code))
        return _failure("exception", {"path": path.name}, _exception(exc.code, str(exc)))
    except Exception as exc:  # sibling isolation is more important than one parser failure
        return _failure("exception", {"path": path.name}, _exception("source_unreadable", type(exc).__name__))

    kind, class_reason = classify(source.text)
    is_ocr = source.provenance.get("text_source") == "ocr"
    provenance = {**source.provenance, "classification": class_reason}
    if not is_ocr:
        provenance["path"] = path.name
    if kind == "fred_report":
        report = parse_fred(source.rows)
        verdicts = validate_fred(report)
        if all(verdict.ok for verdict in verdicts):
            return ExtractionResult(True, kind, {"fred": report}, provenance, verdicts)
        return _failure(kind, provenance, _exception("validation_failed", "Fred validation rail failed", codes=[v.code for v in verdicts if not v.ok]), verdicts=verdicts, fields={"fred": report})
    if kind in {"remittance", "reminder", "proforma", "statement"}:
        return ExtractionResult(True, kind, {}, provenance)
    if kind == "other":
        return _failure(kind, provenance, _exception("unknown_document", "no deterministic document class"))

    try:
        configured_packs = packs if packs is not None else load_packs()
    except ValueError as exc:
        return _failure(kind, provenance, _exception("vendor_pack_invalid", str(exc)))
    if is_ocr:
        observed = find_ocr_supplier_abn(source.text)
        supplier_abn = observed[0] if observed else None
    else:
        observed = None
        supplier_abn = find_abn(source.text)
    vendor = match_vendor_evidence(source.text, supplier_abn, configured_packs, infer_abn=not is_ocr)
    if vendor.pack is None:
        code = "vendor_ambiguous" if vendor.status == "ambiguous" else "vendor_not_found"
        if is_ocr:
            return _failure(kind, provenance, _exception(code, vendor.reason))
        fb = fallback or Fallback()
        _, reason = fb.extract(source.text)
        return _failure(kind, provenance, _exception(code, vendor.reason, fallback=reason))
    if entities is None:
        return _failure(kind, provenance, _exception("entity_not_configured", "configured entity list is required"))
    entity = match_entity_evidence(source.text, entities, exclude_abn=supplier_abn)
    if entity.entity is None:
        return _failure(kind, provenance, _exception("entity_ambiguous" if entity.status == "ambiguous" else "entity_not_found", entity.reason))

    if is_ocr:
        captures = extract_field_captures(source.text, vendor.pack, ocr=True)
        raw = {name: capture.value if capture is not None else None for name, capture in captures.items()}
    else:
        captures = {}
        raw = extract_fields(source.text, vendor.pack)
        blank_gst = vendor.pack.get("blank_gst")
        if blank_gst is not None and all(raw[name] is None for name in ("ex_gst", "gst", "inc_gst")):
            amount = apply_field(source.text, blank_gst)
            if amount is not None:
                raw.update(ex_gst=amount, gst="0.00", inc_gst=amount)
                provenance["gst_blank"] = True
        supplier_abn = supplier_abn or vendor.pack["abn"]
    fields = _normalize_fields(raw, vendor.pack, entity.entity, supplier_abn)
    ex, gst, total = fields["ex_gst"], fields["gst"], fields["inc_gst"]
    gst_items = False
    if (
        kind == "invoice" and source.provenance.get("text_source", "native") == "native"
        and vendor.pack.get("mixed_gst_items") is True
        and all(isinstance(value, Decimal) for value in (ex, gst, total))
        and gst > 0 and not simple_gst(ex, gst, total)
    ):
        reason, _ = check_items(source.text, ex, gst, total)
        gst_items = reason == "ok"
    validation = validation_rail(kind, fields, gst_items=gst_items)
    verdicts = [Verdict(v.code, v.ok, v.detail) for v in validation.verdicts] if is_ocr else list(validation.verdicts)
    if not validation.passed:
        failed = [verdict.code for verdict in validation.verdicts if not verdict.ok]
        return _failure(kind, provenance, _exception("validation_failed", "validation rail failed", codes=failed), verdicts=verdicts, fields=fields)
    if gst_items:
        provenance["gst_items"] = True
    if is_ocr:
        spans = [capture.span for name in _OCR_KEY_FIELDS if (capture := captures.get(name)) is not None]
        if observed is not None:
            spans.append(observed[1])
        weak = any(
            line.score < OCR_KEY_LINE_THRESHOLD and line.start < end and start < line.end
            for line in source.scored_lines
            for start, end in spans
        )
        fields.update(
            confidence=59 if weak else 79,
            confidence_band="Low" if weak else "Medium",
            confidence_reasons="ocr; low_score_key_line" if weak else "ocr",
            review_state="unconfirmed",
        )
        provenance["extraction_method"] = "pack"
    return ExtractionResult(True, kind, fields, provenance, verdicts)


def process_folder(
    folder: str | Path, packs: list[dict[str, Any]] | None = None, entities: list[dict[str, Any]] | None = None,
    *, ocr_backend: OCRBackend | None = None,
) -> dict[str, ExtractionResult]:
    root = Path(folder)
    allowed = {".pdf", ".ods", ".xlsx"}
    return {
        path.name: process(path, packs=packs, entities=entities, ocr_backend=ocr_backend)
        for path in sorted(root.iterdir()) if path.suffix.casefold() in allowed
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract watched-folder invoice sources")
    parser.add_argument("folder")
    args = parser.parse_args(argv)
    for name, result in process_folder(args.folder).items():
        print(json.dumps({"file": name, **result.to_dict()}, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
