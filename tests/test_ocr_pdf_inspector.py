"""Exercise the opt-in pdf-inspector OCR adapter with a fake runtime."""

import importlib
import importlib.metadata
import os
import sys
import traceback
from types import SimpleNamespace

import pytest

from pipeline.ocr import OCRBackend, OCRError, read_ocr

DIST_VERSION = "1.27.2"
MODEL_REVISION = "oar-ocr-v0.7.0"


def _page(number, markdown, *, score=0.91, source="ocr", revision=MODEL_REVISION, ocr_model="default"):
    if ocr_model == "default":
        ocr_model = SimpleNamespace(name="oar-ocr", revision=revision)
    provenance = SimpleNamespace(source=source, ocr_confidence=score, ocr_model=ocr_model)
    return SimpleNamespace(page_number=number, markdown=markdown, provenance=provenance)


def _install_runtime(monkeypatch, handler):
    calls = []

    def process_pdf_with_ocr(path, **kwargs):
        calls.append((path, kwargs))
        return handler(path, kwargs)

    monkeypatch.setitem(sys.modules, "pdf_inspector", SimpleNamespace(process_pdf_with_ocr=process_pdf_with_ocr))
    return calls


@pytest.fixture
def adapter(monkeypatch):
    module = importlib.import_module("pipeline.ocr_pdf_inspector")
    monkeypatch.setattr(module, "version", lambda _name: DIST_VERSION)
    return module


@pytest.fixture
def model_dir(tmp_path, monkeypatch):
    directory = tmp_path / "ocr-models"
    directory.mkdir()
    monkeypatch.setenv("INVOICE_OCR_MODEL_DIR", str(directory))
    return directory


def test_import_loads_no_runtime_or_environment(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("import-time runtime access")

    monkeypatch.setitem(sys.modules, "pdf_inspector", None)
    monkeypatch.setattr(importlib.metadata, "version", forbidden)
    monkeypatch.delenv("INVOICE_OCR_MODEL_DIR", raising=False)
    environ_get = type(os.environ).get

    def guarded_get(self, key, default=None):
        if key == "INVOICE_OCR_MODEL_DIR":
            raise AssertionError("import-time model directory read")
        return environ_get(self, key, default)

    monkeypatch.setattr(type(os.environ), "get", guarded_get)
    monkeypatch.delitem(sys.modules, "pipeline.ocr_pdf_inspector", raising=False)
    module = importlib.import_module("pipeline.ocr_pdf_inspector")
    assert isinstance(module.backend, OCRBackend)
    assert callable(module.backend.render_page) and callable(module.backend.ocr)


def test_read_ocr_two_pages(adapter, model_dir, monkeypatch, tmp_path):
    markdown = {1: "First\n\n  \nSecond", 2: "Third\nFourth"}
    scores = {1: 0.91, 2: 0.74}

    def handle(path, kwargs):
        number = kwargs["page_numbers"][0]
        return SimpleNamespace(pages=[_page(number, markdown[number], score=scores[number])])

    calls = _install_runtime(monkeypatch, handle)
    path = tmp_path / "synthetic-scanned.pdf"
    text = read_ocr(path, 2, adapter.backend)

    assert calls == [
        (str(path), {"mode": "force", "page_numbers": [number],
                     "model_directory": str(model_dir), "offline": True})
        for number in (1, 2)
    ]
    assert (text.engine, text.version) == ("pdf-inspector", f"{DIST_VERSION}+{MODEL_REVISION}")
    assert text.markdown == "First\nSecond\nThird\nFourth"
    assert [(text.markdown[line.start:line.end], line.score) for line in text.lines] == [
        ("First", 0.91), ("Second", 0.91), ("Third", 0.74), ("Fourth", 0.74),
    ]


def test_render_request_carries_only_path_and_index(adapter, model_dir, monkeypatch, tmp_path):
    calls = _install_runtime(monkeypatch, lambda _path, _kwargs: SimpleNamespace(
        pages=[_page(4, "Text", score=0.5)]))

    path = tmp_path / "synthetic-scanned.pdf"
    request = adapter.backend.render_page(path, 3)
    assert vars(request) == {"path": path, "index": 3}
    adapter.backend.ocr(request)
    assert calls == [(str(path), {"mode": "force", "page_numbers": [4],
                                  "model_directory": str(model_dir), "offline": True})]


@pytest.mark.parametrize("index", [True, False, -1, 0.0, "0"])
def test_render_rejects_invalid_index(adapter, tmp_path, index):
    with pytest.raises(ValueError, match="invalid OCR page index"):
        adapter.backend.render_page(tmp_path / "synthetic-scanned.pdf", index)


@pytest.mark.parametrize("kind", ["unset", "empty", "missing", "file"])
def test_ocr_requires_existing_model_directory(adapter, monkeypatch, tmp_path, kind):
    calls = _install_runtime(monkeypatch, lambda _path, _kwargs: None)
    if kind == "unset":
        monkeypatch.delenv("INVOICE_OCR_MODEL_DIR", raising=False)
    elif kind == "empty":
        monkeypatch.setenv("INVOICE_OCR_MODEL_DIR", "")
    elif kind == "missing":
        monkeypatch.setenv("INVOICE_OCR_MODEL_DIR", str(tmp_path / "absent-models"))
    else:
        target = tmp_path / "model-path-file"
        target.write_text("file")
        monkeypatch.setenv("INVOICE_OCR_MODEL_DIR", str(target))
    with pytest.raises(OCRError, match="^ocr_engine_failed$"):
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert calls == []


def test_missing_runtime_is_engine_failure(adapter, model_dir, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "pdf_inspector", None)
    with pytest.raises(OCRError, match="^ocr_engine_failed$"):
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)


