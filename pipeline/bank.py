"""Import local bank CSV bytes and apply explicit invoice selections."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from . import bank_matching
from .ledger import Ledger
from .nab import BankRow, parse_csv
from .statements import normalize_reference


@dataclass(frozen=True)
class BankOutcome:
    transaction_id: str | None
    status: str


def _key(namespace: str, *parts: object) -> str:
    encoded = json.dumps(parts, separators=(",", ":")).encode("ascii")
    return f"bank:{namespace}:" + hashlib.sha256(encoded).hexdigest()


@contextmanager
def _write(ledger: Ledger):
    # Acquire the writer lock before any balance or replay lookup. Leave an
    # existing caller transaction untouched if this boundary cannot be opened.
    connection = ledger.connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _exception(ledger: Ledger, source: str, reason: str, transaction_id=None) -> BankOutcome:
    ledger.record_unarchived_source(source, category=reason, commit=False)
    return BankOutcome(transaction_id, reason)


def _transfer_refusal(row: BankRow) -> str | None:
    if row.mode != "transfer":
        return {
            "direct_debit": "bank_direct_debit",
            "statement_total": "bank_statement_total",
            "reversal": "bank_reversal",
        }.get(row.mode, "bank_unknown_mode")
    if row.signed_cents > 0:
        return "bank_incoming"
    if row.signed_cents == 0:
        return "bank_zero_amount"
    return None


def _import_row(
    ledger: Ledger, row: BankRow, account: str, entity: str, occurrence: int,
) -> BankOutcome:
    transaction_id = _key("v1", account, row.posted_date, row.signed_cents, row.reference, occurrence)
    connection = ledger.connection
    existing = connection.execute(
        "SELECT mode, status, mode_conflict FROM BankTransactions WHERE id = ?", (transaction_id,)
    ).fetchone()
    if existing:
        if existing["mode"] != row.mode and not existing["mode_conflict"]:
            connection.execute("UPDATE BankTransactions SET mode_conflict = 1 WHERE id = ?", (transaction_id,))
            return _exception(ledger, transaction_id + ":mode", "bank_mode_conflict", transaction_id)
        status = "bank_mode_conflict" if existing["mode_conflict"] else existing["status"]
        return BankOutcome(transaction_id, status)

    status = _transfer_refusal(row)
    payment_id = None
    if status is None:
        # The bank record retains the literal reference. Only its normalized
        # invoice lookup value reaches the generated Payments workbook.
        payment_id = ledger.create_payment(
            payment_identity=transaction_id, amount_cents=-row.signed_cents,
            payment_date=row.posted_date, reference=normalize_reference(row.reference),
            source_identity=transaction_id, commit=False,
        )
        status = bank_matching.exact_match(
            ledger, payment_id, entity, row.reference, -row.signed_cents,
        )
    connection.execute(
        """INSERT INTO BankTransactions(id, account_alias, posted_date, signed_cents,
           reference, occurrence, mode, status, payment_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (transaction_id, account, row.posted_date, row.signed_cents, row.reference,
         occurrence, row.mode, status, payment_id),
    )
    if status != "allocated":
        return _exception(ledger, transaction_id, status, transaction_id)
    return BankOutcome(transaction_id, status)


def import_nab_csv(
    ledger: Ledger, data: bytes, *, account_alias: str, entity_id: str,
) -> list[BankOutcome]:
    """Import one file atomically, returning outcomes in logical record order."""
    if not isinstance(account_alias, str) or not account_alias.strip():
        raise ValueError("bank_account_required")
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise ValueError("bank_entity_required")
    file_key = _key("file", account_alias, hashlib.sha256(data).hexdigest())
    try:
        rows = parse_csv(data)
    except ValueError as exc:
        with _write(ledger):
            return [_exception(ledger, file_key, str(exc))]

    outcomes = []
    occurrences = Counter()
    with _write(ledger) as connection:
        connection.execute(
            "INSERT INTO BankAccounts VALUES (?, ?) ON CONFLICT(account_alias) DO NOTHING",
            (account_alias, entity_id),
        )
        bound = connection.execute(
            "SELECT entity_id FROM BankAccounts WHERE account_alias = ?", (account_alias,)
        ).fetchone()
        if bound["entity_id"] != entity_id:
            return [_exception(ledger, _key("binding", account_alias, entity_id), "bank_account_conflict")]
        for number, row in enumerate(rows, start=1):
            if isinstance(row, str):
                outcomes.append(_exception(ledger, f"{file_key}:{number}", row))
                continue
            key = row.posted_date, row.signed_cents, row.reference
            occurrences[key] += 1
            outcomes.append(_import_row(ledger, row, account_alias, entity_id, occurrences[key]))
    return outcomes


def allocate_selected(
    ledger: Ledger, transaction_id: str, invoice_ids: Sequence[str],
) -> BankOutcome:
    """Settle one supported transfer against the complete selected invoice group."""
    with _write(ledger) as connection:
        row = connection.execute(
            """SELECT t.*, a.entity_id FROM BankTransactions t
               JOIN BankAccounts a USING(account_alias) WHERE t.id = ?""", (transaction_id,)
        ).fetchone()
        if row is None:
            return _exception(ledger, _key("missing", transaction_id), "bank_transaction_missing")
        if row["mode_conflict"]:
            return BankOutcome(transaction_id, "bank_mode_conflict")
        if row["payment_id"] is None:
            return BankOutcome(transaction_id, row["status"])
        if isinstance(invoice_ids, (str, bytes)) or not isinstance(invoice_ids, Sequence):
            ids = ()
        else:
            ids = tuple(invoice_ids)
        if not all(isinstance(item, str) and item for item in ids):
            ids = ()
        previous = connection.execute(
            "SELECT invoice_id, amount_cents FROM PaymentAllocations WHERE payment_id = ?",
            (row["payment_id"],),
        ).fetchall()
        if previous or row["status"] == "allocated":
            same_group = len(ids) >= 2 and sorted(ids) == sorted(r["invoice_id"] for r in previous)
            original_amount = sum(r["amount_cents"] for r in previous)
            if row["status"] == "allocated" and same_group and original_amount == -row["signed_cents"]:
                return BankOutcome(transaction_id, "allocated")
            reason = "bank_selection_conflict"
        else:
            reason = bank_matching.select_invoices(
                ledger, row["payment_id"], row["entity_id"], ids, -row["signed_cents"],
            )
        if reason != "allocated":
            # One actionable issue per failure category for this transfer.
            return _exception(ledger, f"{transaction_id}:selection:{reason}", reason, transaction_id)
        connection.execute("UPDATE BankTransactions SET status = 'allocated' WHERE id = ?", (transaction_id,))
        connection.execute(
            """UPDATE Exceptions SET state = 'resolved', resolved_at = CURRENT_TIMESTAMP,
               updated_at = CURRENT_TIMESTAMP WHERE state = 'open' AND
               (source_identity = ? OR source_identity GLOB ?)""",
            (transaction_id, transaction_id + ":selection:*"),
        )
        return BankOutcome(transaction_id, "allocated")
