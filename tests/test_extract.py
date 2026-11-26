"""Synthetic contract tests; all source files are generated in pytest tmp_path."""

from datetime import date
from decimal import Decimal
import json
import sys
from types import SimpleNamespace
import zipfile

import pytest

from pipeline.classify import classify
from pipeline.entities import match_entity_evidence, valid_abn
from pipeline.extract import main, parse_fred, process, validate_fred
from pipeline.llm import Fallback
from pipeline.money import parse_money
from pipeline.sources import read_source
from pipeline.validation import business_key
from pipeline.vendors import load_packs, match_vendor_evidence, validate_pack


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
    return """Tax Invoice
Synthetic Office Supplies
ABN: 69 166 626 428
Buyer ABN: 46 138 739 580
Invoice Number: INV-7
Invoice Date: 10/01/2026
Due Date: {due}
Ex GST: 100.00
GST: 10.00
Total: {total}
""".format(total=total, due=due)


def install_pdf(monkeypatch, markdown, pdf_type="text"):
    monkeypatch.setitem(sys.modules, "pdf_inspector", SimpleNamespace(process_pdf=lambda _: SimpleNamespace(markdown=markdown, pdf_type=pdf_type, confidence=Decimal("0.98"))))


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
