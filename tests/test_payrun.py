"""Pay-run workbooks generated from a synthetic ledger. Every value is invented."""

from __future__ import annotations

import hashlib
import io
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from pipeline import payrun
from pipeline.documents import ExtractionResult
from pipeline.ledger import Ledger
from pipeline.payrun import generate_payrun

FEB = date(2027, 2, 1)
MAR = date(2027, 3, 1)
PACKS = [{"id": "beta", "payment_terms": "net14"}, {"id": "delta", "payment_terms": "net30"}, {"id": "acme"}]
HEADINGS = [
    "Invoice", "Invoice date", "Due date", "Printed due", "All unpaid", "Last month's unpaid",
    "Recommended", "Confidence", "Why", "Statement", "Y/N", "Last answer", "Notes",
]
BLOCKS = {"TO PAY": "to_pay", "CHECK FIRST": "check_first", "PAID, AWAITING BANK": "awaiting_bank"}


@pytest.fixture
def ledger(tmp_path):
    with closing(Ledger(tmp_path / "ledger.sqlite", archive=tmp_path / "archive")) as opened:
        yield opened


def add_invoice(ledger, number, cents, invoiced, *, supplier="acme", entity="store-a", band="High", score=90, **changes):
    total = Decimal(cents).scaleb(-2)
    kind = changes.pop("kind", "invoice")
    fields = {
        "entity": "Store A" if entity == "store-a" else entity, "entity_id": entity,
        "supplier": supplier.title(), "supplier_id": supplier, "invoice_number": number,
        "invoice_date": invoiced, "ex_gst": total, "gst": Decimal(0), "inc_gst": total,
        "confidence": score, "confidence_band": band, **changes,
    }
    source = f"{entity}/{supplier}/{number}"
    result = ledger.process(ExtractionResult(True, kind, fields, {}), source.encode())
    assert result.state == "ledgered", result
    return ledger.connection.execute(
        "SELECT id FROM Invoices WHERE document_id = ?", (result.document_id,)
    ).fetchone()["id"]


def add_payment(ledger, invoice_id, cents, state):
    payment_id = ledger.create_payment(
        payment_identity=f"{invoice_id}/{state}/{cents}", amount_cents=cents, payment_state=state,
    )
    ledger.allocate_payment(payment_id, invoice_id, amount_cents=cents)


def add_statement(ledger, lines, *, supplier="acme", start=date(2027, 1, 1), end=date(2027, 1, 31), dated=None):
    """``lines`` holds (reference, cents, role) tuples."""
    fields = {
        "entity_id": "store-a", "supplier_id": supplier, "period_start": start, "period_end": end,
        "statement_date": dated,
        "lines": [{"reference": ref, "amount_cents": cents, "role": role} for ref, cents, role in lines],
    }
    result = ledger.process(
        ExtractionResult(True, "statement", fields, {}), f"statement {supplier} {start} {dated} {lines}".encode(),
    )
    assert result.state == "non_ledger", result


def run(ledger, folder, *, run_date=FEB, **changes):
    return generate_payrun(ledger, changes.pop("entity", "store-a"), folder, run_date=run_date, packs=PACKS, **changes)


def read_sheet(path):
    """Read a workbook the way its reader sees it: header, supplier rows and lines."""
    book = load_workbook(path)
    sheet = book["Pay run"]
    heading = next(row for row in range(1, 20) if sheet.cell(row, 1).value == "Invoice")
    info = {}
    for row in range(1, heading):
        for column in range(1, 13, 2):
            if sheet.cell(row, column).value:
                info[sheet.cell(row, column).value] = sheet.cell(row, column + 1).value
    lines, suppliers, block = {}, {}, None
    for number in range(heading + 1, sheet.max_row + 1):
        cells = [sheet.cell(number, column) for column in range(1, 15)]
        values = dict(zip(HEADINGS, (cell.value for cell in cells), strict=False))
        entry = SimpleNamespace(row=number, block=block, cells=cells, id=cells[13].value, values=values)
        if cells[0].value in BLOCKS:
            block = BLOCKS[cells[0].value]
        elif entry.id:
            lines[cells[0].value] = entry
        elif cells[0].value:
            suppliers[block, cells[0].value] = entry
    headings = [sheet.cell(heading, column).value for column in range(1, 14)]
    return SimpleNamespace(book=book, sheet=sheet, info=info, lines=lines, suppliers=suppliers, headings=headings)


