"""Walk a raw email into its eligible document attachments.

Only a suffix derived from the filename and the decoded bytes leave this
module; names, subjects and bodies are never logged or returned.
"""

import logging
from dataclasses import dataclass
from email import policy
from email.errors import MultipartInvariantViolationDefect, StartBoundaryNotFoundDefect
from email.message import EmailMessage, MIMEPart
from email.parser import BytesParser
from pathlib import PurePosixPath

LOGGER = logging.getLogger(__name__)

SUFFIXES = frozenset({".pdf", ".ods", ".xlsx"})
CONTENT_TYPE_SUFFIX = {
    "application/pdf": ".pdf",
    "application/vnd.oasis.opendocument.spreadsheet": ".ods",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}
STRUCTURAL_DEFECTS = (StartBoundaryNotFoundDefect, MultipartInvariantViolationDefect)
MAX_CONTAINER_DEPTH = 10


@dataclass(frozen=True)
class AttachmentCandidate:
    part_path: str
    suffix: str
    data: bytes


@dataclass(frozen=True)
class AttachmentScan:
    items: tuple[AttachmentCandidate, ...]
    malformed: bool
    message: EmailMessage | None


def scan_message(raw: bytes) -> AttachmentScan:
    try:
        root = BytesParser(policy=policy.default).parsebytes(raw)
        items: list[AttachmentCandidate] = []
        malformed = False

        def visit(part: EmailMessage | MIMEPart, path: str, depth: int) -> None:
            nonlocal malformed
            if any(isinstance(defect, STRUCTURAL_DEFECTS) for defect in part.defects):
                malformed = True
                return
            if part.is_multipart():
                if depth >= MAX_CONTAINER_DEPTH:
                    malformed = True
                    return
                for index, child in enumerate(part.iter_parts(), 1):
                    visit(child, f"{path}.{index}" if path else str(index), depth + 1)
                return
            suffix = _suffix(part)
            if suffix is not None:
                items.append(AttachmentCandidate(part_path=path or "1", suffix=suffix, data=_payload_bytes(part)))

        visit(root, "", 0)
        return AttachmentScan(tuple(items), malformed, root)
    except Exception as exc:
        LOGGER.warning("attachment scan failed error_type=%s", type(exc).__name__)
        return AttachmentScan((), True, None)


def sender_address(message: EmailMessage) -> str | None:
    try:
        header = message["From"]
        if header is None:
            return None
        addresses = getattr(header, "addresses", ())
        if not addresses:
            return None
        return addresses[0].addr_spec.lower()
    except Exception as exc:
        LOGGER.warning("sender address parse failed error_type=%s", type(exc).__name__)
        return None


def header_message_id(message: EmailMessage) -> str | None:
    try:
        header = message["Message-ID"]
        return None if header is None else str(header)
    except Exception as exc:
        LOGGER.warning("message-id parse failed error_type=%s", type(exc).__name__)
        return None


def _suffix(part: EmailMessage | MIMEPart) -> str | None:
    filename = part.get_filename()
    if isinstance(filename, str) and filename:
        suffix = PurePosixPath(filename.replace("\\", "/")).suffix.casefold()
        return suffix if suffix in SUFFIXES else None
    return CONTENT_TYPE_SUFFIX.get(part.get_content_type())


def _payload_bytes(part: EmailMessage | MIMEPart) -> bytes:
    data = part.get_payload(decode=True)
    if isinstance(data, bytes) and data:
        return data
    text = part.get_payload(decode=False)
    if isinstance(text, str) and text:
        return text.encode("utf-8", "surrogateescape")
    return b""
