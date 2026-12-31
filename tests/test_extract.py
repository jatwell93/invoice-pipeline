"""Synthetic contract tests; all source files are generated in pytest tmp_path."""

import json
import re
import sys
import zipfile
from contextlib import closing
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pdf_inspector
import pytest
import synthetic
from synthetic import ENTITIES, image_only_pdf, strip_invoice_pdf

from pipeline.classify import classify
from pipeline.entities import match_entity_evidence, valid_abn
from pipeline.extract import main, parse_fred, process, validate_fred
from pipeline.item_gst import check_items
from pipeline.ledger import Ledger
from pipeline.llm import Fallback
from pipeline.money import parse_money
from pipeline.ocr import OCRBackend, OCRLine, OCRResult
from pipeline.sources import SourceError, read_source
from pipeline.validation import business_key
from pipeline.vendors import (
    extract_field_captures,
    extract_fields,
    load_packs,
    match_vendor_evidence,
    validate_pack,
)

VENDOR_ABN = "69166626428"
ENTITY_ABN = "46138739580"


def pack():
    return {
        "schema_version": 1,
        "id": "synthetic-vendor",
        "name": "Synthetic Office Supplies",
        "abn": VENDOR_ABN,
        "match_names": ["SYNTHETIC OFFICE"],
        "currency": "AUD",
        "fields": {
            "invoice_number": r"Invoice Number:\s*([A-Z0-9-]+)",
            "invoice_date": r"Invoice Date:\s*(\d{2}/\d{2}/\d{4})",
            "due_date": r"Due Date:\s*(\d{2}/\d{2}/\d{4})",
            "ex_gst": {"regex": r"Ex GST:\s*\$?([\d,.]+)", "group": 1},
            "gst": {"regex": r"(?m)^GST:\s*\$?([\d,.]+)", "group": 1},
            "inc_gst": {"regex": r"Total:\s*\$?([\d,.]+)", "group": 1},
        },
    }


def invoice_text(total="110.00", due="20/01/2026"):
    return f"""Tax Invoice
Synthetic Office Supplies
ABN: 69 166 626 428
Buyer ABN: 46 138 739 580
Invoice Number: INV-7
Invoice Date: 10/01/2026
Due Date: {due}
Ex GST: 100.00
GST: 10.00
Total: {total}
"""


def install_pdf(monkeypatch, markdown, pdf_type="text"):
    inspected = SimpleNamespace(markdown=markdown, pdf_type=pdf_type, confidence=Decimal("0.98"))
    monkeypatch.setitem(sys.modules, "pdf_inspector", SimpleNamespace(
        process_pdf=lambda _: inspected,
        process_pdf_with_ocr=lambda path, **kwargs: SimpleNamespace(pages=[]),
    ))


def write_zip(path, members):
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)


def test_classification_precedence_and_title_anchoring():
    assert classify("Tax Invoice\nADJUSTMENT NOTE\nInvoice") [0] == "credit_note"
    assert classify("Please send your remittance advice to us\nTax Invoice") [0] == "invoice"
    assert classify("Remittance Advice\nInvoice 10") [0] == "remittance"
    assert classify("Payment Reminder\nInvoice 10") [0] == "reminder"
    assert classify("Completed Invoice Summary\nSupplier Name: X") [0] == "fred_report"
    assert classify("Proforma Invoice") [0] == "proforma"
    assert classify("Account Statement") [0] == "statement"
    assert classify("A wholly unknown report") [0] == "other"


def test_pdf_source_types_and_orchestration(monkeypatch, tmp_path):
    install_pdf(monkeypatch, invoice_text())
    pdf = tmp_path / "synthetic.pdf"
    pdf.write_bytes(b"synthetic")
    result = process(pdf, packs=[pack()], entities=[{"id": "store-a", "name": "Synthetic Store", "abn": ENTITY_ABN}])
    # The source is mocked at the parser boundary, so no persistent fixture is needed.
    assert result.accepted
    assert result.fields["ex_gst"] == Decimal("100.00")
    assert result.fields["inc_gst"] == Decimal("110.00")
    assert result.fields["due_date"] == date(2026, 1, 20)
    assert result.provenance["pdf_type"] == "text"

    install_pdf(monkeypatch, invoice_text(), pdf_type="mixed")
    mixed = process(pdf, packs=[pack()], entities=[{"id": "store-a", "name": "Synthetic Store", "abn": ENTITY_ABN}])
    assert mixed.accepted and mixed.provenance["pdf_type"] == "mixed"

    install_pdf(monkeypatch, "image", pdf_type="image-only")
    image = process(pdf, packs=[pack()], entities=[])
    assert not image.accepted and image.exception.code == "image_only_pdf"


def test_table_source_dispatch_and_fred_runtime_files(tmp_path):
    ods = tmp_path / "report.ods"
    ods_xml = '''<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><table:table><table:table-row><table:table-cell><text:p>Completed Invoice Summary</text:p></table:table-cell></table:table-row><table:table-row><table:table-cell><text:p>Supplier Name: Alpha</text:p></table:table-cell><table:table-cell><text:p>33.00</text:p></table:table-cell></table:table-row><table:table-row><table:table-cell><text:p>Invoice Date: 01/01/2026</text:p></table:table-cell><table:table-cell><text:p>33.00</text:p></table:table-cell></table:table-row><table:table-row><table:table-cell><text:p>123456</text:p></table:table-cell><table:table-cell><text:p>33.00</text:p></table:table-cell></table:table-row><table:table-row><table:table-cell><text:p>33.00</text:p></table:table-cell></table:table-row></table:table></office:document-content>'''
    write_zip(ods, {"content.xml": ods_xml})
    source = read_source(ods)
    assert source.provenance["source_type"] == "ods" and source.rows
    result = process(ods)
    assert result.accepted and result.kind == "fred_report"

    xlsx = tmp_path / "report.xlsx"
    workbook = '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" r:id="rId1"/></sheets></workbook>'
    rels = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
    sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Fred</t></is></c><c r="B1"><v>2</v></c></row></sheetData></worksheet>'
    write_zip(xlsx, {"xl/workbook.xml": workbook, "xl/_rels/workbook.xml.rels": rels, "xl/worksheets/sheet1.xml": sheet})
    assert read_source(xlsx).rows[0][0] == "Fred"


def test_source_failures_are_isolated(monkeypatch, tmp_path):
    good = tmp_path / "good.pdf"
    bad = tmp_path / "bad.ods"
    encrypted = tmp_path / "encrypted.xlsx"
    good.write_bytes(b"not parsed by the mock")
    bad.write_bytes(b"not a zip")
    encrypted.write_bytes(b"not a zip")
    install_pdf(monkeypatch, invoice_text())
    results = {p.name: process(p, packs=[pack()], entities=[{"name": "Synthetic Store", "abn": ENTITY_ABN}]) for p in (good, bad, encrypted)}
    assert results["good.pdf"].accepted
    assert all(not results[name].accepted and results[name].exception.code == "source_unreadable" for name in ("bad.ods", "encrypted.xlsx"))
    assert process(tmp_path / "notes.txt").exception.code == "unsupported_source"


def test_vendor_pack_schema_and_match_precedence():
    with pytest.raises(ValueError):
        validate_pack({"schema_version": 1})
    malformed = pack()
    malformed["fields"].pop("gst")
    with pytest.raises(ValueError):
        validate_pack(malformed)
    assert load_packs()
    conflicting = [{**pack(), "abn": "18095360731", "match_names": ["SYNTHETIC OFFICE"]}, pack()]
    matched = match_vendor_evidence("SYNTHETIC OFFICE\nABN: 69 166 626 428", VENDOR_ABN, conflicting)
    assert matched.status == "matched" and matched.pack["id"] == "synthetic-vendor"
    unknown = match_vendor_evidence("SYNTHETIC OFFICE\nABN: 46 138 739 580", "46138739580", [pack()])
    assert unknown.status == "unknown"


def test_entity_match_is_configured_and_unambiguous():
    assert valid_abn(ENTITY_ABN)
    entities = [{"id": "store-a", "name": "Synthetic Store", "abn": ENTITY_ABN}, {"name": "Other Store", "abn": "69166626428"}]
    assert match_entity_evidence("Supplier ABN: 69 166 626 428 Buyer ABN: 46 138 739 580 Synthetic Store", entities, exclude_abn=VENDOR_ABN).entity["id"] == "store-a"
    assert match_entity_evidence("Synthetic Store Other Store", entities).status == "ambiguous"
    assert match_entity_evidence("Buyer ABN: 51824753556", entities).status == "unknown"


def test_money_parsing_is_exact():
    assert parse_money("$1,234.565") == Decimal("1234.57")
    assert parse_money("(1,234.50)") == Decimal("-1234.50")
    assert parse_money("-0.005") == Decimal("-0.01")
    assert not isinstance(parse_money("0.10"), float)