def recommended(view):
    return {number for number, line in view.lines.items() if line.values["Recommended"] is not None}


def dollars(cents):
    return pytest.approx(cents / 100, abs=0.001)


def test_a1_only_invoices_due_in_the_window_or_overdue_are_recommended(ledger, tmp_path):
    january = date(2027, 1, 15)
    add_invoice(ledger, "JAN-EOM30", 10001, january)  # due 2 March
    add_invoice(ledger, "FEB-EOM30", 20000, date(2027, 2, 1))  # due 30 March
    add_invoice(ledger, "OVERDUE", 30003, date(2026, 11, 5))  # due 30 December
    add_invoice(ledger, "NET14-IN", 40005, date(2027, 2, 17), supplier="beta")  # due 3 March
    add_invoice(ledger, "NET14-OUT", 50000, date(2027, 2, 18), supplier="beta")  # due 4 March
    add_invoice(ledger, "NET30-IN", 60007, date(2027, 2, 1), supplier="delta")  # due 3 March
    add_invoice(ledger, "NET30-OUT", 70000, date(2027, 2, 2), supplier="delta")  # due 4 March
    add_invoice(ledger, "NO-PACK", 80009, january, supplier="unlisted")  # EOM+30, due 2 March
    add_invoice(ledger, "OTHER-STORE", 90000, january, entity="store-b")

    view = read_sheet(run(ledger, tmp_path / "out").path)

    assert recommended(view) == {"JAN-EOM30", "OVERDUE", "NET14-IN", "NET30-IN", "NO-PACK"}
    assert view.info["Recommended total"] == dollars(10001 + 30003 + 40005 + 60007 + 80009)
    assert view.info["Check first subtotal"] == 0
    assert view.info["Pays invoices due up to"] == datetime(2027, 3, 3)
    assert "OTHER-STORE" not in view.lines
    assert view.lines["NET14-OUT"].values["Due date"] == datetime(2027, 3, 4)
    for waiting in ("FEB-EOM30", "NET14-OUT", "NET30-OUT"):
        assert view.lines[waiting].block == "to_pay"
        assert view.lines[waiting].values["Why"] == "Not due this run"
    assert view.lines["OVERDUE"].values["Why"] == "Overdue"


def test_grace_days_move_the_window(ledger, tmp_path):
    add_invoice(ledger, "JAN", 10000, date(2027, 1, 15))  # due 2 March
    add_invoice(ledger, "NET14", 5000, date(2027, 2, 18), supplier="beta")  # due 4 March
    wanted = {0: set(), 1: set(), 2: {"JAN"}, 3: {"JAN"}, 4: {"JAN", "NET14"}}
    for grace, numbers in wanted.items():
        assert recommended(read_sheet(run(ledger, tmp_path / "out", grace_days=grace).path)) == numbers


def seed_every_doubt(ledger):
    """The A2 ledger: one due invoice for every reason to hold back, and one Medium."""
    january = date(2027, 1, 15)
    ids = {
        "MEDIUM": add_invoice(ledger, "MEDIUM", 10000, january, band="Medium", score=65, confidence_reasons="alias match"),
        "LOW": add_invoice(ledger, "LOW", 2001, january, band="Low", score=20),
        "NOBAND": add_invoice(ledger, "NOBAND", 2002, january, band=None, score=None),
        "UNCONFIRMED": add_invoice(ledger, "UNCONFIRMED", 2003, january, review_state="unconfirmed"),
        "DUPSTATE": add_invoice(ledger, "DUPSTATE", 2004, january, review_state="duplicate-suspected"),
        "DISPUTED": add_invoice(ledger, "DISPUTED", 2005, january, review_state="disputed"),
        "DISPUTEDPAY": add_invoice(ledger, "DISPUTEDPAY", 2006, january),
        "BOTH": add_invoice(ledger, "BOTH", 2007, january),
        "OWNERPAID": add_invoice(ledger, "OWNERPAID", 4000, january, supplier="gamma", score=88),
        "BANKPAID": add_invoice(ledger, "BANKPAID", 5000, january),
    }
    add_payment(ledger, ids["DISPUTEDPAY"], 2006, "disputed")
    add_payment(ledger, ids["BOTH"], 2007, "owner-evidenced")
    add_payment(ledger, ids["BOTH"], 1, "disputed")
    add_payment(ledger, ids["OWNERPAID"], 4000, "owner_evidenced")
    add_payment(ledger, ids["BANKPAID"], 5000, "bank-confirmed")
    return ids


