"""Versioned JSON vendor packs and deterministic pack matching."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .entities import find_abn, valid_abn

SCHEMA_VERSION = 1
REQUIRED_FIELDS = {"invoice_number", "invoice_date", "ex_gst", "gst", "inc_gst"}
PAYMENT_TERMS = ("eom30", "net30", "net14")
_MONEY_FIELDS = {"ex_gst", "gst", "inc_gst"}
_FALLBACK_KEYS = {"anchor", "value_regex", "group"}
_CONFUSABLES = {"o": "[O0]", "0": "[O0]", "l": "[L1]", "1": "[L1]", "s": "[S5]", "5": "[S5]"}
_OCR_MONEY_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?"
_OCR_MONEY = re.compile(
    rf"(?:(?:-?\$?|\$-)[ \t\u00a0]*{_OCR_MONEY_NUMBER}"
    rf"|\([ \t\u00a0]*\$?[ \t\u00a0]*{_OCR_MONEY_NUMBER}[ \t\u00a0]*\))"
)
_OCR_MONEY_FRAGMENT = re.compile(r"[0-9OILS.,()+$-]+", re.IGNORECASE | re.ASCII)
_OCR_NEIGHBOR = r"[^ \t\u00a0\r\n:|*]"
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_OCR_CURRENCY_PREFIX = re.compile(r"[Aa]?\$[ \t\u00a0]*")
_OCR_PERCENT = re.compile(r"[0-9]+(?:\.[0-9]+)?%")


def _validate_group(pattern: re.Pattern[str], group: Any, error: ValueError) -> None:
    if isinstance(group, bool):
        raise error
    if isinstance(group, int):
        if not 1 <= group <= pattern.groups:
            raise error
    elif not isinstance(group, str) or group not in pattern.groupindex:
        raise error


def _validate_ocr_fallback(field_name: str, fallback: Any) -> None:
    error = ValueError(f"vendor_pack_invalid_ocr_fallback:{field_name}")
    if not isinstance(fallback, dict) or not fallback.keys() <= _FALLBACK_KEYS:
        raise error
    anchor = fallback.get("anchor")
    value_regex = fallback.get("value_regex")
    if (
        not isinstance(anchor, str) or not anchor.strip() or anchor.splitlines() != [anchor]
        or not isinstance(value_regex, str) or not value_regex.strip()
    ):
        raise error
    try:
        pattern = re.compile(value_regex, re.IGNORECASE)
    except re.error as exc:
        raise error from exc
    _validate_group(pattern, fallback.get("group", 1), error)


def _validate_capture(regex: Any, group: Any, error: ValueError) -> None:
    if not isinstance(regex, str) or not regex.strip():
        raise error
    try:
        pattern = re.compile(regex, re.DOTALL | re.IGNORECASE)
    except re.error as exc:
        raise error from exc
    _validate_group(pattern, group, error)


def validate_pack(pack: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(pack, dict) or pack.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("vendor_pack_schema_version")
    for key in ("id", "name", "abn", "match_names", "fields"):
        if not pack.get(key):
            raise ValueError(f"vendor_pack_missing_{key}")
    if not isinstance(pack["id"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", pack["id"]):
        raise ValueError("vendor_pack_invalid_id")
    if not valid_abn(str(pack["abn"])):
        raise ValueError("vendor_pack_invalid_abn")
    if not isinstance(pack["match_names"], list) or not all(isinstance(x, str) and x.strip() for x in pack["match_names"]):
        raise ValueError("vendor_pack_invalid_match_names")
    if not isinstance(pack["fields"], dict) or not REQUIRED_FIELDS.issubset(pack["fields"]):
        raise ValueError("vendor_pack_missing_required_field")
    for field_name, spec in pack["fields"].items():
        if not isinstance(spec, (str, dict)):
            raise ValueError(f"vendor_pack_invalid_field:{field_name}")
        if isinstance(spec, dict) and (not isinstance(spec.get("regex"), str) or not spec["regex"]):
            raise ValueError(f"vendor_pack_invalid_regex:{field_name}")
        regex = spec if isinstance(spec, str) else spec["regex"]
        try:
            pattern = re.compile(regex)
        except re.error as exc:
            raise ValueError(f"vendor_pack_invalid_regex:{field_name}") from exc
        if isinstance(spec, dict) and "native_regex" in spec:
            error = ValueError(f"vendor_pack_invalid_native_regex:{field_name}")
            if not spec.keys() <= {"regex", "native_regex", "group", "ocr_fallback"}:
                raise error
            group = spec.get("group", 1)
            _validate_group(pattern, group, error)
            _validate_capture(spec["native_regex"], group, error)
        if isinstance(spec, dict) and "ocr_fallback" in spec:
            _validate_ocr_fallback(field_name, spec["ocr_fallback"])
    if "mixed_gst_items" in pack and not isinstance(pack["mixed_gst_items"], bool):
        raise ValueError("vendor_pack_invalid_mixed_gst_items")
    if "blank_gst" in pack:
        blank = pack["blank_gst"]
        error = ValueError("vendor_pack_invalid_blank_gst")
        if not isinstance(blank, dict) or blank.keys() != {"regex", "group"}:
            raise error
        _validate_capture(blank["regex"], blank["group"], error)
    payment_terms(pack)
    return pack


def payment_terms(pack: dict[str, Any]) -> str:
    """Return the supplier's agreed terms: 30 days after month end unless set."""
    terms = pack.get("payment_terms", PAYMENT_TERMS[0])
    if terms not in PAYMENT_TERMS:
        raise ValueError("vendor_pack_invalid_payment_terms")
    return terms


