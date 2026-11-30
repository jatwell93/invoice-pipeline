"""Synthetic XLSX view contracts for Step 2."""

from datetime import date
from decimal import Decimal
from pathlib import Path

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
