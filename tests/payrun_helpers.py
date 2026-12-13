"""Synthetic ledger seeding and workbook reading shared by the pay-run tests."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from openpyxl import load_workbook

from pipeline.documents import ExtractionResult
from pipeline.payrun import generate_payrun

FEB = date(2027, 2, 1)
MAR = date(2027, 3, 1)
PACKS = [{"id": "beta", "payment_terms": "net14"}, {"id": "delta", "payment_terms": "net30"}, {"id": "acme"}]
HEADINGS = [
    "Invoice", "Invoice date", "Due date", "Printed due", "All unpaid", "Last month's unpaid",
    "Recommended", "Confidence", "Why", "Statement", "Y/N", "Last answer", "Notes",
]
BLOCKS = {"TO PAY": "to_pay", "CHECK FIRST": "check_first", "PAID, AWAITING BANK": "awaiting_bank"}


def add_invoice(ledger, number, cents, invoiced, *, supplier="acme", entity="store-a", band="High", score=90, **changes):
    total = Decimal(cents).scaleb(-2)
    kind = changes.pop("kind", "invoice")
    fields = {
        "entity": "Store A" if entity == "store-a" else entity, "entity_id": entity,
        "supplier": supplier.title(), "supplier_id": supplier, "invoice_number": number,
        "invoice_date": invoiced, "ex_gst": total, "gst": Decimal(0), "inc_gst": total,
        "confidence": score, "confidence_band": band, **changes,
    }
    source = f"{entity}/{supplier}/{number}"
    result = ledger.process(ExtractionResult(True, kind, fields, {}), source.encode())
    assert result.state == "ledgered", result
    return ledger.connection.execute(
        "SELECT id FROM Invoices WHERE document_id = ?", (result.document_id,)
    ).fetchone()["id"]


def add_payment(ledger, invoice_id, cents, state):
    payment_id = ledger.create_payment(
        payment_identity=f"{invoice_id}/{state}/{cents}", amount_cents=cents, payment_state=state,
    )
    ledger.allocate_payment(payment_id, invoice_id, amount_cents=cents)


def add_statement(ledger, lines, *, supplier="acme", start=date(2027, 1, 1), end=date(2027, 1, 31), dated=None):
    """``lines`` holds (reference, cents, role) tuples."""
    fields = {
        "entity_id": "store-a", "supplier_id": supplier, "period_start": start, "period_end": end,
        "statement_date": dated,
        "lines": [{"reference": ref, "amount_cents": cents, "role": role} for ref, cents, role in lines],
    }
    result = ledger.process(
        ExtractionResult(True, "statement", fields, {}), f"statement {supplier} {start} {dated} {lines}".encode(),
    )
    assert result.state == "non_ledger", result


def run(ledger, folder, *, run_date=FEB, **changes):
    return generate_payrun(ledger, changes.pop("entity", "store-a"), folder, run_date=run_date, packs=PACKS, **changes)


def heading_row(sheet):
    return next(row for row in range(1, 20) if sheet.cell(row, 1).value == "Invoice")


def read_sheet(path):
    """Read a workbook the way its reader sees it: header, supplier rows and lines."""
    book = load_workbook(path)
    sheet = book["Pay run"]
    heading = heading_row(sheet)
    info = {}
    for row in range(1, heading):
        for column in range(1, 13, 2):
            if sheet.cell(row, column).value:
                info[sheet.cell(row, column).value] = sheet.cell(row, column + 1).value
    lines, suppliers, block = {}, {}, None
    for number in range(heading + 1, sheet.max_row + 1):
        cells = [sheet.cell(number, column) for column in range(1, 15)]
        values = dict(zip(HEADINGS, (cell.value for cell in cells), strict=False))
        entry = SimpleNamespace(row=number, block=block, cells=cells, id=cells[13].value, values=values)
        if cells[0].value in BLOCKS:
            block = BLOCKS[cells[0].value]
        elif entry.id:
            lines[cells[0].value] = entry
        elif cells[0].value:
            suppliers[block, cells[0].value] = entry
    headings = [sheet.cell(heading, column).value for column in range(1, 14)]
    return SimpleNamespace(book=book, sheet=sheet, info=info, lines=lines, suppliers=suppliers, headings=headings)


def edit(source, target, answers=None, *, notes=None, finished=None):
    """Save a copy of a workbook with the owner's typing in it."""
    view = read_sheet(source)
    for column, typed in (("Y/N", answers), ("Notes", notes)):
        for number, value in (typed or {}).items():
            view.lines[number].cells[HEADINGS.index(column)].value = value
    if finished is not None:
        view.sheet["F2"] = finished
    view.book.save(target)
    return target