DOUBTFUL = {"LOW", "NOBAND", "UNCONFIRMED", "DUPSTATE", "DISPUTED", "DISPUTEDPAY", "BOTH"}


def test_a2_doubtful_and_paid_invoices_are_never_recommended(ledger, tmp_path):
    seed_every_doubt(ledger)
    view = read_sheet(run(ledger, tmp_path / "out").path)

    assert recommended(view) == {"MEDIUM"}
    assert "BANKPAID" not in view.lines
    assert view.lines["OWNERPAID"].block == "awaiting_bank"
    assert {number for number, line in view.lines.items() if line.block == "check_first"} == DOUBTFUL
    assert view.info["Recommended total"] == dollars(10000)
    assert view.info["Check first subtotal"] == dollars(sum(range(2001, 2008)))
    assert view.lines["MEDIUM"].values["Confidence"] == "65 Medium"
    assert view.lines["MEDIUM"].values["Why"] == "alias match"
    assert view.lines["NOBAND"].values["Why"] == "No confidence recorded"
    assert view.lines["OWNERPAID"].values["Why"] == "You say paid; bank not confirmed"


def test_a3_sheet_matches_the_agreed_layout_and_ledger_cents(ledger, tmp_path):
    seed_every_doubt(ledger)
    january = date(2027, 1, 15)
    add_invoice(ledger, "=1+1", 12345, january, due_date=date(2027, 2, 14), confidence_reasons="=HYPERLINK(\"x\")")
    add_invoice(ledger, "INV-090", 22000, date(2026, 12, 10))
    add_invoice(ledger, "INV-120", 5000, FEB)
    add_statement(ledger, [("=1+1", 12345, "debit"), ("MISSING-1", 700, "debit"), ("CR-1", 100, "credit")])
    output = run(ledger, tmp_path / "out")
    view = read_sheet(output.path)

    assert view.headings == HEADINGS
    assert view.info["Store"] == "Store A"
    assert view.info["Month"] == "February 2027"
    assert view.info["Pay-run ID"] == output.run_id
    assert view.info["Revision"] == 1
    assert "Run finished? (Y)" in view.info
    assert view.info["Run finished? (Y)"] is None

    formula = view.lines["=1+1"]
    assert (formula.cells[0].data_type, formula.cells[8].data_type) == ("s", "s")
    assert formula.values["Printed due"] == datetime(2027, 2, 14)
    assert formula.values["Why"] == 'Printed due date is earlier; =HYPERLINK("x")'
    assert formula.values["Statement"] == "Reconciled to Statement"
    assert view.lines["INV-090"].values["Why"] == "Overdue"
    assert view.lines["INV-090"].values["Last month's unpaid"] is None
    assert view.lines["INV-120"].values["Recommended"] is None

    header = view.suppliers["to_pay", "Acme (EOM+30)"].values
    assert header["All unpaid"] == dollars(10000 + 12345 + 22000 + 5000)
    assert header["Last month's unpaid"] == dollars(10000 + 12345)
    assert header["Recommended"] == dollars(10000 + 12345 + 22000)
    assert header["Confidence"] == "lowest: Low"
    assert header["Statement"] == "1 missing invoice; 1 possible credit"
    assert view.info["Recommended total"] == header["Recommended"]
    awaiting = view.suppliers["awaiting_bank", "Gamma (EOM+30)"].values
    assert (awaiting["All unpaid"], awaiting["Confidence"]) == (None, "lowest: 88 High")

    stored = {row["id"]: row for row in ledger.table_rows("Invoices")}
    for line in view.lines.values():
        assert line.values["All unpaid"] == dollars(stored[line.id]["total_cents"])
        assert line.cells[4].number_format == "#,##0.00"
    fills = {number: view.lines[number].cells[7].fill for number in ("LOW", "MEDIUM", "INV-090")}
    assert fills["LOW"].fgColor.rgb != fills["MEDIUM"].fgColor.rgb
    assert (fills["LOW"].fill_type, fills["INV-090"].fill_type) == ("solid", None)
    assert view.sheet.column_dimensions["N"].hidden
    assert view.book["_payrun"].sheet_state == "veryHidden"
    assert not any(
        cell.data_type == "f" for sheet in view.book for row in sheet.iter_rows() for cell in row
    )