def test_validation_boundaries_and_failed_rail(tmp_path):
    pdf = tmp_path / "synthetic.pdf"
    pdf.write_bytes(b"synthetic")
    result = process(pdf, packs=[pack()], entities=[{"name": "Synthetic Store", "abn": ENTITY_ABN}], fallback=Fallback())
    # No PDF dependency is available in this test; a parser failure is still a typed exception.
    assert not result.accepted
    fields = {
        "supplier": "Synthetic Office Supplies", "supplier_abn": VENDOR_ABN, "entity": "Synthetic Store", "entity_id": "store-a",
        "invoice_number": "INV-7", "invoice_date": date(2026, 1, 10), "due_date": date(2026, 1, 9),
        "ex_gst": Decimal("100.00"), "gst": Decimal("10.00"), "inc_gst": Decimal("110.00"),
    }
    from pipeline.validation import validation_rail
    rail = validation_rail("invoice", fields)
    assert not rail.passed and any(v.code == "due_after_invoice" for v in rail.verdicts)
    assert business_key("store-a", "vendor", "INV-7") == business_key("STORE A", "VENDOR", "inv/7")
    assert business_key("store-a", "other-vendor", "INV-7") != business_key("store-a", "vendor", "INV-7")


def test_fred_grouping_totals_duplicates_and_generated_date():
    rows = [
        ("Completed Invoice Summary",), ("Supplier Name: Alpha", "33.00"),
        ("Invoice Date: 01/01/2026", "33.00"), ("123456-2", "33.00"), ("33.00",),
    ]
    report = parse_fred(rows)
    assert report["suppliers"][0]["groups"][0]["invoices"][0]["number"] == "123456-2"
    assert report["generated"] == date(2026, 1, 1)
    assert all(verdict.ok for verdict in validate_fred(report))
    report["suppliers"][0]["groups"][0]["invoices"].append({"number": "123456-2", "total": Decimal("0.00"), "tax": Decimal("0.00")})
    assert not all(verdict.ok for verdict in validate_fred(report))


def test_fallback_is_offline_and_disabled_by_default():
    assert Fallback().extract("anything")[1] == "disabled"
    assert Fallback(enabled=True).extract("anything")[1] == "fallback_unconfigured"
    assert Fallback(enabled=True, configured=True).extract("anything")[1] == "fallback_provider_unavailable"


def test_watched_folder_end_to_end_and_cli(monkeypatch, tmp_path, capsys):
    install_pdf(monkeypatch, invoice_text())
    valid = tmp_path / "invoice.pdf"
    corrupt = tmp_path / "broken.ods"
    valid.write_bytes(b"synthetic")
    corrupt.write_bytes(b"broken")
    results = {valid.name: process(valid, packs=[pack()], entities=[{"name": "Synthetic Store", "abn": ENTITY_ABN}]), corrupt.name: process(corrupt)}
    assert set(results) == {"invoice.pdf", "broken.ods"}
    assert results["invoice.pdf"].accepted and not results["broken.ods"].accepted
    assert main([str(tmp_path)]) == 0
    assert '"file": "invoice.pdf"' in capsys.readouterr().out


@pytest.mark.parametrize("fallback", [
    None,
    "anchor",
    42,
    {},
    {"anchor": "Code:", "value_regex": r"\d+", "extra": True},
    {"value_regex": r"\d+"},
    {"anchor": "Code:"},
    {"anchor": "   ", "value_regex": r"\d+"},
    {"anchor": "Code:", "value_regex": "  "},
    {"anchor": 42, "value_regex": r"\d+"},
    {"anchor": "Code:", "value_regex": 42},
    {"anchor": "first\nsecond", "value_regex": r"\d+"},
    {"anchor": "Code:", "value_regex": "("},
    {"anchor": "Code:", "value_regex": r"Code"},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": True},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": 0},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": -1},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": 2},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": "1"},
    {"anchor": "Code:", "value_regex": r"([\d.]+)", "group": "missing"},
])
def test_ocr_fallback_descriptor_validation(fallback):
    broken = pack()
    broken["fields"]["invoice_number"] = {
        "regex": r"Invoice Number:\s*([A-Z0-9-]+)",
        "ocr_fallback": fallback,
    }
    with pytest.raises(ValueError, match="vendor_pack_invalid_ocr_fallback:invoice_number"):
        validate_pack(broken)


def test_ocr_fallback_valid_descriptors():
    default = pack()
    default["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {"anchor": "Code 015.:", "value_regex": r"[ \t]*([\w-]+)"},
    }
    assert validate_pack(default) == default
    text = "Code O15.: INV-D1"
    capture = extract_field_captures(text, default, ocr=True)["invoice_number"]
    assert capture.value == "INV-D1"
    assert capture.span == (text.index("INV-D1"), text.index("INV-D1") + len("INV-D1"))

    named = pack()
    named["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {
            "anchor": "Code 015.:",
            "value_regex": r"[ \t]*(?P<num>[\w-]+)",
            "group": "num",
        },
    }
    assert validate_pack(named) == named
    assert extract_field_captures(text, named, ocr=True)["invoice_number"].value == "INV-D1"

    second = pack()
    second["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {
            "anchor": "Code 015.:",
            "value_regex": r"[ \t]*([A-Z]+)-([0-9]+)",
            "group": 2,
        },
    }
    assert validate_pack(second) == second
    pair = "Code O15.: AB-12"
    assert extract_field_captures(pair, second, ocr=True)["invoice_number"].value == "12"


_CAPTURE_SPECS = [
    ("regex-int", 42, 1, None),
    ("regex-empty", "", 1, None),
    ("regex-space", "   ", 1, None),
    ("regex-unclosed", "(", 1, None),
    ("regex-no-group", r"\d+", 1, None),
    ("unknown-key", r"(\d+)", 1, "extra"),
    ("group-false", r"(\d+)", False, None),
    ("group-true", r"(\d+)", True, None),
    ("group-zero", r"(\d+)", 0, None),
    ("group-negative", r"(\d+)", -1, None),
    ("group-over", r"(\d+)", 2, None),
    ("group-name", r"(\d+)", "missing", None),
]


@pytest.mark.parametrize("kind", ["blank_gst", "native_regex"])
@pytest.mark.parametrize(("label", "regex", "group", "extra"), _CAPTURE_SPECS,
                         ids=[case[0] for case in _CAPTURE_SPECS])
def test_invalid_capture_descriptor(kind, label, regex, group, extra):
    vendor = pack()
    if kind == "blank_gst":
        spec = {"regex": regex, "group": group}
        vendor["blank_gst"] = spec
    else:
        spec = {"regex": r"(\d+)(\d+)", "native_regex": regex, "group": group}
        vendor["fields"]["gst"] = spec
    if extra is not None:
        spec[extra] = True
    with pytest.raises(ValueError, match="vendor_pack_invalid"):
        validate_pack(vendor)


@pytest.mark.parametrize("spec", [None, "x", {}, {"regex": r"(\d+)"}],
                         ids=["none", "string", "empty", "missing-group"])
def test_invalid_blank_gst_shape(spec):
    vendor = pack()
    vendor["blank_gst"] = spec
    with pytest.raises(ValueError, match="vendor_pack_invalid"):
        validate_pack(vendor)


def test_ocr_fallback_preserves_spans():
    vendor = pack()
    vendor["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {"anchor": "Code 015.:", "value_regex": r"[ \t]*([\w-]+)"},
    }
    for found_anchor in ("Code O15.:", "Code 0l5.:", "Code 01S.:", "Code 0 1 5.:", "cOdE O1 S.:"):
        text = f"INV-OlS\r\n{found_anchor} INV-OlS\r\n"
        capture = extract_field_captures(text, vendor, ocr=True)["invoice_number"]
        assert capture.value == "INV-OlS"
        assert capture.span == (text.rindex("INV-OlS"), text.rindex("INV-OlS") + len("INV-OlS"))
        assert extract_fields(text, vendor, ocr=True)["invoice_number"] == "INV-OlS"
        assert extract_fields(text, vendor)["invoice_number"] is None
        assert extract_fields(text, pack(), ocr=True)["invoice_number"] is None

    # The fallback never bridges a line break, even when the value pattern could.
    bridged = pack()
    bridged["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {"anchor": "Code 015.:", "value_regex": r"\s*([\w-]+)"},
    }
    across = "Code OlS.:\nINVOICE-2"
    assert extract_field_captures(across, bridged, ocr=True)["invoice_number"] is None
    assert extract_fields(across, bridged, ocr=True)["invoice_number"] is None

    # Letters cannot gain the digit gap, '.' stays literal, and the anchor
    # cannot hide inside a larger word.
    for bad_anchor in ("Co de O15.:", "Code 015x:", "XCode O15.:"):
        text = f"INV-X\r\n{bad_anchor} INV-X\r\n"
        assert extract_field_captures(text, vendor, ocr=True)["invoice_number"] is None
        assert extract_fields(text, vendor, ocr=True)["invoice_number"] is None

    # An exact match always wins, even when a fallback anchor comes first.
    precedence = "Code OlS.: DECOY\nCode 015.: EXACT"
    assert extract_fields(precedence, vendor, ocr=True)["invoice_number"] == "EXACT"
    assert extract_field_captures(precedence, vendor, ocr=True)["invoice_number"].value == "EXACT"

    # value_regex is matched from the anchor end, never searched.
    searched = pack()
    searched["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *([\w-]+)",
        "ocr_fallback": {"anchor": "Code 015.:", "value_regex": r"[ \t]*prefix[ \t]*([\w-]+)"},
    }
    decoy = "Code O15.: junk prefix INV-9"
    assert extract_field_captures(decoy, searched, ocr=True)["invoice_number"] is None
    assert extract_fields(decoy, searched, ocr=True)["invoice_number"] is None

    # An explicit exact group still applies on the unchanged path.
    grouped = pack()
    grouped["fields"]["invoice_number"] = {
        "regex": r"Code 015\.: *(\w+) *([\w-]+)",
        "group": 2,
        "ocr_fallback": {"anchor": "Code 015.:", "value_regex": r"[ \t]*([\w-]+)"},
    }
    pair_text = "Code 015.: AB INV-2"
    assert extract_fields(pair_text, grouped)["invoice_number"] == "INV-2"
    assert extract_field_captures(pair_text, grouped, ocr=True)["invoice_number"].value == "INV-2"


