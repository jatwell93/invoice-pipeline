"""Watched-folder source readers with a dependency-light table path."""

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from .documents import SourceData
from .ocr import OCRBackend, OCRError, read_ocr

ODS_TABLE = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
ODS_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
XLSX_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_IMAGE_ONLY_TYPES = {"image", "image-only", "image_only", "scanned", "image_based", "image-based"}


class SourceError(ValueError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _ods_rows(path: Path) -> list[tuple[str, ...]]:
    try:
        with zipfile.ZipFile(path) as archive:
            root = ET.fromstring(archive.read("content.xml"))
    except (OSError, KeyError, RuntimeError, ValueError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise SourceError("source_unreadable", "invalid ODS") from exc
    rows: list[tuple[str, ...]] = []
    for row in root.iter(ODS_TABLE + "table-row"):
        repeated_rows = min(int(row.get(ODS_TABLE + "number-rows-repeated", "1")), 1000)
        cells: list[str] = []
        for cell in row.findall(ODS_TABLE + "table-cell"):
            repeated_cells = min(int(cell.get(ODS_TABLE + "number-columns-repeated", "1")), 1000)
            value = _clean(" ".join(node.text or "" for node in cell.iter(ODS_TEXT + "p")))
            cells.extend([value] * repeated_cells)
        for _ in range(repeated_rows):
            rows.append(tuple(cells))
    return rows


def _xlsx_rows(path: Path) -> list[tuple[str, ...]]:
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                shared = [_clean("".join(node.itertext())) for node in root]
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            rels = {}
            if "xl/_rels/workbook.xml.rels" in names:
                relroot = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
                rels = {node.attrib["Id"]: node.attrib["Target"] for node in relroot}
            sheet = workbook.find(f"{{{XLSX_MAIN}}}sheets/{{{XLSX_MAIN}}}sheet")
            if sheet is None:
                return []
            relation = next((value for key, value in sheet.attrib.items() if key.endswith("}id")), None)
            target = rels.get(relation or "", "worksheets/sheet1.xml")
            if target.startswith("/"):
                member = target.lstrip("/")
            elif target.startswith("xl/"):
                member = target
            else:
                member = "xl/" + target
            root = ET.fromstring(archive.read(member))
    except (OSError, KeyError, RuntimeError, ValueError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise SourceError("source_unreadable", "invalid XLSX") from exc

    rows: list[tuple[str, ...]] = []
    for row in root.findall(f".//{{{XLSX_MAIN}}}row"):
        cells: dict[int, str] = {}
        for cell in row.findall(f"{{{XLSX_MAIN}}}c"):
            ref = cell.attrib.get("r", "A1")
            letters = re.match(r"[A-Z]+", ref.upper())
            column = 0
            if letters:
                for char in letters.group():
                    column = column * 26 + ord(char) - 64
                column -= 1
            value_node = cell.find(f"{{{XLSX_MAIN}}}v")
            inline = cell.find(f"{{{XLSX_MAIN}}}is")
            value = ""
            if inline is not None:
                value = _clean("".join(inline.itertext()))
            elif value_node is not None:
                value = value_node.text or ""
                if cell.attrib.get("t") == "s":
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError):
                        value = ""
            cells[column] = _clean(value)
        rows.append(tuple(cells[index] for index in range(max(cells, default=-1) + 1)))
    return rows


def _table_source(path: Path, rows: list[tuple[str, ...]], source_type: str) -> SourceData:
    text = "\n".join(" | ".join(row).rstrip(" |") for row in rows)
    return SourceData(text, {"source_type": source_type, "table": True}, tuple(rows))


def read_source(path: str | Path, *, ocr_backend: OCRBackend | None = None) -> SourceData:
    source = Path(path)
    ext = source.suffix.casefold()
    if ext not in {".pdf", ".ods", ".xlsx"}:
        raise SourceError("unsupported_source", source.name)
    if not source.is_file():
        raise SourceError("source_unreadable", source.name)
    if ext == ".ods":
        return _table_source(source, _ods_rows(source), "ods")
    if ext == ".xlsx":
        return _table_source(source, _xlsx_rows(source), "xlsx")

    try:
        import pdf_inspector
        inspected = pdf_inspector.process_pdf(str(source))
        pdf_type = str(getattr(inspected, "pdf_type", "unknown"))
        provenance = {
            "source_type": "pdf",
            "pdf_type": pdf_type,
            "confidence": getattr(inspected, "confidence", None),
        }
        if pdf_type.casefold() in _IMAGE_ONLY_TYPES:
            # Logos drawn as many image strips can mask a usable text layer.
            try:
                pages = pdf_inspector.process_pdf_with_ocr(str(source), mode="off", offline=True).pages
                markdown = "\n".join(page.markdown for page in pages)
                native = all(page.provenance.source == "native" for page in pages)
            except Exception:
                raise SourceError("source_unreadable") from None
            if native and any(char.isalnum() for char in markdown):
                provenance["pdf_type_overridden"] = True
                return SourceData(markdown, provenance)
            if ocr_backend is None:
                raise SourceError("image_only_pdf", "OCR is not enabled in extract step 1")
            try:
                recognized = read_ocr(source, getattr(inspected, "page_count", None), ocr_backend)
            except OCRError as exc:
                raise SourceError(str(exc)) from None
            return SourceData(
                recognized.markdown,
                {
                    "source_type": "pdf",
                    "pdf_type": pdf_type,
                    "text_source": "ocr",
                    "ocr_engine": recognized.engine,
                    "ocr_engine_version": recognized.version,
                },
                scored_lines=recognized.lines,
            )
        markdown = getattr(inspected, "markdown", None)
        if markdown is None:
            raise SourceError("source_unreadable", "pdf-inspector returned no markdown")
        return SourceData(str(markdown), provenance)
    except SourceError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise SourceError("source_unreadable", "pdf-inspector could not read PDF") from exc
    except ImportError as exc:
        raise SourceError("source_unreadable", "pdf-inspector is not installed") from exc
