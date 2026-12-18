"""Synthetic ledger contracts for PLAN §8 Step 2."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from payrun_helpers import add_invoice

from pipeline import ledger as ledger_module
from pipeline.archive import ArchiveError, ArchiveWriter
from pipeline.bank import import_nab_csv
from pipeline.documents import ExceptionResult, ExtractionResult
from pipeline.evidence import Evidence, manifest_bytes
from pipeline.ledger import CrashSimulation, Ledger, create_schema

PAID = ExtractionResult(True, "payment_evidence")
CLAIM = Evidence("acme", 300, date(2026, 2, 1), "A")


def test_manifest_order_links_replay_and_duplicate(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        invoice = add_invoice(ledger, "A", 300, CLAIM.paid_on)
        images = (b"second", b"first", b"second")
        data = manifest_bytes("mail1", CLAIM, images)
        assert data == manifest_bytes("mail1", CLAIM, images)
        assert data != manifest_bytes("mail2", CLAIM, images)
        entries = [ledger.archive.write(image) for image in images]
        assert json.loads(data)["images"] == [
            {"content_hash": entry.content_hash, "archive_reference": entry.reference} for entry in entries
        ]
        result = ledger.process(PAID, data, source_identity="mail1")
        assert result.state == "non_ledger"
        assert ledger.process(PAID, data, source_identity="mail1") == result
        duplicate = ledger.process(PAID, manifest_bytes("mail2", CLAIM, ()), source_identity="mail2")
        assert duplicate.category == "evidence_duplicate"
        [payment] = ledger.table_rows("Payments")
        assert payment["payment_state"] == "owner-evidenced"
        assert payment["source_identity"] == "mail1"
        assert payment["content_hash"] == sha256(data).hexdigest()
        assert payment["archive_reference"] == result.archive_reference
        assert (payment["payment_date"], payment["reference"]) == ("2026-02-01", "A")
        [allocation] = ledger.table_rows("PaymentAllocations")
        assert (allocation["invoice_id"], allocation["amount_cents"]) == (invoice, 300)
        assert len(ledger.table_rows("Exceptions")) == 1


@pytest.mark.parametrize("problem", ["missing", "corrupt", "identity", "manifest", "reference", "invalid"])
def test_evidence_integrity_failure_never_settles(tmp_path, problem):
    with closing(Ledger(archive=tmp_path)) as ledger:
        add_invoice(ledger, "A", 300, CLAIM.paid_on)
        data = manifest_bytes("other" if problem == "identity" else "mail", CLAIM, (b"image",))
        if problem == "invalid":
            data = b"{}"
        if problem != "missing":
            image = ledger.archive.write(b"image")
            if problem == "corrupt":
                ledger.archive.path_for(image.reference).write_bytes(b"changed")
        with pytest.raises(CrashSimulation):
            ledger.process(PAID, data, source_identity="mail", simulate_crash_after_archive=True)
        if problem == "manifest":
            ledger.archive.path_for(ledger.archive.write(data).reference).write_bytes(b"changed")
        if problem == "reference":
            with ledger.connection:
                ledger.connection.execute(
                    "UPDATE Processing SET archive_reference = ? WHERE source_identity = 'mail'",
                    (ledger.archive.write(manifest_bytes("mail", CLAIM, ())).reference,),
                )
        [result] = ledger.recover()
        assert result.state == "retryable_failure"
        assert not ledger.table_rows("Payments") and not ledger.table_rows("Exceptions")
        if problem == "missing":
            ledger.archive.write(b"image")
            assert ledger.recover()[0].state == "non_ledger"


@pytest.mark.parametrize("error", [ValueError, TypeError])
def test_invalid_evidence_write_rolls_back_and_is_terminal(tmp_path, monkeypatch, error):
    with closing(Ledger(archive=tmp_path)) as ledger:
        add_invoice(ledger, "A", 300, CLAIM.paid_on)
        allocate = ledger.allocate_payment

        def fail(*args, **kwargs):
            allocate(*args, **kwargs)
            raise error("private-error-canary")

        monkeypatch.setattr(ledger, "allocate_payment", fail)
        data = manifest_bytes("mail", CLAIM, ())
        result = ledger.process(PAID, data, source_identity="mail")
        assert (result.state, result.category) == ("exception", "evidence_invalid_data")
        assert not ledger.table_rows("Payments") and not ledger.table_rows("PaymentAllocations")
        assert ledger.recover() == []
        assert ledger.process(PAID, data, source_identity="mail") == result
        [exception] = ledger.table_rows("Exceptions")
        assert (exception["category"], exception["retryable"]) == ("evidence_invalid_data", 0)
        assert "private-error-canary" not in str(dict(exception))


def test_evidence_allocation_failure_rolls_back_and_retries(tmp_path, monkeypatch):
    with closing(Ledger(archive=tmp_path)) as ledger:
        for number, cents in [("A", 100), ("B", 200)]:
            add_invoice(ledger, number, cents, CLAIM.paid_on)
        data = manifest_bytes("mail", Evidence("acme", 300, None, None), ())
        allocate = ledger.allocate_payment

        def fail(*args, **kwargs):
            allocate(*args, **kwargs)
            raise sqlite3.OperationalError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(ledger, "allocate_payment", fail)
            assert ledger.process(PAID, data, source_identity="mail").state == "retryable_failure"
        assert not ledger.table_rows("Payments") and not ledger.table_rows("PaymentAllocations")
        assert not ledger.table_rows("Exceptions")
        assert ledger.recover()[0].state == "non_ledger"
        assert len(ledger.table_rows("PaymentAllocations")) == 2
        assert ledger.recover() == []


def test_disputed_evidence_preserves_review_and_bank_eligibility(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        invoice = add_invoice(ledger, "A", 200, CLAIM.paid_on)
        add_invoice(ledger, "B", 200, CLAIM.paid_on, review_state="unconfirmed")
        before = ledger.table_rows("Invoices")
        result = ledger.process(PAID, manifest_bytes("mail", CLAIM, ()), source_identity="mail")
        assert (result.state, result.category) == ("exception", "evidence_conflict")
        assert ledger.table_rows("Payments")[0]["payment_state"] == "disputed"
        assert ledger.table_rows("PaymentAllocations")[0]["invoice_id"] == invoice
        assert len(ledger.table_rows("Exceptions")) == 1
        blocked = manifest_bytes("other", Evidence("acme", 300, None, "B"), ())
        assert ledger.process(PAID, blocked, source_identity="other").category == "evidence_unmatched"
        assert ledger.table_rows("Invoices") == before
        assert len(ledger.table_rows("Payments")) == 1
        assert bank_transfer(ledger).status == "allocated"


def bank_transfer(ledger):
    data = b"Date,Amount,Reference,Type\n01/02/2026,-2.00,A,Transfer\n"
    return import_nab_csv(ledger, data, account_alias="test", entity_id="store-a")[0]


def test_evidence_rechecks_after_competing_bank_commit(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    with closing(Ledger(path, tmp_path)) as ledger, closing(Ledger(path, tmp_path)) as bank:
        add_invoice(ledger, "A", 200, CLAIM.paid_on)
        read = ledger.archive.read

        def compete(reference):
            data = read(reference)
            assert bank_transfer(bank).status == "allocated"
            return data

        monkeypatch.setattr(ledger.archive, "read", compete)
        result = ledger.process(PAID, manifest_bytes("mail", CLAIM, ()), source_identity="mail")
        assert result.category == "evidence_unmatched"
        assert [row["payment_state"] for row in ledger.table_rows("Payments")] == ["bank-confirmed"]


def test_bank_writer_locked_before_candidate_read(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    with closing(Ledger(path, tmp_path)) as ledger, closing(Ledger(path, tmp_path)) as bank:
        add_invoice(ledger, "A", 300, CLAIM.paid_on)
        bank.connection.execute("PRAGMA busy_timeout = 0")
        resolve = ledger_module.resolve_evidence
        checked = []

        def verify_lock(connection, claim):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                bank_transfer(bank)
            checked.append(True)
            return resolve(connection, claim)

        monkeypatch.setattr(ledger_module, "resolve_evidence", verify_lock)
        result = ledger.process(PAID, manifest_bytes("mail", CLAIM, ()), source_identity="mail")
        assert result.state == "non_ledger" and checked == [True]


@pytest.mark.parametrize("window", ["write", "read"])
def test_competing_recovery_returns_terminal_result_once(tmp_path, monkeypatch, window):
    path = tmp_path / "ledger.db"
    with closing(Ledger(path, tmp_path)) as ledger, closing(Ledger(path, tmp_path)) as other:
        add_invoice(ledger, "A", 300, CLAIM.paid_on)
        operation = getattr(ledger.archive, window)
        data = manifest_bytes("mail", CLAIM, ())

        def finish_elsewhere(*args, **kwargs):
            result = operation(*args, **kwargs)
            if window == "write":
                assert other.process(PAID, data, source_identity="mail").state == "non_ledger"
            else:
                assert other.recover()[0].state == "non_ledger"
            return result

        monkeypatch.setattr(ledger.archive, window, finish_elsewhere)
        result = ledger.process(PAID, data, source_identity="mail")
        assert result.state == "non_ledger"
        assert ledger.state_history(result.document_id) == ["discovered", "archived", "non_ledger"]
        assert len(ledger.table_rows("Payments")) == 1
        assert not ledger.table_rows("Exceptions")


def test_conflicting_group_rolls_back_exception_and_dispute_together(tmp_path):
    with closing(Ledger(archive=tmp_path)) as ledger:
        targets = {add_invoice(ledger, number, 100, CLAIM.paid_on) for number in ("B", "C")}
        statement = ExtractionResult(True, "statement", {
            "entity_id": "store-a", "supplier_id": "acme", "statement_number": "A",
            "period_start": date(2026, 2, 1), "period_end": date(2026, 2, 28),
            "closing_balance_cents": 200,
            "lines": [{"reference": number, "amount_cents": 100} for number in ("B", "C")],
        })
        assert ledger.process(statement, b"statement").state == "non_ledger"
        with pytest.raises(CrashSimulation):
            ledger.process(PAID, manifest_bytes("mail", CLAIM, ()), source_identity="mail", fail_terminal_write=True)
        for table in ("Payments", "PaymentAllocations", "Exceptions"):
            assert not ledger.table_rows(table)
        assert ledger.recover()[0].category == "evidence_conflict"
        [payment] = ledger.table_rows("Payments")
        assert (payment["amount_cents"], payment["payment_state"]) == (300, "disputed")
        assert {row["invoice_id"]: row["amount_cents"] for row in ledger.table_rows("PaymentAllocations")} == {
            target: 0 for target in targets
        }
        assert len(ledger.table_rows("Exceptions")) == 1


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


def test_rejected_ocr_fields_are_not_persisted(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    fields = {
        "invoice_number": "INV-OCR-REJECT",
        "invoice_date": date(2026, 1, 10),
        "ex_gst": Decimal("100.00"),
        "gst": Decimal("10.00"),
        "inc_gst": Decimal("110.00"),
    }
    result = ExtractionResult(
        False,
        "invoice",
        fields,
        {"text_source": "ocr", "ocr_engine": "fake", "ocr_engine_version": "1.2"},
        exceptions=[ExceptionResult("validation_failed", "rail failed")],
    )
    with pytest.raises(CrashSimulation):
        ledger.process(
            result,
            b"rejected-ocr-bytes",
            source_identity="ocr-rejected",
            document_id="docr",
            simulate_crash_after_archive=True,
        )
    row = ledger.connection.execute(
        "SELECT fields_json, provenance_json FROM Processing WHERE document_id = 'docr'"
    ).fetchone()
    assert json.loads(row["fields_json"]) == {}
    assert json.loads(row["provenance_json"])["text_source"] == "ocr"
    assert result.fields == fields
    assert [item.state for item in ledger.recover()] == ["exception"]
    row = ledger.connection.execute(
        "SELECT fields_json FROM Processing WHERE document_id = 'docr'"
    ).fetchone()
    assert json.loads(row["fields_json"]) == {}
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


def test_ingest_tables_exist_and_enforce_identity() -> None:
    connection = sqlite3.connect(":memory:")
    create_schema(connection)
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"IngestRuns", "IngestMailboxes", "IngestMessages", "IngestAttachments"} <= tables
    connection.execute(
        "INSERT INTO IngestRuns(account, folder, status, event_watermark, started_at)"
        " VALUES ('acc', '[Gmail]/All Mail', 'running', 0, 't')"
    )
    connection.execute(
        "INSERT INTO IngestMessages(account, folder, uidvalidity, uid, first_run_id)"
        " VALUES ('acc', '[Gmail]/All Mail', 1, 101, 1)"
    )
    connection.execute(
        "INSERT INTO IngestAttachments(message_row_id, part_path, last_run_id, created_at, updated_at)"
        " VALUES (1, '0.1', 1, 't', 't')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO IngestMessages(account, folder, uidvalidity, uid, first_run_id)"
            " VALUES ('acc', '[Gmail]/All Mail', 1, 101, 1)"
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO IngestAttachments(message_row_id, part_path, last_run_id, created_at, updated_at)"
            " VALUES (1, '0.1', 1, 't', 't')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO IngestAttachments(message_row_id, part_path, last_run_id, created_at, updated_at)"
            " VALUES (999, '0.2', 1, 't', 't')"
        )
    connection.close()


def test_existing_database_gains_ingest_tables_on_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "upgrade.db"
    ledger = Ledger(db_path, archive=tmp_path / "archive")
    ledger.process(_invoice(), b"upgrade-bytes", source_identity="up1", document_id="dup1")
    ledger.close()

    connection = sqlite3.connect(db_path)
    for table in ("IngestAttachments", "IngestMessages", "IngestMailboxes", "IngestRuns"):
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.commit()
    connection.close()

    reopened = Ledger(db_path, archive=tmp_path / "archive")
    tables = {
        row[0]
        for row in reopened.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"IngestRuns", "IngestMailboxes", "IngestMessages", "IngestAttachments"} <= tables
    invoices = reopened.table_rows("Invoices")
    assert len(invoices) == 1
    assert invoices[0]["total_cents"] == 11000
    assert reopened.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    reopened.close()


def test_record_unarchived_source_is_terminal_visible_and_idempotent(tmp_path: Path) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    first = ledger.record_unarchived_source(
        "imap:1f2a3b4c:[Gmail]/All Mail:7:101:2", category="source_unavailable"
    )
    second = ledger.record_unarchived_source(
        "imap:1f2a3b4c:[Gmail]/All Mail:7:101:2", category="source_unavailable"
    )
    assert first.document_id == second.document_id
    assert (first.state, second.state) == ("exception", "exception")
    assert (first.category, second.category) == ("source_unavailable", "source_unavailable")
    assert first.archive_reference is None
    exceptions = ledger.table_rows("Exceptions")
    assert len(exceptions) == 1
    assert exceptions[0]["category"] == "source_unavailable"
    assert exceptions[0]["detail"] == "category:source_unavailable"
    row = ledger.connection.execute(
        "SELECT state FROM Processing WHERE document_id = ?", (first.document_id,)
    ).fetchone()
    assert row["state"] == "exception"
    archive_objects = list((tmp_path / "archive").rglob("*")) if (tmp_path / "archive").exists() else []
    assert not archive_objects
    delivered = ledger.process(_invoice(), b"real-bytes", source_identity="imap:1f2a3b4c:[Gmail]/All Mail:8:501:2")
    assert delivered.state == "ledgered"
    ledger.close()


def test_record_unarchived_source_sanitises_category_and_stays_quiet(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    with caplog.at_level(logging.WARNING):
        disposition = ledger.record_unarchived_source(
            "imap:quiet:7:1:1", category="Message Malformed!"
        )
    assert disposition.category == "message_malformed_"
    assert caplog.records == []
    ledger.close()


def test_retire_unarchived_retryable_breaks_replay_and_keeps_history(tmp_path: Path) -> None:
    db_path = tmp_path / "retire.db"
    ledger = Ledger(db_path, archive=_unwritable_archive(tmp_path))
    failed = ledger.process(_invoice(), b"retire-me", source_identity="rt1", document_id="drt1")
    assert (failed.state, failed.category) == ("retryable_failure", "archive_write_failed")
    rows_before = ledger.connection.execute("SELECT COUNT(*) FROM Processing").fetchone()[0]
    events_before = ledger.connection.execute("SELECT COUNT(*) FROM ProcessingEvents").fetchone()[0]
    ledger.retire_unarchived_retryable("drt1", source_identity="rt1")
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    row = restarted.connection.execute("SELECT * FROM Processing WHERE document_id = 'drt1'").fetchone()
    assert row["source_identity"] == "rt1:retired"
    assert row["content_hash"].startswith("retired:")
    assert row["state"] == "exception"
    assert row["error_category"] == "source_unavailable"
    assert restarted.state_history("drt1")[-1] == "exception"
    disposition = restarted.process(_invoice(), b"retire-me", source_identity="rt1")
    assert "archived" in restarted.state_history(disposition.document_id)
    assert disposition.document_id != "drt1"
    rows_after = restarted.connection.execute("SELECT COUNT(*) FROM Processing").fetchone()[0]
    events_after = restarted.connection.execute("SELECT COUNT(*) FROM ProcessingEvents").fetchone()[0]
    assert rows_after > rows_before
    assert events_after > events_before
    restarted.close()


def test_standalone_retirement_does_not_reserve_the_content_derived_id(tmp_path: Path) -> None:
    db_path = tmp_path / "retire-derived.db"
    data = b"synthetic content-derived replay key"
    with closing(Ledger(db_path, archive=_unwritable_archive(tmp_path))) as ledger:
        failed = ledger.process(_invoice(), data, source_identity="old-uid")
        ledger.retire_unarchived_retryable(failed.document_id, source_identity="old-uid")

    with closing(Ledger(db_path, archive=tmp_path / "archive")) as ledger:
        resend = ledger.process(_invoice(), data, source_identity="fresh-uid")
        assert resend.state == "ledgered"
        assert resend.document_id != failed.document_id
        assert ledger.process(_invoice(), data, source_identity="duplicate-uid") == resend
        assert [row["document_id"] for row in ledger.table_rows("Invoices")] == [resend.document_id]
        assert [row["category"] for row in ledger.table_rows("Exceptions")] == ["source_unavailable"]
        assert ledger.state_history(failed.document_id) == ["discovered", "retryable_failure", "exception"]


def test_recover_archived_only_skips_rows_without_an_archive_object(tmp_path: Path) -> None:
    db_path = tmp_path / "archived-only.db"
    ledger = Ledger(db_path, archive=_unwritable_archive(tmp_path))
    unarchived = ledger.process(_invoice(), b"never-archived", source_identity="ao1", document_id="dao1")
    assert unarchived.state == "retryable_failure"
    before = ledger.connection.execute(
        "SELECT state, error_category, attempts FROM Processing WHERE document_id = 'dao1'"
    ).fetchone()
    assert ledger.recover(archived_only=True) == []
    after = ledger.connection.execute(
        "SELECT state, error_category, attempts FROM Processing WHERE document_id = 'dao1'"
    ).fetchone()
    assert tuple(before) == tuple(after)
    ledger.close()

    restarted = Ledger(db_path, archive=tmp_path / "archive")
    with pytest.raises(CrashSimulation):
        restarted.process(
            _invoice(),
            b"crash-archived-only",
            source_identity="ao2",
            document_id="dao2",
            simulate_crash_after_archive=True,
        )
    recovered = restarted.recover(archived_only=True)
    assert len(recovered) == 1
    assert recovered[0].state == "ledgered"
    left = restarted.connection.execute(
        "SELECT state, error_category, attempts FROM Processing WHERE document_id = 'dao1'"
    ).fetchone()
    assert tuple(left) == tuple(after)
    restarted.close()


def _seed_ingest_occurrence(ledger: Ledger, uid: int, content_hash: str, *, settled: int) -> None:
    ledger.connection.execute(
        "INSERT INTO IngestRuns(account, folder, status, event_watermark, started_at)"
        " VALUES ('acc', '[Gmail]/All Mail', 'running', 0, 't')"
    )
    ledger.connection.execute(
        "INSERT INTO IngestMessages(account, folder, uidvalidity, uid, first_run_id)"
        " VALUES ('acc', '[Gmail]/All Mail', 1, ?, 1)",
        (uid,),
    )
    ledger.connection.execute(
        "INSERT INTO IngestAttachments(message_row_id, part_path, content_hash, settled, last_run_id, created_at, updated_at)"
        " VALUES (?, '0.1', ?, ?, 1, 't', 't')",
        (ledger.connection.execute("SELECT MAX(id) FROM IngestMessages").fetchone()[0], content_hash, settled),
    )
    ledger.connection.commit()


def test_recover_adopt_unlinked_surfaces_corrupt_but_continues_past_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    def park_unarchived(ledger: Ledger, identity: str, document_id: str, data: bytes) -> None:
        def halt(content: bytes, source_name: str | None = None) -> None:
            raise RuntimeError("halt")

        monkeypatch.setattr(ledger.archive, "write", halt)
        try:
            ledger.process(_invoice(), data, source_identity=identity, document_id=document_id)
        except RuntimeError:
            pass
        monkeypatch.undo()

    ledger = Ledger(":memory:", archive=tmp_path / "archive")
    park_unarchived(ledger, "cm1", "dcm1", b"corrupt-me")
    park_unarchived(ledger, "cm2", "dcm2", b"missing-me")
    _seed_ingest_occurrence(ledger, 1, hashlib.sha256(b"corrupt-me").hexdigest(), settled=0)
    _seed_ingest_occurrence(ledger, 2, hashlib.sha256(b"missing-me").hexdigest(), settled=0)
    corrupt_hash = hashlib.sha256(b"corrupt-me").hexdigest()
    corrupt_path = ledger.archive.path_for(f"objects/{corrupt_hash[:2]}/{corrupt_hash}")
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"tampered-bytes")
    with pytest.raises(ArchiveError) as raised:
        ledger.recover(adopt_unlinked=True)
    assert str(raised.value) == "archive_integrity_failed"
    corrupt_row = ledger.connection.execute(
        "SELECT state, archive_reference FROM Processing WHERE document_id = 'dcm1'"
    ).fetchone()
    assert (corrupt_row["state"], corrupt_row["archive_reference"]) == ("discovered", None)
    corrupt_path.write_bytes(b"corrupt-me")
    ledger.archive.write(b"missing-me")
    missing_hash = hashlib.sha256(b"missing-me").hexdigest()
    assert ledger.archive.path_for(f"objects/{missing_hash[:2]}/{missing_hash}").exists()
    recovered = ledger.recover(adopt_unlinked=True)
    assert [item.state for item in recovered] == ["ledgered", "ledgered"]
    for document_id in ("dcm1", "dcm2"):
        row = ledger.connection.execute(
            "SELECT state, archive_reference FROM Processing WHERE document_id = ?", (document_id,)
        ).fetchone()
        assert row["state"] == "ledgered"
    ledger.close()


def test_recover_adopt_unlinked_requires_unsettled_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    ledger = Ledger(":memory:", archive=tmp_path / "archive")

    def halt(content: bytes, source_name: str | None = None) -> None:
        raise RuntimeError("halt")

    monkeypatch.setattr(ledger.archive, "write", halt)
    rows = {
        "unmatched": b"unmatched-me",
        "settled": b"settled-me",
        "open": b"open-me",
    }
    for document_id, data in rows.items():
        with pytest.raises(RuntimeError):
            ledger.process(_invoice(), data, source_identity=f"ad-{document_id}", document_id=document_id)
    monkeypatch.undo()

    for data in rows.values():
        ledger.archive.write(data)
    _seed_ingest_occurrence(ledger, 1, hashlib.sha256(b"settled-me").hexdigest(), settled=1)
    _seed_ingest_occurrence(ledger, 2, hashlib.sha256(b"open-me").hexdigest(), settled=0)

    snapshots_before = {
        document_id: tuple(
            ledger.connection.execute(
                "SELECT state, archive_reference, error_category, attempts FROM Processing WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        )
        for document_id in rows
    }
    recovered = ledger.recover(archived_only=True, adopt_unlinked=True)
    assert [item.document_id for item in recovered] == ["open"]
    for document_id in ("unmatched", "settled"):
        after = ledger.connection.execute(
            "SELECT state, archive_reference, error_category, attempts FROM Processing WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        assert tuple(after) == snapshots_before[document_id]
    open_row = ledger.connection.execute(
        "SELECT state, archive_reference FROM Processing WHERE document_id = 'open'"
    ).fetchone()
    assert open_row["state"] == "ledgered"
    assert open_row["archive_reference"] is not None
    ledger.close()


@pytest.mark.parametrize(
    "entry_point",
    ["ledger", "create_schema", "create_schema_autocommit", "create_schema_managed"],
)
def test_legacy_database_gets_ocr_provenance(tmp_path: Path, entry_point: str) -> None:
    db_path = tmp_path / "legacy.db"
    ledger = Ledger(db_path, archive=tmp_path / "archive")
    ledger.process(_invoice(), b"legacy-bytes", source_identity="lg1", document_id="dlg1")
    legacy = dict(ledger.table_rows("Invoices")[0])
    columns = {row[1] for row in ledger.connection.execute("PRAGMA table_info(Invoices)")}
    for name in ("text_source", "ocr_engine", "ocr_engine_version"):
        if name in columns:
            ledger.connection.execute(f"ALTER TABLE Invoices DROP COLUMN {name}")
    ledger.connection.commit()
    ledger.close()
    for name in ("text_source", "ocr_engine", "ocr_engine_version"):
        legacy.pop(name, None)
    expected = {**legacy, "text_source": "native", "ocr_engine": None, "ocr_engine_version": None}

    for attempt in range(2):
        if entry_point == "ledger":
            reopened = Ledger(db_path, archive=tmp_path / "archive")
            row = reopened.table_rows("Invoices")[0]
            reopened.close()
        else:
            if entry_point == "create_schema":
                connection = sqlite3.connect(db_path)
            else:
                if not hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"):
                    pytest.skip("sqlite3.connect(autocommit=...) requires Python 3.12+")
                connection = sqlite3.connect(
                    db_path, autocommit=(entry_point == "create_schema_autocommit"),
                )
            connection.row_factory = sqlite3.Row
            create_schema(connection)
            assert connection.in_transaction == (entry_point == "create_schema_managed")
            row = connection.execute("SELECT * FROM Invoices").fetchone()
            connection.close()
        assert dict(row) == expected
        if attempt == 0:
            raw = sqlite3.connect(db_path)
            raw.row_factory = sqlite3.Row
            persisted = raw.execute("SELECT * FROM Invoices").fetchone()
            raw.close()
            assert dict(persisted) == expected


def test_ocr_provenance_survives_terminal_write_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "ocr-recovery.db"
    archive_root = tmp_path / "archive"
    ledger = Ledger(db_path, archive=archive_root)
    result = _invoice(confidence=79, confidence_band="Medium", review_state="unconfirmed")
    result.provenance.update(text_source="ocr", ocr_engine="fake", ocr_engine_version="1.2")
    with pytest.raises(CrashSimulation):
        ledger.process(
            result, b"ocr-bytes", source_identity="ocr1", document_id="docr1", fail_terminal_write=True,
        )
    assert ledger.table_rows("Invoices") == []
    ledger.close()

    restarted = Ledger(db_path, archive=archive_root)
    assert [item.state for item in restarted.recover()] == ["ledgered"]
    assert restarted.recover() == []
    replay = restarted.process(result, b"ocr-bytes", source_identity="ocr1", document_id="docr1")
    assert replay.state == "ledgered"
    [row] = restarted.table_rows("Invoices")
    assert (
        row["extraction_method"], row["text_source"], row["ocr_engine"], row["ocr_engine_version"],
        row["confidence"], row["confidence_band"], row["review_state"], row["total_cents"],
    ) == ("pack", "ocr", "fake", "1.2", 79, "Medium", "unconfirmed", 11000)
    restarted.close()
