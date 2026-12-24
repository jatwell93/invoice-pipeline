"""Exercise the opt-in Tesseract OCR adapter with a fake subprocess runtime."""

import importlib
import math
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from pipeline.ocr import OCRBackend, OCRError, read_ocr

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
VERSION_OUTPUT = b"tesseract 5.3.4\n leptonica-1.82.0 build details ignored\n"
IMAGES = {1: b"\x89PNG-synthetic-page-one", 2: b"\x89PNG-synthetic-page-two"}
DOCUMENT = Path("synthetic invoice.pdf")


def _row(level, text, conf, *, page=1, block=1, paragraph=1, line=1, word=1):
    return "\t".join([
        level, str(page), str(block), str(paragraph), str(line), str(word),
        "10", "20", "30", "12", str(conf), text,
    ])


def word(text, conf, *, page=1, block=1, paragraph=1, line=1, word=1):
    return _row("5", text, conf, page=page, block=block, paragraph=paragraph, line=line, word=word)


def tsv(*rows):
    return (HEADER + "\n" + "\n".join(rows) + "\n").encode("utf-8")


def _page_of(image):
    for number, png in IMAGES.items():
        if image == png:
            return number
    raise AssertionError("unexpected image bytes")


def _pages_handle(tsvs):
    def handle(args, kwargs):
        if args[0] == "pdftoppm":
            return IMAGES[int(args[2])]
        if args == ["tesseract", "--version"]:
            return VERSION_OUTPUT
        assert args == ["tesseract", "stdin", "stdout", "tsv"]
        return tsvs[_page_of(kwargs["input"])]
    return handle