def test_outstanding_ignores_owner_evidenced_and_disputed_money(ledger, tmp_path):
    invoice = add_invoice(ledger, "PART", 10000, date(2027, 1, 15))
    add_payment(ledger, invoice, 2500, "bank-confirmed")
    huge = add_invoice(ledger, "HUGE", 9_000_000_000_000_000_000, date(2027, 1, 15), supplier="delta")
    for part in range(3):
        add_payment(ledger, huge, 4_000_000_000_000_000_000 + part, "bank-confirmed")
    view = read_sheet(run(ledger, tmp_path / "out").path)
    assert view.lines["PART"].values["Recommended"] == dollars(7500)
    assert "HUGE" not in view.lines


def test_credit_notes_and_unledgered_rows_stay_off_the_lines(ledger, tmp_path):
    add_invoice(ledger, "CN-1", -5000, date(2027, 1, 15), kind="credit_note")
    held = add_invoice(ledger, "HELD", 5000, date(2027, 1, 15))
    ledger.connection.execute("UPDATE Invoices SET processing_state = 'exception' WHERE id = ?", (held,))
    ledger.connection.commit()
    assert read_sheet(run(ledger, tmp_path / "out").path).lines == {}


def test_newest_statement_decides_the_duplicate_flag(ledger, tmp_path):
    add_invoice(ledger, "INV-1", 1000, date(2027, 1, 15))
    twice = [("INV-1", 1000, "debit")] * 2
    add_statement(ledger, twice, dated=date(2027, 2, 5))
    view = read_sheet(run(ledger, tmp_path / "out").path)
    assert view.lines["INV-1"].block == "check_first"
    assert view.lines["INV-1"].values["Why"] == "Possible duplicate"
    assert view.lines["INV-1"].values["Statement"] == "Possible Duplicate"

    # An older statement imported later does not clear it; a newer one does,
    # and a newer one for another period that never names the invoice does not.
    add_statement(ledger, [("INV-1", 1000, "debit")], dated=date(2027, 2, 1))
    assert read_sheet(run(ledger, tmp_path / "out").path).lines["INV-1"].block == "check_first"
    add_statement(ledger, [("FEB-9", 1, "debit")], start=FEB, end=date(2027, 2, 28), dated=date(2027, 3, 5))
    assert read_sheet(run(ledger, tmp_path / "out").path).lines["INV-1"].block == "check_first"
    add_statement(ledger, [("INV-1", 1000, "debit")], dated=date(2027, 2, 9))
    assert recommended(read_sheet(run(ledger, tmp_path / "out").path)) == {"INV-1"}


def test_statement_without_a_date_is_ordered_by_its_period(ledger, tmp_path):
    add_invoice(ledger, "INV-1", 1000, date(2027, 1, 15))
    add_statement(ledger, [("INV-1", 1000, "debit")] * 2, end=date(2027, 2, 28))
    add_statement(ledger, [("INV-1", 1000, "debit")], dated=date(2027, 2, 1))
    assert read_sheet(run(ledger, tmp_path / "out").path).lines["INV-1"].block == "check_first"


