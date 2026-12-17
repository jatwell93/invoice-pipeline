"""Replay and rejection contracts for the assumed NAB format, using synthetic bytes."""

import sqlite3
from contextlib import closing
from datetime import date

import pytest
from payrun_helpers import add_invoice, add_payment

from pipeline.bank import allocate_selected, import_nab_csv
from pipeline.ledger import Ledger

HEADER = b"Date,Amount,Reference,Type\n"
TRANSFER = b"01/12/2026,-1.23,TEST-7,Transfer\n"


def submit(ledger, data, account="test-account", entity="test-entity"):
    return import_nab_csv(ledger, data, account_alias=account, entity_id=entity)


def snapshot(ledger):
    return {
        table: [tuple(row) for row in ledger.connection.execute(f"SELECT * FROM {table}")]
        for table in ("BankTransactions", "Payments", "PaymentAllocations", "Exceptions")
    }


@pytest.mark.parametrize("state", ["owner-evidenced", "disputed", "OWNER_EVIDENCED", "Disputed"])
def test_exact_bank_match_ignores_evidence_but_counts_prior_settlement(tmp_path, state):
    with closing(Ledger(archive=tmp_path)) as ledger:
        invoice = add_invoice(ledger, "TEST-7", 200, date(2026, 11, 1))
        add_payment(ledger, invoice, 200, state)
        add_payment(ledger, invoice, 77, "bank-confirmed")
        data = HEADER + TRANSFER
        [result] = submit(ledger, data, entity="store-a")
        assert result.status == "allocated"
        before = snapshot(ledger)
        assert submit(ledger, data, entity="store-a") == [result]
        assert snapshot(ledger) == before


