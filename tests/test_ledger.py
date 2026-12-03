"""Synthetic ledger contracts for PLAN §8 Step 2."""

from __future__ import annotations

import logging
import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from pipeline.archive import ArchiveWriter
from pipeline.documents import ExceptionResult, ExtractionResult
from pipeline.ledger import CrashSimulation, Ledger, create_schema


def _invoice(**overrides) -> ExtractionResult:
    fields = {
        "entity": "Store A",
        "entity_id": "store-a",
        "supplier": "Acme Supplies",
        "supplier_id": "acme",
        "invoice_number": "INV-100",
        "invoice_date": date(2026, 1, 15),
        "due_date": date(2026, 2, 14),
        "ex_gst": Decimal("100.00"),
        "gst": Decimal("10.00"),
        "inc_gst": Decimal("110.00"),
        "currency": "AUD",
        "pack_id": "acme",
        "pack_version": 1,
        "confidence": 88,
        "confidence_band": "High",
        "confidence_reasons": "pack+abn",
    }
    fields.update(overrides)
    return ExtractionResult(True, "invoice", fields, {"path": "inv.pdf", "extraction_method": "pack"})


def _credit(**overrides) -> ExtractionResult:
    fields = {
        "entity": "Store A",
        "entity_id": "store-a",
        "supplier": "Acme Supplies",
        "supplier_id": "acme",
        "invoice_number": "CN-9",
        "ref_invoice": "INV-100",
        "invoice_date": date(2026, 1, 20),
        "ex_gst": Decimal("-50.00"),
        "gst": Decimal("-5.00"),
        "inc_gst": Decimal("-55.00"),
        "currency": "AUD",
        "pack_id": "acme",
        "pack_version": 1,
    }
    fields.update(overrides)
    return ExtractionResult(True, "credit_note", fields, {"path": "cn.pdf"})


def _statement(**overrides) -> ExtractionResult:
    fields = {
        "entity": "Store A",
        "entity_id": "store-a",
        "supplier": "Wholesaler",
        "supplier_id": "wh1",
        "statement_number": "ST-1",
        "statement_date": date(2026, 1, 31),
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 1, 31),
        "opening_balance": Decimal("10.00"),
        "closing_balance": Decimal("120.00"),
        "lines": (
            {"date": date(2026, 1, 5), "reference": "INV-1", "description": "goods", "amount": Decimal("110.00")},
        ),
    }
    fields.update(overrides)
    return ExtractionResult(True, "statement", fields, {"path": "st.pdf"})


def test_schema_tables_foreign_keys_indexes_and_constraints(tmp_path: Path) -> None:
    connection = sqlite3.connect(":memory:")
    create_schema(connection)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert {
        "Invoices",
        "Statements",
        "StatementLines",
        "Payments",
        "PaymentAllocations",
        "Exceptions",
        "Processing",
        "ProcessingEvents",
    } <= tables
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    indexes = {row[1] for row in connection.execute("PRAGMA index_list('Invoices')")}
    assert any("business_key" in name or name.startswith("sqlite_autoindex") for name in indexes)
    # FK enforcement: StatementLines require a statement
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO StatementLines(id, statement_id, line_order, created_at) VALUES ('l1','missing',0,'t')"
        )
        connection.commit()
    connection.close()


