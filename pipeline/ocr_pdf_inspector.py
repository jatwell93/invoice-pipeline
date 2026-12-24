"""Opt-in offline pdf-inspector OCR backend.

It reports a page score, not line scores; every line inherits it, so one
weak line can be hidden and the key-line confidence check is weaker than
with true line scores.
"""

import os
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

from .ocr import _ENGINE_TOKEN, OCRBackend, OCRLine, OCRResult


@dataclass(frozen=True)
class _PageRequest:
    path: Path
    index: int


def _render_page(path: Path, index: int) -> _PageRequest:
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("invalid OCR page index")
    return _PageRequest(path, index)


def _ocr(image: object) -> OCRResult:
    if not isinstance(image, _PageRequest):
        raise ValueError("invalid OCR page request")
    model_dir = os.environ.get("INVOICE_OCR_MODEL_DIR")
    if not model_dir or not Path(model_dir).is_dir():
        raise ValueError("missing OCR model directory")

    from pdf_inspector import process_pdf_with_ocr

    page_number = image.index + 1
    result = process_pdf_with_ocr(
        str(image.path), mode="force", page_numbers=[page_number],
        model_directory=model_dir, offline=True,
    )
    if len(result.pages) != 1 or result.pages[0].page_number != page_number:
        raise ValueError("invalid OCR page selection")
    page = result.pages[0]
    provenance = page.provenance
    if provenance.source != "ocr":
        raise ValueError("invalid OCR page provenance")
    score = provenance.ocr_confidence
    if (
        isinstance(score, bool) or not isinstance(score, (int, float))
        or not 0 <= score <= 1
    ):
        raise ValueError("invalid OCR page score")
    model = provenance.ocr_model
    revision = model.revision if model is not None else None
    if not isinstance(revision, str) or not revision.strip():
        raise ValueError("missing OCR model revision")
    engine_version = f"{version('pdf-inspector')}+{revision}"
    if not _ENGINE_TOKEN.fullmatch(engine_version):
        raise ValueError("invalid OCR version")
    lines = tuple(OCRLine(line, score) for line in page.markdown.splitlines() if line.strip())
    return OCRResult("pdf-inspector", engine_version, lines)


backend = OCRBackend(render_page=_render_page, ocr=_ocr)
