"""Synthetic archive contracts for Step 2."""

from hashlib import sha256
from pathlib import Path

import pytest

from pipeline.archive import ArchiveError, ArchiveWriter


def test_archive_is_collision_safe_and_idempotent(tmp_path: Path) -> None:
    archive = ArchiveWriter(tmp_path / "archive")
    reference = archive.reference_for(sha256(b"same-bytes").hexdigest())
    assert not archive.exists(reference)
    first = archive.write(b"same-bytes", source_name="invoice-a.pdf")
    assert first.reference == reference
    second = archive.write(b"same-bytes", source_name="invoice-b.pdf")
    assert first.reference == second.reference
    assert first.content_hash == second.content_hash
    assert archive.read(first.reference) == b"same-bytes"

    other = archive.write(b"different-bytes", source_name="invoice-a.pdf")
    assert other.reference != first.reference
    assert archive.read(other.reference) == b"different-bytes"
    assert archive.read(first.reference) == b"same-bytes"

    # Force a hash-path collision by writing different bytes under the same digest path.
    destination = archive.path_for(first.reference)
    destination.write_bytes(b"tampered")
    with pytest.raises(ArchiveError):
        archive.write(b"same-bytes")
