from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

import pytest
from openpyxl import load_workbook
from test_payrun import DAY, STORE, database, flag, invoice, pay, statement

from pipeline import payrun
from pipeline.payrun import generate_payrun, import_payrun


@pytest.fixture
def sample(tmp_path):
    db = database(tmp_path)
    invoice(db, "A")
    invoice(db, "B", confidence=45, confidence_band="Low")
    return db, generate_payrun(db, STORE, DAY, tmp_path)


def rows(sheet):
    return {r[1].value: r for r in sheet.iter_rows(min_row=4) if r[14].value}


def test_sheet(tmp_path):
    db = database(tmp_path)
    invoice(db, "A", confidence_reasons="verified")
    invoice(db, "B", confidence_band="Medium", confidence=70)
    invoice(db, "C", confidence=None)
    invoice(db, "D", currency="USD")
    pay(db, "owner-evidenced", {invoice(db, "E"): 1001})
    statement(db, "s")
    flag(db, "f", "s", "Missing Invoice", "missing", "Z")
    db.connection.commit()
    sheet = load_workbook(generate_payrun(db, STORE, DAY, tmp_path)).active
    assert (
        sheet.protection.sheet
        and sheet["B1"].value == db.table_rows("PayRuns")[0]["id"]
    )
    assert sheet["K3"].value == "Low" and sheet["J2"].value == "Confidence"
    data = rows(sheet)
    assert data["A"][11].value == "verified"
    assert data["A"][0].fill.patternType is None
    assert data["B"][0].fill.fgColor.rgb.endswith("FFEB9C")
    assert data["C"][0].fill.fgColor.rgb.endswith("FFC7CE")
    for ref, row in data.items():
        assert row[5].protection.locked
        for cell in row[12:14]:
            assert cell.protection.locked == (ref in ("E", "Z"))
            assert cell.number_format == "@"
        if ref in "CDEZ":
            assert row[7].value is None
    assert {
        (r[0].value, r[4].value, r[5].value)
        for r in sheet.rows
        if "subtotal" in str(r[0].value)
    } == {
        ("Normal subtotal", "AUD", 2002),
        ("Check first subtotal", "AUD", 1001),
        ("Check first subtotal", "USD", 1001),
    }


def test_awaiting_excludes_prior_edits_and_supplier_score(sample, tmp_path):
    db, path = sample
    book = load_workbook(path)
    row = rows(book["Pay-run"])["B"]
    row[12].value = "Y"
    row[13].value = "previous decision"
    book.save(path)
    invoice_id = row[14].value.removeprefix("invoice:")
    pay(db, "owner-evidenced", {invoice_id: 1001})
    awaiting = generate_payrun(db, STORE, DAY, tmp_path)
    sheet = load_workbook(awaiting)["Pay-run"]
    assert (sheet["J3"].value, sheet["K3"].value) == (95, "High")
    [locked] = [
        r for r in db.table_rows("PayRunLines") if r["kind"] == "Paid, awaiting bank"
    ]
    assert locked["choice"] is None and locked["notes"] is None
    with db.connection:
        db.connection.execute("UPDATE Payments SET payment_state='disputed'")
    reopened = generate_payrun(db, STORE, DAY, tmp_path)
    row = rows(load_workbook(reopened)["Pay-run"])["B"]
    assert [cell.value for cell in row[12:14]] == [None, None]


def test_normalize_owner_choices(sample):
    db, path = sample
    book = load_workbook(path)
    data = rows(book["Pay-run"])
    data["A"][12].value = " y "
    data["B"][12].value = "n "
    book.save(path)
    import_payrun(db, path)
    assert {r["choice"] for r in db.table_rows("PayRunLines")} == {"Y", "N"}


