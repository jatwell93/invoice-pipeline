"""Observable synthetic contracts for Step 3 statement processing."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging

import pytest

from pipeline.documents import ExtractionResult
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


def test_reconciled_requires_unique_exact_reference_and_cents():
    result = reconcile([_line("L1", "INV-1", 1000)], [_invoice("I1", "INV1", 1000)], **PERIOD)
    assert [(item.statement_line_id, item.invoice_id, item.flag) for item in result] == [("L1", "I1", StatementFlag.RECONCILED)]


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