@pytest.mark.parametrize(("anchor", "observed"), [("LOT S:", "L0T 5:"), ("L0T 5:", "LOT S:")])
def test_ocr_fallback_matches_uppercase_confusables(anchor, observed):
    vendor = pack()
    vendor["fields"]["invoice_number"] = {
        "regex": r"Invoice Number: *([\w-]+)",
        "ocr_fallback": {"anchor": anchor, "value_regex": r" *([\w-]+)"},
    }
    assert extract_fields(f"{observed} INV-5", vendor, ocr=True)["invoice_number"] == "INV-5"


@pytest.mark.parametrize("label", ["Total:", "T0tal:"])
@pytest.mark.parametrize("token", [
    "12O.34", "12.34x", "12.345", "12,34.56", "12:34", "12 34.56", "12.34-", "12.34\u00a056\u00a0AUD", "12.34 56BAD",
    "12.34 )", "12.34 56 AUD", "12.34 -", "12.34 +", "12.34 $56BAD", "12.34 A$56BAD",
])
def test_ocr_amount_rejects_partial_or_corrupted_token(label, token):
    vendor = pack()
    vendor["fields"]["inc_gst"] = {
        "regex": r"Total:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        "ocr_fallback": {
            "anchor": "Total:",
            "value_regex": r"[ \t]*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        },
    }
    text = f"{label} {token}"
    assert extract_field_captures(text, vendor, ocr=True)["inc_gst"] is None
    assert extract_fields(text, vendor, ocr=True)["inc_gst"] is None


def test_ocr_amount_accepts_only_complete_lexemes():
    generous = pack()
    generous["fields"]["inc_gst"] = {
        "regex": r"Total:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        "ocr_fallback": {
            "anchor": "Total:",
            "value_regex": r"[ \t]*([()$+\-.,0-9]+)",
        },
    }
    for text, expected in (
        ("T0tal: $1,234.56", Decimal("1234.56")),
        ("T0tal: (1234.50)", Decimal("-1234.50")),
        ("T0tal: 12.34 | GST 1.23", Decimal("12.34")),
        ("T0tal: 12.34\nT0tal: 56.78", Decimal("12.34")),
    ):
        capture = extract_field_captures(text, generous, ocr=True)["inc_gst"]
        assert capture is not None
        assert parse_money(capture.value) == expected

    native_text = "Total: $12.34 | GST 1.23"
    assert extract_fields(native_text, generous)["inc_gst"] == "12.34"
    assert parse_money(extract_fields(native_text, generous, ocr=True)["inc_gst"]) == Decimal("12.34")

    # A permissive prefix may skip '(' or '-$', but uncaptured signs and
    # parentheses are still rejected.
    permissive = pack()
    permissive["fields"]["inc_gst"] = {
        "regex": r"Total:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        "ocr_fallback": {
            "anchor": "Total:",
            "value_regex": r"[ \t($-]*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        },
    }
    for label in ("Total:", "T0tal:"):
        for token in ("(12.34)", "-$12.34"):
            text = f"{label} {token}"
            assert extract_field_captures(text, permissive, ocr=True)["inc_gst"] is None
            assert extract_fields(text, permissive, ocr=True)["inc_gst"] is None

    # A split numeric fragment before the capture is still a corrupt token.
    split = pack()
    split["fields"]["inc_gst"] = {
        "regex": r"Total:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        "ocr_fallback": {
            "anchor": "Total:",
            "value_regex": r"[ \t]*[0-9]+ +([0-9]+(?:\.[0-9]{1,2})?)",
        },
    }
    assert extract_field_captures("T0tal: 12 34.56", split, ocr=True)["inc_gst"] is None

    # An exact capture that fails token safety is final: no fallback rescue.
    poisoned = pack()
    poisoned["fields"]["inc_gst"] = {
        "regex": r"Total:\s*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        "ocr_fallback": {
            "anchor": "Total:",
            "value_regex": r"[ \t]*\$?([0-9]+(?:\.[0-9]{1,2})?)",
        },
    }
    text = "Total: 12.34x\nT0tal: 99.99"
    assert extract_field_captures(text, poisoned, ocr=True)["inc_gst"] is None
    assert extract_fields(text, poisoned, ocr=True)["inc_gst"] is None


def test_ocr_structured_amounts():
    shipped = next(pack for pack in load_packs() if pack["id"] == "clifford-hallam")
    markup = "100.00 10.00 110.00 Totals in AUD"
    fields = extract_fields(markup, shipped, ocr=True)
    assert tuple(fields[key] for key in ("ex_gst", "gst", "inc_gst")) == ("100.00", "10.00", "110.00")

    vendor = pack()
    for name, group in (("ex_gst", 1), ("gst", 2), ("inc_gst", 3)):
        vendor["fields"][name] = {
            "regex": r"Code 015: *([0-9]+\.[0-9]{2}) +([0-9]+\.[0-9]{2}) +([0-9]+\.[0-9]{2})",
            "group": group,
            "ocr_fallback": {
                "anchor": "Code 015:",
                "value_regex": r" *([0-9]+\.[0-9]{2}) +([0-9]+\.[0-9]{2}) +([0-9]+\.[0-9]{2})",
                "group": group,
            },
        }
    fields = extract_fields("Code O l S: 100.00 10.00 110.00", vendor, ocr=True)
    assert tuple(fields[key] for key in ("ex_gst", "gst", "inc_gst")) == ("100.00", "10.00", "110.00")


@pytest.mark.parametrize('mode', ['siblings', 'fallback', 'separate'])
def test_ocr_currency_columns(mode):
    vendor = pack()
    names = ('ex_gst', 'gst', 'inc_gst')
    amount = r'\$?([\d,]+\.\d{2})'
    row = ' '.join([amount] * 3)
    if mode == 'separate':
        for index, name in enumerate(names):
            vendor['fields'][name] = r'Totals ' + r'\$?[\d,]+\.\d{2} ' * index + amount
        text = 'Totals $100.00 $10.00 $110.00'
    else:
        for index, name in enumerate(names, 1):
            vendor['fields'][name] = {
                'regex': 'Totals ' + row,
                'group': index,
                'ocr_fallback': {'anchor': 'Totals', 'value_regex': ' ' + row, 'group': index},
            }
        label = 'T0tals' if mode == 'fallback' else 'Totals'
        text = f'{label} $100.00 $10.00 $110.00'
    captures = extract_field_captures(text, vendor, ocr=True)
    for name, expected in zip(names, ('100.00', '10.00', '110.00'), strict=True):
        capture = captures[name]
        assert capture is not None
        assert capture.value == expected
        assert capture.span == (text.index('$' + expected) + 1, text.index('$' + expected) + 1 + len(expected))


@pytest.mark.parametrize(("text", "expr", "expected"), [
    ("Total ($) 110.00", r"Total \(\$\) +([0-9.]+)", "110.00"),
    ("Total is 110.00", r"Total is +([0-9.]+)", "110.00"),
    ("Total: 110.00 + GST", r"Total: +([0-9.]+)", "110.00"),
    ("GST 10% $10.00", r"GST 10%\s+\$?([\d,]+\.\d{2})", "10.00"),
    ("Total: A$110.00", r"Total:\s*A?\$([\d,]+\.\d{2})", "110.00"),
])
def test_ocr_amount_labels(text, expr, expected):
    vendor = pack()
    vendor["fields"]["inc_gst"] = expr
    assert extract_fields(text, vendor, ocr=True)["inc_gst"] == expected


