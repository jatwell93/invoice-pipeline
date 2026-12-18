"""Local adapter contract for rendering and recognizing image-only PDF pages."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

OCR_KEY_LINE_THRESHOLD = 0.80
_ENGINE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")


@dataclass(frozen=True)
class OCRLine:
    text: str
    score: float


@dataclass(frozen=True)
class OCRResult:
    engine: str
    version: str
    lines: tuple[OCRLine, ...]


@dataclass(frozen=True)
class OCRBackend:
    """Render zero-based pages and recognize one opaque image at a time."""

    render_page: Callable[[Path, int], object]
    ocr: Callable[[object], OCRResult]


@dataclass(frozen=True)
class ScoredLine:
    start: int
    end: int
    score: float


@dataclass(frozen=True)
class OCRText:
    markdown: str
    lines: tuple[ScoredLine, ...]
    engine: str
    version: str


class OCRError(ValueError):
    """An OCR failure identified by a fixed, non-document category."""


def read_ocr(path: Path, page_count: object, backend: OCRBackend) -> OCRText:
    if isinstance(page_count, bool) or not isinstance(page_count, int) or page_count < 1:
        raise OCRError("ocr_render_failed")
    identity: tuple[str, str] | None = None
    text: list[str] = []
    lines: list[ScoredLine] = []
    offset = 0
    for index in range(page_count):
        try:
            image = backend.render_page(path, index)
        except Exception:
            raise OCRError("ocr_render_failed") from None
        try:
            result = backend.ocr(image)
        except Exception:
            raise OCRError("ocr_engine_failed") from None
        if not isinstance(result, OCRResult) or not isinstance(result.lines, tuple):
            raise OCRError("ocr_invalid_result")
        page_identity = (result.engine, result.version)
        if not all(isinstance(value, str) and _ENGINE_TOKEN.fullmatch(value) for value in page_identity):
            raise OCRError("ocr_invalid_result")
        if identity is not None and identity != page_identity:
            raise OCRError("ocr_invalid_result")
        identity = page_identity
        for line in result.lines:
            if (
                not isinstance(line, OCRLine) or not isinstance(line.text, str)
                or isinstance(line.score, bool) or not isinstance(line.score, (int, float))
                or not 0 <= line.score <= 1
            ):
                raise OCRError("ocr_invalid_result")
            line_text = line.text.strip()
            if not line_text:
                continue
            if line_text.splitlines() != [line_text] or any(
                not char.isprintable() and not char.isspace() for char in line_text
            ):
                raise OCRError("ocr_invalid_result")
            end = offset + len(line_text)
            text.append(line_text)
            lines.append(ScoredLine(offset, end, line.score))
            offset = end + 1
    if not lines or identity is None:
        raise OCRError("ocr_no_text")
    return OCRText("\n".join(text), tuple(lines), *identity)