def _install(monkeypatch, handle):
    calls = []

    def run(args, **kwargs):
        calls.append((list(args), dict(kwargs)))
        outcome = handle(list(args), dict(kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(args, 0, stdout=outcome)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.fixture
def adapter():
    return importlib.import_module("pipeline.ocr_tesseract")


def test_import_loads_no_subprocess(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("import-time subprocess access")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.delitem(sys.modules, "pipeline.ocr_tesseract", raising=False)
    module = importlib.import_module("pipeline.ocr_tesseract")
    assert isinstance(module.backend, OCRBackend)
    assert callable(module.backend.render_page) and callable(module.backend.ocr)


def test_read_ocr_two_pages_sorts_lines_and_words(adapter, monkeypatch):
    page_one = tsv(
        _row("4", "", "-1", page=1, block=1, paragraph=1, line=1, word=0),
        word("", "nan", page=1, block=9, paragraph=9, line=9, word=0),
        word("  \u00a0  ", "bogus", page=1, block=9, paragraph=9, line=9, word=-3),
        word("Second", 95, page=1, block=2, line=1),
        word("again", 85, page=1, line=2),
        word("world", 70, page=1, line=1, word=2),
        word("Hello", 92, page=1, line=1, word=1),
    )
    page_two = tsv(
        word("page", 91, page=2, word=2),
        word("Next", 88, page=2, word=1),
    )
    calls = _install(monkeypatch, _pages_handle({1: page_one, 2: page_two}))

    text = read_ocr(DOCUMENT, 2, adapter.backend)

    expected_path = str(DOCUMENT.absolute())
    assert [call[0] for call in calls] == [
        ["pdftoppm", "-f", "1", "-l", "1", "-r", "300", "-png", expected_path],
        ["tesseract", "--version"],
        ["tesseract", "stdin", "stdout", "tsv"],
        ["pdftoppm", "-f", "2", "-l", "2", "-r", "300", "-png", expected_path],
        ["tesseract", "--version"],
        ["tesseract", "stdin", "stdout", "tsv"],
    ]
    for args, kwargs in calls:
        assert isinstance(args, list)
        assert all(isinstance(part, str) for part in args)
        assert not kwargs.get("shell", False)
        assert kwargs["check"] is True
        assert kwargs["stdout"] is subprocess.PIPE
        assert kwargs["stderr"] is subprocess.DEVNULL
        timeout = kwargs["timeout"]
        assert isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
        assert math.isfinite(timeout) and timeout > 0
    tsv_inputs = [kwargs["input"] for args, kwargs in calls
                  if args == ["tesseract", "stdin", "stdout", "tsv"]]
    assert tsv_inputs == [IMAGES[1], IMAGES[2]]
    other_inputs = [kwargs["input"] for args, kwargs in calls
                    if args != ["tesseract", "stdin", "stdout", "tsv"]]
    assert other_inputs == [b""] * 4
    assert (text.engine, text.version) == ("tesseract", "5.3.4")
    assert text.markdown == "Hello world\nagain\nSecond\nNext page"
    assert [(text.markdown[line.start:line.end], line.score) for line in text.lines] == [
        ("Hello world", 0.70), ("again", 0.85), ("Second", 0.95), ("Next page", 0.88),
    ]


def test_render_page_uses_one_based_page_number(adapter, monkeypatch):
    calls = _install(monkeypatch, lambda args, kwargs: b"\x89PNG-page-four")

    result = adapter.backend.render_page(DOCUMENT, 3)

    assert result == b"\x89PNG-page-four"
    assert calls[0][0] == [
        "pdftoppm", "-f", "4", "-l", "4", "-r", "300", "-png", str(DOCUMENT.absolute()),
    ]


def test_render_page_passes_300_dpi(adapter, monkeypatch):
    calls = _install(monkeypatch, lambda args, kwargs: b"\x89PNG-page-one")

    result = adapter.backend.render_page(DOCUMENT, 0)

    assert result == b"\x89PNG-page-one"
    assert calls[0][0] == [
        "pdftoppm", "-f", "1", "-l", "1", "-r", "300", "-png", str(DOCUMENT.absolute()),
    ]


@pytest.mark.parametrize("index", [True, False, -1, 0.0, "0"])
def test_render_rejects_invalid_index(adapter, tmp_path, index):
    with pytest.raises(ValueError, match="invalid OCR page index"):
        adapter.backend.render_page(tmp_path / "synthetic-scanned.pdf", index)


@pytest.mark.parametrize("image", ["bytes?", bytearray(b"x"), None, 12])
def test_ocr_requires_bytes_image(adapter, image):
    with pytest.raises(ValueError, match="invalid OCR page image"):
        adapter.backend.ocr(image)


def test_empty_render_is_render_failure_without_engine(adapter, monkeypatch, tmp_path):
    document = tmp_path / "synthetic-scanned.pdf"

    def handle(args, kwargs):
        assert args[0] == "pdftoppm"
        return b""

    calls = _install(monkeypatch, handle)
    with pytest.raises(OCRError) as excinfo:
        read_ocr(document, 1, adapter.backend)
    assert str(excinfo.value) == "ocr_render_failed"
    assert [call[0] for call in calls] == [
        ["pdftoppm", "-f", "1", "-l", "1", "-r", "300", "-png", str(document.absolute())]
    ]


@pytest.mark.parametrize("stage", ["render", "version", "recognize"])
@pytest.mark.parametrize("kind", ["missing", "exit", "timeout"])
def test_subprocess_failures_are_safe_stage_errors(
    adapter, monkeypatch, tmp_path, capsys, caplog, stage, kind
):
    canary = "subprocess-canary-7f3a"
    document = tmp_path / "private-document-name-canary.pdf"

    def handle(args, kwargs):
        failing = (
            (stage == "render" and args[0] == "pdftoppm")
            or (stage == "version" and args == ["tesseract", "--version"])
            or (stage == "recognize" and args == ["tesseract", "stdin", "stdout", "tsv"])
        )
        if failing:
            if kind == "missing":
                raise FileNotFoundError(2, f"{canary} no such binary", args[0])
            if kind == "exit":
                raise subprocess.CalledProcessError(
                    3, list(args),
                    output=f"{canary}-stdout".encode(), stderr=f"{canary}-stderr".encode(),
                )
            raise subprocess.TimeoutExpired(
                list(args), 30,
                output=f"{canary}-out".encode(), stderr=f"{canary}-err".encode(),
            )
        if args[0] == "pdftoppm":
            return IMAGES[int(args[2])]
        if args == ["tesseract", "--version"]:
            return VERSION_OUTPUT
        return tsv(word("Hi", 90))

    _install(monkeypatch, handle)
    expected = "ocr_render_failed" if stage == "render" else "ocr_engine_failed"
    with pytest.raises(OCRError) as excinfo:
        read_ocr(document, 1, adapter.backend)
    assert str(excinfo.value) == expected
    formatted = "".join(traceback.format_exception(excinfo.value))
    out, err = capsys.readouterr()
    for leaked in (canary, document.name, str(document.absolute())):
        assert leaked not in formatted
        assert leaked not in out + err
        assert leaked not in caplog.text


def test_version_is_read_for_every_page(adapter, monkeypatch, tmp_path):
    document = tmp_path / "synthetic-scanned.pdf"
    version_calls = []

    def handle(args, kwargs):
        if args[0] == "pdftoppm":
            return IMAGES[int(args[2])]
        if args == ["tesseract", "--version"]:
            version_calls.append(args)
            if len(version_calls) == 2:
                raise FileNotFoundError("tesseract vanished")
            return VERSION_OUTPUT
        return tsv(word("Hi", 90))

    calls = _install(monkeypatch, handle)
    with pytest.raises(OCRError) as excinfo:
        read_ocr(document, 2, adapter.backend)
    assert str(excinfo.value) == "ocr_engine_failed"
    assert len(version_calls) == 2
    assert sum(1 for args, _ in calls if args[0] == "pdftoppm") == 2
    assert sum(1 for args, _ in calls if args == ["tesseract", "stdin", "stdout", "tsv"]) == 1


@pytest.mark.parametrize("payload", [
    pytest.param(HEADER.encode("utf-8"), id="header-only"),
    pytest.param((HEADER + "\n").encode("utf-8"), id="header-newline"),
    pytest.param(tsv(word("", "90"), word("   ", "80"), _row("1", "", "-1")), id="blank-words"),
])
def test_no_usable_words_is_no_text(adapter, monkeypatch, tmp_path, payload):
    _install(monkeypatch, _pages_handle({1: payload}))
    with pytest.raises(OCRError) as excinfo:
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert str(excinfo.value) == "ocr_no_text"


def test_crlf_tsv_is_accepted(adapter, monkeypatch, tmp_path):
    payload = (HEADER + "\r\n" + word("Hi", 90) + "\r\n").encode("utf-8")
    _install(monkeypatch, _pages_handle({1: payload}))

    text = read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)

    assert (text.engine, text.version) == ("tesseract", "5.3.4")
    assert text.markdown == "Hi"
    assert [(text.markdown[line.start:line.end], line.score) for line in text.lines] == [("Hi", 0.9)]


@pytest.mark.parametrize(("output", "expected"), [
    pytest.param(b"tesseract 5.3.4\n leptonica-1.82.0\n", "5.3.4", id="plain"),
    pytest.param(b"tesseract 5.3.4\r\n leptonica-1.82.0\r\n", "5.3.4", id="crlf"),
    pytest.param(b"tesseract\t5.3.4\nsecond line\n", "5.3.4", id="tab-separated"),
])
def test_version_output_parsing(adapter, monkeypatch, tmp_path, output, expected):
    def handle(args, kwargs):
        if args[0] == "pdftoppm":
            return IMAGES[1]
        if args == ["tesseract", "--version"]:
            return output
        return tsv(word("Hi", 90))

    _install(monkeypatch, handle)
    text = read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert (text.engine, text.version) == ("tesseract", expected)


@pytest.mark.parametrize("output", [
    pytest.param(b"", id="empty"),
    pytest.param(b"tesseract\n", id="no-version"),
    pytest.param(b"tesseract x.y\n", id="non-numeric-version"),
    pytest.param(b"5.3.4\n", id="missing-name"),
    pytest.param(b"tesseract 5.3.4 extra\n", id="trailing-junk"),
    pytest.param(b"tesseract " + b"1" * 65 + b"\n", id="overlong-version"),
])
def test_unparseable_version_is_engine_failure(adapter, monkeypatch, tmp_path, output):
    def handle(args, kwargs):
        if args[0] == "pdftoppm":
            return IMAGES[1]
        if args == ["tesseract", "--version"]:
            return output
        return tsv(word("Hi", 90))

    _install(monkeypatch, handle)
    with pytest.raises(OCRError) as excinfo:
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert str(excinfo.value) == "ocr_engine_failed"


@pytest.mark.parametrize("payload", [
    pytest.param(b"", id="empty-output"),
    pytest.param(b"not a tsv\n" + tsv(word("Hi", 90)), id="bad-header"),
    pytest.param((HEADER.replace("\ttext", "") + "\n" + word("Hi", 90) + "\n").encode(), id="short-header"),
    pytest.param(b"\xff\xfe" + tsv(word("Hi", 90)), id="invalid-utf8"),
    pytest.param(tsv(_row("6", "Hi", "90")), id="level-out-of-range"),
    pytest.param(tsv(_row("x", "Hi", "90")), id="level-nonnumeric"),
    pytest.param(tsv("5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t90.0"), id="missing-text-column"),
    pytest.param(tsv(word("Hi", "nan")), id="conf-nan"),
    pytest.param(tsv(word("Hi", "inf")), id="conf-inf"),
    pytest.param(tsv(word("Hi", "-inf")), id="conf-neg-inf"),
    pytest.param(tsv(word("Hi", "-0.5")), id="conf-negative"),
    pytest.param(tsv(word("Hi", "100.1")), id="conf-over-100"),
    pytest.param(tsv(word("Hi", "abc")), id="conf-nonnumeric"),
    pytest.param(tsv(word("Hi", 90, page=0)), id="zero-page"),
    pytest.param(tsv(word("Hi", 90, page="x")), id="nonnumeric-page"),
    pytest.param(tsv(word("Hi", 90, block=-2)), id="negative-block"),
    pytest.param(tsv(word("Hi", 90, word=0)), id="zero-word"),
])
def test_malformed_tsv_is_engine_failure(adapter, monkeypatch, tmp_path, payload):
    _install(monkeypatch, _pages_handle({1: payload}))
    with pytest.raises(OCRError) as excinfo:
        read_ocr(tmp_path / "synthetic-scanned.pdf", 1, adapter.backend)
    assert str(excinfo.value) == "ocr_engine_failed"