def test_ocr_amount_labels_rejects_sign_before_currency_alias():
    vendor = pack()
    vendor["fields"]["inc_gst"] = r"Total:\s*-?A?\$([\d,]+\.\d{2})"
    assert extract_field_captures("Total: -A$12.34", vendor, ocr=True)["inc_gst"] is None
    assert extract_fields("Total: -A$12.34", vendor, ocr=True)["inc_gst"] is None


def test_ocr_partial_peer_capture_does_not_validate_neighbor():
    vendor = pack()
    vendor["fields"]["inc_gst"] = r"Total: (\d+\.\d{2})"
    vendor["fields"]["gst"] = r" (\d+)BAD"
    captures = extract_field_captures("Total: 12.34 56BAD", vendor, ocr=True)
    assert captures["inc_gst"] is None
    assert captures["gst"] is None


@pytest.fixture
def ocr_pdf(tmp_path):
    path = tmp_path / "synthetic-image.pdf"
    path.write_bytes(image_only_pdf())
    return path


def _inspect_pdf(monkeypatch, pdf_type, markdown, page_count=1, *, pages=()):
    inspected = SimpleNamespace(pdf_type=pdf_type, markdown=markdown, page_count=page_count, confidence=0.98)

    def probe(path, *, mode, offline):
        if pdf_type in ("text", "text_based", "mixed"):
            pytest.fail("unexpected native probe")
        assert mode == "off" and offline is True
        return SimpleNamespace(pages=[
            SimpleNamespace(markdown=text, provenance=SimpleNamespace(source=source))
            for source, text in pages
        ])

    monkeypatch.setitem(
        sys.modules, "pdf_inspector",
        SimpleNamespace(process_pdf=lambda _: inspected, process_pdf_with_ocr=probe),
    )


def _fake_ocr(pages, *, weak_line=None, score=0.79, engine="fake", version="1.2"):
    rendered = []

    def render(path, index):
        rendered.append((path, index))
        return index

    def recognize(index):
        return OCRResult(engine, version, tuple(
            OCRLine(line, score if line == weak_line else 0.80) for line in pages[index]
        ))

    return OCRBackend(render, recognize), rendered


_CH2_INVOICE = """Printed 19/03/2026 14:35
Tax Invoice
Clifford Hallam Healthcare Pty Ltd
ABN: 38 001 655 554
Buyer ABN: 46 138 739 580
Invoice: 752608RI
Date: 12/03/2026
Date Due: 11/04/2026
Synthetic item 20.00 2.00 22.00
Days of receipt of order. 1,240.00  124.00 1,364.00
Totals in AUD
"""


def _ch2_ocr(monkeypatch, ocr_pdf, text):
    _inspect_pdf(monkeypatch, "scanned", None)
    backend, _ = _fake_ocr([text.splitlines()])
    return process(ocr_pdf, entities=ENTITIES, ocr_backend=backend)


@pytest.mark.parametrize("number", ["752608RI", "752608 RI", "752608Ri", "752608"],
                         ids=["attached", "spaced", "mixed-case", "bare"])
def test_ch2_ocr_receipt_totals(monkeypatch, ocr_pdf, number):
    result = _ch2_ocr(monkeypatch, ocr_pdf, _CH2_INVOICE.replace("752608RI", number))
    assert result.accepted and all(v.ok for v in result.verdicts)
    fields = result.fields
    assert fields["pack_id"] == "clifford-hallam"
    assert fields["invoice_number"] == number
    assert fields["invoice_date"] == date(2026, 3, 12)
    assert fields["due_date"] == date(2026, 4, 11)
    assert (fields["ex_gst"], fields["gst"], fields["inc_gst"]) == (
        Decimal("1240.00"), Decimal("124.00"), Decimal("1364.00"),
    )
    assert (fields["confidence_band"], fields["review_state"]) == ("Medium", "unconfirmed")


def test_ch2_native_same_line_totals(monkeypatch, ocr_pdf):
    text = _CH2_INVOICE.replace("  124.00", " 124.00").replace("\nTotals in AUD", " Totals in AUD")
    _inspect_pdf(monkeypatch, "text", text)
    result = process(ocr_pdf, entities=ENTITIES)
    assert result.accepted and result.fields["invoice_number"] == "752608RI"
    assert result.fields["inc_gst"] == Decimal("1364.00")


def test_ch2_ocr_product_is_not_totals(monkeypatch, ocr_pdf):
    text = _CH2_INVOICE.replace("Days of receipt of order. 1,240.00  124.00 1,364.00\n", "")
    result = _ch2_ocr(monkeypatch, ocr_pdf, text)
    assert not result.accepted and result.exception.code == "validation_failed"
    for name in ("ex_gst", "gst", "inc_gst"):
        assert result.fields[name] is None
        assert f"required:{name}" in result.exception.evidence["codes"]


@pytest.mark.parametrize(("old", "new", "code"), [
    pytest.param("1,364.00", "1,394.00", "total", id="wrong-total"),
    pytest.param("1,240.00", "#1,240.00", "required:ex_gst", id="stray-mark"),
    pytest.param("Date: 12/03/2026", "", "required:invoice_date", id="missing-date"),
])
def test_ch2_ocr_validation(monkeypatch, ocr_pdf, old, new, code):
    result = _ch2_ocr(monkeypatch, ocr_pdf, _CH2_INVOICE.replace(old, new))
    assert not result.accepted and result.exception.code == "validation_failed"
    assert code in result.exception.evidence["codes"]
    assert result.fields["due_date"] == date(2026, 4, 11)
    if code.startswith("required:"):
        assert result.fields[code.split(":")[1]] is None


@pytest.mark.parametrize("suffix", ["R1", "Rl", " R1", " Rl", "RIX"],
                         ids=["one", "ell", "spaced-one", "spaced-ell", "trailing-letter"])
def test_ch2_ocr_damaged_suffix(monkeypatch, ocr_pdf, suffix):
    result = _ch2_ocr(monkeypatch, ocr_pdf, _CH2_INVOICE.replace("752608RI", "752608" + suffix))
    assert not result.accepted and result.exception.code == "validation_failed"
    assert result.fields["invoice_number"] is None
    assert "required:invoice_number" in result.exception.evidence["codes"]


_CH2_CELLS = """Tax Invoice
Clifford Hallam Healthcare Pty Ltd
ABN: 38 001 655 554
Buyer ABN: 46 138 739 580
|Invoice:|12345678 RI|
|Date:|13/11/2026|
|Date Due:|25/12/2026|
"""


def _ch2_native(monkeypatch, path, totals, *, header=_CH2_CELLS, packs=None):
    _inspect_pdf(monkeypatch, "text", header + totals)
    return process(path, entities=ENTITIES, packs=packs)


def _amounts(result):
    return tuple(result.fields[key] for key in ("ex_gst", "gst", "inc_gst"))


_CH2_SPLIT = """## Line Product Description SSCC UOM excl. GST excl. GST Disc % GST TOTAL

## Supplied (C)ancel

|1.000 1234567|ACME-1234SAMPLE EAR DROPS|.80 8.80|
|---|---|---|
|AB-1234|12ML||

EACH 1 8.0032 8.00

2.000 7654321 ACME-AB100SAMPLE WASH 133ML EACH 2 6.0024 12.00 12.00 AB-X100 SAMPLE
A12345_B12 12345 123 12-A-1234 10:11:12 X **Terms:** **7 Days of receipt of order. 20.00.80 20.80**

|7 Days of receipt of order.|- Goods|.80 20.80|
"""
_CH2_WRAPPED = """### Supplied (C)ancel
1.000 1234 SAMPLE THING 1234
2 25.0000 50.00 5.00 55.00 1234

A12345 **7 Days of receipt of order.50.00 5.00 55.00** - Goods
"""
_CH2_TABLE = """### Supplied (C)ancel

1.000 1234567 SAMPLE TABS 28 X PKT 10
B 5 12.3456 A-123456

|2.000|7654321|SAMPLE GEL 5X 10/BX|EACH|2|100.0000|200.00|20.00|220.00|
|---|---|---|---|---|---|---|---|---|
||A-1234567|SAMPLE|||||||
|4.000|7654322|SAMPLE WASH 100/5/10ML|EACH|1|30.0000|30.00||30.00|
A12345 **7 Days of receipt of order. 230.00 20.00 250.00** - Goods
"""
_CH2_GAPS = """## Supplied (C)ancel
2.000 1234567 SAMPLE CREAM 10G EACH 1 100.0000 100.00 10.00 110.00 A-B-12345 1.5L
5.000 7654321 SAMPLE TABS 2X PKT 10 2 4.0000 8.00.80 8.80 A-B-12345 X
7.000 7654322 SAMPLE WASH EACH 1 5.0000 5.00 5.00
A12345 **7 Days of receipt of order. 113.00 10.80 123.80** - Goods
"""


def _no_item_leak(result, caplog):
    blob = repr((result.exceptions, result.verdicts, result.provenance, caplog.text))
    for token in ("SAMPLE", "8.0032", "8.80", "12.3456", "200.00", "220.00"):
        assert token not in blob


