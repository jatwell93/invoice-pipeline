"""Ordered, deterministic document classification."""

import re


def _lines(text: str) -> list[str]:
    text = re.sub(r"<[^>]+>", "", text or "")
    return [re.sub(r"^[#\s|]+|[#\s|]+$", "", line).strip() for line in text.splitlines()]


def classify(text: str) -> tuple[str, str]:
    lines = _lines(text)
    title = "\n".join(lines[:12])
    all_text = "\n".join(lines)

    # A Fred heading is more specific than the invoice/credit words in its
    # report rows and must be recognized before the broad rules below.
    if re.search(r"(?im)^completed\s+(?:invoice|credit\s+note)\s+(?:summary|details)\b", title):
        return "fred_report", "title:completed report"
    if re.search(r"(?im)^(?:adjustment\s+note|credit\s+(?:note|memo))\b", title) or re.search(
        r"(?i)\b(?:adjustment\s+note|credit\s+memo)\b", all_text
    ):
        return "credit_note", "credit evidence"
    if re.search(r"(?i)\bpro[ -]?forma\b", title):
        return "proforma", "title:proforma"
    if re.search(r"(?im)^(?:account\s+)?statement(?:\s|$)|^(?:opening|closing)\s+balance\b", title):
        return "statement", "title:statement"
    if re.search(r"(?im)^\s*#?\s*remittance\s+(?:advice|receipt)\b", title):
        return "remittance", "title:remittance"
    if re.search(r"(?im)^\s*#?\s*(?:payment\s+reminder|overdue\s+notice|final\s+notice)\b", title):
        return "reminder", "title:reminder"
    if re.search(r"(?im)^\s*(?:tax\s+)?invoice\b|\btax\s+invoice\b", title):
        return "invoice", "title:invoice"
    return "other", "no rule hit"


RULES = ("fred_report", "credit_note", "proforma", "statement", "remittance", "reminder", "invoice")