def test_invoice_and_credit_note_are_ledgered_in_integer_cents(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    inv = ledger.process(_invoice(), b"invoice-bytes", source_identity="a1", document_id="d1")
    cn = ledger.process(_credit(), b"credit-bytes", source_identity="a2", document_id="d2")
    assert inv.state == "ledgered"
    assert cn.state == "ledgered"
    invoices = ledger.table_rows("Invoices")
    assert len(invoices) == 2
    by_type = {row["document_type"]: row for row in invoices}
    assert by_type["invoice"]["total_cents"] == 11000
    assert by_type["credit_note"]["total_cents"] == -5500
    assert isinstance(by_type["invoice"]["total_cents"], int)
    ledger.close()


def test_statement_and_lines_preserve_order_and_exact_values(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    disposition = ledger.process(_statement(), b"statement-bytes", source_identity="s1", document_id="ds1")
    assert disposition.state == "non_ledger"
    statements = ledger.table_rows("Statements")
    lines = ledger.table_rows("StatementLines")
    assert len(statements) == 1
    assert statements[0]["opening_balance_cents"] == 1000
    assert statements[0]["closing_balance_cents"] == 12000
    assert len(lines) == 1
    assert lines[0]["line_order"] == 0
    assert lines[0]["amount_cents"] == 11000
    ledger.close()


def test_rejected_statement_leaves_no_statement_rows(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    broken = _statement(lines=(
        {"date": date(2026, 1, 5), "reference": "INV-1", "description": "goods", "amount": Decimal("110.00")},
        {"date": date(2026, 1, 6), "reference": "INV-2", "description": "goods"},
    ))
    disposition = ledger.process(broken, b"statement-bytes", source_identity="s2", document_id="ds2")
    assert (disposition.state, disposition.category) == ("exception", "money_missing")
    assert ledger.table_rows("Statements") == []
    assert ledger.table_rows("StatementLines") == []
    ledger.close()


def test_payment_allocation_is_exact_unique_and_referential(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    ledger.process(_invoice(), b"inv", source_identity="p-src", document_id="dp1")
    invoice_id = ledger.table_rows("Invoices")[0]["id"]
    payment_id = ledger.create_payment(Decimal("110.00"), payment_identity="pay-1")
    allocation_id = ledger.allocate_payment(payment_id, invoice_id, Decimal("110.00"))
    assert allocation_id
    assert ledger.table_rows("PaymentAllocations")[0]["amount_cents"] == 11000
    with pytest.raises(sqlite3.IntegrityError):
        ledger.allocate_payment(payment_id, invoice_id, amount_cents=1)
    with pytest.raises(sqlite3.IntegrityError):
        ledger.allocate_payment(payment_id, "missing-invoice", amount_cents=1)
    ledger.close()


def test_non_ledger_disposition(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    result = ExtractionResult(True, "remittance", {}, {"path": "rem.pdf"})
    disposition = ledger.process(result, b"remit", source_identity="r1", document_id="dr1")
    assert disposition.state == "non_ledger"
    assert ledger.table_rows("Invoices") == []
    assert ledger.table_rows("Exceptions") == []
    ledger.close()


def test_exception_disposition_is_safe(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    result = ExtractionResult(
        False,
        "invoice",
        {"invoice_number": "SECRET-TEXT-SHOULD-NOT-LOG"},
        {"path": "bad.pdf"},
        exceptions=[ExceptionResult("validation_failed", "rail failed")],
    )
    with caplog.at_level(logging.WARNING):
        disposition = ledger.process(result, b"bad-bytes", source_identity="e1", document_id="de1")
    assert disposition.state == "exception"
    rows = ledger.table_rows("Exceptions")
    assert len(rows) == 1
    assert rows[0]["category"] == "validation_failed"
    assert "SECRET" not in rows[0]["detail"]
    assert "SECRET" not in caplog.text
    assert "bad-bytes" not in caplog.text
    ledger.close()


def test_processing_state_transition_order(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    disposition = ledger.process(_invoice(), b"ordered", source_identity="o1", document_id="do1")
    assert disposition.state == "ledgered"
    assert ledger.state_history("do1") == ["discovered", "archived", "ledgered"]
    ledger.close()


def test_retryable_failure_recovers_from_archive_after_restart(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    db_path = tmp_path / "ledger.db"
    archive = ArchiveWriter(archive_root)
    entry = archive.write(b"recover-me")
    fields_json = (
        '{"entity":"Store A","entity_id":"store-a","supplier":"Acme","supplier_id":"acme",'
        '"invoice_number":"INV-R","invoice_date":"2026-01-01","ex_gst":{"__decimal__":"10.00"},'
        '"gst":{"__decimal__":"1.00"},"inc_gst":{"__decimal__":"11.00"}}'
    )
    connection = sqlite3.connect(db_path)
    create_schema(connection)
    connection.execute(
        """INSERT INTO Processing(document_id, source_identity, content_hash, archive_reference,
           kind, accepted, fields_json, provenance_json, exceptions_json, state, attempts, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'invoice', 1, ?, '{}', '[]', 'retryable_failure', 1, 't', 't')""",
        ("dr", "sid", entry.content_hash, entry.reference, fields_json),
    )
    connection.commit()
    connection.close()

    ledger = Ledger(db_path, archive=archive_root)
    recovered = ledger.recover()
    assert len(recovered) == 1
    assert recovered[0].state == "ledgered"
    assert ledger.table_rows("Invoices")[0]["total_cents"] == 1100
    ledger.close()


def _unwritable_archive(tmp_path: Path) -> Path:
    """An archive root that is a regular file, so every archive write fails."""
    root = tmp_path / "unwritable-archive"
    root.write_bytes(b"not a directory")
    return root


def test_failed_archive_write_is_retried_on_resubmission(tmp_path: Path) -> None:
    db_path = tmp_path / "retry.db"
    ledger = Ledger(db_path, archive=_unwritable_archive(tmp_path))
    first = ledger.process(_invoice(), b"retry-me", source_identity="rw1", document_id="drw1")
    assert (first.state, first.category) == ("retryable_failure", "archive_write_failed")
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    disposition = restarted.process(_invoice(), b"retry-me", source_identity="rw1", document_id="drw1")
    assert disposition.state == "ledgered"
    assert restarted.archive.read(disposition.archive_reference) == b"retry-me"
    assert restarted.state_history("drw1") == ["discovered", "retryable_failure", "archived", "ledgered"]
    assert len(restarted.table_rows("Invoices")) == 1
    restarted.close()


def test_retried_record_recovers_after_a_crash_following_its_archive_write(tmp_path: Path) -> None:
    db_path = tmp_path / "crash-on-retry.db"
    ledger = Ledger(db_path, archive=_unwritable_archive(tmp_path))
    ledger.process(_invoice(), b"retry-me", source_identity="rw2", document_id="drw2")
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    with pytest.raises(CrashSimulation):
        restarted.process(_invoice(), b"retry-me", source_identity="rw2", document_id="drw2", simulate_crash_after_archive=True)
    assert [item.state for item in restarted.recover()] == ["ledgered"]
    assert len(restarted.table_rows("Invoices")) == 1
    restarted.close()


def test_unarchived_record_rejects_resubmission_with_different_bytes(tmp_path: Path) -> None:
    db_path = tmp_path / "changed.db"
    ledger = Ledger(db_path, archive=_unwritable_archive(tmp_path))
    ledger.process(_invoice(), b"original-bytes", source_identity="rc1", document_id="drc1")
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    disposition = restarted.process(_invoice(), b"changed-bytes", source_identity="rc1", document_id="drc1")
    assert (disposition.state, disposition.category) == ("exception", "source_identity_changed")
    assert restarted.table_rows("Invoices") == []
    assert not (tmp_path / "archive").exists()
    restarted.close()


def test_discovered_record_is_completed_on_resubmission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "discovered.db"
    ledger = Ledger(db_path, archive=tmp_path / "archive")

    def crash_before_archive(*args, **kwargs):
        raise CrashSimulation("crash_before_archive")

    monkeypatch.setattr(ledger.archive, "write", crash_before_archive)
    with pytest.raises(CrashSimulation):
        ledger.process(_invoice(), b"interrupted", source_identity="dv1", document_id="ddv1")
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    disposition = restarted.process(_invoice(), b"interrupted", source_identity="dv1", document_id="ddv1")
    assert disposition.state == "ledgered"
    assert restarted.state_history("ddv1") == ["discovered", "archived", "ledgered"]
    assert len(restarted.table_rows("Invoices")) == 1
    restarted.close()


def test_transaction_rolls_back_on_terminal_write_failure(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    with pytest.raises(CrashSimulation):
        ledger.process(
            _invoice(),
            b"crash-terminal",
            source_identity="ct1",
            document_id="dct1",
            fail_terminal_write=True,
        )
    row = ledger.connection.execute("SELECT state FROM Processing WHERE document_id = ?", ("dct1",)).fetchone()
    assert row["state"] == "archived"
    assert ledger.table_rows("Invoices") == []
    assert ledger.table_rows("Exceptions") == []
    # Recovery finishes the work
    recovered = ledger.recover()
    assert recovered[0].state == "ledgered"
    ledger.close()


def test_duplicate_source_identity_or_hash_is_idempotent(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    first = ledger.process(_invoice(), b"same-payload", source_identity="dup-1", document_id="dd1")
    second = ledger.process(_invoice(), b"same-payload", source_identity="dup-1", document_id="dd1")
    assert first.state == second.state == "ledgered"
    assert first.document_id == second.document_id
    assert len(ledger.table_rows("Invoices")) == 1
    ledger.close()


def test_changed_total_for_business_key_becomes_exception(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    ledger.process(_invoice(), b"orig", source_identity="bk1", document_id="db1")
    changed = _invoice(inc_gst=Decimal("999.00"), ex_gst=Decimal("908.18"), gst=Decimal("90.82"))
    disposition = ledger.process(changed, b"changed", source_identity="bk2", document_id="db2")
    assert disposition.state == "exception"
    assert disposition.category == "business_key_total_changed"
    assert len(ledger.table_rows("Invoices")) == 1
    assert ledger.table_rows("Invoices")[0]["total_cents"] == 11000
    ledger.close()


def test_crash_after_archive_does_not_duplicate_on_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "crash.db"
    archive_root = tmp_path / "archive"
    ledger = Ledger(db_path, archive=archive_root)
    with pytest.raises(CrashSimulation):
        ledger.process(
            _invoice(),
            b"after-archive",
            source_identity="ca1",
            document_id="dca1",
            simulate_crash_after_archive=True,
        )
    ledger.close()

    restarted = Ledger(db_path, archive=archive_root)
    recovered = restarted.recover()
    assert len(recovered) == 1
    assert recovered[0].state == "ledgered"
    assert len(restarted.table_rows("Invoices")) == 1
    # Second recover is a no-op for terminal work
    assert restarted.recover() == []
    restarted.close()


def test_logs_contain_no_document_content(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    # Force archive failure by pointing at an unwritable archive path after init is hard;
    # instead verify exception path logging stays safe (covered) and success path is quiet.
    with caplog.at_level(logging.INFO):
        ledger.process(_invoice(invoice_number="NO-LEAK-INV"), b"VISIBLE-SOURCE-BYTES", source_identity="log1", document_id="dlog1")
    assert "VISIBLE-SOURCE-BYTES" not in caplog.text
    assert "NO-LEAK-INV" not in caplog.text
    ledger.close()