@pytest.mark.parametrize(("body", "expected", "mixed"), [
    (_CH2_SPLIT, ("20.00", "0.80", "20.80"), True),
    (_CH2_WRAPPED, ("50.00", "5.00", "55.00"), False),
    (_CH2_TABLE, ("230.00", "20.00", "250.00"), True),
    (_CH2_GAPS, ("113.00", "10.80", "123.80"), True),
], ids=["split", "wrapped", "table", "gaps"])
def test_ch2_mixed_gst(monkeypatch, ocr_pdf, body, expected, mixed, caplog):
    result = _ch2_native(monkeypatch, ocr_pdf, body)
    assert _amounts(result) == tuple(map(Decimal, expected))
    assert result.accepted, result.exception
    assert all(v.ok for v in result.verdicts)
    if mixed:
        assert result.provenance["gst_items"] is True
    else:
        assert "gst_items" not in result.provenance
    _no_item_leak(result, caplog)


def test_gst_items_wrapped():
    assert check_items(
        _CH2_CELLS + _CH2_WRAPPED, Decimal("50.00"), Decimal("5.00"), Decimal("55.00")
    ) == ("ok", 1)


@pytest.mark.parametrize("receipt", [
    " 230.00 20.00 250.00",
    ". 230.00 20.00 250.00 1.00.",
    ". 231.00 19.00 250.00",
    ". 1.00 230.00 20.00 250.00",
    ". Handling 230.00 20.00 250.00",
    "",
], ids=["no-period", "extra", "different", "rebate", "not-immediate", "empty"])
def test_gst_items_requires_exact_receipt(receipt):
    text = _CH2_TABLE.partition("receipt of order")[0] + "receipt of order" + receipt
    reason, _ = check_items(text, Decimal("230.00"), Decimal("20.00"), Decimal("250.00"))
    assert reason != "ok"


@pytest.mark.parametrize("prefix", [".00 ", "|0.00|", "\t0.00\t"])
def test_mixed_gst_zero_rebate(monkeypatch, ocr_pdf, prefix):
    body = _CH2_TABLE.replace("order. ", "order." + prefix)
    result = _ch2_native(monkeypatch, ocr_pdf, body)
    assert result.accepted and result.provenance["gst_items"] is True


@pytest.mark.parametrize("mark", ["\u2013", "-", "\u2022"], ids=["en-dash", "hyphen", "bullet"])
def test_mixed_gst_repeat_label(monkeypatch, ocr_pdf, mark):
    body = _CH2_SPLIT.replace("- Goods", f"{mark} Goods supplied on this invoice")
    result = _ch2_native(monkeypatch, ocr_pdf, body)
    assert result.accepted and result.provenance["gst_items"] is True


def test_mixed_gst_product_size_is_not_an_amount(monkeypatch, ocr_pdf):
    result = _ch2_native(monkeypatch, ocr_pdf, _CH2_GAPS.replace("1.5L", "1.25L"))
    assert result.accepted and result.provenance["gst_items"] is True


_CH2_MISSING_TOTAL = _CH2_TABLE.replace("30.00||30.00|", "30.00|||")


@pytest.mark.parametrize("body", [
    pytest.param(_CH2_TABLE.replace("250.00", "250.01"), id="cent"),
    pytest.param(_CH2_TABLE.replace("230.00 20.00", "231.00 19.00"), id="shifted"),
    pytest.param(_CH2_TABLE.replace("|20.00|", "|21.00|"), id="misread"),
    pytest.param(_CH2_MISSING_TOTAL, id="missing-total"),
    pytest.param(_CH2_TABLE.replace("|1|30.0000|30.00||30.00|", ""), id="missing-row"),
    pytest.param(_CH2_TABLE.replace("|4.000|", "|2.000|"), id="duplicate"),
    pytest.param(_CH2_TABLE.replace("B 5 12.3456", "B 5 12.3456 1.00"), id="backorder-charge"),
    pytest.param(_CH2_TABLE.replace("A12345", "Freight 4.00\nA12345"), id="freight"),
    pytest.param(_CH2_TABLE.replace("A12345", "Discount 1.00\nA12345"), id="discount"),
    pytest.param(_CH2_TABLE.replace("EACH|2|", "EACH|3|"), id="quantity"),
    pytest.param(_CH2_TABLE + "5.000 1234567 SAMPLE EACH 1 4.0000 4.00 4.00", id="late-item"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A-123456\n", "A-123456 30.00\n"), id="borrowed-backorder"),
    pytest.param(
        _CH2_MISSING_TOTAL.replace("B 5 12.3456", "C 5 12.3456").replace("A-123456\n", "A-123456 30.00\n"),
        id="borrowed-cancelled",
    ),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Freight 30.00\nA12345"), id="borrowed-freight"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Discount 30.00\nA12345"), id="borrowed-discount"),
    pytest.param(_CH2_TABLE + "Discount 1.00", id="footer"),
    pytest.param(_CH2_SPLIT.replace("|.80 20.80|", "|.81 20.80|"), id="changed-repeat"),
    pytest.param(_CH2_SPLIT.replace("|.80 20.80|", "|.80 20.81|"), id="changed-repeat-total"),
    pytest.param(_CH2_SPLIT.replace("- Goods", "- Goods 1.00"), id="repeat-amount"),
    pytest.param(_CH2_SPLIT.replace("- Goods", "- Goods|supplied"), id="repeat-extra-cell"),
    pytest.param(
        _CH2_GAPS.replace("PKT 10 2 4.0000 8.00.80 8.80", "PKT 10 3 5.0000 50.00 5.00 55.00")
        .replace("113.00 10.80 123.80", "155.00 15.00 170.00"),
        id="pack-size-as-quantity",
    ),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Handling 30.00\nA12345"), id="borrowed-charge"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Freight\n30.00\nA12345"), id="wrapped-freight"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "-30.00\nA12345"), id="negative-tail"),
    pytest.param(_CH2_TABLE.replace("A12345", "Discount 1.00.\nA12345"), id="punctuated-discount"),
    pytest.param(_CH2_TABLE.replace("SAMPLE WASH 100/5/10ML", "Freight"), id="priced-freight"),
    pytest.param(_CH2_TABLE.replace("SAMPLE WASH 100/5/10ML", "Discount"), id="priced-discount"),
    pytest.param(
        _CH2_TABLE.replace("7 Days", "Terms: receipt of order. Freight 10.00 7 Days"),
        id="earlier-receipt-charge",
    ),
    pytest.param(_CH2_TABLE.replace("- Goods", "- Discount"), id="receipt-adjustment"),
    pytest.param(_CH2_TABLE.replace("EACH|1|", "EACH|-1|"), id="negative-quantity"),
    pytest.param(_CH2_TABLE.replace("EACH|2|", "SAMPLE-2 3 "), id="hyphenated-product-quantity"),
    pytest.param(_CH2_TABLE.replace("EACH|2|", "SAMPLE 10/2 3 "), id="slashed-product-quantity"),
    pytest.param(_CH2_SPLIT.replace("DROPS|", "DROPS|Handling 5.00.|"), id="hidden-heading-charge"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Handling\n30.00\nA12345"), id="wrapped-handling"),
    pytest.param(_CH2_MISSING_TOTAL.replace("A12345", "Delivery\n30.00\nA12345"), id="wrapped-delivery"),
])
def test_mixed_gst_refuses_unproven_items(monkeypatch, ocr_pdf, body, caplog):
    result = _ch2_native(monkeypatch, ocr_pdf, body)
    assert not result.accepted and result.exception.code == "validation_failed"
    assert result.exception.evidence["codes"] == ["gst"]
    assert [v.code for v in result.verdicts if not v.ok] == ["gst"]
    assert "gst_items" not in result.provenance
    _no_item_leak(result, caplog)


@pytest.fixture
def no_gst_items(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected item proof")

    monkeypatch.setattr("pipeline.extract.check_items", unexpected)


@pytest.mark.parametrize("mode", ["absent", "false", "credit", "ocr"])
def test_mixed_gst_requires_native_opted_in_invoice(monkeypatch, ocr_pdf, no_gst_items, mode, caplog):
    if mode == "ocr":
        text = (
            _CH2_INVOICE.partition("Synthetic item")[0]
            + _CH2_TABLE.partition("A12345")[0]
            + "Days of receipt of order. 230.00 20.00 250.00\n"
        )
        result = _ch2_ocr(monkeypatch, ocr_pdf, text)
        assert result.provenance["text_source"] == "ocr"
    elif mode == "credit":
        result = _ch2_native(
            monkeypatch, ocr_pdf, _CH2_TABLE, header=_CH2_CELLS.replace("Tax Invoice", "Credit Note")
        )
        assert result.kind == "credit_note"
    else:
        vendor = next(p for p in load_packs() if p["id"] == "clifford-hallam")
        if mode == "absent":
            vendor.pop("mixed_gst_items")
        else:
            vendor["mixed_gst_items"] = False
        result = _ch2_native(monkeypatch, ocr_pdf, _CH2_TABLE, packs=[vendor])
    assert _amounts(result) == (Decimal("230.00"), Decimal("20.00"), Decimal("250.00"))
    assert not result.accepted and result.exception.code == "validation_failed"
    assert "gst" in result.exception.evidence["codes"]
    assert any(v.code == "gst" and not v.ok for v in result.verdicts)
    assert "gst_items" not in result.provenance
    _no_item_leak(result, caplog)


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        (_CH2_WRAPPED, True),
        ("receipt of order. 100.00 0.00 100.00", True),
        ("receipt of order. 100.00 10.03 110.03", True),
        ("receipt of order. 100.00 0.00 100.01", False),
        ("receipt of order. 100.00", False),
    ],
    ids=["taxed", "zero", "boundary", "zero-mismatch", "missing"],
)
def test_gst_items_skips_simple_or_ineligible(monkeypatch, ocr_pdf, no_gst_items, body, accepted):
    result = _ch2_native(monkeypatch, ocr_pdf, body)
    assert result.accepted is accepted
    assert "gst_items" not in result.provenance


