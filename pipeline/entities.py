"""Configuration-driven buyer/entity matching."""

import re
from dataclasses import dataclass
from typing import Any

ABN_WEIGHTS = (10, 1, 3, 5, 7, 9, 11, 13, 15, 17, 19)
_OCR_ABN = re.compile(
    r"\bABN[ \t\u00a0]*[:#]?[ \t\u00a0]*((?:[0-9][ \t\u00a0]*){10}[0-9])\b(?![ \t\u00a0]*[0-9])",
    re.IGNORECASE,
)
_BUYER_LABEL = re.compile(r"\b(?:buyer|customer)[ \t\u00a0]*\Z", re.IGNORECASE)


def normalize_abn(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def valid_abn(value: str | None) -> bool:
    digits = normalize_abn(value)
    if len(digits) != 11 or not digits.isdigit():
        return False
    numbers = [int(char) for char in digits]
    numbers[0] -= 1
    return sum(number * weight for number, weight in zip(numbers, ABN_WEIGHTS)) % 89 == 0


def find_abn(text: str) -> str | None:
    match = re.search(r"\bABN\s*[:#]?\s*((?:\d[ \u00a0]*){11})\b", text or "", re.IGNORECASE)
    if not match:
        return None
    return normalize_abn(match.group(1))


def find_ocr_supplier_abn(text: str) -> tuple[str, tuple[int, int]] | None:
    """Find the printed supplier ABN and its span without repairing digits."""
    offset = 0
    for line in text.splitlines(keepends=True):
        for match in _OCR_ABN.finditer(line):
            if _BUYER_LABEL.search(line[:match.start()]):
                continue
            start, end = match.span(1)
            return normalize_abn(match.group(1)), (offset + start, offset + end)
        offset += len(line)
    return None


@dataclass(frozen=True)
class EntityMatch:
    entity: dict[str, Any] | None
    status: str
    reason: str


def match_entity_evidence(text: str, entities: list[dict[str, Any]], exclude_abn: str | None = None) -> EntityMatch:
    configured = []
    for entity in entities:
        if not entity.get("name"):
            continue
        if entity.get("abn") and not valid_abn(entity["abn"]):
            continue
        configured.append(entity)

    observed_abns = [normalize_abn(match) for match in re.findall(r"\bABN\s*[:#]?\s*((?:\d[ \u00a0]*){11})\b", text or "", re.IGNORECASE)]
    observed_abns = [value for value in observed_abns if value]
    excluded = normalize_abn(exclude_abn)
    observed_abns = [value for value in observed_abns if value != excluded]
    if observed_abns:
        abn_hits = [e for e in configured if normalize_abn(e.get("abn")) in observed_abns]
        if len(abn_hits) == 1:
            return EntityMatch(abn_hits[0], "matched", "abn")
        # An explicit but unknown ABN must not be overridden by a name alias.
        return EntityMatch(None, "ambiguous" if len(abn_hits) > 1 else "unknown", "abn_not_configured")

    name_hits = [e for e in configured if str(e["name"]).casefold() in text.casefold()]
    if len(name_hits) == 1:
        return EntityMatch(name_hits[0], "matched", "name")
    if len(name_hits) > 1:
        return EntityMatch(None, "ambiguous", "multiple_names")
    return EntityMatch(None, "unknown", "no_entity_evidence")


def match_entity(text: str, entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Compatibility wrapper; orchestration uses the typed evidence result."""

    return match_entity_evidence(text, entities).entity
