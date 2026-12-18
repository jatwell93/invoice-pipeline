"""Synthetic XLSX view contracts for Step 2."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from pipeline.documents import ExtractionResult
from pipeline.ledger import Ledger
from pipeline.views import SHEETS, generate_views


def _invoice_result(**overrides):
    fields = {
        "entity": "Store A",
        "entity_id": "store-a",
        "supplier": "Acme Supplies",
        "supplier_id": "acme",
        "invoice_number": "INV-100",
        "invoice_date": date(2026, 1, 15),
        "due_date": date(2026, 2, 14),
        "ex_gst": Decimal("100.00"),
        "gst": Decimal("10.00"),
        "inc_gst": Decimal("110.00"),
        "currency": "AUD",
        "pack_id": "acme",
        "pack_version": 1,
        "confidence": 90,
        "confidence_band": "High",
        "confidence_reasons": "pack",
    }
    fields.update(overrides)
    return ExtractionResult(True, "invoice", fields, {"path": "inv.pdf"})


def test_xlsx_views_have_stable_columns_and_exact_values(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    ledger.process(_invoice_result(), b"pdf-bytes-1", source_identity="att-1", document_id="doc-1")
    path = generate_views(ledger, tmp_path / "out")
    workbook = load_workbook(path)
    assert set(workbook.sheetnames) == set(SHEETS)
    invoices = workbook["Invoices"]
    assert [cell.value for cell in invoices[1]] == list(SHEETS["Invoices"])
    headers = [cell.value for cell in invoices[1]]
    total_idx = headers.index("total_cents") + 1
    assert invoices.cell(2, total_idx).value == 11000
    assert invoices.cell(2, 1).value  # id present
    ledger.close()


def test_xlsx_regeneration_does_not_mutate_ledger(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    ledger.process(_invoice_result(), b"pdf-bytes-2", source_identity="att-2", document_id="doc-2")
    before = [dict(row) for row in ledger.table_rows("Invoices")]
    generate_views(ledger, tmp_path / "out", filename="one.xlsx")
    generate_views(ledger, tmp_path / "out", filename="two.xlsx")
    after = [dict(row) for row in ledger.table_rows("Invoices")]
    assert before == after
    ledger.close()


@pytest.mark.parametrize("engine,version", [("fake", "1.2"), ("=1+2", "=1+3")])
def test_xlsx_shows_ocr_provenance_beside_confidence(tmp_path: Path, engine: str, version: str) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    native = _invoice_result()
    ocr = _invoice_result(
        invoice_number="INV-200", confidence=79, confidence_band="Medium", review_state="unconfirmed",
    )
    ocr.provenance.update(text_source="ocr", ocr_engine=engine, ocr_engine_version=version)
    ledger.process(native, b"pdf-bytes-1", source_identity="att-1", document_id="doc-1")
    ledger.process(ocr, b"pdf-bytes-2", source_identity="att-2", document_id="doc-2")
    path = generate_views(ledger, tmp_path / "out")
    workbook = load_workbook(path)
    sheet = workbook["Invoices"]
    headers = [cell.value for cell in sheet[1]]
    rows = {
        row[headers.index("invoice_number")]: dict(zip(headers, row, strict=True))
        for row in sheet.iter_rows(min_row=2, values_only=True)
    }
    assert headers[headers.index("confidence_band") + 1:][:3] == [
        "text_source", "ocr_engine", "ocr_engine_version",
    ]
    native_row = rows["INV-100"]
    assert (
        native_row["text_source"], native_row["ocr_engine"], native_row["ocr_engine_version"],
    ) == ("native", None, None)
    ocr_row = rows["INV-200"]
    assert (
        ocr_row["text_source"], ocr_row["ocr_engine"], ocr_row["ocr_engine_version"],
        ocr_row["confidence_band"],
    ) == ("OCR", engine, version, "Medium")
    assert sheet.cell(3, headers.index("ocr_engine") + 1).data_type == "s"
    assert sheet.cell(3, headers.index("ocr_engine_version") + 1).data_type == "s"
    ledger.close()
