from datetime import date

import pytest
from test_bank import add_invoice, import_transfer

from pipeline.ledger import Ledger
from pipeline.payrun import project

DAY = date(2026, 2, 10)
STORE = "store-a"


def database(tmp_path):
    return Ledger(tmp_path / "db", archive=tmp_path / "archive")


def invoice(db, ref, cents=1001, **fields):
    return add_invoice(
        db, ref, cents, **({"confidence": 95, "confidence_band": "High"} | fields)
    )


def pay(db, state, amounts):
    pid = db.create_payment(
        payment_identity=state, payment_state=state, amount_cents=sum(amounts.values())
    )
    for key, amount in amounts.items():
        db.allocate_payment(pid, key, amount_cents=amount)


def test_balances(tmp_path):
    db = database(tmp_path)
    a, b, c, d, e = [invoice(db, x) for x in "ABCDE"]
    invoice(db, "A", entity="store-b")
    pay(db, "bank-confirmed", {a: 201, b: 1001, c: 1, d: 1})
    pay(db, "owner-evidenced", {c: 600})
    pay(db, "disputed", {d: 500, c: 400})
    pay(db, "owner_evidenced", {e: 2})
    lines = {
        x.invoice_id: (x.kind, x.balance, x.recommended)
        for x in project(db, STORE, DAY)
    }
    assert lines == {
        a: ("Normal", 800, 800),
        c: ("Paid, awaiting bank", 1000, None),
        d: ("Check first", 1000, None),
        e: ("Normal", 999, 999),
    }
    assert import_transfer(db, reference="D", amount="-5.00").status == "allocated"
    assert project(db, "empty", DAY) == []


@pytest.mark.parametrize(
    "fields",
    [
        {"confidence": None},
        {"confidence_band": None},
        {"confidence_band": "Low"},
        {"review_state": "duplicate_suspected"},
        {"review_state": "unconfirmed"},
        {"review_state": "disputed"},
        {"currency": "USD"},
        {"review_state": "amount_mismatch"},
    ],
)
def test_review(tmp_path, fields):
    db = database(tmp_path)
    invoice(db, "R", **fields)
    [line] = project(db, STORE, DAY)
    assert line.kind == "Check first" and line.recommended is None
    if "confidence" in fields or "confidence_band" in fields:
        assert line.band == "Low"


def test_dates_and_credit(tmp_path):
    db = database(tmp_path)
    late = invoice(db, "L", invoice_date=None)
    first = invoice(db, "F", invoice_date=date(2026, 2, 1))
    ids = sorted(invoice(db, x) for x in "AB")
    db.connection.execute(
        "UPDATE Invoices SET document_type='credit_note',total_cents=-23 WHERE id=?",
        (late,),
    )
    lines = project(db, STORE, DAY)
    assert [x.invoice_id for x in lines] == ids + [first, late]
    assert [x.prior for x in lines] == [1001, 1001, 0, 0]
    assert lines[-1].balance == -23 and lines[-1].kind == "Check first"


def statement(db, key, supplier="supplier-a", entity=STORE, day=None):
    db.connection.execute(
        """INSERT INTO Processing(document_id,source_identity,content_hash,state,created_at,updated_at)
      VALUES(?,?,?,'non_ledger','','')""",
        (key, key, key),
    )
    db.connection.execute(
        """INSERT INTO Statements(id,document_id,entity_id,supplier_id,statement_date,period_end,
        source_identity,content_hash,archive_reference,created_at,updated_at)
        VALUES(?,?,?,?,?,'2026-02-01','','','','','')""",
        (key, key, entity, supplier, day),
    )


def flag(db, key, sid, label, reason, ref="A", linked=None):
    db.connection.execute(
        """INSERT INTO StatementReconciliations(id,statement_id,flag,reason_code,
        normalized_reference,invoice_id,statement_amount_cents,created_at) VALUES(?,?,?,?,?,?,500,'')""",
        (key, sid, label, reason, ref, linked),
    )


def test_flags(tmp_path):
    db = database(tmp_path)
    a, b, c = [invoice(db, x) for x in "ABC"]
    other = invoice(db, "A", supplier="other")
    pay(db, "partial", {a: 1})
    for key, day in [
        ("old", "2026-01-01"),
        ("tie", "2026-02-01"),
        ("future", "2026-02-11"),
    ]:
        statement(db, key, day=day)
        flag(db, key, key, "Missing Invoice", "old")
    statement(db, "z")
    statement(db, "only", "only")
    statement(db, "foreign", entity="store-b")
    flag(db, "foreign", "foreign", "Possible Credit", "credit")
    flag(db, "one", "only", "Missing Invoice", "missing")
    flag(db, "two", "z", "Missing Invoice", "amount_mismatch")
    flag(db, "three", "z", "Possible Credit", "credit", "B")
    flag(db, "four", "z", "Possible Duplicate", "ambiguous_candidates", "C")
    flag(db, "five", "z", "Invoice Direct from Supplier", "direct", "A", a)
    lines = project(db, STORE, DAY)
    assert {x.reconciliation_id for x in lines if not x.invoice_id} == {
        "one",
        "two",
        "three",
        "four",
    }
    assert {x.invoice_id for x in lines if x.kind == "Check first"} == {a, b, c}
    assert [x.invoice_id for x in lines if x.kind == "Normal"] == [other]
    [line] = [x for x in lines if x.invoice_id == a]
    assert (
        line.balance == 1000
        and "direct" in line.flags
        and "amount_mismatch" in line.flags
    )
