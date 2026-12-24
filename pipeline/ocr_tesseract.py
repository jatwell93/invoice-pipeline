"""Opt-in Tesseract OCR backend using system Poppler and Tesseract binaries."""

import re
import subprocess
from pathlib import Path

from .ocr import OCRBackend, OCRLine, OCRResult

_TSV_HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
_LEVELS = {"1", "2", "3", "4", "5"}
_RENDER_DPI = 300


def _run(args: list[str], *, data: bytes = b"") -> bytes:
    try:
        return subprocess.run(
            args,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError("tesseract command failed") from None


def _render_page(path: Path, index: int) -> bytes:
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("invalid OCR page index")
    page = str(index + 1)
    png = _run(
        ["pdftoppm", "-f", page, "-l", page, "-r", str(_RENDER_DPI), "-png", str(path.absolute())]
    )
    if not png:
        raise ValueError("empty OCR page render")
    return png


def _ocr(image: object) -> OCRResult:
    if not isinstance(image, bytes):
        raise ValueError("invalid OCR page image")
    version_output = _run(["tesseract", "--version"])
    match = re.fullmatch(
        rb"tesseract[ \t]+([0-9][A-Za-z0-9._+-]{0,63})[ \t]*",
        version_output.partition(b"\n")[0].removesuffix(b"\r"),
    )
    if match is None:
        raise ValueError("invalid tesseract version")
    tsv = _run(["tesseract", "stdin", "stdout", "tsv"], data=image)
    return OCRResult("tesseract", match[1].decode("ascii"), _lines(tsv))


def _lines(tsv: bytes) -> tuple[OCRLine, ...]:
    try:
        header, _, body = tsv.decode("utf-8").partition("\n")
        if header.removesuffix("\r") != _TSV_HEADER:
            raise ValueError("invalid TSV header")
        groups: dict[tuple[int, int, int, int], list[tuple[int, str, float]]] = {}
        for raw in body.split("\n"):
            if not raw.strip():
                continue
            fields = raw.removesuffix("\r").split("\t", 11)
            if len(fields) != 12 or fields[0] not in _LEVELS:
                raise ValueError("invalid TSV row")
            text = fields[11].strip()
            if fields[0] != "5" or not text:
                continue
            page, block, paragraph, line, word = map(int, fields[1:6])
            confidence = float(fields[10])
            if min(page, block, paragraph, line, word) < 1 or not 0 <= confidence <= 100:
                raise ValueError("invalid TSV values")
            groups.setdefault((page, block, paragraph, line), []).append((word, text, confidence))
    except ValueError:
        raise ValueError("invalid tesseract TSV") from None
    lines = []
    for key in sorted(groups):
        words = groups[key]
        words.sort(key=lambda entry: entry[0])
        lines.append(OCRLine(
            " ".join(entry[1] for entry in words),
            min(entry[2] for entry in words) / 100,
        ))
    return tuple(lines)


backend = OCRBackend(_render_page, _ocr)