def test_mixed_gst_requires_remaining_verdicts(monkeypatch, ocr_pdf):
    result = _ch2_native(
        monkeypatch, ocr_pdf, _CH2_SPLIT, header=_CH2_CELLS.replace("25/12/2026", "25/10/2026")
    )
    assert not result.accepted and result.exception.evidence["codes"] == ["due_after_invoice"]
    assert "gst_items" not in result.provenance


def test_mixed_gst_opt_in():
    assert [p["id"] for p in load_packs() if p.get("mixed_gst_items")] == ["clifford-hallam"]


@pytest.mark.parametrize("flag", [None, "true", "false", 0, 1, 2, [], {}])
def test_mixed_gst_invalid_flag(flag):
    with pytest.raises(ValueError, match="^vendor_pack_invalid_mixed_gst_items$"):
        validate_pack({**pack(), "mixed_gst_items": flag})


@pytest.mark.parametrize("accepted", [True, False])
def test_mixed_gst_ledger(monkeypatch, ocr_pdf, tmp_path, accepted):
    result = _ch2_native(monkeypatch, ocr_pdf, _CH2_SPLIT if accepted else _CH2_MISSING_TOTAL)
    with closing(Ledger(":memory:", archive=tmp_path / "archive")) as ledger:
        disposition = ledger.process(result, ocr_pdf.read_bytes())
        if not accepted:
            assert disposition.state == "exception"
            assert not ledger.table_rows("Invoices")
            assert len(ledger.table_rows("Exceptions")) == 1
            return
        assert disposition.state == "ledgered"
        [row] = ledger.table_rows("Invoices")
        assert (row["subtotal_cents"], row["gst_cents"], row["total_cents"]) == (2000, 80, 2080)
        assert json.loads(row["provenance_json"])["gst_items"] is True


def test_ch2_native_strip_cells(monkeypatch, tmp_path):
    text = _CH2_CELLS.replace("Date Due:|25/12/2026", "Date Due: Customer A/C :|25/12/2026 777")
    monkeypatch.setattr(synthetic, "_CH2_LINES", (*text.splitlines(), "Days of receipt of order..00 4.50.45 4.95"))
    path = tmp_path / "cells.pdf"
    path.write_bytes(strip_invoice_pdf())
    assert pdf_inspector.process_pdf(str(path)).pdf_type == "image_based"
    result = process(path, entities=ENTITIES)
    assert result.accepted and result.provenance["pdf_type_overridden"] is True
    assert result.fields["invoice_number"] == "12345678 RI"
    assert result.fields["invoice_date"] == date(2026, 11, 13)
    assert result.fields["due_date"] == date(2026, 12, 25)
    assert _amounts(result) == (Decimal("4.50"), Decimal("0.45"), Decimal("4.95"))


@pytest.mark.parametrize(("line", "expected"), [
    ("receipt of order. 100.00 10.00 110.00", ("100.00", "10.00", "110.00")),
    ("receipt of order..00 100.00 10.00 110.00 Totals in AUD", ("100.00", "10.00", "110.00")),
    ("receipt of order.|0.00|1,200.00|120.00|1,320.00|Totals in AUD|", ("1200.00", "120.00", "1320.00")),
    ("receipt of order..00 4.50 .45 4.95", ("4.50", "0.45", "4.95")),
    ("receipt of order..00 4.50.45 4.95", ("4.50", "0.45", "4.95")),
    ("100.00 10.00 110.00 Totals in AUD", ("100.00", "10.00", "110.00")),
], ids=["bare", "zero", "pipes", "fraction", "joined", "legacy"])
def test_ch2_native_totals(monkeypatch, ocr_pdf, line, expected):
    result = _ch2_native(monkeypatch, ocr_pdf, line)
    assert result.accepted and result.fields["invoice_number"] == "12345678 RI"
    assert result.fields["invoice_date"] == date(2026, 11, 13)
    assert result.fields["due_date"] == date(2026, 12, 25)
    assert _amounts(result) == tuple(map(Decimal, expected))
    assert "gst_blank" not in result.provenance


@pytest.mark.parametrize(("line", "expected", "blank"), [
    ("**7 Days of receipt of order. 100.00 10.00 110.00** - Goods remain ours - until paid. Totals in AUD Payment Terms - see over",
     ("100.00", "10.00", "110.00"), False),
    ("**7 Days of receipt of order..00 100.00 10.00 110.00** - Goods remain ours - until paid. Totals in AUD Payment Terms - see over",
     ("100.00", "10.00", "110.00"), False),
    ("**7 Days of receipt of order..00 4.50.45 4.95**", ("4.50", "0.45", "4.95"), False),
    ("**7 Days of receipt of order. 100.00 10.00 110.00**", ("100.00", "10.00", "110.00"), False),
    ("**7 Days of receipt of order..00 100.00** - Goods remain ours - until paid. Totals in AUD Payment Terms - see over",
     ("100.00", "0.00", "100.00"), True),
], ids=["A", "B", "C", "D", "E"])
def test_ch2_native_ending_accepts(monkeypatch, ocr_pdf, line, expected, blank):
    result = _ch2_native(monkeypatch, ocr_pdf, line)
    assert _amounts(result) == tuple(map(Decimal, expected))
    assert result.accepted
    if blank:
        assert result.provenance["gst_blank"] is True
    else:
        assert "gst_blank" not in result.provenance


_CH2_ENDING = "** - Goods remain ours - until paid. Totals in AUD Payment Terms - see over"
_CH2_EXTRA = _CH2_ENDING.replace("Totals in AUD", "Totals in AUD 4.00")


@pytest.mark.parametrize("line", [
    *[
        f"**7 Days of receipt of order.{amounts}"
        for ending in (_CH2_ENDING, _CH2_EXTRA)
        for amounts in (
            f" 2.00 100.00 10.00 110.00{ending}",
            f" 100.00 10.00 110.00 4.00{ending}",
            f".00 100.00 10.00{ending}",
            f" 100.00\n10.00 110.00{ending}",
            f".00 100.00{ending}\n10.00 110.00",
        )
    ],
    f"**7 Days of receipt of order. 100.00 10.00 110.00{_CH2_EXTRA}",
    f"**7 Days of receipt of order..00 100.00{_CH2_EXTRA}",
    "**7 Days of receipt of order..00 100.00-**",
    "**7 Days of receipt of order. 100.00 10.00 110.00-**",
    "**7 Days of receipt of order..00 100.00CR**",
    "**7 Days of receipt of order. 100.00 10.00 110.00.5**",
    f"**7 Days of receipt of order..00 100.00{_CH2_ENDING}\n**10.00 110.00**",
    "**7 Days of receipt of order..00 100.00**\n|**10.00**|**110.00**|",
])
def test_ch2_native_ending_refuses(monkeypatch, ocr_pdf, line):
    result = _ch2_native(monkeypatch, ocr_pdf, line)
    assert not result.accepted and result.exception.code == "validation_failed"
    assert _amounts(result) == (None, None, None)
    assert "gst_blank" not in result.provenance


@pytest.mark.parametrize(("old", "new", "field"), [
    ("|Date:|13/11/2026|", "", "invoice_date"),
    (" RI|", " R1|", "invoice_number"),
    (" RI|", "RIX|", "invoice_number"),
], ids=["missing-date", "damaged", "suffix"])
def test_ch2_native_missing_field(monkeypatch, ocr_pdf, old, new, field):
    result = _ch2_native(monkeypatch, ocr_pdf, "receipt of order. 100.00 10.00 110.00",
                         header=_CH2_CELLS.replace(old, new))
    assert not result.accepted and result.fields[field] is None
    assert f"required:{field}" in result.exception.evidence["codes"]
    assert result.fields["due_date"] == date(2026, 12, 25)