def load_packs(directory: str | Path | None = None) -> list[dict[str, Any]]:
    root = Path(directory) if directory is not None else Path(__file__).parent / "vendors"
    packs = []
    for path in sorted(root.glob("*.json")):
        try:
            pack = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"vendor_pack_unreadable:{path.name}") from exc
        packs.append(validate_pack(pack))
    return packs


@dataclass(frozen=True)
class VendorMatch:
    pack: dict[str, Any] | None
    status: str
    reason: str


def match_vendor_evidence(
    text: str, abn: str | None, packs: list[dict[str, Any]], *, infer_abn: bool = True,
) -> VendorMatch:
    observed = abn or (find_abn(text) if infer_abn else None)
    if observed:
        hits = [pack for pack in packs if pack["abn"] == observed]
        if len(hits) == 1:
            return VendorMatch(hits[0], "matched", "abn")
        # A present ABN is stronger than an alias and may not be silently
        # replaced by a name match.
        return VendorMatch(None, "ambiguous" if len(hits) > 1 else "unknown", "abn_not_configured")

    hits = [
        pack
        for pack in packs
        if any(alias.casefold() in text.casefold() for alias in pack["match_names"])
    ]
    if len(hits) == 1:
        return VendorMatch(hits[0], "matched", "name")
    if len(hits) > 1:
        return VendorMatch(None, "ambiguous", "multiple_aliases")
    return VendorMatch(None, "unknown", "no_pack_match")


def match_vendor(text: str, abn: str | None, packs: list[dict[str, Any]]) -> dict[str, Any] | None:
    return match_vendor_evidence(text, abn, packs).pack


@dataclass(frozen=True)
class FieldCapture:
    value: str
    span: tuple[int, int]


def _trimmed_span(value: str, start: int) -> tuple[int, int]:
    return start + len(value) - len(value.lstrip()), start + len(value.rstrip())


@dataclass(frozen=True)
class _FieldMatch:
    capture: FieldCapture
    match: re.Match[str]
    offset: int = 0
    lower_bound: int = 0


def _group_capture(match: re.Match[str], group: int | str, offset: int = 0) -> FieldCapture | None:
    try:
        value = match.group(group)
    except IndexError:
        return None
    if value is None:
        return None
    start, end = match.span(group)
    return FieldCapture(value, (offset + start, offset + end))


def _anchor_pattern(anchor: str) -> re.Pattern[str]:
    parts: list[str] = []
    for index, char in enumerate(anchor):
        if index and "0" <= char <= "9" and "0" <= anchor[index - 1] <= "9":
            parts.append(r"[ \t\u00a0]*")
        parts.append(_CONFUSABLES.get(char.lower(), re.escape(char)))
    pattern = "".join(parts)
    if anchor[0].isalnum():
        pattern = r"(?<!\w)" + pattern
    if anchor[-1].isalnum():
        pattern += r"(?!\w)"
    return re.compile(pattern, re.IGNORECASE | re.ASCII)


