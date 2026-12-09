"""Adapter for the assumed NAB CSV layout pending NU-16.

The assumed export is UTF-8 with an optional BOM, comma delimiters and
Date, Amount, Reference and Type headers. Date is the DD/MM/YYYY posted
date. Amount is signed AUD with up to two decimal places and outgoing
payments are negative. Type marks a transfer, direct debit, statement
total or reversal. The caller supplies the account separately.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import datetime

_COLUMNS = ("Date", "Amount", "Reference", "Type")
_DATE = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{4}")
_DATE_FORMAT = "%d/%m/%Y"
_AMOUNT = re.compile(r"([+-]?)([0-9]+)(?:\.([0-9]{1,2}))?")
_MAX_CENTS = 2**63 - 1
_MODES = {
    "transfer": "transfer",
    "direct debit": "direct_debit",
    "statement total": "statement_total",
    "reversal": "reversal",
}


@dataclass(frozen=True)
class BankRow:
    posted_date: str
    signed_cents: int
    reference: str
    mode: str


def _signed_cents(amount: str) -> int | None:
    match = _AMOUNT.fullmatch(amount)
    if match is None:
        return None
    sign, dollars, fraction = match.groups()
    dollars = dollars.lstrip("0")
    if len(dollars) > 17:
        return None
    cents = 100 * int(dollars or "0") + int((fraction or "").ljust(2, "0"))
    if cents > _MAX_CENTS:
        return None
    return -cents if sign == "-" else cents


def _parse_row(row: list[str], indexes: tuple[int, ...], width: int) -> BankRow | str:
    if len(row) != width or any("\x00" in value for value in row):
        return "bank_invalid_row"
    posted, amount, reference, transaction_type = (row[index] for index in indexes)
    if _DATE.fullmatch(posted) is None:
        return "bank_invalid_date"
    try:
        posted_date = datetime.strptime(posted, _DATE_FORMAT).date().isoformat()
    except ValueError:
        return "bank_invalid_date"
    signed_cents = _signed_cents(amount)
    if signed_cents is None:
        return "bank_invalid_amount"
    mode = _MODES.get(" ".join(transaction_type.casefold().split()), "unknown")
    return BankRow(posted_date, signed_cents, reference, mode)


def parse_csv(data: bytes) -> list[BankRow | str]:
    """Parse logical records in order, with a safe reason for each invalid row.

    An unreadable file raises ValueError with a safe category. Validate the
    whole file before returning so callers can reject it before ledger writes.
    """
    try:
        reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if any(header.count(column) != 1 for column in _COLUMNS):
            raise ValueError("bank_invalid_header")
        indexes = tuple(header.index(column) for column in _COLUMNS)
        return [_parse_row(row, indexes, len(header)) for row in reader]
    except (UnicodeDecodeError, csv.Error):
        raise ValueError("bank_invalid_csv") from None
