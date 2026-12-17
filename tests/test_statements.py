"""Observable synthetic contracts for Step 3 statement processing."""

from __future__ import annotations

import logging
from contextlib import closing
from datetime import date
from decimal import Decimal

import pytest
from payrun_helpers import add_invoice, add_payment

from pipeline.documents import ExtractionResult
from pipeline.evidence import Evidence, Resolution, resolve_evidence
from pipeline.ledger import Ledger
from pipeline.statements import StatementFlag, reconcile, statement_balance

PERIOD = {"entity_id": "E1", "supplier_id": "S1", "period_start": "2026-01-01", "period_end": "2026-01-31"}


def _line(identifier: str, reference: str, cents: int, role: str = "debit") -> dict:
    return {"id": identifier, "reference": reference, "amount_cents": cents, "role": role}


def _invoice(identifier: str, reference: str, cents: int, *, invoice_date: str = "2026-01-15", document_type: str = "invoice") -> dict:
    return {"id": identifier, "entity_id": "E1", "supplier_id": "S1", "invoice_number": reference, "invoice_date": invoice_date, "total_cents": cents, "document_type": document_type}


def _statement(*, lines: list[dict], supplier_id: str | None = "S1") -> ExtractionResult:
    fields = {
        "entity_id": "E1", "supplier_id": supplier_id, "statement_number": "ST-1",
        "period_start": date(2026, 1, 1), "period_end": date(2026, 1, 31),
        "opening_balance": Decimal("20.00"), "new_charges": Decimal("15.00"),
        "credits": Decimal("3.00"), "payments": Decimal("2.00"),
        "closing_balance": Decimal("30.00"), "lines": lines,
    }
    return ExtractionResult(True, "statement", fields, {})


def statement_target(ledger, number, cents):
    return add_invoice(ledger, number, cents, date(2026, 1, 15), entity="E1", supplier="S1")


def match_statement(ledger, ref="st1", cents=3000):
    return resolve_evidence(ledger.connection, Evidence("S1", cents, None, ref))