def test_group_bank_match_settles_only_remaining_balances_despite_evidence(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        first = add_invoice(ledger, "A1", 100, date(2026, 11, 1))
        second = add_invoice(ledger, "A2", 73, date(2026, 11, 1))
        add_payment(ledger, first, 100, "owner-evidenced")
        add_payment(ledger, first, 50, "bank-confirmed")
        add_payment(ledger, second, 73, "disputed")
        data = HEADER + TRANSFER
        [result] = submit(ledger, data, entity="store-a")
        assert result.status == "bank_unmatched"
        selected = allocate_selected(ledger, result.transaction_id, [first, second])
        assert selected.status == "allocated"
        rows = ledger.connection.execute(
            "SELECT a.invoice_id, a.amount_cents FROM PaymentAllocations a "
            "JOIN BankTransactions b ON b.payment_id = a.payment_id",
        )
        assert sorted(map(tuple, rows)) == sorted([(first, 50), (second, 73)])
        before = snapshot(ledger)
        submit(ledger, data, entity="store-a")
        assert snapshot(ledger) == before


def test_import_identity_and_replay_after_reopen(tmp_path):
    path = tmp_path / "ledger.db"
    ledger = Ledger(path, tmp_path / "archive")
    first = submit(ledger, HEADER + TRANSFER * 2)
    second = submit(ledger, HEADER + TRANSFER, "another-account")
    assert len({outcome.transaction_id for outcome in first + second}) == 3
    assert [tuple(row) for row in ledger.connection.execute(
        "SELECT signed_cents, occurrence FROM BankTransactions ORDER BY rowid"
    )] == [(-123, 1), (-123, 2), (-123, 1)]
    before = snapshot(ledger)
    ledger.close()

    ledger = Ledger(path, tmp_path / "archive")
    assert submit(ledger, HEADER + TRANSFER * 2) == first
    assert submit(ledger, HEADER + TRANSFER, "another-account") == second
    assert snapshot(ledger) == before
    ledger.close()


def test_unsupported_and_malformed_inputs_have_stable_exceptions(tmp_path):
    ledger = Ledger(archive=tmp_path)
    mixed = HEADER + TRANSFER + b"""01/12/2026,-1.23,X,Direct Debit
01/12/2026,-1.23,X,Statement Total
01/12/2026,-1.23,X,Reversal
01/12/2026,1.23,X,Transfer
01/12/2026,0.00,X,Transfer
01/12/2026,-1.23,X,New mode
10/99/2026,-1.23,X,Transfer
01/12/2026,invalid-secret-text,X,Transfer
"""
    outcomes = submit(ledger, mixed)
    assert len(outcomes) == 9
    assert len({r.status for r in outcomes}) == 9
    for row in outcomes[1:7]:
        assert allocate_selected(ledger, row.transaction_id, ["test-a", "test-b"]).status == row.status
    bad_files = (b"Date,Amount\n", HEADER + TRANSFER + b'"unterminated', b"\xff")
    for data in bad_files:
        assert submit(ledger, data)[0].transaction_id is None
    before = snapshot(ledger)
    assert len(before["BankTransactions"]) == 7
    assert len(before["Payments"]) == 1
    assert len(before["Exceptions"]) == 12
    assert "invalid-secret-text" not in repr(before["Exceptions"])
    assert submit(ledger, mixed) == outcomes
    for data in bad_files:
        submit(ledger, data)
    assert snapshot(ledger) == before


def test_identity_context_and_mode_conflict(tmp_path):
    ledger = Ledger(archive=tmp_path)
    transfer = submit(ledger, HEADER + TRANSFER)[0]
    other_mode = HEADER + TRANSFER.replace(b"Transfer", b"Direct Debit")
    for _ in range(2):
        assert submit(ledger, other_mode)[0].status == "bank_mode_conflict"
        assert submit(ledger, HEADER + TRANSFER, entity="another")[0].status == "bank_account_conflict"
    assert allocate_selected(ledger, transfer.transaction_id, ["a", "b"]).status == "bank_mode_conflict"
    assert len(ledger.table_rows("Payments")) == 1
    assert len(ledger.table_rows("Exceptions")) == 3
    assert not ledger.table_rows("PaymentAllocations")


def test_import_rolls_back_on_failed_write_and_preserves_existing_ledger(tmp_path):
    path = tmp_path / "old.db"
    ledger = Ledger(path, tmp_path / "archive")
    old_id = ledger.create_payment(payment_identity="legacy", amount_cents=25)
    ledger.connection.executescript("DROP TABLE BankTransactions; DROP TABLE BankAccounts;")
    ledger.close()
    ledger = Ledger(path, tmp_path / "archive")
    ledger.connection.execute("""CREATE TEMP TRIGGER stop_second BEFORE INSERT ON BankTransactions
        WHEN NEW.occurrence = 2 BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        submit(ledger, HEADER + TRANSFER * 2)
    assert len(ledger.table_rows("Payments")) == 1
    assert not ledger.table_rows("Exceptions")
    ledger.connection.execute("DROP TRIGGER stop_second")
    assert len(submit(ledger, HEADER + TRANSFER * 2)) == 2
    assert ledger.table_rows("Payments")[0]["id"] == old_id
    ledger.close()


def test_transaction_boundary_on_caller_connection(tmp_path):
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        ledger = Ledger(connection, tmp_path)
        submit(ledger, HEADER + TRANSFER)
        assert not connection.in_transaction
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO BankAccounts VALUES ('pending', 'temporary')")
        with pytest.raises(sqlite3.OperationalError, match="transaction"):
            submit(ledger, HEADER + TRANSFER)
        assert connection.in_transaction
        connection.rollback()
        assert connection.execute("SELECT COUNT(*) FROM BankAccounts").fetchone()[0] == 1
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("account", "entity", "expected"),
    [
        ("", "test-entity", "bank_account_required"),
        ("   ", "test-entity", "bank_account_required"),
        ("test-account", "", "bank_entity_required"),
        ("test-account", "   ", "bank_entity_required"),
    ],
)
def test_import_rejects_blank_account_or_entity_before_writes(tmp_path, account, entity, expected):
    # Reject an importer that skips context validation or writes blank BankAccounts bindings.
    ledger = Ledger(archive=tmp_path)
    with pytest.raises(ValueError, match=expected):
        import_nab_csv(ledger, HEADER + TRANSFER, account_alias=account, entity_id=entity)
    assert ledger.connection.execute("SELECT COUNT(*) FROM BankAccounts").fetchone()[0] == 0
    assert ledger.table_rows("Payments") == []
    assert ledger.table_rows("Exceptions") == []


def test_import_header_only_and_empty_reference_occurrences(tmp_path):
    # Reject an importer that fails on header-only files or collapses empty-reference occurrences.
    ledger = Ledger(archive=tmp_path)
    assert submit(ledger, HEADER) == []
    assert ledger.table_rows("Payments") == []
    assert ledger.table_rows("Exceptions") == []

    blank_refs = HEADER + b"01/12/2026,-5.00,,Transfer\n01/12/2026,-5.00,,Transfer\n"
    outcomes = submit(ledger, blank_refs)
    assert [o.status for o in outcomes] == ["bank_unmatched", "bank_unmatched"]
    assert outcomes[0].transaction_id != outcomes[1].transaction_id
    assert [row["occurrence"] for row in ledger.connection.execute(
        "SELECT occurrence FROM BankTransactions ORDER BY rowid"
    )] == [1, 2]
    before = snapshot(ledger)
    assert submit(ledger, blank_refs) == outcomes
    assert snapshot(ledger) == before
