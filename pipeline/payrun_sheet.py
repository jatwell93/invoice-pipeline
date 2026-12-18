"""The pay-run workbook: one sheet for the owner and one hidden identity sheet."""

from __future__ import annotations

import io
import re
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.cell import Cell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from .payrun_lines import PayRunLine
from .payrun_rules import (
    AWAITING_BANK,
    BANDS,
    CHECK_FIRST,
    NOT_DUE,
    RECOMMENDED,
    is_aud,
)

SHEET = "Pay run"
IDENTITY_SHEET = "_payrun"
LAYOUT_VERSION = 1
FINISHED_LABEL = "Run finished? (Y)"
# Heading and column width. The last column is hidden and holds the invoice ID.
COLUMNS = {
    "Invoice": 24, "Invoice date": 14, "Due date": 21, "Printed due": 14, "All unpaid": 18,
    "Last month's unpaid": 20, "Recommended": 14, "Confidence": 16, "Why": 44, "Statement": 28,
    "Y/N": 7, "Last answer": 14, "Notes": 36, "Line ID": 38,
}
COLUMN = {name: number for number, name in enumerate(COLUMNS, start=1)}
BLOCKS = (
    ("TO PAY", (RECOMMENDED, NOT_DUE)),
    ("CHECK FIRST", (CHECK_FIRST,)),
    ("PAID, AWAITING BANK", (AWAITING_BANK,)),
)
TERMS_LABEL = {"eom30": "EOM+30", "net30": "net30", "net14": "net14"}
# A returned workbook is a file from outside: bound it before parsing it.
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
MAX_ROWS = 1_048_576

_ANSWERS = {"": None, "Y": "Y", "YES": "Y", "N": "N", "NO": "N"}

_BOLD = Font(bold=True)
_GREY = PatternFill("solid", fgColor="D9D9D9")
_BAND_FILL = {
    "Low": PatternFill("solid", fgColor="FFC7CE"),
    "Medium": PatternFill("solid", fgColor="FFEB9C"),
}
_UNPRINTABLE = re.compile(f"{ILLEGAL_CHARACTERS_RE.pattern}|[￾￿]")


@dataclass(frozen=True)
class PayRunSheet:
    run_id: str
    revision: int
    store: str
    run_date: date
    window_end: date
    lines: list[PayRunLine]
    terms: Mapping[str, str]
    statement_notes: Mapping[str, str]


def printable(value: Any) -> str:
    return _UNPRINTABLE.sub("", str(value))


def _text(cell: Cell, value: Any) -> None:
    if value in (None, ""):
        return
    cell.value = printable(value)
    # openpyxl would turn a leading "=" into a live formula.
    cell.data_type = "s"


def _number(cell: Cell, value: int) -> None:
    cell.value = value


def _dollars(cell: Cell, cents: int) -> None:
    cell.value = Decimal(cents).scaleb(-2)
    cell.number_format = "#,##0.00"


def _date(cell: Cell, value: date | str | None) -> None:
    if isinstance(value, date):
        cell.value = value
        cell.number_format = "d mmm yyyy"
    else:
        _text(cell, value)


def _total(lines: Iterable[PayRunLine]) -> int:
    return sum(line.outstanding_cents for line in lines if is_aud(line.currency))


def _confidence(line: PayRunLine) -> str:
    band = line.placement.band
    confidence = band if line.score is None else f"{line.score} {band}"
    return f"{confidence} (OCR)" if line.text_source == "ocr" else confidence


def _weakest(lines: Iterable[PayRunLine]) -> PayRunLine:
    return min(lines, key=lambda line: (
        BANDS.index(line.placement.band), -1 if line.score is None else line.score,
    ))


