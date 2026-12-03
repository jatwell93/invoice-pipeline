"""Exact Australian invoice money helpers.

No conversion through binary floating point is permitted here.  Inputs are
kept as text (or Decimal/integer values) until they become a two-place
Decimal.
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

CENT = Decimal("0.01")


def parse_money(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        raw = value
    elif isinstance(value, int):
        raw = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        negative = text.startswith("(") and text.endswith(")")
        text = text.strip("()")
        text = re.sub(r"[^0-9,.-]", "", text).replace(",", "")
        if text in {"", "-", ".", "-."}:
            return None
        try:
            raw = Decimal(text)
        except InvalidOperation:
            return None
        if negative:
            raw = -raw
    else:
        return None
    try:
        return raw.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def money_equal(left: Decimal | None, right: Decimal | None, tolerance: Decimal = CENT) -> bool:
    return left is not None and right is not None and abs(left - right) <= tolerance