@pytest.mark.parametrize("suffix", ["", " Totals in AUD"], ids=["bare", "labelled"])
@pytest.mark.parametrize("line", [
    "receipt of order. 2.00 100.00 10.00 110.00",
    "receipt of order..00 2.00 100.00 10.00 110.00",
    "receipt of order. 100.00 10.00 110.00 4.00",
    "receipt of order..00 100.00 10.00",
    "receipt of order. 0.00 100.00 10.00",
    "receipt of order. 100.00\n10.00 110.00",
    "receipt of order..00 100.00\n10.00 110.00",
    "receipt of order.\n100.00 10.00 110.00",
    "Synthetic product 100.00 10.00 110.00",
    "2.00 100.00 10.00 110.00",
    "100.00 10.00 110.00 4.00",
    "receipt of order..00 100.00\n\n|10.00|110.00|",
], ids=["rebate", "extra-first", "extra-last", "short", "short-zero", "split", "split-blank",
        "split-anchor", "product", "legacy-first", "legacy-last", "paragraph-split"])
def test_ch2_native_invalid_totals(monkeypatch, ocr_pdf, line, suffix):
    result = _ch2_native(monkeypatch, ocr_pdf, line + suffix)
    assert not result.accepted and result.exception.code == "validation_failed"
    assert _amounts(result) == (None, None, None)
    assert "gst_blank" not in result.provenance


@pytest.mark.parametrize("line", ["receipt of order..00 100.00", "receipt of order.|0.00|100.00|Totals in AUD|"],
                         ids=["bare", "pipes"])
def test_ch2_native_blank_gst(monkeypatch, ocr_pdf, line):
    result = _ch2_native(monkeypatch, ocr_pdf, line)
    assert _amounts(result) == (Decimal("100.00"), Decimal("0.00"), Decimal("100.00"))
    assert result.provenance["gst_blank"] is True


@pytest.mark.parametrize("mode", ["ocr", "partial", "unset"])
def test_ch2_blank_gst_requires_native_evidence(monkeypatch, ocr_pdf, mode):
    line = "receipt of order..00 100.00"
    if mode == "ocr":
        result = _ch2_ocr(monkeypatch, ocr_pdf, _CH2_CELLS + line)
        assert result.fields["invoice_number"] is None  # Native cell rules must not run under OCR.
    else:
        vendor = next(p for p in load_packs() if p["id"] == "clifford-hallam")
        if mode == "unset":
            vendor.pop("blank_gst", None)
        else:
            vendor["fields"]["ex_gst"] = r"Partial: (\d+\.\d{2})"
            line += "\nPartial: 5.00"
        result = _ch2_native(monkeypatch, ocr_pdf, line, packs=[vendor])
    assert not result.accepted and result.exception.code == "validation_failed"
    assert _amounts(result) == (Decimal("5.00") if mode == "partial" else None, None, None)
    assert "gst_blank" not in result.provenance


@pytest.mark.parametrize("blank", [True, False], ids=["inferred", "printed"])
def test_zero_gst_ledgers_exact_cents(monkeypatch, ocr_pdf, tmp_path, blank):
    line = "receipt of order..00 100.00" if blank else "receipt of order. 100.00 0.00 100.00"
    result = _ch2_native(monkeypatch, ocr_pdf, line)
    assert result.accepted and all(v.ok for v in result.verdicts)
    assert _amounts(result) == (Decimal("100.00"), Decimal("0.00"), Decimal("100.00"))
    with closing(Ledger(":memory:", archive=tmp_path / "archive")) as ledger:
        assert ledger.process(result, ocr_pdf.read_bytes()).state == "ledgered"
        [row] = ledger.table_rows("Invoices")
        assert (row["subtotal_cents"], row["gst_cents"], row["total_cents"]) == (10000, 0, 10000)
        provenance = json.loads(row["provenance_json"])
        if blank:
            assert provenance["gst_blank"] is True
        else:
            assert "gst_blank" not in provenance


@pytest.mark.parametrize(("subtotal", "gst", "total", "failed"), [
    ("100.00", "5.00", "105.00", ["gst"]),
    ("100.00", None, "100.00", ["required:gst", "money"]),
    ("100.00", "0.00", "100.01", ["gst"]),
    ("0.10", "0.00", "0.11", ["gst"]),
    ("100.00", "10.04", "110.04", ["gst"]),
    ("100.00", "9.96", "109.96", ["gst"]),
], ids=["mixed", "missing", "zero-mismatch", "zero-within-both-tolerances", "above", "below"])
def test_gst_rail_rejections(monkeypatch, ocr_pdf, tmp_path, subtotal, gst, total, failed):
    text = invoice_text(total=total).replace("Ex GST: 100.00", f"Ex GST: {subtotal}")
    text = text.replace("\nGST: 10.00\n", f"\nGST: {gst}\n" if gst is not None else "\n")
    install_pdf(monkeypatch, text)
    result = process(ocr_pdf, packs=[pack()], entities=ENTITIES)
    assert not result.accepted and result.exception.code == "validation_failed"
    assert result.exception.evidence["codes"] == failed
    with closing(Ledger(":memory:", archive=tmp_path / "archive")) as ledger:
        assert ledger.process(result, ocr_pdf.read_bytes()).state == "exception"
        assert not ledger.table_rows("Invoices")


@pytest.mark.parametrize(("gst", "total"), [("10.03", "110.03"), ("9.97", "109.97")], ids=["upper", "lower"])
def test_gst_rail_inclusive_tolerance(monkeypatch, ocr_pdf, gst, total):
    result = _ch2_native(monkeypatch, ocr_pdf, f"receipt of order. 100.00 {gst} {total}")
    assert result.accepted and all(v.ok for v in result.verdicts)


def _unexpected_adapter(*args):
    pytest.fail("unexpected OCR adapter or fallback call")


@pytest.mark.parametrize("pdf_type", ["scanned", "image_based", "image-based", "image", "image-only", "image_only"])
def test_image_only_source_gate(monkeypatch, ocr_pdf, pdf_type):
    _inspect_pdf(monkeypatch, pdf_type, "native decoy")
    with pytest.raises(SourceError) as error:
        read_source(ocr_pdf)
    assert error.value.code == "image_only_pdf"

    backend, rendered = _fake_ocr([["Line one"]])
    source = read_source(ocr_pdf, ocr_backend=backend)
    assert source.text == "Line one"
    assert source.provenance["text_source"] == "ocr"
    assert rendered == [(ocr_pdf, 0)]


@pytest.mark.parametrize("pdf_type", ["text", "text_based", "mixed"])
@pytest.mark.parametrize("markdown", ["Native text", None])
def test_image_only_source_never_ocr_native(monkeypatch, ocr_pdf, pdf_type, markdown):
    _inspect_pdf(monkeypatch, pdf_type, markdown)
    backend = OCRBackend(_unexpected_adapter, _unexpected_adapter)
    if markdown is None:
        with pytest.raises(SourceError) as error:
            read_source(ocr_pdf, ocr_backend=backend)
        assert error.value.code == "source_unreadable"
    else:
        source = read_source(ocr_pdf, ocr_backend=backend)
        assert source.text == markdown
        assert source.provenance == {"source_type": "pdf", "pdf_type": pdf_type, "confidence": 0.98}
        assert source.scored_lines == ()


def test_image_only_source_real_inspector(ocr_pdf):
    with pytest.raises(SourceError) as error:
        read_source(ocr_pdf)
    assert error.value.code == "image_only_pdf"
    backend, rendered = _fake_ocr([[" Line one ", "Line two"]])
    source = read_source(ocr_pdf, ocr_backend=backend)
    assert source.provenance["pdf_type"] in {"scanned", "image_based"}
    assert source.text == "Line one\nLine two"
    assert [(line.start, line.end, line.score) for line in source.scored_lines] == [(0, 8, 0.80), (9, 17, 0.80)]
    assert rendered == [(ocr_pdf, 0)]


def test_image_only_strip_invoice(tmp_path):
    path = tmp_path / "strip.pdf"
    path.write_bytes(strip_invoice_pdf())
    inspected = pdf_inspector.process_pdf(str(path))
    assert inspected.pdf_type == "image_based"
    result = process(path, entities=ENTITIES, ocr_backend=OCRBackend(_unexpected_adapter, _unexpected_adapter))
    assert result.accepted and result.kind == "invoice"
    assert result.fields["pack_id"] == "clifford-hallam"
    assert result.fields["invoice_number"] == "812345RI"
    assert tuple(result.fields[key] for key in ("ex_gst", "gst", "inc_gst")) == (
        Decimal("100.00"), Decimal("10.00"), Decimal("110.00"),
    )
    assert result.provenance["pdf_type"] == "image_based" and result.provenance["pdf_type_overridden"] is True
    assert result.provenance["confidence"] == inspected.confidence
    assert not {"text_source", "ocr_engine", "ocr_engine_version"}.intersection(result.provenance)
    assert not {"confidence", "confidence_band", "confidence_reasons", "review_state"}.intersection(result.fields)


