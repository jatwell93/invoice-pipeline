from datetime import date
from email.message import EmailMessage

import pytest

from pipeline.attachments import scan_message
from pipeline.evidence import Evidence, EvidenceError, parse_evidence

OWNER = "owner@example.invalid"
PASS = "mx.invalid; dmarc=pass"
PACKS = [{"id": "blue", "match_names": ["Blue Sky", "Blue Sky 7", "123"]}]


def mail(subject="PAID Blue Sky 10", sender=OWNER, results=(PASS,)):
    msg = EmailMessage()
    msg["Subject"] = subject
    if sender:
        msg["From"] = sender
    for result in results:
        msg["Authentication-Results"] = result
    return msg


def parse(msg, owners=(OWNER,), provider="mx.invalid", packs=PACKS):
    return parse_evidence(msg, owners, provider, packs)


@pytest.mark.parametrize("subject", ["Re: PAID Blue Sky 10", "Fwd: PAID", "Invoice"])
def test_ordinary(subject):
    assert parse(mail(subject, results=())) is None


@pytest.mark.parametrize("subject,cents,paid_on,ref", [
    ("pAiD blue SKY $1,234.05 2024-02-29 INV-1", 123405, date(2024, 2, 29), "INV-1"),
    ("PAID 123 0.1 3/4/2026", 10, date(2026, 4, 3), None),
    ("PAID Blue Sky 7 $10.00 S-2", 1000, None, "S-2"),
    ("PAID Blue Sky 92233720368547758.07", 2**63 - 1, None, None),
    ("PAID Blue Sky 10 123", 1000, None, "123"),
])
def test_fields(subject, cents, paid_on, ref):
    assert parse(mail(subject)) == Evidence("blue", cents, paid_on, ref)


@pytest.mark.parametrize("subject", [
    "PAIDUP Blue Sky 10", "PAID", "PAID Blue Sky 7 10", "PAID Unknown 10",
    "PAID Blue Sky 1 31/2/2026", "PAID Blue Sky 1 2026-02-29",
    "PAID Blue Sky 1 2026-2-1", "PAID Blue Sky 1 ref extra",
    *[f"PAID Blue Sky {value}" for value in
      ("0", "-1", "1.001", "$12,34", "1e2", "92233720368547758.08", "9" * 5000)],
])
def test_invalid_subject(subject):
    with pytest.raises(EvidenceError, match="^evidence_subject$"):
        parse(mail(subject))


def test_ambiguous_pack():
    with pytest.raises(EvidenceError, match="^evidence_subject$"):
        parse(mail(), packs=PACKS + [{"id": "other", "match_names": ["blue sky"]}])


@pytest.mark.parametrize("results", [
    (), ("else.invalid; dmarc=pass",), ("mx.invalid; dmarc=fail", PASS),
    ("mx.invalid; spf=pass", PASS), ("mx.invalid; dmarc=pass; dmarc=fail",),
    ("mx.invalid dmarc=fail", PASS), ("mx.invalid; dmarc=pass; broken", PASS),
    ("mx.invalid; spf=pass (dmarc=pass)",), ("mx.invalid; dmarc=passx",),
    ("mx.invalid; dmarc=pass garbage",), ("mx.invalid; dmarc=pass dmarc=fail",),
    ('mx.invalid; spf=pass reason="; dmarc=pass; "',),
    ("mx.invalid; dmarc=pass (unterminated",),
])
def test_untrusted_results(results):
    with pytest.raises(EvidenceError, match="^evidence_auth$"):
        parse(mail(results=results))


def test_folded_outer_headers():
    raw = (b"Subject: PAID 123 1\r\nFrom: Owner <owner@example.invalid>\r\n"
           b"Authentication-Results: other.invalid; dmarc=fail\r\n"
           b"Authentication-Results: MX.invalid; spf=pass;\r\n"
           b" DMARC = PASS (p=reject) header.from=example.invalid\r\n"
           b"Authentication-Results: mx.invalid; dmarc=fail\r\n\r\n")
    assert parse(scan_message(raw).message) == Evidence("blue", 100, None, None)
    with pytest.raises(EvidenceError):
        parse(scan_message(b"From: " + OWNER.encode() + b"\r\n" + raw).message)


def test_missing_settings_or_nested_auth():
    for owners, provider in [((), "mx.invalid"), ((OWNER,), None)]:
        with pytest.raises(EvidenceError, match="^evidence_auth$"):
            parse(mail(), owners, provider)
    outer = mail(results=())
    outer.add_attachment(mail())
    with pytest.raises(EvidenceError, match="^evidence_auth$"):
        parse(outer)


def test_duplicate_subject_cannot_hide_evidence():
    raw = (b"Subject: ordinary\r\nSubject: PAID 123 1\r\nFrom: owner@example.invalid\r\n"
           b"Authentication-Results: mx.invalid; dmarc=pass\r\n\r\n")
    with pytest.raises(EvidenceError, match="^evidence_subject$"):
        parse(scan_message(raw).message)


@pytest.mark.parametrize("sender", [None, "other@example.invalid", f"{OWNER}, {OWNER}",
                                    f'"{OWNER}" <other@example.invalid>', "broken"])
def test_untrusted_from(sender):
    with pytest.raises(EvidenceError, match="^evidence_auth$"):
        parse(mail(sender=sender))
