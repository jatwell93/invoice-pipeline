"""Settlement scenarios using synthetic bytes in the assumed NAB format."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from decimal import Decimal
from threading import Barrier

import pytest

from pipeline.bank import allocate_selected, import_nab_csv
from pipeline.documents import ExtractionResult
from pipeline.ledger import Ledger


@pytest.fixture
def open_ledger(tmp_path):
    def open_local_ledger():
        return closing(Ledger(tmp_path / "ledger.sqlite", archive=tmp_path / "archive"))

    return open_local_ledger


def add_invoice(ledger, reference, cents, *, entity="store-a", supplier="supplier-a", **changes):
    total = Decimal(cents).scaleb(-2)
    fields = {
        "entity": entity,
        "entity_id": entity,
        "supplier": supplier,
        "supplier_id": supplier,
        "invoice_number": reference,
        "invoice_date": date(2026, 1, 1),
        "ex_gst": total,
        "gst": Decimal(0),
        "inc_gst": total,
        "currency": "AUD",
    }
    fields.update(changes)
    source = f"{entity}/{supplier}/{reference}"
    result = ledger.process(ExtractionResult(True, "invoice", fields, {}), source.encode())
    assert result.state == "ledgered"
    return ledger.connection.execute(
        "SELECT id FROM Invoices WHERE document_id = ?", (result.document_id,)
    ).fetchone()["id"]


def import_transfer(ledger, *, reference="INV-100", amount="-123.45", day=15):
    data = f"Date,Amount,Reference,Type\n{day:02d}/01/2026,{amount},{reference},Transfer\n".encode()
    [outcome] = import_nab_csv(ledger, data, account_alias="account-a", entity_id="store-a")
    return outcome


def allocations(ledger):
    return {
        row["invoice_id"]: row["amount_cents"] for row in ledger.table_rows("PaymentAllocations")
    }


def test_import_replay_after_new_exact_candidate(open_ledger):
    header = b"Date,Amount,Reference,Type\n"
    transfer = b"15/01/2026,-123.45,INV-100,Transfer\n"
    pair = header + transfer * 2
    copy = header + transfer
    with open_ledger() as ledger:
        original_pair = import_nab_csv(ledger, pair, account_alias="account-a", entity_id="store-a")
        original_copy = import_nab_csv(ledger, copy, account_alias="account-b", entity_id="store-b")
        original_outcomes = original_pair + original_copy
        assert len({outcome.transaction_id for outcome in original_outcomes}) == 3
        assert [outcome.status for outcome in original_outcomes] == ["bank_unmatched"] * 3
        occurrences = ledger.connection.execute(
            "SELECT account_alias, occurrence FROM BankTransactions ORDER BY account_alias, occurrence"
        )
        assert [tuple(row) for row in occurrences] == [("account-a", 1), ("account-a", 2), ("account-b", 1)]
        payment_ids = [row["id"] for row in ledger.table_rows("Payments")]
        exception_ids = [row["id"] for row in ledger.table_rows("Exceptions")]
        assert len(payment_ids) == len(exception_ids) == 3
        add_invoice(ledger, "INV-100", 12345)
        add_invoice(ledger, "INV-100", 12345, entity="store-b")

    with open_ledger() as ledger:
        assert import_nab_csv(ledger, pair, account_alias="account-a", entity_id="store-a") == original_pair
        assert import_nab_csv(ledger, copy, account_alias="account-b", entity_id="store-b") == original_copy
        assert [row["id"] for row in ledger.table_rows("Payments")] == payment_ids
        assert [row["id"] for row in ledger.table_rows("Exceptions")] == exception_ids
        assert ledger.table_rows("PaymentAllocations") == []


def test_exact_match_uses_whole_normalized_reference_and_exact_outstanding_cents(open_ledger):
    with open_ledger() as ledger:
        invoice_id = add_invoice(ledger, "INV-100", 12345)
        add_invoice(ledger, "INV-100", 12345, entity="store-b")
        assert import_transfer(ledger, reference="inv 100").status == "allocated"

    with open_ledger() as ledger:
        assert allocations(ledger) == {invoice_id: 12345}
        [payment] = ledger.table_rows("Payments")
        assert payment["amount_cents"] == 12345
        assert payment["payment_state"] == "bank-confirmed"
        assert ledger.table_rows("Exceptions") == []


@pytest.mark.parametrize(
    ("reference", "amount", "multiple", "expected"),
    [
        ("INV-100", "-123.44", False, "bank_unmatched"),
        ("INV-10", "-123.45", False, "bank_unmatched"),
        ("INV-100", "-123.45", True, "bank_ambiguous"),
    ],
)
def test_exact_match_parks_refused_rows(open_ledger, reference, amount, multiple, expected):
    with open_ledger() as ledger:
        add_invoice(ledger, "INV-100", 12345)
        if multiple:
            add_invoice(ledger, "INV-100", 12345, supplier="supplier-b")
        outcome = import_transfer(ledger, reference=reference, amount=amount)
        assert outcome.status == expected

    with open_ledger() as ledger:
        assert allocations(ledger) == {}
        [exception] = ledger.table_rows("Exceptions")
        assert exception["category"] == expected
        assert exception["state"] == "open"


def test_exact_match_uses_balance_after_legacy_allocation(open_ledger):
    with open_ledger() as ledger:
        invoice = add_invoice(ledger, "INV-100", 12345)
        legacy_payment = ledger.create_payment(payment_identity="legacy-payment", amount_cents=2345)
        legacy_allocation = ledger.allocate_payment(legacy_payment, invoice, amount_cents=2345)
        add_invoice(ledger, "INV-100", 10000, supplier="supplier-b", review_state="disputed")
        add_invoice(ledger, "INV-100", 10000, supplier="supplier-c", currency="USD")
        assert import_transfer(ledger).status == "bank_unmatched"
        assert import_transfer(ledger, amount="-100.00").status == "allocated"

    with open_ledger() as ledger:
        earlier, settlement = ledger.table_rows("PaymentAllocations")
        assert earlier["id"] == legacy_allocation
        assert (settlement["invoice_id"], settlement["amount_cents"]) == (invoice, 10000)


def test_selection_settles_and_resolves_exception_with_idempotent_replay(open_ledger):
    with open_ledger() as ledger:
        first = add_invoice(ledger, "COMBO-1", 4000)
        second = add_invoice(ledger, "COMBO-2", 6000)
        other = add_invoice(ledger, "COMBO-3", 6000)
        imported = import_transfer(ledger, amount="-100.00", reference="COMBO")
        assert imported.status == "bank_unmatched"
        [original_exception] = ledger.table_rows("Exceptions")

        assert allocate_selected(ledger, imported.transaction_id, [first, second]).status == "allocated"
        original_allocations = [dict(row) for row in ledger.table_rows("PaymentAllocations")]

    with open_ledger() as ledger:
        assert allocate_selected(ledger, imported.transaction_id, [second, first]).status == "allocated"
        refused = allocate_selected(ledger, imported.transaction_id, [first, other])
        assert refused.status.startswith("bank_selection_")
        assert allocate_selected(ledger, imported.transaction_id, [other, first]) == refused
        assert [dict(row) for row in ledger.table_rows("PaymentAllocations")] == original_allocations
        assert allocations(ledger) == {first: 4000, second: 6000}
        assert import_transfer(ledger, amount="-100.00", reference="COMBO").status == "allocated"
        resolved, conflict = ledger.table_rows("Exceptions")
        assert resolved["id"] == original_exception["id"]
        assert resolved["state"] == "resolved"
        assert conflict["category"] == refused.status
        assert conflict["state"] == "open"


@pytest.mark.parametrize("scenario", ["duplicate", "foreign", "mixed_supplier", "short", "stale"])
def test_selection_refusal_leaves_all_balances_intact(open_ledger, scenario):
    with open_ledger() as ledger:
        first = add_invoice(ledger, "COMBO-1", 4000)
        second = add_invoice(
            ledger, "COMBO-2", 5999 if scenario == "short" else 6000,
            entity="store-b" if scenario == "foreign" else "store-a",
            supplier="supplier-b" if scenario == "mixed_supplier" else "supplier-a",
        )
        imported = import_transfer(ledger, amount="-100.00", reference="COMBO")
        if scenario == "stale":
            assert import_transfer(ledger, amount="-60.00", reference="COMBO-2").status == "allocated"
        prior_allocations = allocations(ledger)
        selection = [first, first if scenario == "duplicate" else second]
        refused = allocate_selected(ledger, imported.transaction_id, selection)
        assert refused.status.startswith("bank_selection_")

    with open_ledger() as ledger:
        assert allocations(ledger) == prior_allocations
        assert any(
            row["state"] == "open" and row["category"] == refused.status
            for row in ledger.table_rows("Exceptions")
        )


def test_selection_rolls_back_after_first_allocation_then_retries(open_ledger):
    with open_ledger() as ledger:
        first = add_invoice(ledger, "COMBO-1", 4000)
        second = add_invoice(ledger, "COMBO-2", 6000)
        imported = import_transfer(ledger, amount="-100.00", reference="COMBO")
        ledger.connection.execute("""
            CREATE TRIGGER interrupt_selection BEFORE INSERT ON PaymentAllocations
            WHEN EXISTS (SELECT 1 FROM PaymentAllocations WHERE payment_id = NEW.payment_id)
            BEGIN
                SELECT RAISE(ABORT, 'synthetic interruption');
            END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="synthetic interruption"):
            allocate_selected(ledger, imported.transaction_id, [first, second])

    with open_ledger() as ledger:
        assert allocations(ledger) == {}
        [exception] = ledger.table_rows("Exceptions")
        assert exception["state"] == "open"
        ledger.connection.execute("DROP TRIGGER interrupt_selection")
        assert allocate_selected(ledger, imported.transaction_id, [first, second]).status == "allocated"

    with open_ledger() as ledger:
        assert allocations(ledger) == {first: 4000, second: 6000}
        assert len(ledger.table_rows("PaymentAllocations")) == 2