def test_newest_fred_run_naming_the_invoice_decides_duplicates(ledger, tmp_path):
    # Two ledger rows share a base reference, so Fred's split line is ambiguous.
    for number in ("INV-1", "INV 1"):
        add_invoice(ledger, number, 1000, date(2027, 1, 15), supplier="acme" if number == "INV-1" else "beta")
    ledger.connection.execute("UPDATE Invoices SET supplier_id = 'acme'")
    ledger.connection.commit()

    def fred(identity, lines, day, month=1):
        ledger.record_fred_comparison(
            run_identity=identity, year=2027, month=month, report_run_date=date(2027, 2, day), fred_lines=lines,
        )

    line = {"id": "f1", "supplier_id": "acme", "invoice_number": "INV-1", "amount_cents": 1000}
    fred("first", [line], 2)
    view = read_sheet(run(ledger, tmp_path / "out").path)
    assert [entry.block for entry in view.lines.values()] == ["check_first"] * 2
    assert view.lines["INV-1"].values["Why"] == "Possible duplicate"
    fred("other month", [], 8, month=2)
    assert not recommended(read_sheet(run(ledger, tmp_path / "out").path))
    fred("cleared", [], 9)
    assert recommended(read_sheet(run(ledger, tmp_path / "out").path)) == {"INV-1", "INV 1"}


@pytest.mark.parametrize("invoiced", [None, "not a date", date(9999, 12, 31)])
def test_unusable_invoice_date_goes_to_check_first(ledger, tmp_path, invoiced):
    add_invoice(ledger, "NODATE", 1000, invoiced)
    line = read_sheet(run(ledger, tmp_path / "out").path).lines["NODATE"]
    assert line.block == "check_first"
    assert line.values["Due date"] is None
    assert line.values["Why"] == "No usable invoice date"


def test_foreign_currency_is_shown_but_enters_no_total(ledger, tmp_path):
    add_invoice(ledger, "USD-1", 7500, date(2027, 1, 15), currency="USD")
    add_invoice(ledger, "USD-2", 9900, date(2027, 2, 15), currency="USD")
    add_invoice(ledger, "AUD-1", 1000, date(2027, 1, 15), band="Low", score=10)
    view = read_sheet(run(ledger, tmp_path / "out").path)
    assert view.lines["USD-1"].block == "check_first"
    assert view.lines["USD-1"].values["All unpaid"] == "USD 75.00"
    assert view.lines["USD-1"].values["Why"] == "Not in Australian dollars"
    assert view.info["Check first subtotal"] == dollars(1000)
    assert view.suppliers["check_first", "Acme (EOM+30)"].values["All unpaid"] == dollars(1000)
    assert view.suppliers["to_pay", "Acme (EOM+30)"].values["All unpaid"] is None


def test_unprintable_supplier_text_does_not_break_the_sheet(ledger, tmp_path):
    add_invoice(ledger, "A\x00\x0b￾1", 1000, date(2027, 1, 15))
    assert recommended(read_sheet(run(ledger, tmp_path / "out").path)) == {"A1"}


def test_rerun_of_an_open_run_keeps_its_id_and_every_file(ledger, tmp_path):
    folder = tmp_path / "out"
    add_invoice(ledger, "INV-1", 1000, date(2027, 1, 15))
    first = run(ledger, folder)
    before = first.path.read_bytes()
    add_invoice(ledger, "INV-2", 2000, date(2027, 1, 16))
    second = run(ledger, folder, run_date=date(2027, 2, 5))
    assert (first.run_id, first.revision, second.revision) == (second.run_id, 1, 2)
    assert first.path.read_bytes() == before
    assert sorted(path.name for path in folder.iterdir()) == [
        f"payrun_store-a_2027-02_{first.run_id[:8]}_r1.xlsx", f"payrun_store-a_2027-02_{first.run_id[:8]}_r2.xlsx",
    ]
    assert recommended(read_sheet(second.path)) == {"INV-1", "INV-2"}


