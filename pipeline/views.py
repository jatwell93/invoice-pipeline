"""Generated XLSX views of the SQLite ledger.

The workbook is disposable output.  Every value is selected from SQLite, and
money columns retain the persisted integer-cent representation rather than
introducing a floating-point dollar calculation.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font


SHEETS: dict[str, tuple[str, ...]] = {
    "Invoices": (
        "id", "document_id", "entity_id", "entity_name", "supplier_id", "supplier_name",
        "normalized_invoice_number", "business_key", "invoice_number", "document_type",
        "invoice_date", "due_date", "subtotal_cents", "gst_cents", "total_cents", "currency",
        "source_identity", "content_hash", "archive_reference", "extraction_method", "pack_id",
        "pack_version", "confidence", "confidence_band", "confidence_reasons", "review_state",
        "processing_state", "created_at", "updated_at",
    ),
    "Statements": (
        "id", "document_id", "entity_id", "entity_name", "supplier_id", "supplier_name",
        "statement_number", "statement_date", "period_start", "period_end", "opening_balance_cents",
        "closing_balance_cents", "source_identity", "content_hash", "archive_reference", "processing_state",
        "created_at", "updated_at",
    ),
    "StatementLines": (
        "id", "statement_id", "line_order", "line_date", "reference", "description", "amount_cents",
        "source_amount_cents", "created_at",
    ),
    "Payments": (
        "id", "payment_identity", "amount_cents", "payment_date", "reference", "source_identity",
        "content_hash", "archive_reference", "payment_state", "created_at", "updated_at",
    ),
    "PaymentAllocations": ("id", "payment_id", "invoice_id", "amount_cents", "created_at"),
    "Exceptions": (
        "id", "document_id", "source_identity", "content_hash", "archive_reference", "category",
        "detail", "state", "retryable", "attempts", "created_at", "updated_at", "resolved_at",
    ),
}


def _connection(source: Any) -> sqlite3.Connection:
    if isinstance(source, sqlite3.Connection):
        return source
    connection = getattr(source, "connection", None)
    if isinstance(connection, sqlite3.Connection):
        return connection
    raise TypeError("source must be a Ledger or sqlite3.Connection")


def generate_views(source: Any, output_dir: str | Path, *, filename: str = "ledger_views.xlsx") -> Path:
    connection = _connection(source)
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / filename
    workbook = Workbook()
    workbook.remove(workbook.active)
    for sheet_name, columns in SHEETS.items():
        sheet = workbook.create_sheet(sheet_name)
        sheet.append(list(columns))
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        select_sql = {
            "Invoices": "SELECT id, document_id, entity_id, entity_name, supplier_id, supplier_name, normalized_invoice_number, business_key, invoice_number, document_type, invoice_date, due_date, subtotal_cents, gst_cents, total_cents, currency, source_identity, content_hash, archive_reference, extraction_method, pack_id, pack_version, confidence, confidence_band, confidence_reasons, review_state, processing_state, created_at, updated_at FROM Invoices ORDER BY rowid",
            "Statements": "SELECT id, document_id, entity_id, entity_name, supplier_id, supplier_name, statement_number, statement_date, period_start, period_end, opening_balance_cents, closing_balance_cents, source_identity, content_hash, archive_reference, processing_state, created_at, updated_at FROM Statements ORDER BY rowid",
            "StatementLines": "SELECT id, statement_id, line_order, line_date, reference, description, amount_cents, source_amount_cents, created_at FROM StatementLines ORDER BY rowid",
            "Payments": "SELECT id, payment_identity, amount_cents, payment_date, reference, source_identity, content_hash, archive_reference, payment_state, created_at, updated_at FROM Payments ORDER BY rowid",
            "PaymentAllocations": "SELECT id, payment_id, invoice_id, amount_cents, created_at FROM PaymentAllocations ORDER BY rowid",
            "Exceptions": "SELECT id, document_id, source_identity, content_hash, archive_reference, category, detail, state, retryable, attempts, created_at, updated_at, resolved_at FROM Exceptions ORDER BY rowid",
        }[sheet_name]
        rows = connection.execute(select_sql).fetchall()
        for row in rows:
            # sqlite3.Row supports name lookup; tuples do not need any
            # conversion.  Integer cents are written directly as integers.
            sheet.append([row[column] for column in columns])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
    workbook.save(path)
    return path


generate_xlsx = generate_views
write_workbook = generate_views