def test_selection_rejects_payment_already_allocated_outside_bank(open_ledger):
    with open_ledger() as ledger:
        first = add_invoice(ledger, "COMBO-1", 4000)
        second = add_invoice(ledger, "COMBO-2", 6000)
        other = add_invoice(ledger, "COMBO-3", 1000)
        imported = import_transfer(ledger, amount="-100.00", reference="COMBO")
        [payment] = ledger.table_rows("Payments")
        allocation_id = ledger.allocate_payment(payment["id"], other, amount_cents=1000)

    with open_ledger() as ledger:
        refused = allocate_selected(ledger, imported.transaction_id, [first, second])
        assert refused.status.startswith("bank_selection_")
        [unchanged] = ledger.table_rows("PaymentAllocations")
        assert (unchanged["id"], unchanged["invoice_id"], unchanged["amount_cents"]) == (
            allocation_id, other, 1000,
        )
        assert any(
            row["state"] == "open" and row["category"] == refused.status
            for row in ledger.table_rows("Exceptions")
        )


def test_exact_matches_on_separate_connections_cannot_spend_the_same_balance(open_ledger):
    with open_ledger() as ledger:
        invoice = add_invoice(ledger, "INV-100", 12345)

    start = Barrier(2)

    def import_on_own_connection(day):
        with open_ledger() as ledger:
            start.wait(timeout=10)
            return import_transfer(ledger, day=day).status

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(import_on_own_connection, (15, 16))) == ["allocated", "bank_unmatched"]

    with open_ledger() as ledger:
        assert allocations(ledger) == {invoice: 12345}
        assert len(ledger.table_rows("PaymentAllocations")) == 1
