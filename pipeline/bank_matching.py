"""Invoice matching for eligible bank transfers within a ledger write transaction."""

from __future__ import annotations

from sqlite3 import Cursor, Row

from .ledger import Ledger, _now
from .statements import normalize_reference


def _eligible_invoices(
    ledger: Ledger,
    entity_id: str,
    *,
    invoice_id: str | None = None,
    reference: str | None = None,
) -> Cursor:
    return ledger.connection.execute(
        """SELECT id, supplier_id, total_cents
           FROM Invoices
           WHERE entity_id = ?
             AND document_type = 'invoice' AND processing_state = 'ledgered'
             AND currency = 'AUD' AND total_cents > 0
             AND replace(lower(review_state), '_', '-') NOT IN
                 ('disputed', 'unconfirmed', 'duplicate-suspected')
             AND (id = ? OR normalized_invoice_number = ?)""",
        (entity_id, invoice_id, reference),
    )


def _outstanding_cents(ledger: Ledger, invoice: Row) -> int:
    allocations = ledger.connection.execute(
        """SELECT a.amount_cents
           FROM PaymentAllocations a
           JOIN Payments p ON p.id = a.payment_id
           WHERE a.invoice_id = ?
             AND replace(lower(p.payment_state), '_', '-') NOT IN ('owner-evidenced', 'disputed')""",
        (invoice["id"],),
    )
    # Python's integer sum also handles older allocations whose total may
    # overflow SQLite's signed integer accumulator.
    return invoice["total_cents"] - sum(row["amount_cents"] for row in allocations)


def _allocate(ledger: Ledger, payment_id: str, allocations: list[tuple[str, int]]) -> str:
    for invoice_id, cents in allocations:
        ledger.allocate_payment(payment_id, invoice_id, amount_cents=cents, commit=False)
    ledger.connection.execute(
        "UPDATE Payments SET payment_state = 'bank-confirmed', updated_at = ? WHERE id = ?",
        (_now(), payment_id),
    )
    return "allocated"


def exact_match(
    ledger: Ledger, payment_id: str, entity_id: str, reference: str, amount_cents: int,
) -> str:
    """Allocate a positive payment to its unique exact candidate."""
    normalized_reference = normalize_reference(reference)
    if not normalized_reference:
        return "bank_unmatched"
    matching_ids = [
        invoice["id"]
        for invoice in _eligible_invoices(ledger, entity_id, reference=normalized_reference)
        if _outstanding_cents(ledger, invoice) == amount_cents
    ]
    if not matching_ids:
        return "bank_unmatched"
    if len(matching_ids) > 1:
        return "bank_ambiguous"
    return _allocate(ledger, payment_id, [(matching_ids[0], amount_cents)])


def select_invoices(
    ledger: Ledger,
    payment_id: str,
    entity_id: str,
    invoice_ids: tuple[str, ...],
    amount_cents: int,
) -> str:
    """Allocate a positive payment only if it settles the entire selected group."""
    if len(invoice_ids) < 2 or len(set(invoice_ids)) != len(invoice_ids):
        return "bank_selection_invalid"

    allocations: list[tuple[str, int]] = []
    suppliers: set[str] = set()
    for invoice_id in invoice_ids:
        invoice = _eligible_invoices(ledger, entity_id, invoice_id=invoice_id).fetchone()
        if invoice is None:
            return "bank_selection_ineligible"
        balance_cents = _outstanding_cents(ledger, invoice)
        if balance_cents <= 0:
            return "bank_selection_ineligible"
        allocations.append((invoice_id, balance_cents))
        suppliers.add(invoice["supplier_id"])

    if len(suppliers) != 1:
        return "bank_selection_mixed_supplier"
    if sum(cents for _, cents in allocations) != amount_cents:
        return "bank_selection_amount_mismatch"
    return _allocate(ledger, payment_id, allocations)