def _ocr_money_ok(text: str, field: _FieldMatch, money_spans: set[tuple[int, int]]) -> bool:
    """Reject partial amounts before the deliberately lenient money parser."""
    capture, match, offset, lower_bound = field.capture, field.match, field.offset, field.lower_bound
    if _OCR_MONEY.fullmatch(capture.value.strip()) is None:
        return False
    start, end = _trimmed_span(capture.value, capture.span[0])
    left = text[lower_bound:start]
    right = text[end:]
    if "$" not in capture.value:
        prefix = re.search(rf"{_OCR_CURRENCY_PREFIX.pattern}\Z", left)
        if prefix is not None:
            left = left[:prefix.start()]
    if left and not (left[-1].isspace() or left[-1] in ":|*"):
        return False
    if right and not (right[0].isspace() or right[0] in "|*"):
        return False
    # A full amount explicitly captured by another group is a separate column.
    column_spans = money_spans | {
        _trimmed_span(match[index], offset + a)
        for index, (a, b) in enumerate(match.regs[1:], 1)
        if 0 <= a < b
    }
    before = re.search(rf"(?<!{_OCR_NEIGHBOR})({_OCR_NEIGHBOR}+)[ \t\u00a0]*\Z", left)
    after = re.match(rf"[ \t\u00a0]*({_OCR_NEIGHBOR}+)", right)
    for neighbor, base, sign in (
        (before, lower_bound, {"-", "+", "("}),
        (after, end, {")"}),
    ):
        if neighbor is None:
            continue
        token = neighbor[1]
        a, b = neighbor.span(1)
        if neighbor is before and base + a >= offset + match.start() and _OCR_PERCENT.fullmatch(token):
            continue
        prefix = _OCR_CURRENCY_PREFIX.match(token)
        prefix_end = prefix.end() if prefix is not None else 0
        number = token[prefix_end:]
        if number and _OCR_MONEY.fullmatch(number) and (
            (base + a, base + b) in column_spans or (base + a + prefix_end, base + b) in column_spans
        ):
            continue
        if token in sign or (number and number[:1] in "0123456789") or (
            number and _OCR_MONEY_FRAGMENT.fullmatch(number) and any(char in "0123456789" for char in number)
        ):
            return False
        if neighbor is after and token in {"+", "-"} and not right[b:].partition("\n")[0].strip():
            return False
    return True


def _ocr_fallback_capture(text: str, fallback: dict[str, Any]) -> _FieldMatch | None:
    anchor_pattern = _anchor_pattern(fallback["anchor"])
    value_pattern = re.compile(fallback["value_regex"], re.IGNORECASE)
    group = fallback.get("group", 1)
    offset = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip(_LINE_BREAKS)
        for anchor_match in anchor_pattern.finditer(line):
            match = value_pattern.match(line, anchor_match.end())
            if match is None:
                continue
            capture = _group_capture(match, group, offset)
            if capture is None:
                continue
            return _FieldMatch(capture, match, offset, offset + anchor_match.end())
        offset += len(raw)
    return None


def _match_field(text: str, spec: str | dict[str, Any], *, ocr: bool = False) -> _FieldMatch | None:
    descriptor = {"regex": spec} if isinstance(spec, str) else spec
    regex = descriptor["regex"] if ocr else descriptor.get("native_regex", descriptor["regex"])
    match = re.search(regex, text, re.DOTALL | re.IGNORECASE)
    if match is not None:
        capture = _group_capture(match, descriptor.get("group", 1))
        if capture is not None:
            return _FieldMatch(capture, match)
    if not ocr or "ocr_fallback" not in descriptor:
        return None
    return _ocr_fallback_capture(text, descriptor["ocr_fallback"])


def apply_field(text: str, spec: str | dict[str, Any]) -> str | None:
    field = _match_field(text, spec)
    return field.capture.value if field is not None else None


def extract_fields(text: str, pack: dict[str, Any], *, ocr: bool = False) -> dict[str, str | None]:
    return {
        name: capture.value if capture is not None else None
        for name, capture in extract_field_captures(text, pack, ocr=ocr).items()
    }


def extract_field_captures(text: str, pack: dict[str, Any], *, ocr: bool = False) -> dict[str, FieldCapture | None]:
    """Return raw field values and half-open spans into the original text."""
    validate_pack(pack)
    matches = {name: _match_field(text, spec, ocr=ocr) for name, spec in pack["fields"].items()}
    money_spans = {
        _trimmed_span(field.capture.value, field.capture.span[0])
        for name, field in matches.items() if name in _MONEY_FIELDS and field is not None
    } if ocr else set()
    return {
        name: field.capture if field is not None and (
            not ocr or name not in _MONEY_FIELDS or _ocr_money_ok(text, field, money_spans)
        ) else None
        for name, field in matches.items()
    }
