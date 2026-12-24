"""Exercise the owner-only comparison with synthetic PDFs and fake adapters."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline.ocr import OCRBackend, OCRLine, OCRResult
from scripts import ocr_compare
from tests import synthetic

LABELS = {
    "invoice_number": "INV-LABEL-7",
    "invoice_date": "2026-01-10",
    "supplier_abn": synthetic.VENDOR_ABN,
    "ex_gst": 10000,
    "gst": 1000,
    "inc_gst": 11000,
}


def _entry(index, kind="invoice"):
    row = {"id": f"doc-{index}", "file": f"fixture-filename-{index}.pdf", "kind": kind}
    return row if kind == "non_invoice" else {**row, "fields": LABELS.copy()}


def _inputs(tmp_path, rows):
    folder = tmp_path / "source-path-canary"
    folder.mkdir()
    for row in rows:
        (folder / row["file"]).write_bytes(synthetic.image_only_pdf())
    labels = tmp_path / "labels-path-canary.json"
    labels.write_text(json.dumps({"entities": synthetic.ENTITIES, "documents": rows}), encoding="utf-8")
    return ["--folder", str(folder), "--labels", str(labels)]


def _adapter(monkeypatch, name, texts):
    def recognize(file):
        print("adapter-stdout-canary")
        os.write(2, b"adapter-stderr-canary\n")
        text = texts[file]
        if text is None:
            raise RuntimeError("adapter-error-canary")
        return OCRResult("fake", "1.2", tuple(OCRLine(line, 0.95) for line in text.splitlines()))

    monkeypatch.setitem(sys.modules, name, SimpleNamespace(backend=OCRBackend(lambda path, _: path.name, recognize)))
    return ["--adapter", f"{name}:backend"]


def test_example_labels_match_reader_contract():
    path = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic" / "ocr_labels.example.json"
    _, labels = ocr_compare._labels(path)
    assert len(labels) == 10
    assert {label.kind for label in labels} == {"invoice", "credit_note", "non_invoice"}
    documents = json.loads(path.read_text(encoding="utf-8"))["documents"]
    for document in documents:
        if document["kind"] != "non_invoice":
            assert all(type(document["fields"][key]) is int for key in ("ex_gst", "gst", "inc_gst"))


def test_compares_two_engines_through_production_rail(tmp_path, monkeypatch, capfd):
    rows = [_entry(n) for n in range(1, 6)] + [_entry(6, "non_invoice")]
    args = _inputs(tmp_path, rows)
    monkeypatch.setattr(ocr_compare, "load_packs", lambda: [synthetic.pack()])
    invoice = synthetic.invoice_text().replace("INV-7", LABELS["invoice_number"]) + "raw-text-canary\n"
    texts = [invoice, invoice.replace("110.00", "119.00"), invoice.replace("ABN: 69 166 626 428\n", ""),
             invoice.replace("69 166 626 428", "69 166 626 429"), invoice.replace("LABEL-7", "LABEL-70"),
             "Account Statement"]
    args += _adapter(monkeypatch, "ocr_fake_a", dict(zip((row["file"] for row in rows), texts, strict=True)))
    args += _adapter(monkeypatch, "ocr_fake_b", {
        row["file"]: "Account Statement" if row["kind"] == "non_invoice" else invoice for row in rows
    })
    assert ocr_compare.main(args) == 0
    out, err = capfd.readouterr()
    assert not err
    first, second = json.loads(out)["engines"]
    assert (first["id"], second["id"]) == ("engine-1", "engine-2")
    assert {
        key: first[key] for key in (
            "documents_attempted", "expected_invoice_or_credit", "unsupported_or_unreadable", "adapter_errors",
            "pre_rail_no_candidate", "non_invoice_or_credit", "rail_attempts", "rail_rejections",
            "rail_rejection_rate", "arithmetic_rejections", "rail_passing", "rail_passing_wrong",
            "rail_passing_wrong_rate",
        )
    } == {
        "documents_attempted": 6, "expected_invoice_or_credit": 5, "unsupported_or_unreadable": 0,
        "adapter_errors": 0, "pre_rail_no_candidate": 1, "non_invoice_or_credit": 1,
        "rail_attempts": 4, "rail_rejections": 2, "rail_rejection_rate": 0.5,
        "arithmetic_rejections": 1, "rail_passing": 2, "rail_passing_wrong": 1, "rail_passing_wrong_rate": 0.5,
    }
    assert first["key_fields"]["invoice_number"] == {
        "exact_matches": 3, "expected_values": 5, "exact_match_rate": 0.6, "digit_edits": 1,
        "compared_values": 4, "reference_digits": 4, "digit_edit_rate": 0.25,
    }
    assert first["key_fields"]["inc_gst"]["digit_edits"] == 1
    assert first["key_fields"]["inc_gst"]["reference_digits"] == 20
    assert first["key_fields"]["supplier_abn"]["compared_values"] == 3
    assert first["key_fields"]["supplier_abn"]["exact_matches"] == 3
    assert first["key_fields"]["invoice_date"]["exact_matches"] == 4
    assert (second["rail_attempts"], second["rail_passing_wrong"], second["rail_passing_wrong_rate"]) == (5, 0, 0)
    assert set(second["key_fields"]) == set(LABELS)
    assert all(field["exact_match_rate"] == 1 and field["digit_edit_rate"] == 0
               for field in second["key_fields"].values())
    for engine in (first, second):
        assert [item["id"] for item in engine["documents"]] == [row["id"] for row in rows]
        assert all(set(item) == {"id", "elapsed_ms"} and item["elapsed_ms"] >= 0 for item in engine["documents"])
    for token in ("fixture-filename", "source-path", "labels-path", "adapter-", "raw-text-canary", "ocr_fake_",
                  LABELS["invoice_number"], LABELS["supplier_abn"], LABELS["invoice_date"], "119.00"):
        assert token not in out


@pytest.mark.parametrize(("number", "exact", "wrong", "edits"), [
    pytest.param("48162Ri", 1, 0, 0, id="suffix-case"),
    pytest.param("48163RI", 0, 1, 1, id="changed-digit"),
    pytest.param("48162", 0, 1, 0, id="missing-suffix"),
])
def test_invoice_number_uses_ledger_identity(tmp_path, monkeypatch, capfd, number, exact, wrong, edits):
    row = _entry(1)
    row["fields"]["invoice_number"] = "48162RI"
    args = _inputs(tmp_path, [row])
    monkeypatch.setattr(ocr_compare, "load_packs", lambda: [synthetic.pack()])
    invoice = synthetic.invoice_text().replace("INV-7", number)
    args += _adapter(monkeypatch, "ocr_fake_number", {row["file"]: invoice})
    assert ocr_compare.main(args) == 0
    out, err = capfd.readouterr()
    assert not err
    [report] = json.loads(out)["engines"]
    assert report["rail_passing"] == 1
    assert report["rail_passing_wrong"] == wrong
    metrics = report["key_fields"]["invoice_number"]
    assert metrics["exact_matches"] == exact
    assert metrics["digit_edits"] == edits


@pytest.mark.parametrize("empty", [True, False])
def test_no_rail_coverage_is_not_a_pass(tmp_path, monkeypatch, capfd, empty):
    rows = [] if empty else [_entry(1), {**_entry(2), "file": "unsupported-canary.ods"}]
    args = _inputs(tmp_path, rows)
    monkeypatch.setattr(ocr_compare, "load_packs", lambda: [synthetic.pack()])
    args += _adapter(monkeypatch, "ocr_fake_errors", {"fixture-filename-1.pdf": None})
    assert ocr_compare.main(args) == 0
    out, err = capfd.readouterr()
    assert not err
    [report] = json.loads(out)["engines"]
    assert report["documents_attempted"] == report["pre_rail_no_candidate"] == (0 if empty else 2)
    assert report["unsupported_or_unreadable"] == report["adapter_errors"] == (0 if empty else 1)
    assert report["rail_attempts"] == report["rail_passing"] == 0
    assert report["rail_rejection_rate"] is report["rail_passing_wrong_rate"] is None
    assert report["key_fields"]["invoice_number"]["exact_match_rate"] == (None if empty else 0)
    assert report["key_fields"]["invoice_number"]["digit_edit_rate"] is None
    for token in ("adapter-error-canary", "fixture-filename", "unsupported-canary", "adapter-stderr-canary"):
        assert token not in out


@pytest.mark.parametrize(("field", "bad"), [
    ("invoice_date", "secret-invalid-date"), ("supplier_abn", "12345678900"),
    ("inc_gst", 12.34), ("gst", True), ("invoice_number", ""), ("ex_gst", None),
])
def test_bad_labels_require_no_engine_and_emit_no_details(tmp_path, capfd, field, bad):
    row = _entry(1)
    row["fields"][field] = bad
    args = _inputs(tmp_path, [row]) + ["--adapter", "unimportable_private_adapter:backend"]
    assert ocr_compare.main(args) == 2
    assert capfd.readouterr() == ("", "ocr_compare: invalid_labels\n")


@pytest.mark.parametrize(("kind", "total"), [
    ("invoice", -11000), ("invoice", 0), ("credit_note", 11000), ("credit_note", 0),
])
def test_rejects_label_total_with_wrong_sign(tmp_path, capfd, kind, total):
    row = _entry(1, kind)
    row["fields"]["inc_gst"] = total
    args = _inputs(tmp_path, [row]) + ["--adapter", "unimportable_private_adapter:backend"]
    assert ocr_compare.main(args) == 2
    assert capfd.readouterr() == ("", "ocr_compare: invalid_labels\n")


def test_credit_kind_and_signed_amounts_count_in_comparison(tmp_path, monkeypatch, capfd):
    rows = [_entry(1, "credit_note"), _entry(2, "credit_note")]
    for row in rows:
        row["fields"].update(ex_gst=-10000, gst=-1000, inc_gst=-11000)
    args = _inputs(tmp_path, rows)
    vendor = synthetic.pack()
    for name in ("ex_gst", "gst", "inc_gst"):
        vendor["fields"][name]["regex"] = vendor["fields"][name]["regex"].replace(r"([\d,.]+)", r"(-?[\d,.]+)")
    vendor["fields"]["ref_invoice"] = r"Original Invoice: ([A-Z0-9-]+)"
    monkeypatch.setattr(ocr_compare, "load_packs", lambda: [vendor])
    invoice = synthetic.invoice_text().replace("INV-7", LABELS["invoice_number"])
    credit = invoice.replace("Tax Invoice", "ADJUSTMENT NOTE").replace("GST: ", "GST: -")
    credit = credit.replace("Total: ", "Total: -") + "Original Invoice: INV-6\n"
    args += _adapter(monkeypatch, "ocr_fake_kinds", {rows[0]["file"]: credit, rows[1]["file"]: invoice})
    assert ocr_compare.main(args) == 0
    out, err = capfd.readouterr()
    assert not err
    [report] = json.loads(out)["engines"]
    assert (report["rail_passing"], report["rail_passing_wrong"], report["rail_passing_wrong_rate"]) == (2, 1, 0.5)
    assert report["key_fields"]["inc_gst"]["exact_matches"] == 1


def test_cli_errors_and_help_do_not_echo_inputs(tmp_path, capfd):
    with pytest.raises(SystemExit) as invalid:
        ocr_compare.main(["folder-secret", "--unknown", "filename-secret"])
    assert invalid.value.code == 2
    assert capfd.readouterr() == ("", "ocr_compare: invalid_arguments\n")
    with pytest.raises(SystemExit) as help_result:
        ocr_compare.main(["--help", "folder-secret"])
    assert help_result.value.code == 0
    out, err = capfd.readouterr()
    assert not err and all(option in out for option in ("--folder", "--labels", "--adapter"))
    assert "folder-secret" not in out and "default:" not in out
    args = _inputs(tmp_path, []) + ["--adapter", "bad-module-secret:backend"]
    assert ocr_compare.main(args) == 2
    assert capfd.readouterr() == ("", "ocr_compare: invalid_adapter\n")
