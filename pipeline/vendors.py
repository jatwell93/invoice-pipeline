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


def match_vendor_evidence(text: str, abn: str | None, packs: list[dict[str, Any]]) -> VendorMatch:
    observed = abn or find_abn(text)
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


def apply_field(text: str, spec: str | dict[str, Any]) -> str | None:
    descriptor = {"regex": spec} if isinstance(spec, str) else spec
    match = re.search(descriptor["regex"], text, re.DOTALL | re.IGNORECASE)
    if not match:
        return None
    group = descriptor.get("group", 1)
    try:
        return match.group(group)
    except IndexError:
        return None


def extract_fields(text: str, pack: dict[str, Any]) -> dict[str, str | None]:
    validate_pack(pack)
    return {name: apply_field(text, spec) for name, spec in pack["fields"].items()}