def test_evidence_uses_current_debits_once_and_obeys_tier_order(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        lines = [_line("1", "INV-1", 1000), _line("2", "inv1", 1000),
                 _line("3", "INV2", 2000), _line("4", "P", 500, "payment"),
                 _line("5", "C", 100, "credit")]
        ledger.process(_statement(lines=lines), b"early statement")
        first = statement_target(ledger, "INV1", 1000)
        assert match_statement(ledger) == Resolution("evidence_unmatched")
        second = statement_target(ledger, "INV-2", 2000)
        statement_target(ledger, "OTHER", 4000)
        expected = Resolution(allocations=((first, 1000), (second, 2000)))
        assert match_statement(ledger) == match_statement(ledger, None) == expected
        exact = statement_target(ledger, "EXACT", 3000)
        assert match_statement(ledger, None) == Resolution(allocations=((exact, 3000),))
        assert match_statement(ledger) == expected
        assert match_statement(ledger, cents=3100) == Resolution(
            "evidence_conflict", dispute_ids=(first, second),
        )
        add_payment(ledger, first, 1000, "owner-evidenced")
        assert match_statement(ledger) == Resolution("evidence_duplicate")
        add_payment(ledger, second, 100, "bank-confirmed")
        assert match_statement(ledger, cents=3100) == Resolution("evidence_unmatched")


@pytest.mark.parametrize("extra", ["missing", "protected", "mismatch", "short"])
def test_statement_cannot_drop_a_debit_or_force_coverage(tmp_path, extra):
    with closing(Ledger(archive=tmp_path)) as ledger:
        statement_target(ledger, "A", 1000)
        statement_target(ledger, "B", 2000)
        lines = [_line("1", "A", 1000), _line("2", "B", 2000)]
        if extra == "short":
            lines.pop()
        elif extra == "mismatch":
            lines[0]["amount_cents"] = 999
        else:
            lines.append(_line("3", "X", 500))
            if extra == "protected":
                add_payment(ledger, statement_target(ledger, "X", 500), 500, "bank-confirmed")
        ledger.process(_statement(lines=lines), b"incomplete")
        assert match_statement(ledger) == Resolution("evidence_unmatched")
        assert match_statement(ledger, None) == Resolution("evidence_unmatched")


def test_repeated_claim_requires_reference_before_statement_match(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        old = statement_target(ledger, "OLD", 3000)
        add_payment(ledger, old, 3000, "owner-evidenced")
        first = statement_target(ledger, "A", 1000)
        second = statement_target(ledger, "B", 2000)
        statement = _statement(lines=[_line("1", "A", 1000), _line("2", "B", 2000)])
        ledger.process(statement, b"new statement")
        assert match_statement(ledger, None) == Resolution("evidence_duplicate")
        assert match_statement(ledger, "ST-1") == Resolution(allocations=((first, 1000), (second, 2000)))


def test_statement_tie_stops_before_supplier_sum(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        first = statement_target(ledger, "A", 1000)
        second = statement_target(ledger, "B", 2000)
        for number in ("S1", "S2"):
            statement = _statement(lines=[_line("1", "A", 1000), _line("2", "B", 2000)])
            statement.fields["statement_number"] = number
            ledger.process(statement, number.encode())
        assert match_statement(ledger, None) == Resolution("evidence_ambiguous")
        assert match_statement(ledger, "S-2") == Resolution(allocations=((first, 1000), (second, 2000)))


def _credit_note() -> ExtractionResult:
    fields = {
        "entity_id": "E1", "supplier_id": "S1", "invoice_number": "CN-1", "ref_invoice": "INV-1",
        "invoice_date": date(2026, 1, 5), "ex_gst": Decimal("-3.00"), "gst": Decimal("0.00"), "inc_gst": Decimal("-3.00"),
    }
    return ExtractionResult(True, "credit_note", fields, {})


def test_statement_header_and_all_lines_persist_in_order(tmp_path):
    ledger = Ledger(":memory:", tmp_path)
    result = ledger.process(_statement(lines=[
        {"reference": "INV-2", "date": date(2026, 1, 2), "amount": Decimal("5.00"), "role": "debit"},
        {"reference": "CR-1", "date": date(2026, 1, 3), "amount": Decimal("3.00"), "role": "credit"},
        {"reference": "PAY-1", "date": date(2026, 1, 4), "amount": Decimal("2.00"), "role": "payment"},
    ]), b"synthetic statement", source_identity="statement-1")
    assert result.state == "non_ledger"
    header = ledger.table_rows("Statements")[0]
    lines = ledger.table_rows("StatementLines")
    assert (header["opening_balance_cents"], header["new_charges_cents"], header["credits_cents"], header["payments_cents"], header["closing_balance_cents"]) == (2000, 1500, 300, 200, 3000)
    assert [row["line_order"] for row in lines] == [0, 1, 2]
    assert [row["role"] for row in lines] == ["debit", "credit", "payment"]
    assert [row["amount_cents"] for row in lines] == [500, 300, 200]
    assert all(row["statement_id"] == header["id"] for row in lines)


def test_statement_replay_is_idempotent(tmp_path):
    ledger = Ledger(":memory:", tmp_path)
    statement = _statement(lines=[{"reference": "INV-1", "amount": Decimal("15.00"), "role": "debit"}])
    first = ledger.process(statement, b"same bytes", source_identity="same-source")
    second = ledger.process(statement, b"same bytes", source_identity="same-source")
    assert first.document_id == second.document_id
    assert len(ledger.table_rows("Statements")) == 1
    assert len(ledger.table_rows("StatementLines")) == 1
    assert len(ledger.table_rows("StatementBalanceResults")) == 1
    assert len(ledger.table_rows("StatementReconciliations")) == 1


def test_credit_line_reconciles_with_ledgered_credit_note(tmp_path):
    ledger = Ledger(":memory:", tmp_path)
    ledger.process(_credit_note(), b"credit note", source_identity="credit-1")
    ledger.process(_statement(lines=[{"reference": "CN-1", "amount": Decimal("-3.00"), "role": "credit"}]), b"statement", source_identity="statement-1")
    reconciliations = ledger.table_rows("StatementReconciliations")
    assert [row["flag"] for row in reconciliations] == [StatementFlag.RECONCILED.value]
    assert reconciliations[0]["statement_line_id"] == ledger.table_rows("StatementLines")[0]["id"]
    assert reconciliations[0]["invoice_id"] == ledger.table_rows("Invoices")[0]["id"]


def test_reconciled_requires_unique_exact_reference_and_cents():
    result = reconcile([_line("L1", "INV-1", 1000)], [_invoice("I1", "INV1", 1000)], **PERIOD)
    assert [(item.statement_line_id, item.invoice_id, item.flag) for item in result] == [("L1", "I1", StatementFlag.RECONCILED)]


@pytest.mark.parametrize(
    ("line", "invoices", "expected"),
    [
        (_line("L1", "INV-1", 1000), [_invoice("I1", "INV-1", 1000), _invoice("C1", "INV-1", -1000, document_type="credit_note")], [("L1", "I1", StatementFlag.RECONCILED), (None, "C1", StatementFlag.DIRECT)]),
        (_line("L1", "CR-1", 1000, "credit"), [_invoice("C1", "CR-1", -1000, document_type="credit_note"), _invoice("I1", "CR-1", 1000)], [("L1", "C1", StatementFlag.RECONCILED), (None, "I1", StatementFlag.DIRECT)]),
    ],
)
def test_credit_and_invoice_sides_match_separately(line, invoices, expected):
    assert [(item.statement_line_id, item.invoice_id, item.flag) for item in reconcile([line], invoices, **PERIOD)] == expected


def test_negative_amount_line_reconciles_with_credit_note():
    result = reconcile([_line("L1", "CR-1", -1000)], [_invoice("C1", "CR-1", -1000, document_type="credit_note")], **PERIOD)
    assert [(item.statement_line_id, item.invoice_id, item.flag) for item in result] == [("L1", "C1", StatementFlag.RECONCILED)]


def test_invoice_direct_from_supplier_is_ledger_side_only():
    result = reconcile([], [_invoice("I1", "INV-1", 1000)], **PERIOD)
    assert len(result) == 1
    assert result[0].statement_line_id is None
    assert result[0].invoice_id == "I1"
    assert result[0].flag is StatementFlag.DIRECT


def test_payment_line_is_excluded_from_invoice_reconciliation():
    result = reconcile([_line("P1", "INV-1", 1000, "payment")], [_invoice("I1", "INV-1", 1000)], **PERIOD)
    assert [(item.statement_line_id, item.invoice_id, item.flag) for item in result] == [(None, "I1", StatementFlag.DIRECT)]


def test_missing_invoice_is_unmatched_positive_statement_line():
    result = reconcile([_line("L1", "INV-1", 1000)], [], **PERIOD)
    assert len(result) == 1
    assert result[0].flag is StatementFlag.MISSING
    assert result[0].statement_line_id == "L1"


def test_possible_credit_precedes_missing_invoice():
    result = reconcile([_line("L1", "CR-1", 500, "credit")], [], **PERIOD)
    assert [item.flag for item in result] == [StatementFlag.CREDIT]


def test_possible_duplicate_precedes_exact_credit_and_missing_rules():
    lines = [_line("L1", "CR-1", 500, "credit"), _line("L2", "CR-1", 500, "credit")]
    invoices = [_invoice("I1", "CR-1", 500, document_type="credit_note")]
    result = reconcile(lines, invoices, **PERIOD)
    assert {item.flag for item in result} == {StatementFlag.DUPLICATE}
    assert not any(item.flag in {StatementFlag.CREDIT, StatementFlag.MISSING, StatementFlag.RECONCILED} for item in result)


def test_same_number_different_amount_does_not_reconcile():
    result = reconcile([_line("L1", "INV-1", 1000)], [_invoice("I1", "INV-1", 1001)], **PERIOD)
    by_flag = {item.flag: item for item in result}
    assert set(by_flag) == {StatementFlag.MISSING, StatementFlag.DIRECT}
    assert by_flag[StatementFlag.MISSING].reason_code == "amount_mismatch"
    assert by_flag[StatementFlag.MISSING].invoice_amount_cents == 1001


def test_out_of_period_invoice_is_not_direct_supplier_for_statement():
    result = reconcile([], [_invoice("I1", "INV-1", 1000, invoice_date="2026-02-01")], **PERIOD)
    assert result == ()


def test_insufficient_scope_becomes_exception_not_flag():
    with pytest.raises(ValueError, match="insufficient_statement_scope"):
        reconcile([_line("L1", "INV-1", 1000)], [], entity_id="E1", supplier_id=None, period_start="2026-01-01", period_end="2026-01-31")


def test_balance_tolerance_boundaries():
    assert [statement_balance(1000, 500, 100, 200, closing).balanced for closing in (1202, 1201, 1200, 1199, 1198)] == [False, True, True, True, False]


def test_balance_signs_and_zero_components():
    result = statement_balance(-100, 500, 0, 200, 200)
    assert result.calculated_closing_cents == 200
    assert result.difference_cents == 0
    assert result.balanced is True


def test_missing_balance_component_is_not_zero():
    result = statement_balance(None, 500, 0, 200, 300)
    assert result.calculated_closing_cents is None
    assert result.balanced is None
    assert result.reason_code == "missing_balance_component"


def test_statement_logs_exclude_document_content(tmp_path, caplog):
    canary_payload = "SYNTHETIC-CONTENT-MUST-NOT-LOG"
    ledger = Ledger(":memory:", tmp_path)
    with caplog.at_level(logging.DEBUG):
        ledger.process(_statement(lines=[{"reference": "INV-1", "amount": Decimal("15.00"), "role": "debit"}]), canary_payload.encode(), source_identity="safe-source-id")
    assert canary_payload not in caplog.text
