"""Protected owner worksheet. Money is always integer cents, including static totals."""

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time
from itertools import groupby
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Protection
from openpyxl.utils import get_column_letter

NORMAL = "Normal"
CHECK = "Check first"
AWAITING = "Paid, awaiting bank"
INFO = "Statement info"
HEADINGS = (
    "Section",
    "Reference",
    "Invoice date",
    "Due date",
    "Currency",
    "All unpaid (cents)",
    "Last month's unpaid (cents)",
    "Recommended payment (cents)",
    "Statement flags",
    "Confidence",
    "Band",
    "Why",
    "Y/N",
    "Notes",
    "Line ID",
)
COLORS = {"Low": "FFC7CE", "Medium": "FFEB9C"}


@dataclass(frozen=True)
class Line:
    supplier_id: str
    supplier: str
    kind: str
    reference: str | None
    invoice_id: str | None = None
    reconciliation_id: str | None = None
    invoice_date: str | None = None
    due: str | None = None
    currency: str | None = None
    balance: int | None = None
    prior: int | None = None
    recommended: int | None = None
    flags: str | None = None
    score: int | None = None
    band: str | None = None
    why: str | None = None

    @property
    def line_id(self):
        return (
            "invoice:" + self.invoice_id
            if self.invoice_id
            else f"flag:{self.reconciliation_id}"
        )


def _weakness(line):
    return (
        ("Low", "Medium", "High").index(line.band),
        line.score if line.score is not None else -1,
    )


def _layout(run, lines) -> Iterator[tuple]:
    """Both writer and validator derive the entire layout from frozen lines."""
    yield ("Pay-run ID", run["id"], "Entity", run["entity_id"], "As of", run["as_of"])
    yield HEADINGS
    totals = defaultdict(int)
    for supplier, group in groupby(lines, key=lambda line: line.supplier_id):
        items = list(group)
        weakest = min(
            (x for x in items if x.kind in (NORMAL, CHECK)), key=_weakness, default=None
        )
        yield (
            "Supplier",
            items[0].supplier,
            supplier or None,
            None,
            None,
            None,
            None,
            None,
            None,
            weakest.score if weakest else None,
            weakest.band if weakest else None,
            weakest.why if weakest else None,
        )
        for x in items:
            yield (
                x.kind,
                x.reference,
                x.invoice_date,
                x.due,
                x.currency,
                x.balance,
                x.prior,
                x.recommended,
                x.flags,
                x.score,
                x.band,
                x.why,
                None,
                None,
                x.line_id,
            )
            if x.kind in (NORMAL, CHECK):
                totals[x.kind, x.currency] += x.balance
    for kind in (NORMAL, CHECK):
        for currency in sorted(c for k, c in totals if k == kind):
            amount = totals[kind, currency]
            yield (
                kind + " subtotal",
                None,
                None,
                None,
                currency,
                amount,
                None,
                amount if kind == NORMAL else None,
            )


def write(path, run, lines, decisions):
    book = Workbook()
    sheet = book["Sheet"]
    sheet.title = "Pay-run"
    sheet.freeze_panes = "C3"
    for col, width in enumerate(
        (24, 40, 16, 16, 14, 22, 30, 34, 48, 15, 14, 52, 10, 40, 48), 1
    ):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for index, values in enumerate(_layout(run, lines), 1):
        editable = values[0] in (NORMAL, CHECK)
        row = list(values)
        if editable:
            row[12:14] = decisions.get(row[14], (None, None))
        color = COLORS.get(row[10]) if len(row) > 10 else None
        for col, value in enumerate(row, 1):
            cell = sheet.cell(index, col, value)
            if isinstance(value, str):
                if cell.value != value:
                    raise ValueError("Text exceeds Excel cell limit")
                cell.data_type = "s"
            if col in (13, 14):
                cell.number_format = "@"
                if editable:
                    cell.protection = Protection(locked=False)
            if color:
                cell.fill = PatternFill("solid", fgColor=color)
            if index <= 2 or len(row) < len(HEADINGS):
                cell.font = Font(bold=True)
    sheet.protection.sheet = True
    book.save(path)


def _note(cell):
    value = cell.value
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).upper()
    fmt = cell.number_format.lower()
    if isinstance(value, (int, float)):
        if re.fullmatch(r"0+", fmt):
            return f"{value:0{len(fmt)}.0f}"
        if re.fullmatch(r"(#,##)?0(\.0+)?%?", fmt):
            places = len(fmt.rstrip("%").partition(".")[2])
            grouping = "," if "," in fmt else ""
            suffix = "%" if fmt.endswith("%") else "f"
            return format(value, f"{grouping}.{places}{suffix}")
    if isinstance(value, datetime) and fmt in (
        "dd/mm/yyyy",
        "mm/dd/yyyy",
        "dd-mm-yyyy",
    ):
        return value.strftime(
            fmt.replace("dd", "%d").replace("mm", "%m").replace("yyyy", "%Y")
        )
    if isinstance(value, datetime) and value.time() == time():
        return value.date().isoformat()
    return str(value)


def read(path: Path):
    try:
        book = load_workbook(path, data_only=False)
        if book.sheetnames != ["Pay-run"]:
            raise ValueError("Invalid sheet")
        return book["Pay-run"]
    except Exception as exc:
        raise ValueError("Missing or unreadable pay-run workbook") from exc


def edits(sheet, run, lines):
    if not sheet.protection.sheet:
        raise ValueError("Unprotected pay-run")
    expected = list(_layout(run, lines))
    if (sheet.max_row, sheet.max_column) != (
        len(expected),
        len(HEADINGS),
    ) or sheet.merged_cells.ranges:
        raise ValueError("Changed pay-run layout")
    result = []
    for cells, values in zip(sheet.rows, expected, strict=True):
        editable = values[0] in (NORMAL, CHECK)
        for col, cell in enumerate(cells):
            if cell.data_type in ("f", "e"):
                raise ValueError("Formula or error in pay-run")
            if editable and col in (12, 13):
                continue
            if not cell.protection.locked:
                raise ValueError("Unlocked generated cell")
            original = values[col] if col < len(values) else None
            if type(cell.value) is not type(original) or cell.value != original:
                raise ValueError(f"Changed generated cell {cell.coordinate}")
        if editable:
            choice = cells[12].value
            if isinstance(choice, str):
                choice = choice.strip().upper() or None
            if choice not in (None, "Y", "N"):
                raise ValueError("Expected blank, Y or N")
            result.append((choice, _note(cells[13]), run["id"], values[14]))
    return result
