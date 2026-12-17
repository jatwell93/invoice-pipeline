"""Durable, content-addressed storage for source documents.

The archive deliberately has a very small API.  A ledger record stores the
returned relative reference, so recovery never needs to look at the watched
folder again.  Archive paths do not contain the source filename: filenames are
not stable identifiers and can contain information which is not suitable for
an operational path.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


class ArchiveError(RuntimeError):
    """Raised when an archive object cannot be safely written or read."""


@dataclass(frozen=True)
class ArchiveEntry:
    reference: str
    content_hash: str
    size: int


class ArchiveWriter:
    """Write immutable content-addressed objects below ``root``.

    The object name is the SHA-256 digest.  The two-character directory prefix
    keeps large archives manageable while retaining a deterministic reference.
    Writes use a temporary file, flush and fsync, then an atomic replace.  An
    existing object is checked byte-for-byte before it is reused; a digest
    collision therefore cannot silently replace data.
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.objects = self.root / "objects"

    @staticmethod
    def reference_for(content_hash: str) -> str:
        return f"objects/{content_hash[:2]}/{content_hash}"

    def path_for(self, reference: str) -> Path:
        reference_path = Path(reference)
        if reference_path.is_absolute() or ".." in reference_path.parts:
            raise ArchiveError("invalid_archive_reference")
        path = self.root / reference
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise ArchiveError("invalid_archive_reference") from exc
        return path

    def write(self, content: bytes | bytearray | memoryview, *, source_name: str | None = None) -> ArchiveEntry:
        del source_name  # Kept as a compatibility hint; it is never put in a path.
        if not isinstance(content, (bytes, bytearray, memoryview)):
            raise TypeError("archive content must be bytes-like")
        data = bytes(content)
        digest = hashlib.sha256(data).hexdigest()
        reference = self.reference_for(digest)
        destination = self.path_for(reference)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ArchiveError("archive_write_failed") from exc

        if destination.exists():
            try:
                existing = destination.read_bytes()
            except OSError as exc:
                raise ArchiveError("archive_read_failed") from exc
            if existing != data:
                raise ArchiveError("archive_hash_collision")
            return ArchiveEntry(reference, digest, len(data))

        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=destination.parent, prefix=f".{digest}.", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            # No other content can legitimately use this digest.  replace is
            # safe if two workers race to write identical bytes; the check
            # above makes a hash collision explicit on later reads.
            os.replace(temporary, destination)
            temporary = None
            return ArchiveEntry(reference, digest, len(data))
        except OSError as exc:
            raise ArchiveError("archive_write_failed") from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    # Natural aliases make the integration point explicit without adding a
    # second archive implementation.
    archive = write
    write_bytes = write

    def read(self, reference: str) -> bytes:
        path = self.path_for(reference)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ArchiveError("archive_read_failed") from exc
        expected = Path(reference).name
        if len(expected) != 64 or hashlib.sha256(data).hexdigest() != expected:
            raise ArchiveError("archive_integrity_failed")
        return data

    def exists(self, reference: str) -> bool:
        return self.path_for(reference).is_file()