class _Writer:
    def __init__(self, sheet: Worksheet, content: PayRunSheet):
        self.sheet = sheet
        self.content = content
        self.row = 1
        self.yes_no = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
        sheet.add_data_validation(self.yes_no)
        first = content.run_date.replace(day=1)
        self.last_month = (first.year, first.month - 1) if first.month > 1 else (first.year - 1, 12)

    def cell(self, column: str) -> Cell:
        return self.sheet.cell(self.row, COLUMN[column])

    def _shade(self, fill: PatternFill | None, *, bold: bool = False) -> None:
        for number in range(1, len(COLUMNS)):
            cell = self.sheet.cell(self.row, number)
            if fill:
                cell.fill = fill
            if bold:
                cell.font = _BOLD

    def _from_last_month(self, lines: Iterable[PayRunLine]) -> list[PayRunLine]:
        return [
            line for line in lines
            if line.invoice_date and (line.invoice_date.year, line.invoice_date.month) == self.last_month
        ]

    def _block(self, *names: str) -> list[PayRunLine]:
        return [line for line in self.content.lines if line.placement.block in names]

    def header(self) -> None:
        content = self.content
        rows = (
            (("Store", _text, content.store), ("Month", _text, f"{content.run_date:%B %Y}"),
             ("Pay-run ID", _text, content.run_id)),
            (("Pays invoices due up to", _date, content.window_end), ("Revision", _number, content.revision),
             (FINISHED_LABEL, _text, None)),
            (("Recommended total", _dollars, _total(self._block(RECOMMENDED))),
             ("Check first subtotal", _dollars, _total(self._block(CHECK_FIRST)))),
        )
        for row in rows:
            for position, (label, write, value) in enumerate(row):
                cell = self.sheet.cell(self.row, position * 2 + 1, label)
                cell.font = _BOLD
                answer = self.sheet.cell(self.row, position * 2 + 2)
                write(answer, value)
                if label == FINISHED_LABEL:
                    self.yes_no.add(answer)
            self.row += 1
        self.row += 1
        for name in COLUMNS:
            self.cell(name).value = name
        self._shade(_GREY, bold=True)
        self.row += 1
        self.sheet.freeze_panes = self.sheet.cell(self.row, 2)

    def block(self, title: str, names: tuple[str, ...]) -> None:
        self.cell("Invoice").value = title
        self._shade(_GREY, bold=True)
        self.row += 1
        suppliers: dict[str, list[PayRunLine]] = {}
        for line in self._block(*names):
            suppliers.setdefault(line.supplier_id, []).append(line)
        for _, lines in sorted(suppliers.items(), key=lambda item: (item[1][0].supplier_name.casefold(), item[0])):
            self.supplier(lines, counted=AWAITING_BANK not in names)
            for line in lines:
                self.line(line)

    def supplier(self, lines: list[PayRunLine], *, counted: bool) -> None:
        supplier_id = lines[0].supplier_id
        terms = TERMS_LABEL[self.content.terms.get(supplier_id, "eom30")]
        _text(self.cell("Invoice"), f"{lines[0].supplier_name} ({terms})")
        if counted:
            amounts = {
                "All unpaid": lines,
                "Last month's unpaid": self._from_last_month(lines),
                "Recommended": [line for line in lines if line.placement.block == RECOMMENDED],
            }
            for column, members in amounts.items():
                if cents := _total(members):
                    _dollars(self.cell(column), cents)
        # The warning covers the supplier's whole sheet, not only this block.
        weakest = _weakest(line for line in self.content.lines if line.supplier_id == supplier_id)
        _text(self.cell("Confidence"), f"lowest: {_confidence(weakest)}")
        _text(self.cell("Statement"), self.content.statement_notes.get(supplier_id))
        self._shade(None, bold=True)
        if fill := _BAND_FILL.get(weakest.placement.band):
            self.cell("Confidence").fill = fill
        self.row += 1

    def _amount(self, column: str, line: PayRunLine) -> None:
        if is_aud(line.currency):
            _dollars(self.cell(column), line.outstanding_cents)
        else:
            # As text, so no sum of the dollar column can include it.
            amount = Decimal(line.outstanding_cents).scaleb(-2)
            _text(self.cell(column), f"{line.currency} {amount:,.2f}")

    def line(self, line: PayRunLine) -> None:
        _text(self.cell("Invoice"), line.invoice_number)
        _date(self.cell("Invoice date"), line.invoice_date)
        _date(self.cell("Due date"), line.due)
        _date(self.cell("Printed due"), line.printed_due)
        self._amount("All unpaid", line)
        if self._from_last_month([line]):
            self._amount("Last month's unpaid", line)
        if line.placement.block == RECOMMENDED:
            self._amount("Recommended", line)
        _text(self.cell("Confidence"), _confidence(line))
        _text(self.cell("Why"), line.why)
        _text(self.cell("Statement"), line.statement_flag)
        _text(self.cell("Y/N"), line.answer)
        _text(self.cell("Last answer"), line.last_answer)
        _text(self.cell("Notes"), line.notes)
        _text(self.cell("Line ID"), line.invoice_id)
        self._shade(_BAND_FILL.get(line.placement.band))
        for column in ("Why", "Notes"):
            self.cell(column).alignment = Alignment(wrap_text=True, vertical="top")
        self.yes_no.add(self.cell("Y/N"))
        self.row += 1