@pytest.mark.parametrize("invisible_text", [False, True], ids=["scan", "hidden"])
def test_image_only_scan(tmp_path, invisible_text):
    path = tmp_path / "scan.pdf"
    path.write_bytes(image_only_pdf(invisible_text=invisible_text))
    pages = pdf_inspector.process_pdf_with_ocr(str(path), mode="off", offline=True).pages
    assert len(pages) == 1
    has_words = re.search(r"\w", "\n".join(page.markdown for page in pages)) is not None
    assert not has_words
    result = process(path, entities=ENTITIES)
    assert not result.accepted and result.exception.code == "image_only_pdf"


def test_image_only_native_pages(monkeypatch, ocr_pdf):
    pages = [("native", "first"), ("native", ""), ("native", "last")]
    _inspect_pdf(monkeypatch, "scanned", "decoy", 3, pages=pages)
    source = read_source(ocr_pdf)
    assert source.text == "first\n\nlast"
    assert source.scored_lines == ()
    assert source.provenance == {
        "source_type": "pdf", "pdf_type": "scanned", "pdf_type_overridden": True, "confidence": 0.98,
    }


@pytest.mark.parametrize("pages", [
    [("native", "")],
    [("native", " |---| ... ")],
    [("native", "words"), ("fused", "more")],
    [("ocr", "words")],
], ids=["empty", "punctuation", "fused", "ocr"])
def test_image_only_unusable_probe(monkeypatch, ocr_pdf, pages):
    _inspect_pdf(monkeypatch, "image_based", "decoy", len(pages), pages=pages)
    with pytest.raises(SourceError) as error:
        read_source(ocr_pdf)
    assert error.value.code == "image_only_pdf"
    backend, rendered = _fake_ocr([["recognized"]] * len(pages))
    source = read_source(ocr_pdf, ocr_backend=backend)
    assert source.provenance["text_source"] == "ocr"
    assert len(rendered) == len(pages)


def test_image_only_failed_probe(monkeypatch, ocr_pdf, caplog, capsys):
    def fail(path, *, mode, offline):
        raise RuntimeError(f"probe-canary {path}")

    _inspect_pdf(monkeypatch, "scanned", None)
    monkeypatch.setattr(sys.modules["pdf_inspector"], "process_pdf_with_ocr", fail)
    result = process(ocr_pdf, entities=ENTITIES, ocr_backend=OCRBackend(_unexpected_adapter, _unexpected_adapter))
    assert not result.accepted and result.exception.code == result.exception.detail == "source_unreadable"
    out = capsys.readouterr()
    diagnostics = str(result.exceptions) + out.out + out.err + caplog.text
    assert "probe-canary" not in diagnostics and ocr_pdf.name not in diagnostics


@pytest.mark.parametrize(("weak_line", "low"), [
    ("ABN: 69 166 626 428", True),
    ("Invoice Number: INV-7", True),
    ("Invoice Date: 10/01/2026", True),
    ("Ex GST: 100.01", True),
    ("GST: 10.02", True),
    ("T0tal: 110.03", True),
    ("Reference copy: INV-7", False),
    ("Buyer ABN: 46 138 739 580", False),
    (None, False),
])
def test_scored_ocr_key_confidence(monkeypatch, ocr_pdf, weak_line, low):
    _inspect_pdf(monkeypatch, "scanned", None, page_count=2)
    text = invoice_text(total="110.03").replace("100.00", "100.01").replace("10.00", "10.02").replace("Total:", "T0tal:")
    lines = ["Reference copy: INV-7", *text.splitlines()]
    backend, rendered = _fake_ocr([lines[:7], lines[7:]], weak_line=weak_line)
    vendor = pack()
    vendor["fields"]["inc_gst"]["ocr_fallback"] = {"anchor": "Total:", "value_regex": r"[ \t]*([\d,.]+)"}

    result = process(ocr_pdf, packs=[vendor], entities=ENTITIES, ocr_backend=backend)
    assert result.accepted, result.exception
    assert rendered == [(ocr_pdf, 0), (ocr_pdf, 1)]
    assert tuple(result.fields[key] for key in ("ex_gst", "gst", "inc_gst")) == (
        Decimal("100.01"), Decimal("10.02"), Decimal("110.03"),
    )
    assert (result.fields["confidence"], result.fields["confidence_band"], result.fields["review_state"]) == (
        (59, "Low", "unconfirmed") if low else (79, "Medium", "unconfirmed")
    )
    assert result.fields["confidence_reasons"] == ("ocr; low_score_key_line" if low else "ocr")
    assert (result.provenance["text_source"], result.provenance["ocr_engine"], result.provenance["ocr_engine_version"],
            result.provenance["extraction_method"]) == ("ocr", "fake", "1.2", "pack")


def test_scored_ocr_credit_ledgers_exact_cents(monkeypatch, ocr_pdf, tmp_path):
    _inspect_pdf(monkeypatch, "scanned", None)
    text = invoice_text(total="-110.00").replace("Tax Invoice", "ADJUSTMENT NOTE")
    text = text.replace("Ex GST: 100.00", "Ex GST: -100.00").replace("GST: 10.00", "GST: -10.00")
    backend, _ = _fake_ocr([[*text.splitlines(), "Original Invoice: INV-6"]])
    vendor = pack()
    for name in ("ex_gst", "gst", "inc_gst"):
        vendor["fields"][name]["regex"] = vendor["fields"][name]["regex"].replace(r"([\d,.]+)", r"(-?[\d,.]+)")
    vendor["fields"]["ref_invoice"] = r"Original Invoice: ([A-Z0-9-]+)"
    result = process(ocr_pdf, packs=[vendor], entities=ENTITIES, ocr_backend=backend)
    assert result.accepted and result.kind == "credit_note"
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    assert ledger.process(result, ocr_pdf.read_bytes()).state == "ledgered"
    [row] = ledger.table_rows("Invoices")
    assert (row["total_cents"], row["confidence"], row["review_state"], row["text_source"]) == (
        -11000, 79, "unconfirmed", "ocr",
    )
    ledger.close()


@pytest.mark.parametrize(("stage", "category"), [
    ("renderer", "ocr_render_failed"),
    ("engine", "ocr_engine_failed"),
    ("metadata", "ocr_invalid_result"),
    ("score", "ocr_invalid_result"),
])
def test_scored_ocr_bad_adapter(monkeypatch, ocr_pdf, tmp_path, stage, category):
    _inspect_pdf(monkeypatch, "scanned", None)
    canary = "raw private OCR canary"

    def fail(*args):
        raise RuntimeError(canary)

    backend, _ = _fake_ocr([["Tax Invoice"]], weak_line="Tax Invoice", score=float("nan") if stage == "score" else 0.8,
                           engine=canary if stage == "metadata" else "fake")
    if stage == "renderer":
        backend = OCRBackend(fail, _unexpected_adapter)
    elif stage == "engine":
        backend = OCRBackend(backend.render_page, fail)
    result = process(ocr_pdf, packs=[pack()], entities=ENTITIES, ocr_backend=backend)
    assert not result.accepted and result.exception.code == category
    assert canary not in str(result.to_dict()) and ocr_pdf.name not in str(result.to_dict())
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    assert ledger.process(result, ocr_pdf.read_bytes()).state == "exception"
    assert not ledger.table_rows("Invoices")
    ledger.close()


@pytest.mark.parametrize("score", [False, -0.01, 1.01, float("inf"), "0.90"])
def test_scored_ocr_invalid_scores(monkeypatch, ocr_pdf, score):
    _inspect_pdf(monkeypatch, "scanned", None)
    backend, _ = _fake_ocr([["Tax Invoice"]], weak_line="Tax Invoice", score=score)
    with pytest.raises(SourceError) as error:
        read_source(ocr_pdf, ocr_backend=backend)
    assert error.value.code == "ocr_invalid_result"


@pytest.mark.parametrize(("old", "new", "category", "failed_check"), [
    ("Total: 110.00", "Total: 119.00", "validation_failed", "total"),
    ("ABN: 69 166 626 428\n", "", "validation_failed", "abn"),
    ("69 166 626 428", "69 166 626 42O", "validation_failed", "abn"),
    ("69 166 626 428", "69 166 626 429", "vendor_not_found", None),
])
def test_scored_ocr_rail_rejects(monkeypatch, ocr_pdf, tmp_path, old, new, category, failed_check):
    _inspect_pdf(monkeypatch, "scanned", None)
    backend, _ = _fake_ocr([invoice_text().replace(old, new).splitlines()])
    result = process(ocr_pdf, packs=[pack()], entities=ENTITIES, fallback=SimpleNamespace(extract=_unexpected_adapter),
                     ocr_backend=backend)
    assert not result.accepted and result.exception.code == category
    if failed_check is None:
        assert result.exception.detail == "abn_not_configured"
        assert not result.verdicts
    else:
        assert failed_check in {verdict.code for verdict in result.verdicts if not verdict.ok}
        assert all(not verdict.evidence for verdict in result.verdicts)
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    assert ledger.process(result, ocr_pdf.read_bytes()).state == "exception"
    assert not ledger.table_rows("Invoices")
    ledger.close()
