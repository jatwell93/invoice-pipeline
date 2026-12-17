import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from hashlib import sha256
from sqlite3 import Connection, Row
from typing import Any

from .archive import ArchiveError, ArchiveWriter
from .payrun_rules import normalize_state
from .statements import normalize_reference


@dataclass(frozen=True)
class Evidence:
    vendor_id: str
    total_cents: int
    paid_on: date | None
    ref: str | None


class EvidenceError(ValueError):
    pass


def _encode_manifest(identity: str, outcome: Evidence | str, hashes: list[str]) -> bytes:
    images = [
        {"content_hash": digest, "archive_reference": ArchiveWriter.reference_for(digest)}
        for digest in hashes
    ]
    payload = {"source_identity": identity, "images": images}
    if isinstance(outcome, Evidence):
        if not (
            isinstance(outcome.vendor_id, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", outcome.vendor_id)
            and type(outcome.total_cents) is int and 0 < outcome.total_cents < 2**63
            and (outcome.ref is None or re.fullmatch(r"[\w./#-]+", outcome.ref))
        ):
            raise EvidenceError("evidence_manifest")
        payload["evidence"] = {
            "vendor_id": outcome.vendor_id, "total_cents": outcome.total_cents,
            "paid_on": outcome.paid_on.isoformat() if outcome.paid_on else None, "ref": outcome.ref,
        }
    elif outcome in (
        "evidence_auth", "evidence_subject", "evidence_duplicate",
        "evidence_auth_documents_ignored", "evidence_subject_documents_ignored",
    ):
        payload["rejection"] = outcome
    else:
        raise EvidenceError("evidence_manifest")
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def manifest_bytes(identity: str, outcome: Evidence | str, images: Iterable[bytes]) -> bytes:
    return _encode_manifest(identity, outcome, [sha256(image).hexdigest() for image in images])


def read_manifest(archive: ArchiveWriter, identity: str, data: bytes) -> Evidence | str:
    try:
        payload = json.loads(data)
        hashes = [image["content_hash"] for image in payload["images"]]
        if any(not re.fullmatch("[0-9a-f]{64}", digest) for digest in hashes):
            raise EvidenceError("evidence_manifest")
        if "evidence" in payload:
            fields = payload["evidence"]
            paid_on = fields["paid_on"]
            outcome = Evidence(
                fields["vendor_id"], fields["total_cents"],
                date.fromisoformat(paid_on) if paid_on is not None else None, fields["ref"],
            )
        else:
            outcome = payload["rejection"]
        if _encode_manifest(identity, outcome, hashes) != data:
            raise EvidenceError("evidence_manifest")
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ArchiveError("archive_integrity_failed") from None
    for digest in hashes:
        archive.read(archive.reference_for(digest))
    return outcome


@dataclass(frozen=True)
class Resolution:
    rejection: str | None = None
    allocations: tuple[tuple[str, int], ...] = ()
    dispute_ids: tuple[str, ...] = ()


_UNMATCHED = Resolution("evidence_unmatched")
_AMBIGUOUS = Resolution("evidence_ambiguous")
_DUPLICATE = Resolution("evidence_duplicate")


def _resolve_targets(targets: list[Row], owners: set[str], total: int) -> Resolution:
    if not targets:
        return _UNMATCHED
    if len({row["entity_id"] for row in targets}) != 1:
        return _AMBIGUOUS
    allocations = tuple((row["id"], row["total_cents"]) for row in targets)
    if sum(cents for _, cents in allocations) != total:
        return _UNMATCHED
    if any(identifier in owners for identifier, _ in allocations):
        return _DUPLICATE
    return Resolution(allocations=allocations)


def _statement_targets(db: Connection, statement: Row, invoices: list[Row]) -> list[Row]:
    by_ref = {
        row["normalized_invoice_number"]: row for row in invoices
        if row["entity_id"] == statement["entity_id"]
    }
    targets = {}
    for line in db.execute(
        "SELECT normalized_reference, amount_cents FROM StatementLines "
        "WHERE statement_id = ? AND role = 'debit' AND amount_cents > 0 ORDER BY line_order",
        (statement["id"],),
    ):
        ref = line["normalized_reference"]
        invoice = by_ref.get(ref)
        if not ref or invoice is None or invoice["total_cents"] != line["amount_cents"]:
            return []
        targets[invoice["id"]] = invoice
    if sum(row["total_cents"] for row in targets.values()) != statement["closing_balance_cents"]:
        return []
    return list(targets.values())


def _payment_history(db: Connection, evidence: Evidence) -> tuple[set[str], set[str], bool]:
    owners = set()
    protected = set()
    repeated = False
    paid_on = evidence.paid_on.isoformat() if evidence.paid_on else None
    for payment in db.execute(
        "SELECT a.invoice_id, p.payment_state, p.amount_cents, p.payment_date, p.reference "
        "FROM PaymentAllocations a "
        "JOIN Payments p ON p.id = a.payment_id JOIN Invoices i ON i.id = a.invoice_id "
        "WHERE i.supplier_id = ?", (evidence.vendor_id,),
    ):
        if normalize_state(payment["payment_state"]) == "owner-evidenced":
            owners.add(payment["invoice_id"])
            if (
                payment["amount_cents"] == evidence.total_cents
                and payment["payment_date"] == paid_on
                and payment["reference"] is None
            ):
                repeated = True
        else:
            protected.add(payment["invoice_id"])

    return owners, protected, repeated


def resolve_evidence(db: Connection, evidence: Evidence) -> Resolution:
    ref = normalize_reference(evidence.ref)
    if evidence.ref is not None and not ref:
        return _UNMATCHED
    total = evidence.total_cents
    owners, protected, repeated = _payment_history(db, evidence)
    invoices = list(db.execute(
        "SELECT id, entity_id, normalized_invoice_number, total_cents FROM Invoices "
        "WHERE supplier_id = ? AND document_type = 'invoice' AND processing_state = 'ledgered' "
        "AND currency = 'AUD' AND total_cents > 0 AND replace(lower(review_state), '_', '-') "
        "NOT IN ('disputed', 'unconfirmed', 'duplicate-suspected') ORDER BY rowid",
        (evidence.vendor_id,),
    ))
    available = [row for row in invoices if row["id"] not in protected]
    opened = [row for row in available if row["id"] not in owners]
    if not ref:
        exact = [row for row in opened if row["total_cents"] == total]
        if len(exact) > 1:
            return _AMBIGUOUS
        if exact:
            return _resolve_targets(exact, owners, total)

    statements = db.execute(
        "SELECT id, entity_id, statement_number, closing_balance_cents FROM Statements "
        "WHERE supplier_id = ? AND processing_state = 'non_ledger' "
        "AND (? OR closing_balance_cents = ?)", (evidence.vendor_id, bool(ref), total),
    )
    matching = [row for row in statements if not ref or normalize_reference(row["statement_number"]) == ref]
    if len(matching) > 1:
        return _AMBIGUOUS
    targets = opened
    if ref:
        targets = [row for row in invoices if row["normalized_invoice_number"] == ref]
        if len(targets) + len(matching) > 1:
            return _AMBIGUOUS
        if targets and targets[0]["id"] in protected:
            return _UNMATCHED
    if matching:
        targets = _statement_targets(db, matching[0], available)
    if ref and targets and sum(row["total_cents"] for row in targets) != total:
        return Resolution("evidence_conflict", dispute_ids=tuple(row["id"] for row in targets))
    result = _resolve_targets(targets, owners, total)
    if not ref and repeated and result == _UNMATCHED:
        return _DUPLICATE
    return result


_RESULT = re.compile(
    r"([a-z][a-z0-9_-]*)\s*=\s*([a-z][a-z0-9_-]*)"
    r"(?:\s+(?:reason|action|[a-z]+\.[a-z0-9_-]+)\s*=\s*[^\s;=]+)*",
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