def test_a_new_month_supersedes_and_an_older_month_is_refused(ledger, tmp_path):
    folder = tmp_path / "out"
    february = run(ledger, folder)
    other_store = run(ledger, folder, entity="store-b")
    march = run(ledger, folder, run_date=MAR)
    assert len({february.run_id, other_store.run_id, march.run_id}) == 3
    files = sorted(folder.iterdir())
    with pytest.raises(ValueError, match="^payrun_month_superseded$"):
        run(ledger, folder)
    assert sorted(folder.iterdir()) == files
    states = dict(ledger.connection.execute("SELECT id, state FROM PayRuns").fetchall())
    assert states == {february.run_id: "superseded", other_store.run_id: "open", march.run_id: "open"}


def test_issued_workbook_is_recorded_for_later_comparison(ledger, tmp_path):
    invoice = add_invoice(ledger, "INV-1", 1000, date(2027, 1, 15))
    output = run(ledger, tmp_path / "out")
    [line] = ledger.connection.execute("SELECT * FROM PayRunLines").fetchall()
    assert tuple(line) == (output.run_id, 1, invoice, "recommended", "2027-03-02", 1000, None, None)
    [issued] = ledger.connection.execute("SELECT run_id, revision, file_sha256 FROM PayRunFiles").fetchall()
    assert tuple(issued) == (output.run_id, 1, hashlib.sha256(output.path.read_bytes()).hexdigest())


def test_an_existing_file_is_never_overwritten(ledger, tmp_path, monkeypatch):
    folder = tmp_path / "out"
    folder.mkdir()
    fixed = "0" * 32
    monkeypatch.setattr(payrun.uuid, "uuid4", lambda: fixed)
    taken = folder / "payrun_store-a_2027-02_00000000_r1.xlsx"
    taken.write_bytes(b"owner file")
    output = run(ledger, folder)
    assert taken.read_bytes() == b"owner file"
    assert output.path.name == "payrun_store-a_2027-02_00000000_r1-2.xlsx"


def test_a_failed_write_leaves_no_run_and_no_file(ledger, tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(payrun, "render", broken)
    with pytest.raises(OSError, match="disk full"):
        run(ledger, tmp_path / "out")
    assert list((tmp_path / "out").iterdir()) == []
    assert ledger.connection.execute("SELECT COUNT(*) FROM PayRuns").fetchone()[0] == 0
    assert not ledger.connection.in_transaction


def test_a_crash_before_the_file_lands_is_repaired_by_the_next_run(ledger, tmp_path, monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(payrun.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("crash")))
        with pytest.raises(OSError, match="crash"):
            run(ledger, tmp_path / "out")
    assert list((tmp_path / "out").iterdir()) == []
    again = run(ledger, tmp_path / "out")
    assert again.revision == 2
    assert again.path.is_file()


@pytest.mark.parametrize("entity", ["", "  ", None, 7])
def test_store_is_required(ledger, tmp_path, entity):
    with pytest.raises(ValueError, match="^payrun_entity_required$"):
        run(ledger, tmp_path / "out", entity=entity)


def test_invalid_grace_starts_nothing(ledger, tmp_path):
    with pytest.raises(ValueError, match="^payrun_invalid_grace$"):
        run(ledger, tmp_path / "out", grace_days=-1)
    assert ledger.connection.execute("SELECT COUNT(*) FROM PayRuns").fetchone()[0] == 0


def test_store_name_cannot_leave_the_output_folder(ledger, tmp_path):
    output = run(ledger, tmp_path / "out", entity="../../Über Store/")
    assert output.path.parent == tmp_path / "out"
    assert output.path.name.startswith("payrun_ber-store_2027-02_")


def test_empty_store_still_gets_a_sheet_with_zero_totals(ledger, tmp_path):
    view = read_sheet(io.BytesIO(run(ledger, tmp_path / "out").path.read_bytes()))
    assert view.lines == {}
    assert (view.info["Recommended total"], view.info["Check first subtotal"]) == (0, 0)
    assert view.info["Store"] == "store-a"
