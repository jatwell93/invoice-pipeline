from contextlib import closing
from datetime import date
from email.message import EmailMessage

import pytest
from payrun_helpers import add_invoice, add_payment

from pipeline.attachments import scan_message
from pipeline.evidence import (
    Evidence,
    EvidenceError,
    Resolution,
    parse_evidence,
    resolve_evidence,
)
from pipeline.ledger import Ledger

OWNER = "owner@example.invalid"
DAY = date(2026, 1, 15)
PASS = "mx.invalid; dmarc=pass"
PACKS = [{"id": "blue", "match_names": ["Blue Sky", "Blue Sky 7", "123"]}]


@pytest.fixture
def ledger(tmp_path):
    with closing(Ledger(archive=tmp_path)) as opened:
        yield opened


def resolve(ledger, cents, ref=None):
    return resolve_evidence(ledger.connection, Evidence("acme", cents, None, ref))


def test_exact_then_all_open_without_subsets(ledger):
    first = add_invoice(ledger, "A-1", 100, DAY)
    second = add_invoice(ledger, "B", 200, DAY)
    third = add_invoice(ledger, "C", 300, DAY)
    add_invoice(ledger, "C", 300, DAY, supplier="other")
    assert resolve(ledger, 300) == Resolution(allocations=((third, 300),))
    assert resolve(ledger, 500) == Resolution("evidence_unmatched")
    assert resolve(ledger, 600) == Resolution(allocations=((first, 100), (second, 200), (third, 300)))
    assert resolve(ledger, 100, "a1") == Resolution(allocations=((first, 100),))
    assert resolve(ledger, 300, "unknown") == Resolution("evidence_unmatched")
    assert resolve(ledger, 600, "---") == Resolution("evidence_unmatched")
    assert resolve(ledger, 300, "a1") == Resolution("evidence_conflict", dispute_ids=(first,))
    assert not ledger.table_rows("Payments")


def test_ties_and_cross_entity_candidates(ledger):
    first = add_invoice(ledger, "A", 100, DAY)
    add_invoice(ledger, "B", 100, DAY)
    assert resolve(ledger, 100) == Resolution("evidence_ambiguous")
    assert resolve(ledger, 100, "A") == Resolution(allocations=((first, 100),))
    add_invoice(ledger, "A", 200, DAY, entity="store-b")
    assert resolve(ledger, 400) == Resolution("evidence_ambiguous")
    assert resolve(ledger, 150, "A") == Resolution("evidence_ambiguous")
    assert resolve(ledger, 200, "A") == Resolution("evidence_ambiguous")


@pytest.mark.parametrize("column,value", [
    ("document_type", "credit_note"), ("currency", "USD"), ("total_cents", 0),
    ("total_cents", -100), ("processing_state", "exception"), ("review_state", "disputed"),
    ("review_state", "unconfirmed"), ("review_state", "DUPLICATE_SUSPECTED"),
])
def test_ineligible_targets_cannot_be_paid_or_disputed(ledger, column, value):
    add_invoice(ledger, "X", 100, DAY)
    ledger.connection.execute(f"UPDATE Invoices SET {column} = ?", (value,))
    assert resolve(ledger, 100) == Resolution("evidence_unmatched")
    assert resolve(ledger, 90, "X") == Resolution("evidence_unmatched")


@pytest.mark.parametrize("state,cents", [("bank-confirmed", 100), ("partial", 40),
                                         ("bank-confirmed", 40), ("disputed", 100)])
def test_protected_allocations_never_become_targets(ledger, state, cents):
    invoice = add_invoice(ledger, "X", 100, DAY)
    add_payment(ledger, invoice, cents, state)
    for total in (100, 60):
        assert resolve(ledger, total, "X") == Resolution("evidence_unmatched")
    assert resolve(ledger, 100) == Resolution("evidence_unmatched")


def test_duplicate_is_not_a_conflict_and_bank_protection_wins(ledger):
    invoice = add_invoice(ledger, "X", 100, DAY)
    add_payment(ledger, invoice, 100, "OWNER_EVIDENCED")
    assert resolve(ledger, 100) == Resolution("evidence_duplicate")
    assert resolve(ledger, 100, "X") == Resolution("evidence_duplicate")
    assert resolve(ledger, 90) == Resolution("evidence_unmatched")
    assert resolve(ledger, 90, "X") == Resolution("evidence_conflict", dispute_ids=(invoice,))
    add_payment(ledger, invoice, 20, "bank-confirmed")
    assert resolve(ledger, 90, "X") == Resolution("evidence_unmatched")


def test_prior_group_does_not_block_an_exact_open_invoice(ledger):
    payment = ledger.create_payment(payment_identity="group", amount_cents=300, payment_state="owner-evidenced")
    for number, cents in [("A", 100), ("B", 200)]:
        invoice = add_invoice(ledger, number, cents, DAY)
        ledger.allocate_payment(payment, invoice, amount_cents=cents)
    assert resolve(ledger, 300) == Resolution("evidence_duplicate")
    new = add_invoice(ledger, "C", 300, DAY)
    assert resolve(ledger, 300) == Resolution(allocations=((new, 300),))
    assert resolve(ledger, 300, "C") == Resolution(allocations=((new, 300),))
    assert resolve(ledger, 100, "A") == Resolution("evidence_duplicate")


@pytest.mark.parametrize("confirmed", [False, True])
def test_recurring_total_matches_current_open_invoices(ledger, confirmed):
    old = add_invoice(ledger, "OLD", 300, DAY)
    payment = ledger.create_payment(
        payment_identity="old", amount_cents=300, payment_state="owner-evidenced", payment_date=DAY,
    )
    ledger.allocate_payment(payment, old, amount_cents=300)
    if confirmed:
        add_payment(ledger, old, 300, "bank-confirmed")
    later = Evidence("acme", 300, date(2026, 2, 15), None)
    assert resolve_evidence(ledger.connection, later) == Resolution("evidence_unmatched")
    first = add_invoice(ledger, "NEW1", 100, DAY)
    second = add_invoice(ledger, "NEW2", 200, DAY)
    assert resolve(ledger, 300) == Resolution("evidence_duplicate")
    assert resolve_evidence(ledger.connection, later) == Resolution(allocations=((first, 100), (second, 200)))
    exact = add_invoice(ledger, "NEW3", 300, DAY)
    assert resolve_evidence(ledger.connection, later) == Resolution(allocations=((exact, 300),))
    add_invoice(ledger, "NEW4", 300, DAY)
    assert resolve(ledger, 300) == Resolution("evidence_ambiguous")


def test_open_sum_ignores_settled_invoices_and_protects_bank_targets(ledger):
    first = add_invoice(ledger, "A", 100, DAY)
    second = add_invoice(ledger, "B", 200, DAY)
    paid = add_invoice(ledger, "C", 400, DAY)
    add_payment(ledger, paid, 400, "bank-confirmed")
    assert resolve(ledger, 300) == Resolution(allocations=((first, 100), (second, 200)))
    assert resolve(ledger, 300, "C") == Resolution("evidence_unmatched")
    assert resolve(ledger, 700) == Resolution("evidence_unmatched")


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


def test_provider_action_property_requires_explicit_dmarc_pass():
    result = "mx.invalid; dmarc=pass action=none header.from=example.invalid"
    assert parse(mail(results=(result,))) == Evidence("blue", 1000, None, None)
    with pytest.raises(EvidenceError, match="evidence_auth"):
        parse(mail(results=(result.replace("pass", "fail"), PASS)))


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