def test_roundtrip(sample, tmp_path):
    db, path = sample
    book = load_workbook(path)
    data = rows(book.active)
    for ref, choice, note in [("A", "Y", 123), ("B", "N", date(2026, 1, 2))]:
        data[ref][12].value = choice
        data[ref][13].value = note
    book.save(path)
    import_payrun(db, path)
    import_payrun(db, path)
    assert {(r["choice"], r["notes"]) for r in db.table_rows("PayRunLines")} == {
        ("Y", "123"),
        ("N", "2026-01-02"),
    }
    data["A"][12].value = data["A"][13].value = None
    data["B"][13].value = "new"
    book.save(path)
    before = path.read_bytes()
    empty = generate_payrun(db, "other", DAY, tmp_path)
    new = generate_payrun(db, STORE, DAY, tmp_path)
    assert new != path and path.read_bytes() == before
    data = rows(load_workbook(new).active)
    assert [c.value for c in data["A"][12:14]] == [None, None]
    assert [c.value for c in data["B"][12:14]] == ["N", "new"]
    import_payrun(db, empty)
    with pytest.raises(ValueError):
        import_payrun(db, path)


@pytest.mark.parametrize(
    "change",
    [
        "id",
        "entity",
        "duplicate",
        "missing",
        "extra",
        "locked",
        "subtotal",
        1,
        0.1,
        "X",
        "=1",
        "#REF!",
    ],
)
def test_atomic_rejection(sample, change):
    db, path = sample
    book = load_workbook(path)
    s = book.active
    a, b = rows(s).values()
    a[12].value = "Y"
    if change == "id":
        s["B1"] = "unknown"
    elif change == "entity":
        s["D1"] = "other"
    elif change == "duplicate":
        b[14].value = a[14].value
    elif change == "missing":
        s.delete_rows(b[0].row)
    elif change == "extra":
        s.append(["extra"])
    elif change == "locked":
        b[1].value = "changed"
    elif change == "subtotal":
        s.cell(s.max_row, 6).value = 0
    elif isinstance(change, (int, float)):
        b[5].value += change
    elif change == "X":
        b[12].value = change
    else:
        b[13].value = change
    book.save(path)
    with pytest.raises(ValueError):
        import_payrun(db, path)
    assert all(r["choice"] is None for r in db.table_rows("PayRunLines"))


@pytest.mark.parametrize("missing", [True, False])
def test_override(sample, tmp_path, missing):
    db, path = sample
    book = load_workbook(path)
    rows(book.active)["A"][12].value = "N"
    book.save(path)
    import_payrun(db, path)
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"broken")
    with pytest.raises(ValueError):
        generate_payrun(db, STORE, DAY, tmp_path)
    new = generate_payrun(db, STORE, DAY, tmp_path, override=True)
    assert rows(load_workbook(new).active)["A"][12].value == "N"


def test_publish_failure(sample, tmp_path, monkeypatch):
    db, path = sample
    before = path.read_bytes()

    def fail(*args):
        raise FileExistsError

    monkeypatch.setattr(payrun.os, "link", fail)
    with pytest.raises(FileExistsError):
        generate_payrun(db, STORE, DAY, tmp_path)
    assert path.read_bytes() == before and list(tmp_path.glob("*.xlsx")) == [path]
    import_payrun(db, path)


def test_concurrent(sample, tmp_path, monkeypatch):
    db, _ = sample
    barrier = Barrier(2)
    original = payrun._open_run

    def sync(*args):
        row = original(*args)
        if not args[0].in_transaction:
            barrier.wait(timeout=10)
        return row

    monkeypatch.setattr(payrun, "_open_run", sync)

    def run(_):
        other = database(tmp_path)
        try:
            generate_payrun(other, STORE, DAY, tmp_path)
            return True
        except ValueError:
            return False
        finally:
            other.close()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2))) == [False, True]
    assert len(db.table_rows("PayRuns")) == 2


def test_formatted_notes_and_invalid_auto_import(sample, tmp_path):
    db, path = sample
    book = load_workbook(path)
    data = rows(book["Pay-run"])
    note = data["A"][13]
    note.value = 23
    note.number_format = "0000"
    data["B"][12].value = "invalid"
    book.save(path)
    with pytest.raises(ValueError):
        generate_payrun(db, STORE, DAY, tmp_path)
    assert db.table_rows("PayRuns")[0]["status"] == "open"
    data["B"][12].value = "Y"
    book.save(path)
    new = generate_payrun(db, STORE, DAY, tmp_path)
    assert rows(load_workbook(new)["Pay-run"])["A"][13].value == "0023"