def render(content: PayRunSheet) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET
    writer = _Writer(sheet, content)
    writer.header()
    for title, names in BLOCKS:
        writer.block(title, names)
    for number, width in enumerate(COLUMNS.values(), start=1):
        sheet.column_dimensions[sheet.cell(1, number).column_letter].width = width
    sheet.column_dimensions[sheet.cell(1, COLUMN["Line ID"]).column_letter].hidden = True

    identity = book.create_sheet(IDENTITY_SHEET)
    identity.sheet_state = "veryHidden"
    for row in (("run_id", content.run_id), ("revision", content.revision), ("layout", LAYOUT_VERSION)):
        identity.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


class Unreadable(ValueError):
    """The file is not a pay-run workbook this version can read."""


class InvalidAnswer(ValueError):
    """A Y/N, note or "Run finished?" cell holds something else."""


@dataclass(frozen=True)
class ReturnedRow:
    """One row below the headings, exactly as the owner left it."""

    number: int
    line_id: str
    invoice_number: str
    answer: Any
    notes: Any


@dataclass(frozen=True)
class ReturnedSheet:
    finished: Any
    finished_row: int
    rows: list[ReturnedRow]


def open_workbook(data: bytes) -> Workbook:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            unpacked = sum(item.file_size for item in archive.infolist())
        if len(data) > MAX_FILE_BYTES or unpacked > MAX_UNPACKED_BYTES:
            raise Unreadable
        return load_workbook(io.BytesIO(data), read_only=True)
    except Exception as exc:
        # Whatever a damaged file breaks in the parser, the answer is the same.
        raise Unreadable from exc


def read_identity(book: Workbook) -> tuple[Any, Any, Any]:
    """Return the hidden run ID, revision and layout, or None for each."""
    if IDENTITY_SHEET not in book.sheetnames:
        return None, None, None
    try:
        sheet = book[IDENTITY_SHEET]
        sheet.reset_dimensions()
        found = dict(sheet.iter_rows(max_row=3, max_col=2, values_only=True))
    except Exception as exc:
        raise Unreadable from exc
    return found.get("run_id"), found.get("revision"), found.get("layout")


def read_answers(book: Workbook, layout: Any) -> ReturnedSheet:
    if layout != LAYOUT_VERSION or SHEET not in book.sheetnames:
        raise Unreadable
    try:
        sheet = book[SHEET]
        # The file's own size claim could hide rows from the reader.
        sheet.reset_dimensions()
        return _read_rows(sheet.iter_rows(max_col=len(COLUMNS), values_only=True))
    except Exception as exc:
        raise Unreadable from exc


def _read_rows(source: Iterable[tuple[Any, ...]]) -> ReturnedSheet:
    finished: tuple[Any, int] | None = None
    headings_seen = False
    rows = []
    for number, cells in enumerate(source, start=1):
        if number > MAX_ROWS:
            raise Unreadable
        if headings_seen:
            if any(value is not None for value in cells):
                rows.append(ReturnedRow(
                    number=number,
                    line_id=str(cells[COLUMN["Line ID"] - 1] or "").strip(),
                    invoice_number=str(cells[COLUMN["Invoice"] - 1] or ""),
                    answer=cells[COLUMN["Y/N"] - 1],
                    notes=cells[COLUMN["Notes"] - 1],
                ))
        elif cells == tuple(COLUMNS):
            headings_seen = True
        elif FINISHED_LABEL in cells[:-1]:
            finished = cells[cells.index(FINISHED_LABEL) + 1], number
    if not headings_seen or finished is None:
        raise Unreadable
    return ReturnedSheet(*finished, rows)


def parse_answer(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        answer = value.strip().upper()
        if answer in _ANSWERS:
            return _ANSWERS[answer]
    raise InvalidAnswer


def parse_notes(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime) and value.time() == time.min:
        value = value.date()
    if not isinstance(value, (str, int, float, date, time, timedelta)):
        raise InvalidAnswer
    text = printable(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.strip() or None
