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
_HORIZONTAL = " \t\u00a0"
_OCR_MONEY_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?"
_OCR_MONEY = re.compile(
    rf"(?:(?:-?\$?|\$-)[ \t\u00a0]*{_OCR_MONEY_NUMBER}"
    rf"|\([ \t\u00a0]*\$?[ \t\u00a0]*{_OCR_MONEY_NUMBER}[ \t\u00a0]*\))"
)
_OCR_MONEY_FRAGMENT = r"[0-9OILS.,()+$-]+"
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"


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
    group = fallback.get("group", 1)
    if isinstance(group, bool):
        raise error
    if isinstance(group, int):
        if not 1 <= group <= pattern.groups:
            raise error
    elif not isinstance(group, str) or group not in pattern.groupindex:
        raise error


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
            re.compile(regex)
        except re.error as exc:
            raise ValueError(f"vendor_pack_invalid_regex:{field_name}") from exc
        if isinstance(spec, dict) and "ocr_fallback" in spec:
            _validate_ocr_fallback(field_name, spec["ocr_fallback"])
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


def _ocr_money_ok(text: str, capture: FieldCapture, lower_bound: int) -> bool:
    """Reject partial amounts before the deliberately lenient money parser."""
    raw = text[capture.span[0]:capture.span[1]]
    stripped = raw.strip()
    if _OCR_MONEY.fullmatch(stripped) is None:
        return False
    start = capture.span[0] + len(raw) - len(raw.lstrip())
    end = capture.span[1] - (len(raw) - len(raw.rstrip()))
    left = text[lower_bound:start]
    right = text[end:]
    if "$" not in stripped and left.rstrip(_HORIZONTAL).endswith("$"):
        left = left.rstrip(_HORIZONTAL)[:-1]
    if left and not (left[-1].isspace() or left[-1] in ":|*"):
        return False
    if right and not (right[0].isspace() or right[0] in "|*"):
        return False
    if re.search(rf"(?:^|[\s\u00a0:|*]){_OCR_MONEY_FRAGMENT}[ \t\u00a0]*\Z", left, re.IGNORECASE | re.ASCII):
        return False
    return re.match(
        rf"[ \t\u00a0]*(?:[0-9]|{_OCR_MONEY_FRAGMENT}(?=$|[\s\u00a0:|*]))", right, re.IGNORECASE | re.ASCII,
    ) is None


def _ocr_fallback_capture(text: str, fallback: dict[str, Any], *, money: bool) -> FieldCapture | None:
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
            if money and not _ocr_money_ok(text, capture, offset + anchor_match.end()):
                return None
            return capture
        offset += len(raw)
    return None


def _capture_field(text: str, spec: str | dict[str, Any], *, ocr: bool = False, money: bool = False) -> FieldCapture | None:
    descriptor = {"regex": spec} if isinstance(spec, str) else spec
    match = re.search(descriptor["regex"], text, re.DOTALL | re.IGNORECASE)
    if match is not None:
        capture = _group_capture(match, descriptor.get("group", 1))
        if capture is not None:
            if ocr and money and not _ocr_money_ok(text, capture, 0):
                return None
            return capture
    if not ocr or "ocr_fallback" not in descriptor:
        return None
    return _ocr_fallback_capture(text, descriptor["ocr_fallback"], money=money)


def apply_field(text: str, spec: str | dict[str, Any]) -> str | None:
    capture = _capture_field(text, spec, ocr=False, money=False)
    return capture.value if capture is not None else None


def extract_fields(text: str, pack: dict[str, Any], *, ocr: bool = False) -> dict[str, str | None]:
    return {
        name: capture.value if capture is not None else None
        for name, capture in extract_field_captures(text, pack, ocr=ocr).items()
    }


def extract_field_captures(text: str, pack: dict[str, Any], *, ocr: bool = False) -> dict[str, FieldCapture | None]:
    """Return raw field values and half-open spans into the original text."""
    validate_pack(pack)
    return {
        name: _capture_field(text, spec, ocr=ocr, money=name in _MONEY_FIELDS)
        for name, spec in pack["fields"].items()
    }