@pytest.mark.parametrize("failure", [ImportError, RuntimeError, FileNotFoundError])
def test_engine_failures_are_fixed_and_quiet(adapter, model_dir, monkeypatch, tmp_path, capsys, caplog, failure):
    canary = "runtime-canary-7f3a"
    document = tmp_path / "private-document-name-canary.pdf"

    def handle(path, kwargs):
        raise failure(f"{canary} reading {path}")

    _install_runtime(monkeypatch, handle)
    with pytest.raises(OCRError) as excinfo:
        read_ocr(document, 1, adapter.backend)
    assert str(excinfo.value) == "ocr_engine_failed"
    formatted = "".join(traceback.format_exception(excinfo.value))
    assert "ocr_engine_failed" in formatted
    out, err = capsys.readouterr()
    for leaked in (canary, document.name, str(model_dir)):
        assert leaked not in formatted
        assert leaked not in out + err
        assert leaked not in caplog.text


def test_blank_markdown_is_no_text(adapter, model_dir, monkeypatch, tmp_path):
    def handle(path, kwargs):
        return SimpleNamespace(pages=[_page(1, "\n  \n\t\n")])

    _install_runtime(monkeypatch, handle)
    with pytest.raises(OCRError) as excinfo:
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert str(excinfo.value) == "ocr_no_text"


_INVALID_SCORES = (None, True, False, "0.9", float("nan"), float("inf"), float("-inf"), -0.01, 1.01)
_INVALID_SOURCES = ("native", "fused")
_MISSING_REVISIONS = (
    ({"ocr_model": None}, "no-model"),
    ({"revision": None}, "none-revision"),
    ({"revision": ""}, "empty-revision"),
    ({"revision": "   "}, "blank-revision"),
    ({"revision": 123}, "non-string-revision"),
)
_UNSAFE_REVISIONS = (
    ("bad rev", "space"),
    ("rev!", "punctuation"),
    ("a" * 100, "too-long"),
    ("rev\nrev", "newline"),
)


@pytest.mark.parametrize("pages", [
    pytest.param([], id="no-pages"),
    pytest.param([_page(1, "Text"), _page(2, "Text")], id="extra-page"),
    pytest.param([_page(2, "Text")], id="wrong-page"),
    *[pytest.param([_page(1, "Text", score=score)], id=f"score-{score}") for score in _INVALID_SCORES],
    *[pytest.param([_page(1, "Text", source=source)], id=f"source-{source}") for source in _INVALID_SOURCES],
    *[pytest.param([_page(1, "Text", **kwargs)], id=label) for kwargs, label in _MISSING_REVISIONS],
    *[pytest.param([_page(1, "Text", revision=revision)], id=label) for revision, label in _UNSAFE_REVISIONS],
])
def test_invalid_page_result_is_safe_engine_failure(adapter, model_dir, monkeypatch, tmp_path, pages):
    _install_runtime(monkeypatch, lambda _path, _kwargs: SimpleNamespace(pages=pages))
    with pytest.raises(OCRError, match="^ocr_engine_failed$"):
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
