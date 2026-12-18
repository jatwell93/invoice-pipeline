"""Typed values exchanged by the extract slice.

The ledger is deliberately not part of this module.  These objects describe
one attempt to understand a source document and are safe to hand to the later
ledger step without parsing human-oriented output.
"""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from .ocr import ScoredLine


@dataclass(frozen=True)
class ExceptionResult:
    code: str
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    code: str
    ok: bool
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceData:
    """Normalized source data.

    ``text`` is the common extraction input.  Table sources also retain
    ``rows`` so Fred-style reports do not have to reconstruct cells from a
    flattened string.  Iteration keeps compatibility with the first draft's
    ``text, provenance = read_source(...)`` API.
    """

    text: str
    provenance: dict[str, Any]
    rows: tuple[tuple[str, ...], ...] = ()
    scored_lines: tuple[ScoredLine, ...] = ()

    def __iter__(self):
        yield self.text
        yield self.provenance


@dataclass
class ExtractionResult:
    accepted: bool
    kind: str
    fields: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    verdicts: list[Verdict] = field(default_factory=list)
    exceptions: list[ExceptionResult] = field(default_factory=list)

    @property
    def exception(self) -> ExceptionResult | None:
        return self.exceptions[0] if self.exceptions else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "kind": self.kind,
            "fields": self.fields,
            "provenance": self.provenance,
            "verdicts": [v.__dict__ for v in self.verdicts],
            "exceptions": [e.__dict__ for e in self.exceptions],
        }


@dataclass(frozen=True)
class ValidationResult:
    passed: bool
    verdicts: tuple[Verdict, ...]
    business_key: tuple[str, str, str] | None = None


def typed_field_values(fields: dict[str, Any]) -> bool:
    """Small guard used by tests and future callers to assert money typing."""

    return all(
        value is None or isinstance(value, (Decimal, date)) or not key.endswith(("_gst", "_amount"))
        for key, value in fields.items()
    )
