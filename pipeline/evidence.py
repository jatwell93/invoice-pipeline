import re
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from typing import Any


@dataclass(frozen=True)
class Evidence:
    vendor_id: str
    total_cents: int
    paid_on: date | None
    ref: str | None


class EvidenceError(ValueError):
    pass


_RESULT = re.compile(
    r"([a-z][a-z0-9_-]*)\s*=\s*([a-z][a-z0-9_-]*)"
    r"(?:\s+(?:reason|[a-z]+\.[a-z0-9_-]+)\s*=\s*[^\s;=]+)*",
    re.ASCII | re.IGNORECASE,
)


def _provider_passes(message: EmailMessage, provider: str) -> bool:
    for name, value in message.raw_items():
        if name.lower() != "authentication-results":
            continue
        service, _, results = value.partition(";")
        service = service.strip().lower()
        if not re.match(re.escape(provider.lower()) + r"(?=$|[\s(])", service):
            continue
        if service != provider.lower() or '"' in results:
            return False
        results = re.sub(r'\((?:[^()\\]|\\.)*\)', " ", results)
        if any(char in results for char in '()\\'):
            return False
        dmarc = []
        for clause in results.split(";"):
            match = _RESULT.fullmatch(clause.strip())
            if not match:
                return False
            if match[1].lower() == "dmarc":
                dmarc.append(match[2].lower())
        return dmarc == ["pass"]
    return False


def _authenticated(message: EmailMessage, owners: tuple[str, ...], provider: str | None) -> bool:
    if not owners or not provider:
        return False
    try:
        senders = message.get_all("From", [])
        if len(senders) != 1 or senders[0].defects:
            return False
        header = senders[0]
        if len(header.addresses) != 1 or any(group.display_name is not None for group in header.groups):
            return False
        address = header.addresses[0]
        if not address.username or not address.domain or not address.addr_spec.isascii():
            return False
        if address.addr_spec.lower() not in {owner.lower() for owner in owners}:
            return False
        return _provider_passes(message, provider)
    except (ValueError, IndexError, AttributeError):
        return False


def _fields(vendor_id: str, amount: str, *tail: str) -> Evidence | None:
    if not re.fullmatch(r"\$?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?", amount):
        return None
    whole, _, fraction = amount.removeprefix("$").replace(",", "").partition(".")
    whole = whole.lstrip("0") or "0"
    if len(whole) > 17:
        return None
    cents = int(whole) * 100 + int(fraction.ljust(2, "0"))
    if not 0 < cents < 2**63:
        return None

    paid_on = None
    if tail and re.fullmatch(r"[0-9]+[-/][0-9]+[-/][0-9]+", tail[0]):
        token, *tail = tail
        try:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", token):
                paid_on = date.fromisoformat(token)
            elif re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", token):
                day, month, year = map(int, token.split("/"))
                paid_on = date(year, month, day)
            else:
                return None
        except ValueError:
            return None
    if len(tail) > 1 or (tail and not re.fullmatch(r"[\w./#-]+", tail[0])):
        return None
    return Evidence(vendor_id, cents, paid_on, tail[0] if tail else None)


def parse_evidence(
    message: EmailMessage,
    owner_allowlist: tuple[str, ...],
    authserv_id: str | None,
    packs: list[dict[str, Any]],
) -> Evidence | None:
    subjects = message.get_all("Subject", [])
    if not any(subject[:4].lower() == "paid" for subject in subjects):
        return None
    if not _authenticated(message, owner_allowlist, authserv_id):
        raise EvidenceError("evidence_auth")
    if len(subjects) != 1 or subjects[0].defects:
        raise EvidenceError("evidence_subject")
    words = subjects[0].split()
    if words[0].lower() != "paid":
        raise EvidenceError("evidence_subject")

    matches = []
    for index in range(max(2, len(words) - 3), len(words)):
        supplier = " ".join(words[1:index]).casefold()
        for pack in packs:
            if any(" ".join(alias.split()).casefold() == supplier for alias in pack["match_names"]):
                fields = _fields(pack["id"], *words[index:])
                if fields:
                    matches.append(fields)
    if len(matches) != 1:
        raise EvidenceError("evidence_subject")
    return matches[0]
