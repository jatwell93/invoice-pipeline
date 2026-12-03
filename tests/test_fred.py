"""Observable synthetic contracts for Step 3 Fred comparison."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import logging

from pipeline.documents import ExtractionResult
from pipeline.fred import FredReason, compare_fred, strip_trailing_split_suffix
from pipeline.ledger import Ledger


RUN_DATE = date(2026, 1, 25)


def _fred(identifier: str, reference: str, cents: int, *, supplier: str = "S1", role: str = "debit") -> dict:
    return {"id": identifier, "supplier_id": supplier, "invoice_number": reference, "amount_cents": cents, "role": role}


def _invoice(identifier: str, reference: str, cents: int, *, supplier: str = "S1", invoice_date: object = "2026-01-15", received_date: object = "2026-01-15", document_type: str = "invoice", due_date: object = None) -> dict:
    return {"id": identifier, "supplier_id": supplier, "invoice_number": reference, "total_cents": cents, "invoice_date": invoice_date, "received_date": received_date, "due_date": due_date, "document_type": document_type}


def _compare(fred=(), invoices=()):
    return compare_fred(fred, invoices, year=2026, month=1, report_run_date=RUN_DATE)


def _reason_for_fred(results, identifier: str):
    return next(item.reason for item in results if identifier in item.fred_line_ids)


def test_invoice_date_defines_month_not_due_or_received_date():
    rows = [
        _invoice("in", "IN", 100, invoice_date="2026-01-15", due_date="2026-02-15", received_date="2026-02-01"),
        _invoice("out", "OUT", 100, invoice_date="2025-12-31", due_date="2026-01-15", received_date="2026-01-10"),
    ]
    results = _compare([_fred("f-in", "IN", 100), _fred("f-out", "OUT", 100)], rows)
    assert _reason_for_fred(results, "f-in") is FredReason.NOT_YET_RECEIVED
    assert _reason_for_fred(results, "f-out") is FredReason.MISSING_INVOICE


def test_month_cutoff_includes_last_day_and_excludes_next_day():
    rows = [_invoice("last", "LAST", 100, invoice_date="2026-01-31"), _invoice("next", "NEXT", 100, invoice_date="2026-02-01")]
    results = _compare([_fred("f-last", "LAST", 100), _fred("f-next", "NEXT", 100)], rows)
    assert _reason_for_fred(results, "f-last") is None
    assert _reason_for_fred(results, "f-next") is FredReason.MISSING_INVOICE


def test_late_received_in_month_invoice_is_not_yet_received():
    results = _compare([_fred("f", "INV", 100)], [_invoice("i", "INV", 100, received_date="2026-01-26")])
    assert _reason_for_fred(results, "f") is FredReason.NOT_YET_RECEIVED


def test_late_received_precedes_amount_mismatch():
    results = _compare([_fred("f", "INV", 100)], [_invoice("i", "INV", 200, received_date="2026-01-26")])
    assert _reason_for_fred(results, "f") is FredReason.NOT_YET_RECEIVED


def test_invalid_invoice_date_is_unresolved():
    results = _compare([], [_invoice("i", "INV", 100, invoice_date="invalid", due_date="2026-01-15")])
    assert len(results) == 1
    assert results[0].reason is FredReason.UNRESOLVED
    assert results[0].invoice_ids == ("i",)


def test_exact_identifier_beats_suffix_normalized_match():
    results = _compare([_fred("f", "INV-2", 200)], [_invoice("exact", "INV-2", 200), _invoice("base", "INV", 200)])
    matched = next(item for item in results if "f" in item.fred_line_ids)
    assert matched.reason is None
    assert matched.invoice_ids == ("exact",)


def test_only_final_numeric_dash_suffix_is_normalized():
    assert strip_trailing_split_suffix("INV-2") == "INV"
    assert strip_trailing_split_suffix("INV-10") == "INV"
    assert strip_trailing_split_suffix("INV-2-A") == "INV-2-A"
    assert strip_trailing_split_suffix("INV-A") == "INV-A"
    assert strip_trailing_split_suffix("INV-") == "INV-"


def test_split_suffix_lines_sum_in_integer_cents():
    results = _compare([_fred("f1", "INV-1", 100), _fred("f2", "INV-2", 200)], [_invoice("i", "INV", 300)])
    grouped = next(item for item in results if item.fred_line_ids == ("f1", "f2"))
    assert grouped.reason is FredReason.SPLIT_LINE
    assert grouped.fred_cents == grouped.ledger_cents == 300


def test_ambiguous_suffix_candidates_are_possible_duplicate():
    results = _compare([_fred("f", "INV-1", 100)], [_invoice("i1", "INV", 100), _invoice("i2", "INV", 100)])
    assert _reason_for_fred(results, "f") is FredReason.POSSIBLE_DUPLICATE


def test_zero_fred_line_is_retained_and_matches_zero_ledger_row():
    results = _compare([_fred("f", "ZERO", 0)], [_invoice("i", "ZERO", 0)])
    match = next(item for item in results if "f" in item.fred_line_ids)
    assert match.reason is None
    assert match.fred_cents == match.ledger_cents == 0


def test_zero_fred_line_against_nonzero_is_amount_mismatch():
    results = _compare([_fred("f", "ZERO", 0)], [_invoice("i", "ZERO", 1)])
    assert _reason_for_fred(results, "f") is FredReason.AMOUNT_MISMATCH


def test_unmatched_zero_fred_line_remains_variance():
    results = _compare([_fred("f", "ZERO", 0)], [])
    item = next(item for item in results if "f" in item.fred_line_ids)
    assert item.reason is FredReason.MISSING_INVOICE
    assert item.fred_cents == 0


def test_variance_reason_precedence_table():
    results = _compare(
        [_fred("duplicate", "DUP", 100), _fred("supplier", "SUP", 100, supplier="S1"), _fred("credit", "CR", 100, role="credit"), _fred("amount", "AMT", 100)],
        [_invoice("d1", "DUP", 100), _invoice("d2", "DUP", 100), _invoice("s", "SUP", 100, supplier="S2"), _invoice("c", "CR", 100, document_type="invoice"), _invoice("a", "AMT", 101)],
    )
    assert [_reason_for_fred(results, key) for key in ("duplicate", "supplier", "credit", "amount")] == [FredReason.POSSIBLE_DUPLICATE, FredReason.SUPPLIER_MISMATCH, FredReason.CREDIT_MISMATCH, FredReason.AMOUNT_MISMATCH]


def test_each_plan_reason_code_is_emitted():
    reasons = set()
    reasons.update(item.reason for item in _compare([_fred("missing", "MISS", 10)], []))
    reasons.update(item.reason for item in _compare([_fred("late", "LATE", 10)], [_invoice("late-i", "LATE", 10, received_date="2026-01-26")]))
    reasons.update(item.reason for item in _compare([_fred("amount", "AMT", 10)], [_invoice("amount-i", "AMT", 11)]))
    reasons.update(item.reason for item in _compare([_fred("credit", "CR", 10, role="credit")], [_invoice("credit-i", "CR", 10)]))
    reasons.update(item.reason for item in _compare([_fred("dup", "DUP", 10)], [_invoice("d1", "DUP", 10), _invoice("d2", "DUP", 10)]))
    reasons.update(item.reason for item in _compare([_fred("supplier", "SUP", 10)], [_invoice("s", "SUP", 10, supplier="S2")]))
    reasons.update(item.reason for item in _compare([_fred("split", "SPLIT-1", 10)], [_invoice("split-i", "SPLIT", 10)]))
    reasons.update(item.reason for item in _compare([], [_invoice("bad", "BAD", 10, invoice_date=None)]))
    assert {reason for reason in reasons if reason is not None} == set(FredReason)


def test_clean_match_has_no_variance_reason():
    results = _compare([_fred("f", "INV", 100)], [_invoice("i", "INV", 100)])
    assert len(results) == 1
    assert results[0].reason is None


def test_fred_replay_is_idempotent(tmp_path):
    ledger = Ledger(":memory:", tmp_path)
    invoice = ExtractionResult(True, "invoice", {"entity_id": "E1", "supplier_id": "S1", "invoice_number": "INV", "invoice_date": date(2026, 1, 15), "inc_gst": Decimal("1.00")}, {})
    ledger.process(invoice, b"invoice", source_identity="invoice-source")
    lines = [_fred("f", "INV", 100)]
    first = ledger.record_fred_comparison(run_identity="fred-2026-01", year=2026, month=1, report_run_date=RUN_DATE, fred_lines=lines)
    second = ledger.record_fred_comparison(run_identity="fred-2026-01", year=2026, month=1, report_run_date=RUN_DATE, fred_lines=lines)
    assert first == second
    assert len(ledger.table_rows("FredRuns")) == 1
    assert len(ledger.table_rows("FredVariances")) == 1


def test_fred_logs_exclude_document_content(tmp_path, caplog):
    canary_payload = "SYNTHETIC-FRED-CONTENT-MUST-NOT-LOG"
    ledger = Ledger(":memory:", tmp_path)
    with caplog.at_level(logging.DEBUG):
        ledger.record_fred_comparison(run_identity="safe-run-id", year=2026, month=1, report_run_date=RUN_DATE, fred_lines=[_fred("safe-line-id", canary_payload, 0)])
    assert canary_payload not in caplog.text
