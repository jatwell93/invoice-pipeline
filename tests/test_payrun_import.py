"""The owner's pay-run answers read back into a synthetic ledger."""

from __future__ import annotations

import io
import random
import zipfile
from contextlib import closing
from datetime import date, datetime

import pytest
from openpyxl import Workbook, load_workbook
from payrun_helpers import (
    FEB,
    MAR,
    add_invoice,
    add_payment,
    add_statement,
    edit,
    heading_row,
    read_sheet,
    run,
)

from pipeline import payrun_sheet
from pipeline.ledger import Ledger
from pipeline.payrun_import import import_payrun

JANUARY = date(2027, 1, 15)


@pytest.fixture
def ledger(tmp_path):
    with closing(Ledger(tmp_path / "ledger.sqlite", archive=tmp_path / "archive")) as opened:
        yield opened


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "out"
    path.mkdir()
    return path


def seed(ledger, *numbers):
    return {number: add_invoice(ledger, number, 1000 + index, JANUARY) for index, number in enumerate(numbers)}


def decisions(ledger):
    rows = ledger.connection.execute(
        """SELECT i.invoice_number, d.answer, d.notes FROM PayRunDecisions d
           JOIN Invoices i USING(business_key) ORDER BY i.invoice_number"""
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def open_reasons(ledger):
    return sorted(row["category"] for row in ledger.table_rows("Exceptions") if row["state"] == "open")


def shown(path, number):
    values = read_sheet(path).lines[number].values
    return values["Y/N"], values["Last answer"], values["Notes"]


def test_a4_run_id_changes_only_when_it_should(ledger, folder, tmp_path):
    seed(ledger, "INV-1", "INV-2")
    first = run(ledger, folder)
    add_statement(ledger, [("INV-1", 1000, "debit")], dated=date(2027, 2, 3))
    second = run(ledger, folder, run_date=date(2027, 2, 4))
    assert (second.run_id, second.revision) == (first.run_id, 2)
    assert read_sheet(second.path).lines["INV-1"].values["Statement"] == "Reconciled to Statement"

    finished = import_payrun(ledger, edit(second.path, tmp_path / "done.xlsx", {"INV-1": "Y"}, finished="Y"))
    assert (finished.status, finished.applied, finished.finished) == ("imported", 1, True)
    third = run(ledger, folder, run_date=date(2027, 2, 9))
    assert (third.run_id != first.run_id, third.revision) == (True, 1)
    assert shown(third.path, "INV-1") == (None, "Y (Feb 2027)", None)
    line = read_sheet(third.path).lines["INV-1"].values
    assert "You said Y in an earlier run; not yet seen in the bank" in line["Why"]
    assert "You said" not in (read_sheet(third.path).lines["INV-2"].values["Why"] or "")

    march = run(ledger, folder, run_date=MAR)
    assert march.run_id not in {first.run_id, third.run_id}
    with pytest.raises(ValueError, match="^payrun_month_superseded$"):
        run(ledger, folder)
    assert len(list(folder.iterdir())) == 4


def unrelated_workbook(path):
    Workbook().save(path)
    return path


def change(source, target, action):
    book = load_workbook(source)
    action(book["Pay run"], book)
    book.save(target)
    return target


def row_of(sheet, number):
    return next(row for row in range(heading_row(sheet) + 1, sheet.max_row + 1) if sheet.cell(row, 1).value == number)


def copy_line(sheet, _book):
    row = row_of(sheet, "INV-1")
    sheet.append([sheet.cell(row, column).value for column in range(1, 15)])


def swap_numbers(sheet, _book):
    one, two = row_of(sheet, "INV-1"), row_of(sheet, "INV-2")
    sheet.cell(one, 1).value, sheet.cell(two, 1).value = "INV-2", "INV-1"


def answer_supplier(sheet, _book):
    sheet.cell(row_of(sheet, "Acme (EOM+30)"), 11).value = "Y"


def note_block_title(sheet, _book):
    sheet.cell(row_of(sheet, "CHECK FIRST"), 13).value = "pay all"


def foreign_line(sheet, _book):
    sheet.cell(row_of(sheet, "INV-1"), 14).value = "not-a-line"


def insert_column(sheet, _book):
    sheet.insert_cols(3)


def rename_sheet(sheet, _book):
    sheet.title = "Renamed"


def wrong_revision(_sheet, book):
    book["_payrun"]["B2"] = 10**30


def unknown_id(_sheet, book):
    book["_payrun"]["B1"] = "=cmd|secret"


def wrong_layout(_sheet, book):
    book["_payrun"]["B3"] = 99


@pytest.mark.parametrize(
    ("action", "reason", "numbers"),
    [
        (copy_line, "payrun_duplicate_line", None),
        (swap_numbers, "payrun_line_mismatch", ["INV-1", "INV-2"]),
        (answer_supplier, "payrun_unplaced_answer", ["Acme (EOM+30)"]),
        (note_block_title, "payrun_unplaced_answer", ["CHECK FIRST"]),
        (foreign_line, "payrun_unknown_line", ["INV-1"]),
        (insert_column, "payrun_unreadable", []),
        (rename_sheet, "payrun_unreadable", []),
        (wrong_layout, "payrun_unreadable", []),
        (wrong_revision, "payrun_unknown_run", []),
        (unknown_id, "payrun_unknown_run", []),
    ],
)
def test_a5_damaged_workbook_changes_nothing(ledger, folder, tmp_path, action, reason, numbers):
    seed(ledger, "INV-1", "INV-2")
    output = run(ledger, folder)
    import_payrun(ledger, edit(output.path, tmp_path / "good.xlsx", {"INV-1": "Y"}, notes={"INV-2": "call first"}))
    before = decisions(ledger)
    typed = edit(output.path, tmp_path / "typed.xlsx", {"INV-1": "N", "INV-2": "Y"})
    damaged = change(typed, tmp_path / "damaged.xlsx", action)

    result = import_payrun(ledger, damaged)

    assert (result.status, result.applied, result.finished) == (reason, 0, False)
    if numbers is None:
        assert len(result.lines) == 2
    else:
        sheet = load_workbook(damaged).worksheets[0]
        assert list(result.lines) == sorted(row_of(sheet, number) for number in numbers)
    assert decisions(ledger) == before
    assert open_reasons(ledger) == [reason]
    recorded = " ".join(str(tuple(row)) for row in ledger.table_rows("Exceptions"))
    assert "secret" not in recorded
    assert "not-a-line" not in recorded


@pytest.mark.parametrize("value", ["maybe", "Y N", 1, 0, True, "#REF!", "=A1", datetime(2027, 2, 1)])
def test_a5_one_invalid_answer_refuses_the_whole_file(ledger, folder, tmp_path, value):
    seed(ledger, "INV-1", "INV-2")
    output = run(ledger, folder)
    bad = edit(output.path, tmp_path / "bad.xlsx", {"INV-1": "Y", "INV-2": value}, finished="Y")
    result = import_payrun(ledger, bad)
    assert (result.status, result.lines) == ("payrun_invalid_answer", (read_sheet(bad).lines["INV-2"].row,))
    assert decisions(ledger) == {}
    assert run(ledger, folder).run_id == output.run_id


def test_a5_invalid_finished_cell_is_refused(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    bad = edit(run(ledger, folder).path, tmp_path / "bad.xlsx", {"INV-1": "Y"}, finished="soon")
    result = import_payrun(ledger, bad)
    assert (result.status, result.lines, decisions(ledger)) == ("payrun_invalid_answer", (2,), {})


def test_a5_superseded_finished_unknown_and_unreadable_files(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    january = run(ledger, folder, run_date=date(2027, 1, 20))
    old = edit(january.path, tmp_path / "january.xlsx", {"INV-1": "Y"})
    february = run(ledger, folder)
    garbage = tmp_path / "garbage.xlsx"
    garbage.write_bytes(b"not a workbook")
    assert import_payrun(ledger, old).status == "payrun_stale"
    assert import_payrun(ledger, garbage).status == "payrun_unreadable"
    assert import_payrun(ledger, unrelated_workbook(tmp_path / "other.xlsx")).status == "payrun_unknown_run"
    assert import_payrun(ledger, tmp_path / "missing.xlsx").status == "payrun_unreadable"
    assert decisions(ledger) == {}
    assert open_reasons(ledger) == [
        "payrun_stale", "payrun_unknown_run", "payrun_unreadable", "payrun_unreadable",
    ]

    done = edit(february.path, tmp_path / "done.xlsx", {"INV-1": "N"}, finished="yes")
    assert import_payrun(ledger, done).finished
    assert open_reasons(ledger) == []
    assert import_payrun(ledger, done).status == "payrun_stale"
    # The same refused file asks for attention again after a good import.
    for path, reason in ((old, "payrun_stale"), (garbage, "payrun_unreadable")):
        assert import_payrun(ledger, path).status == reason
    assert open_reasons(ledger) == ["payrun_stale", "payrun_stale", "payrun_unreadable"]
    assert len(ledger.table_rows("Exceptions")) == 5
    assert decisions(ledger) == {"INV-1": ("N", None)}


def test_good_import_clears_only_its_own_store(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    add_invoice(ledger, "B-1", 500, JANUARY, entity="store-b")
    store_a, store_b = run(ledger, folder), run(ledger, folder, entity="store-b")
    for name, output, number in (("a", store_a, "INV-1"), ("b", store_b, "B-1")):
        import_payrun(ledger, edit(output.path, tmp_path / f"{name}.xlsx", {number: "perhaps"}))
    assert import_payrun(ledger, edit(store_a.path, tmp_path / "good.xlsx", {"INV-1": "Y"})).status == "imported"
    [still_open] = [row for row in ledger.table_rows("Exceptions") if row["state"] == "open"]
    assert store_b.run_id in still_open["source_identity"]


def test_a6_newer_answers_survive_old_copies_reruns_and_the_next_month(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    first = run(ledger, folder)
    yes = edit(first.path, tmp_path / "yes.xlsx", {"INV-1": "Y"}, notes={"INV-1": "ask Sam"})
    assert import_payrun(ledger, yes).applied == 2
    no = edit(yes, tmp_path / "no.xlsx", {"INV-1": "N"})
    assert import_payrun(ledger, no).applied == 1
    assert decisions(ledger) == {"INV-1": ("N", "ask Sam")}

    assert import_payrun(ledger, yes).status == "payrun_old_copy"
    assert import_payrun(ledger, first.path).status == "payrun_old_copy"
    again = import_payrun(ledger, no)
    assert (again.status, again.applied) == ("imported", 0)
    assert decisions(ledger) == {"INV-1": ("N", "ask Sam")}

    second = run(ledger, folder)
    assert shown(second.path, "INV-1") == ("N", None, "ask Sam")
    late = import_payrun(ledger, edit(no, tmp_path / "late.xlsx", finished="Y"))
    assert (late.status, late.finished) == ("imported", False)
    assert run(ledger, folder).run_id == first.run_id

    march = run(ledger, folder, run_date=MAR)
    assert shown(march.path, "INV-1") == (None, "N (Feb 2027)", "ask Sam")
    assert import_payrun(ledger, edit(march.path, tmp_path / "march.xlsx", {"INV-1": "Y"})).applied == 1
    assert decisions(ledger) == {"INV-1": ("Y", "ask Sam")}
    assert shown(run(ledger, folder, run_date=MAR).path, "INV-1") == ("Y", None, "ask Sam")


def test_older_revision_cannot_undo_a_newer_answer(ledger, folder, tmp_path):
    seed(ledger, "INV-1", "INV-2")
    first, second = run(ledger, folder), run(ledger, folder)
    import_payrun(ledger, edit(second.path, tmp_path / "new.xlsx", {"INV-1": "N"}))
    older = edit(first.path, tmp_path / "older.xlsx", {"INV-1": "Y", "INV-2": "Y"})
    result = import_payrun(ledger, older)
    assert (result.status, result.applied, result.conflicts) == ("imported", 1, 1)
    assert result.lines == (read_sheet(older).lines["INV-1"].row,)
    assert decisions(ledger) == {"INV-1": ("N", None), "INV-2": ("Y", None)}


def test_newest_revision_with_a_conflict_stays_open(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    first, second = run(ledger, folder), run(ledger, folder)
    import_payrun(ledger, edit(first.path, tmp_path / "first.xlsx", {"INV-1": "N"}))
    result = import_payrun(ledger, edit(second.path, tmp_path / "second.xlsx", {"INV-1": "Y"}, finished="Y"))
    assert (result.conflicts, result.finished) == (1, False)
    assert decisions(ledger) == {"INV-1": ("N", None)}
    assert run(ledger, folder).run_id == first.run_id


def test_a_note_alone_does_not_revive_last_months_answer(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    import_payrun(ledger, edit(run(ledger, folder).path, tmp_path / "feb.xlsx", {"INV-1": "Y"}))
    march = run(ledger, folder, run_date=MAR)
    import_payrun(ledger, edit(march.path, tmp_path / "march.xlsx", notes={"INV-1": "chase"}))
    assert shown(run(ledger, folder, run_date=MAR).path, "INV-1") == (None, "Y (Feb 2027)", "chase")


def test_emptied_cells_do_not_erase_answers(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    output = run(ledger, folder)
    import_payrun(ledger, edit(output.path, tmp_path / "typed.xlsx", {"INV-1": "Y"}, notes={"INV-1": "keep"}))
    second = run(ledger, folder)
    blank = edit(second.path, tmp_path / "blank.xlsx", {"INV-1": "  "}, notes={"INV-1": None})
    assert import_payrun(ledger, blank).applied == 0
    assert decisions(ledger) == {"INV-1": ("Y", "keep")}


def test_answers_are_read_however_the_owner_types_them(ledger, folder, tmp_path):
    seed(ledger, "INV-1", "INV-2", "INV-3", "INV-4")
    typed = {"INV-1": " yes ", "INV-2": "n", "INV-3": "No", "INV-4": "y"}
    notes = {"INV-1": "=SUM(1)", "INV-2": 42, "INV-3": " two\r\nlines ", "INV-4": datetime(2027, 2, 9)}
    output = run(ledger, folder)
    import_payrun(ledger, edit(output.path, tmp_path / "typed.xlsx", typed, notes=notes))
    wanted = {
        "INV-1": ("Y", "=SUM(1)"), "INV-2": ("N", "42"), "INV-3": ("N", "two\nlines"), "INV-4": ("Y", "2027-02-09"),
    }
    assert decisions(ledger) == wanted
    second = run(ledger, folder)
    assert read_sheet(second.path).lines["INV-1"].cells[12].data_type == "s"
    unchanged = import_payrun(ledger, edit(second.path, tmp_path / "unchanged.xlsx"))
    assert (unchanged.applied, unchanged.conflicts) == (0, 0)
    assert decisions(ledger) == wanted


def sort_lines(sheet, _book):
    """Sort every row below the headings, as Excel's sort does."""
    top = heading_row(sheet) + 1
    rows = [[sheet.cell(row, column).value for column in range(1, 15)] for row in range(top, sheet.max_row + 1)]
    rows.sort(key=lambda row: str(row[0]), reverse=True)
    for offset, row in enumerate(rows):
        for column, value in enumerate(row, start=1):
            sheet.cell(top + offset, column).value = value


def delete_line(sheet, _book):
    sheet.delete_rows(row_of(sheet, "INV-2"))


def insert_rows_on_top(sheet, _book):
    sheet.insert_rows(1, 2)


@pytest.mark.parametrize(
    ("action", "answers"),
    [
        (sort_lines, {"INV-1": ("Y", None), "INV-2": ("N", None)}),
        (delete_line, {"INV-1": ("Y", None)}),
        (insert_rows_on_top, {"INV-1": ("Y", None), "INV-2": ("N", None)}),
    ],
)
def test_sorting_and_deleting_lines_is_fine(ledger, folder, tmp_path, action, answers):
    seed(ledger, "INV-1", "INV-2")
    typed = edit(run(ledger, folder).path, tmp_path / "typed.xlsx", {"INV-1": "Y", "INV-2": "N"}, finished="Y")
    result = import_payrun(ledger, change(typed, tmp_path / "changed.xlsx", action))
    assert (result.status, result.finished) == ("imported", True)
    assert decisions(ledger) == answers


def test_answers_on_held_back_lines_are_stored_too(ledger, folder, tmp_path):
    ids = seed(ledger, "PAID")
    add_payment(ledger, ids["PAID"], 1000, "owner-evidenced")
    add_invoice(ledger, "DOUBT", 700, JANUARY, band="Low")
    add_invoice(ledger, "LATER", 800, FEB)
    typed = edit(run(ledger, folder).path, tmp_path / "t.xlsx", {"PAID": "N", "DOUBT": "Y", "LATER": "Y"})
    assert import_payrun(ledger, typed).applied == 3


def test_oversized_workbooks_are_refused_before_parsing(ledger, tmp_path, monkeypatch):
    bomb = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", b"0" * (payrun_sheet.MAX_UNPACKED_BYTES + 1))
    assert bomb.stat().st_size < payrun_sheet.MAX_FILE_BYTES
    monkeypatch.setattr(payrun_sheet, "load_workbook", lambda *_a, **_k: pytest.fail("parsed"))
    assert import_payrun(ledger, bomb).status == "payrun_unreadable"
    large = tmp_path / "large.xlsx"
    large.write_bytes(b"0" * (payrun_sheet.MAX_FILE_BYTES + 1))
    assert import_payrun(ledger, large).status == "payrun_unreadable"


def test_a_row_number_beyond_excel_is_refused_quickly(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    source = run(ledger, folder).path
    target = tmp_path / "far.xlsx"
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for item in old.namelist():
            data = old.read(item)
            if item == "xl/worksheets/sheet1.xml":
                data = data.replace(b"</sheetData>", b'<row r="99999999999"></row></sheetData>')
            new.writestr(item, data)
    assert import_payrun(ledger, target).status == "payrun_unreadable"


def test_failure_while_applying_rolls_everything_back(ledger, folder, tmp_path):
    seed(ledger, "INV-1", "INV-2")
    typed = edit(run(ledger, folder).path, tmp_path / "t.xlsx", {"INV-1": "Y", "INV-2": "Y"}, finished="Y")
    ledger.connection.execute(
        """CREATE TRIGGER broken BEFORE UPDATE OF state ON PayRuns
           BEGIN SELECT RAISE(ABORT, 'synthetic'); END"""
    )
    with pytest.raises(Exception, match="synthetic"):
        import_payrun(ledger, typed)
    assert decisions(ledger) == {}
    ledger.connection.execute("DROP TRIGGER broken")
    assert import_payrun(ledger, typed).finished


@pytest.mark.parametrize("seed_value", range(6))
def test_typing_is_only_replaced_by_later_typing(ledger, folder, tmp_path, seed_value):
    """Random runs, edits and old copies against a model that only counts time.

    Every note holds the moment it was typed, so a stored note may never go
    back in time, and typing in the newest revision must always be stored.
    """
    chance = random.Random(seed_value)
    numbers = ["INV-1", "INV-2"]
    seed(ledger, *numbers)
    live = [run(ledger, folder).path]
    imported, stored, clock = [], dict.fromkeys(numbers, 0), 0
    for step in range(25):
        event = chance.choice(["rerun", "type", "type", "type", "type in old", "old copy"])
        if event == "rerun":
            live.append(run(ledger, folder).path)
        elif event == "old copy" and imported:
            import_payrun(ledger, chance.choice(imported))
        elif event.startswith("type"):
            index = len(live) - 1 if event == "type" else chance.randrange(len(live))
            number = chance.choice(numbers)
            clock += 1
            live[index] = edit(live[index], tmp_path / f"{step}.xlsx", notes={number: f"note {clock}"})
            result = import_payrun(ledger, live[index])
            assert result.status == "imported"
            imported.append(live[index])
            if index == len(live) - 1 and not result.conflicts:
                assert decisions(ledger)[number][1] == f"note {clock}"
        for number, (_, note) in decisions(ledger).items():
            moment = int(note.split()[1]) if note else 0
            assert moment >= stored[number], (event, number)
            stored[number] = moment
    assert max(stored.values()) > 0


def test_workbook_bytes_are_the_ones_compared(ledger, folder, tmp_path):
    """A re-saved but untouched copy is a new file with no changes in it."""
    seed(ledger, "INV-1")
    output = run(ledger, folder)
    stream = io.BytesIO()
    load_workbook(output.path).save(stream)
    copy = tmp_path / "copy.xlsx"
    copy.write_bytes(stream.getvalue())
    result = import_payrun(ledger, copy)
    assert (result.status, result.applied, decisions(ledger)) == ("imported", 0, {})


def test_a_new_note_is_stored_beside_an_answer_that_conflicts(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    first, second = run(ledger, folder), run(ledger, folder)
    import_payrun(ledger, edit(second.path, tmp_path / "new.xlsx", {"INV-1": "N"}))
    result = import_payrun(ledger, edit(first.path, tmp_path / "old.xlsx", {"INV-1": "Y"}, notes={"INV-1": "call"}))
    assert (result.applied, result.conflicts) == (1, 1)
    assert decisions(ledger) == {"INV-1": ("N", "call")}


def test_a_sheet_without_invoices_can_still_be_finished(ledger, folder, tmp_path):
    empty = run(ledger, folder)
    result = import_payrun(ledger, edit(empty.path, tmp_path / "done.xlsx", finished="Y"))
    assert (result.status, result.applied, result.finished) == ("imported", 0, True)
    assert run(ledger, folder).run_id != empty.run_id


def test_a_new_month_first_imports_answers_typed_into_the_open_workbook(ledger, folder):
    seed(ledger, "INV-1")
    february = run(ledger, folder)
    # The owner types straight into the issued file and never imports it.
    edit(february.path, february.path, {"INV-1": "Y"}, notes={"INV-1": "paid by phone"})
    march = run(ledger, folder, run_date=MAR)
    assert decisions(ledger) == {"INV-1": ("Y", "paid by phone")}
    assert shown(march.path, "INV-1") == (None, "Y (Feb 2027)", "paid by phone")
    states = dict(ledger.connection.execute("SELECT id, state FROM PayRuns").fetchall())
    assert states == {february.run_id: "superseded", march.run_id: "open"}


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_a_new_month_stops_when_the_open_workbook_cannot_be_imported(ledger, folder, damage):
    seed(ledger, "INV-1")
    february = run(ledger, folder)
    if damage == "missing":
        february.path.unlink()
    else:
        february.path.write_bytes(b"not a workbook")
    files = sorted(folder.iterdir())
    with pytest.raises(ValueError, match="^payrun_previous_not_imported$"):
        run(ledger, folder, run_date=MAR)
    assert sorted(folder.iterdir()) == files
    assert [tuple(row) for row in ledger.connection.execute("SELECT id, state FROM PayRuns")] == [
        (february.run_id, "open"),
    ]
    if damage == "unreadable":
        assert open_reasons(ledger) == ["payrun_unreadable"]

    march = run(ledger, folder, run_date=MAR, override=True)
    states = dict(ledger.connection.execute("SELECT id, state FROM PayRuns").fetchall())
    assert states == {february.run_id: "superseded", march.run_id: "open"}


def test_an_issued_file_after_an_imported_copy_needs_no_import(ledger, folder, tmp_path):
    seed(ledger, "INV-1")
    february = run(ledger, folder)
    import_payrun(ledger, edit(february.path, tmp_path / "copy.xlsx", {"INV-1": "N"}))
    run(ledger, folder, run_date=MAR)
    assert decisions(ledger) == {"INV-1": ("N", None)}
    assert open_reasons(ledger) == []
