"""Compare trusted local OCR adapters using owner-supplied PDF labels."""

import argparse
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from importlib import import_module
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from pipeline.documents import ExtractionResult
from pipeline.entities import valid_abn
from pipeline.extract import process
from pipeline.ocr import OCRBackend
from pipeline.statements import normalize_reference
from pipeline.vendors import load_packs

_INVOICE_KINDS = {"invoice", "credit_note"}
_NON_INVOICE_KINDS = {"fred_report", "proforma", "reminder", "remittance", "statement"}
_MONEY_FIELDS = ("ex_gst", "gst", "inc_gst")
_FIELDS = ("invoice_number", "invoice_date", "supplier_abn", *_MONEY_FIELDS)
_DOC_ID = re.compile(r"doc-[0-9]{1,9}")
_ADAPTER = re.compile(r"([A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*):([A-Za-z_][A-Za-z_0-9]*)")
_ABN = re.compile(r"[0-9]{11}")


class _InputError(ValueError):
    """An input failure with a fixed diagnostic."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, "ocr_compare: invalid_arguments\n")


@dataclass(frozen=True)
class _Label:
    id: str
    file: str
    kind: str
    fields: dict[str, str | date | Decimal]


def _gold_fields(raw: Any, kind: str) -> dict[str, str | date | Decimal]:
    if not isinstance(raw, dict) or raw.keys() != set(_FIELDS):
        raise _InputError("invalid_labels")
    number, printed_date, abn = (raw[key] for key in _FIELDS[:3])
    if (
        not isinstance(number, str) or not number.strip() or not number.isprintable()
        or not isinstance(printed_date, str)
        or not isinstance(abn, str) or not _ABN.fullmatch(abn) or not valid_abn(abn)
    ):
        raise _InputError("invalid_labels")
    invoice_date = date.fromisoformat(printed_date)
    if invoice_date.isoformat() != printed_date:
        raise _InputError("invalid_labels")
    fields: dict[str, str | date | Decimal] = {
        "invoice_number": number, "invoice_date": invoice_date, "supplier_abn": abn,
    }
    for key in _MONEY_FIELDS:
        cents = raw[key]
        if type(cents) is not int or not -(2**63) <= cents < 2**63:
            raise _InputError("invalid_labels")
        if key == "inc_gst" and (cents == 0 or (cents > 0) != (kind == "invoice")):
            raise _InputError("invalid_labels")
        fields[key] = Decimal(cents).scaleb(-2)
    return fields


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _InputError("invalid_labels")
        obj[key] = value
    return obj


def _labels(path: Path) -> tuple[list[dict[str, Any]], list[_Label]]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(manifest, dict) or manifest.keys() != {"entities", "documents"}:
            raise _InputError("invalid_labels")
        entities, documents = manifest["entities"], manifest["documents"]
        if not isinstance(entities, list) or not entities or not isinstance(documents, list):
            raise _InputError("invalid_labels")
        for entity in entities:
            if (
                not isinstance(entity, dict) or not entity.keys() <= {"id", "name", "abn"}
                or not all(isinstance(entity.get(key), str) and entity[key].strip() for key in ("id", "name"))
                or ("abn" in entity and (
                    not isinstance(entity["abn"], str) or not _ABN.fullmatch(entity["abn"]) or not valid_abn(entity["abn"])
                ))
            ):
                raise _InputError("invalid_labels")
        if len({entity["id"] for entity in entities}) != len(entities):
            raise _InputError("invalid_labels")
        ids: set[str] = set()
        files: set[str] = set()
        labels = []
        for row in documents:
            if not isinstance(row, dict):
                raise _InputError("invalid_labels")
            doc_id, file, kind = row.get("id"), row.get("file"), row.get("kind")
            if (
                not isinstance(doc_id, str) or not _DOC_ID.fullmatch(doc_id) or doc_id in ids
                or not isinstance(file, str) or not file.strip() or not file.isprintable()
                or file in {".", ".."} or "/" in file or "\\" in file or ":" in file or file.casefold() in files
                or not isinstance(kind, str) or kind not in _INVOICE_KINDS | {"non_invoice"}
            ):
                raise _InputError("invalid_labels")
            required = {"id", "file", "kind"} if kind == "non_invoice" else {"id", "file", "kind", "fields"}
            if row.keys() != required:
                raise _InputError("invalid_labels")
            fields = {} if kind == "non_invoice" else _gold_fields(row["fields"], kind)
            labels.append(_Label(doc_id, file, kind, fields))
            ids.add(doc_id)
            files.add(file.casefold())
        return entities, labels
    except (OSError, ValueError, RecursionError):
        raise _InputError("invalid_labels") from None


def _load_adapter(spec: str) -> OCRBackend:
    match = _ADAPTER.fullmatch(spec)
    if match is None:
        raise _InputError("invalid_adapter")
    try:
        module, attribute = match.groups()
        backend = getattr(import_module(module), attribute)
    except (Exception, SystemExit):
        raise _InputError("invalid_adapter") from None
    if not isinstance(backend, OCRBackend) or not callable(backend.render_page) or not callable(backend.ocr):
        raise _InputError("invalid_adapter")
    return backend


@contextmanager
def _quiet() -> Iterator[None]:
    """Keep adapter and parser diagnostics off both report streams."""
    sys.stdout.flush()
    sys.stderr.flush()
    with open(os.devnull, "w", encoding="utf-8") as sink, ExitStack() as stack:
        for fd in (1, 2):
            saved = os.dup(fd)
            stack.callback(os.close, saved)
            stack.callback(os.dup2, saved, fd)
            os.dup2(sink.fileno(), fd)
        with redirect_stdout(sink), redirect_stderr(sink):
            yield


def _rate(count: int, total: int) -> float | None:
    return count / total if total else None


def _digits(value: str | date | Decimal) -> str:
    text = format(value, ".2f") if isinstance(value, Decimal) else str(value)
    return re.sub(r"[^0-9]", "", text)


def _digit_distance(reference: str, observed: str) -> int:
    previous = list(range(len(observed) + 1))
    for index, expected_digit in enumerate(reference, 1):
        current = [index]
        for column, observed_digit in enumerate(observed, 1):
            current.append(min(current[-1] + 1, previous[column] + 1,
                               previous[column - 1] + (expected_digit != observed_digit)))
        previous = current
    return previous[-1]


@dataclass
class _FieldMetrics:
    expected_values: int = 0
    exact_matches: int = 0
    compared_values: int = 0
    reference_digits: int = 0
    digit_edits: int = 0

    def record(self, expected: str | date | Decimal, actual: str | date | Decimal | None, *, matched: bool) -> None:
        self.expected_values += 1
        self.exact_matches += matched
        if actual is None:
            return
        reference, observed = _digits(expected), _digits(actual)
        if reference and observed:
            self.compared_values += 1
            self.reference_digits += len(reference)
            self.digit_edits += _digit_distance(reference, observed)

    def report(self) -> dict[str, int | float | None]:
        return {
            **asdict(self),
            "exact_match_rate": _rate(self.exact_matches, self.expected_values),
            "digit_edit_rate": _rate(self.digit_edits, self.reference_digits),
        }


def _attempt(
    path: Path, backend: OCRBackend, packs: list[dict[str, Any]], entities: list[dict[str, Any]],
) -> ExtractionResult | None:
    if path.suffix.casefold() != ".pdf" or path.is_symlink() or not path.is_file():
        return None
    try:
        result = process(path, packs=packs, entities=entities, ocr_backend=backend)
    except SystemExit:
        # A local adapter should raise ordinary exceptions, not terminate the run.
        return ExtractionResult(False, "exception", provenance={"text_source": "ocr"})
    return result if result.provenance.get("text_source") == "ocr" else None


def _measure(
    index: int, backend: OCRBackend, folder: Path, labels: list[_Label],
    packs: list[dict[str, Any]], entities: list[dict[str, Any]],
) -> dict[str, Any]:
    fields = {name: _FieldMetrics() for name in _FIELDS}
    counts = dict.fromkeys((
        "expected_invoice_or_credit", "unsupported_or_unreadable", "adapter_errors", "pre_rail_no_candidate",
        "non_invoice_or_credit", "rail_attempts", "rail_rejections", "arithmetic_rejections",
        "rail_passing", "rail_passing_wrong",
    ), 0)
    timings = []
    for label in labels:
        start = perf_counter_ns()
        result = _attempt(folder / label.file, backend, packs, entities)
        timings.append({"id": label.id, "elapsed_ms": (perf_counter_ns() - start) / 1_000_000})

        counts["expected_invoice_or_credit"] += bool(label.fields)
        reached_rail = result is not None and result.kind in _INVOICE_KINDS and bool(result.verdicts)
        actual = result.fields if reached_rail else {}
        fields_match = True
        for name, expected in label.fields.items():
            value = actual.get(name)
            if type(value) is not type(expected):
                value = None
            matched = value is not None and (
                normalize_reference(value) == normalize_reference(expected)
                if name == "invoice_number" else value == expected
            )
            fields[name].record(expected, value, matched=matched)
            if not matched:
                fields_match = False

        if result is None:
            counts["unsupported_or_unreadable"] += 1
            counts["pre_rail_no_candidate"] += 1
        elif result.kind in _NON_INVOICE_KINDS:
            counts["non_invoice_or_credit"] += 1
        elif not reached_rail:
            counts["pre_rail_no_candidate"] += 1
            if result.kind == "exception":
                counts["adapter_errors"] += 1
        else:
            counts["rail_attempts"] += 1
            if result.accepted:
                counts["rail_passing"] += 1
                if result.kind != label.kind or not fields_match:
                    counts["rail_passing_wrong"] += 1
            else:
                counts["rail_rejections"] += 1
                if any(not item.ok and item.code in {"gst", "total"} for item in result.verdicts):
                    counts["arithmetic_rejections"] += 1
    return {
        "id": f"engine-{index}",
        "documents_attempted": len(labels),
        **counts,
        "rail_rejection_rate": _rate(counts["rail_rejections"], counts["rail_attempts"]),
        "arithmetic_rejection_rate": _rate(counts["arithmetic_rejections"], counts["rail_attempts"]),
        "rail_passing_wrong_rate": _rate(counts["rail_passing_wrong"], counts["rail_passing"]),
        "key_fields": {name: item.report() for name, item in fields.items()},
        "documents": timings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="ocr_compare", description=__doc__, allow_abbrev=False)
    parser.add_argument("--folder", required=True, metavar="FOLDER", help="folder containing the labelled PDFs")
    parser.add_argument("--labels", required=True, metavar="JSON", help="owner-supplied labels manifest")
    parser.add_argument("--adapter", required=True, action="append", metavar="MODULE:ATTRIBUTE",
                        help="trusted local OCRBackend; repeat to compare multiple adapters")
    args = parser.parse_args(argv)
    try:
        with _quiet():
            folder = Path(args.folder).resolve()
            if not folder.is_dir():
                raise _InputError("invalid_folder")
            entities, labels = _labels(Path(args.labels))
            backends = [_load_adapter(spec) for spec in args.adapter]
            packs = load_packs()
            report = {
                "engines": [_measure(index, backend, folder, labels, packs, entities)
                            for index, backend in enumerate(backends, 1)],
            }
    except _InputError as exc:
        print(f"ocr_compare: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("ocr_compare: comparison_failed", file=sys.stderr)
        return 2
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
