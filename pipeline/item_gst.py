"""Prove native CH2 invoice totals from charged items without exporting line details."""

import re
from decimal import Decimal

from .money import CENT

_PRICE = r"(?:\d{1,3}(?:,\d{3})+|\d*)\.\d{4}(?!\d)"
_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d*)\.\d{2}(?![\w%])(?!\.(?!\d{2}(?!\d)))"
_GAP = r"(?:[ |]+|(?=\.\d{2}(?!\d)))"  # The reader can join amounts: 8.00.80.
_MARKER = re.compile(r"(?<![\w.,])(\d{1,3})\.000[ |]+\d{4,8}(?!\w)")
_ROW = re.compile(
    r"(?<![^\s|])(\d+)[ |]+"
    rf"({_PRICE})[ |]+({_AMOUNT})((?:{_GAP}{_AMOUNT})*)"
)
_UNSUPPLIED = re.compile(rf"(?<!\w)[BC][ |]+\d+[ |]+{_PRICE}")
_LOOSE = re.compile(rf"(?<![\w.,]){_AMOUNT}(?:{_GAP}{_AMOUNT})*")
# Detect leftovers even when punctuation prevents parsing them as a valid item amount.
_CENTS = re.compile(r"\.\d{2}(?![\w%])")
_ADJUSTMENT = re.compile(r"\b(?:freight|discount)\b", re.IGNORECASE)
_RECEIPT = re.compile(
    rf"\.[ \t|]*(?:0?\.00[ \t|]+)?({_AMOUNT})(?:[ \t|]+|(?=\.))"
    rf"({_AMOUNT})[ \t|]+({_AMOUNT})(?=[\s|*]|$)"
)
_REPEAT = re.compile(
    rf"\s*\|\d+ Days of receipt of order\.\|[^\d|]*\|({_AMOUNT})[ ]+({_AMOUNT})\|\s*",
    re.IGNORECASE,
)


def _money(value: str) -> Decimal:
    # Unit prices need all four places until multiplied by quantity.
    return Decimal(value.replace(",", ""))


def _item_tax(ex: Decimal, tail: list[Decimal]) -> Decimal | None:
    if len(tail) == 1:
        tail = [Decimal(0), *tail]
    if len(tail) != 2 or tail[0] + ex != tail[1]:
        return None
    return tail[0] if tail[0] == 0 or abs(tail[0] - ex / 10) <= CENT else None


def check_items(text: str, ex_gst: Decimal, gst: Decimal, inc_gst: Decimal) -> tuple[str, int]:
    """Return a reason and count; only 'ok' proves all three totals exactly."""
    parts = re.split(r"\breceipt of order\b", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        return "no_totals_line", 0
    body, receipt = parts
    if _MARKER.search(receipt):
        return "items_after_totals", 0
    # The pack can skip a malformed first receipt and capture a later one.
    lines = receipt.splitlines()
    totals = _RECEIPT.match(lines[0]) if lines else None
    if (
        not totals or _ADJUSTMENT.search(lines[0]) or _CENTS.search(lines[0], totals.end())
        or tuple(map(_money, totals.groups())) != (ex_gst, gst, inc_gst)
    ):
        return "unexplained_amount", 0
    for line in lines[1:]:
        if _CENTS.search(line):
            repeat = _REPEAT.fullmatch(line)
            if not repeat or (_money(repeat[1]), _money(repeat[2])) != (gst, inc_gst):
                return "unexplained_amount", 0

    markers = list(_MARKER.finditer(body))
    count = len(markers)
    if not markers or len({int(m[1]) for m in markers}) != count:
        return "line_numbers", count
    if _CENTS.search(body[:markers[0].start()]):
        return "unexplained_amount", count

    # A missing tail may be read above its price, but never belongs to another line number.
    ex_sum = tax_sum = Decimal(0)
    charged = 0
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < count else len(body)
        item = body[marker.start():end]
        if _ADJUSTMENT.search(item):
            return "unexplained_amount", count
        rows = list(_ROW.finditer(item))
        unsupplied = _UNSUPPLIED.findall(item)
        if len(rows) + len(unsupplied) != 1:
            return "row_count", count
        if not rows:
            if _CENTS.search(item):
                return "unexplained_amount", count
            continue
        charged += 1
        row = rows[0]
        quantity, price, subtotal, tail_text = row.groups()
        ex = _money(subtotal)
        if abs(Decimal(quantity) * _money(price) - ex) > CENT:
            return "quantity_times_price", count
        tail = [_money(a) for a in re.findall(_AMOUNT, tail_text)]
        if _CENTS.search(item, row.end()):
            return "unexplained_amount", count
        loose = [line for line in item[:row.start()].splitlines() if _CENTS.search(line)]
        if loose:
            if tail or len(loose) != 1:
                return "unexplained_amount", count
            # Detached amounts must stand alone or occupy the last cell of the item heading.
            line = loose[0].strip(" |*\t")
            if _MARKER.match(line):
                amounts = _LOOSE.search(line)
                if not amounts:
                    return "unexplained_amount", count
                prefix = line[:amounts.start()]
                if _CENTS.search(prefix) or not prefix.rstrip().endswith("|"):
                    return "unexplained_amount", count
                line = line[amounts.start():]
            if not _LOOSE.fullmatch(line):
                return "unexplained_amount", count
            tail = [_money(a) for a in re.findall(_AMOUNT, line)]
        if not tail:
            return "item_total_missing", count
        tax = _item_tax(ex, tail)
        if tax is None:
            return "item_gst", count
        ex_sum += ex
        tax_sum += tax
    if not charged:
        return "row_count", count
    if (ex_sum, tax_sum, ex_sum + tax_sum) != (ex_gst, gst, inc_gst):
        return "totals_differ", charged
    return "ok", charged
