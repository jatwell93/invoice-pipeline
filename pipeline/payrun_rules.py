"""Pay-run date, window and block rules. No SQLite and no workbook here."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

DEFAULT_GRACE_DAYS = 3
BANDS = ("Low", "Medium", "High")

RECOMMENDED = "recommended"
CHECK_FIRST = "check_first"
AWAITING_BANK = "awaiting_bank"
NOT_DUE = "not_due"
OMITTED = "omitted"


@dataclass(frozen=True)
class InvoiceFacts:
    """What the ledger already knows about one invoice."""

    outstanding_cents: int
    due: date | None
    band: str | None
    score: int | None
    currency: str
    review_state: str
    owner_evidenced: bool
    disputed: bool
    duplicate: bool
    credit: bool = False
    amount_mismatch: bool = False


@dataclass(frozen=True)
class Placement:
    block: str
    band: str
    reasons: tuple[str, ...]


def normalize_state(value: str) -> str:
    """Compare stored states the way bank matching does."""
    return value.lower().replace("_", "-")


def is_aud(currency: str) -> bool:
    return currency.strip().upper() == "AUD"


def _month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def due_date(invoice_date: date, terms: str) -> date:
    if terms == "eom30":
        return _month_end(invoice_date) + timedelta(days=30)
    return invoice_date + timedelta(days={"net30": 30, "net14": 14}[terms])


def window_end(run_date: date, grace_days: int = DEFAULT_GRACE_DAYS) -> date:
    if isinstance(grace_days, bool) or not isinstance(grace_days, int) or grace_days < 0:
        raise ValueError("payrun_invalid_grace")
    try:
        return _month_end(run_date) + timedelta(days=grace_days)
    except OverflowError as exc:
        raise ValueError("payrun_invalid_grace") from exc


def _band(facts: InvoiceFacts) -> tuple[str, str | None]:
    """Return the shown band, and why it is Low when it is."""
    stored = (facts.band or "").strip()
    band = stored.capitalize()
    if band in BANDS:
        return band, "Low confidence" if band == "Low" else None
    if stored:
        return "Low", "Confidence band not recognised"
    if facts.score is None:
        return "Low", "No confidence recorded"
    return "Low", "No confidence band recorded"


def classify(facts: InvoiceFacts, run_date: date, last_due: date) -> Placement:
    """Place one invoice in its block. The first matching rule wins."""
    band, low_reason = _band(facts)
    state = normalize_state(facts.review_state)
    disputed = facts.disputed or state == "disputed"
    if facts.credit:
        # Never netted or recommended: the owner checks it is applied.
        if facts.outstanding_cents == 0:
            return Placement(OMITTED, band, ())
        return Placement(CHECK_FIRST, band, ("Credit note",))
    if facts.outstanding_cents <= 0:
        return Placement(OMITTED, band, ())
    if facts.owner_evidenced and not disputed:
        return Placement(AWAITING_BANK, band, ("You say paid; bank not confirmed",))

    doubts = [low_reason] if low_reason else []
    if state == "unconfirmed":
        doubts.append("Unconfirmed")
    if facts.duplicate or state == "duplicate-suspected":
        doubts.append("Possible duplicate")
    if disputed:
        doubts.append("Disputed")
    if facts.amount_mismatch:
        doubts.append("Statement amount differs")
    if not is_aud(facts.currency):
        doubts.append("Not in Australian dollars")
    if facts.due is None:
        doubts.append("No usable invoice date")

    if facts.due is not None and facts.due > last_due:
        return Placement(NOT_DUE, band, ("Not due this run", *doubts))
    overdue = ("Overdue",) if facts.due is not None and facts.due < run_date else ()
    return Placement(CHECK_FIRST if doubts else RECOMMENDED, band, (*overdue, *doubts))
