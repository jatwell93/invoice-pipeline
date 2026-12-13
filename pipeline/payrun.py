"""Monthly owner review. Statement flags reflect the ledger at statement ingest.

Confidence scoring is a spec gap. Never infer a missing score or band from
other fields. Missing evidence is Low and requires review.
"""

import json
import os
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import payrun_workbook as workbook
from .ledger import Ledger, _now
from .payrun_workbook import AWAITING, CHECK, INFO, NORMAL, Line
from .statements import StatementFlag, normalize_reference


@dataclass
class Allocations:
    applied: int = 0
    disputed: bool = False
    awaiting: bool = False


def _allocations(conn, entity):
    amounts = defaultdict(Allocations)
    for row in conn.execute(
        """SELECT a.invoice_id,a.amount_cents,p.payment_state
        FROM PaymentAllocations a JOIN Payments p ON p.id=a.payment_id
        JOIN Invoices i ON i.id=a.invoice_id WHERE i.entity_id=?""",
        (entity,),
    ):
        item = amounts[row["invoice_id"]]
        if row["payment_state"] == "owner-evidenced":
            item.awaiting = True
        elif row["payment_state"] == "disputed":
            item.disputed = True
        else:
            item.applied += row["amount_cents"]
    return amounts


def _flags(conn, entity, as_of):
    return conn.execute(
        """WITH ranked AS (
        SELECT id,supplier_id,supplier_name,ROW_NUMBER() OVER (
            PARTITION BY supplier_id ORDER BY COALESCE(statement_date,period_end) DESC,id DESC
        ) AS rank FROM Statements WHERE entity_id=? AND COALESCE(statement_date,period_end)<=?
    ) SELECT s.supplier_id,s.supplier_name,r.* FROM ranked s
      JOIN StatementReconciliations r ON r.statement_id=s.id
      WHERE s.rank=1 ORDER BY r.id""",
        (entity, as_of.isoformat()),
    )


def _warning(row):
    return row["reason_code"] == "amount_mismatch" or row["flag"] in (
        StatementFlag.DUPLICATE,
        StatementFlag.CREDIT,
    )


def _label(row):
    return f"{row['flag']} ({row['reason_code']})"


def _invoice(row, alloc, flags, month):
    balance = row["total_cents"] - alloc.applied
    if balance == 0 or (balance < 0 and row["total_cents"] > 0):
        return None
    reasons = []
    score = row["confidence"]
    band = (row["confidence_band"] or "").title()
    if score is None or band not in ("Low", "Medium", "High"):
        band = "Low"
        reasons.append("Missing confidence score or band")
    if row["confidence_reasons"]:
        reasons.append(row["confidence_reasons"])
    state = row["review_state"].lower().replace("_", "-")
    risks = []
    if state in ("unconfirmed", "duplicate-suspected", "disputed", "amount-mismatch"):
        risks.append(state)
    if alloc.disputed:
        risks.append("Disputed payment")
    if row["document_type"] == "credit_note" or balance < 0:
        risks.append("Credit note")
    if row["currency"] != "AUD":
        risks.append("Non-AUD")
    kind = NORMAL
    if risks or band == "Low" or any(map(_warning, flags)):
        kind = CHECK
    if alloc.awaiting:
        kind = AWAITING
    dated = row["invoice_date"]
    return Line(
        row["supplier_id"],
        row["supplier_name"] or row["supplier_id"],
        kind,
        row["invoice_number"],
        invoice_id=row["id"],
        invoice_date=dated,
        due=row["due_date"],
        currency=row["currency"],
        balance=balance,
        prior=balance if dated and dated < month else 0,
        recommended=balance if kind == NORMAL else None,
        flags="; ".join(map(_label, flags)) or None,
        score=score,
        band=band,
        why="; ".join(reasons + risks) or None,
    )


def project(ledger: Ledger, entity_id: str, as_of: date) -> list[Line]:
    """Use current ledger balances, including later invoices and allocations.

    as_of controls the statement cutoff and prior-month boundary only.
    """
    conn = ledger.connection
    allocations = _allocations(conn, entity_id)
    linked = defaultdict(list)
    warnings = defaultdict(list)
    lines = []
    for flag in _flags(conn, entity_id, as_of):
        supplier = flag["supplier_id"] or ""
        if flag["invoice_id"]:
            linked[supplier, flag["invoice_id"]].append(flag)
            continue
        ref = flag["normalized_reference"]
        lines.append(
            Line(
                supplier,
                flag["supplier_name"] or supplier or "Unknown supplier",
                INFO,
                ref,
                reconciliation_id=flag["id"],
                flags=_label(flag),
            )
        )
        if ref and _warning(flag):
            warnings[supplier, normalize_reference(ref)].append(flag)
    month = as_of.replace(day=1).isoformat()
    for row in conn.execute(
        "SELECT * FROM Invoices WHERE entity_id=? AND processing_state='ledgered'",
        (entity_id,),
    ):
        supplier = row["supplier_id"]
        flags = (
            linked[supplier, row["id"]]
            + warnings[supplier, row["normalized_invoice_number"]]
        )
        line = _invoice(row, allocations[row["id"]], flags, month)
        if line:
            lines.append(line)
    return sorted(
        lines,
        key=lambda x: (
            x.supplier_id,
            x.invoice_date is None,
            x.invoice_date or "",
            x.line_id,
        ),
    )


def _open_run(conn, entity):
    return conn.execute(
        "SELECT * FROM PayRuns WHERE entity_id=? AND status='open'", (entity,)
    ).fetchone()


def _apply(conn, run, sheet):
    lines = [
        Line(**json.loads(row["snapshot"]))
        for row in conn.execute(
            "SELECT snapshot FROM PayRunLines WHERE run_id=? ORDER BY position",
            (run["id"],),
        )
    ]
    changes = workbook.edits(sheet, run, lines)
    conn.executemany(
        "UPDATE PayRunLines SET choice=?,notes=? WHERE run_id=? AND line_id=?", changes
    )
    conn.execute("UPDATE PayRuns SET imported_at=? WHERE id=?", (_now(), run["id"]))


def import_payrun(ledger: Ledger, path: str | Path):
    conn = ledger.connection
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        sheet = workbook.read(Path(path))
        run = _open_run(conn, sheet["D1"].value)
        if not run or sheet["B1"].value != run["id"]:
            raise ValueError("Stale or unknown pay-run")
        _apply(conn, run, sheet)


def _decisions(conn, entity):
    rows = conn.execute(
        """SELECT line_id,choice,notes FROM PayRunLines WHERE kind IN (?,?)
        AND run_id=(SELECT id FROM PayRuns WHERE entity_id=? AND imported_at IS NOT NULL
                    ORDER BY generation DESC LIMIT 1)""",
        (NORMAL, CHECK, entity),
    )
    return {r["line_id"]: (r["choice"], r["notes"]) for r in rows}


def _record(conn, run, path, lines, decisions):
    conn.execute(
        "UPDATE PayRuns SET status='superseded' WHERE entity_id=? AND status='open'",
        (run["entity_id"],),
    )
    conn.execute(
        """INSERT INTO PayRuns(id,entity_id,as_of,workbook_path,status)
        VALUES(?,?,?,?,'open')""",
        (run["id"], run["entity_id"], run["as_of"], str(path)),
    )
    conn.executemany(
        """INSERT INTO PayRunLines(run_id,line_id,position,invoice_id,
        reconciliation_id,kind,snapshot,choice,notes) VALUES(?,?,?,?,?,?,?,?,?)""",
        [
            (
                run["id"],
                x.line_id,
                i,
                x.invoice_id,
                x.reconciliation_id,
                x.kind,
                json.dumps(asdict(x)),
                *(
                    decisions.get(x.line_id, (None, None))
                    if x.kind in (NORMAL, CHECK)
                    else (None, None)
                ),
            )
            for i, x in enumerate(lines)
        ],
    )


def generate_payrun(
    ledger: Ledger,
    entity_id: str,
    as_of: date,
    output_dir: str | Path,
    *,
    override=False,
) -> Path:
    """Serialize projection through publication. Override only skips invalid prior workbooks.

    The output filesystem must support hard links for atomic publication
    without replacing existing files. FAT and exFAT are unsupported.
    """
    if not entity_id:
        raise ValueError("An entity is required")
    conn = ledger.connection
    previous = _open_run(conn, entity_id)
    run = {"id": str(uuid4()), "entity_id": entity_id, "as_of": as_of.isoformat()}
    directory = Path(output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"payrun-{as_of.isoformat()}-{run['id']}.xlsx"
    published = False
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _open_run(conn, entity_id)
            if current != previous:
                raise ValueError("Open pay-run changed during generation")
            if current:
                try:
                    _apply(conn, current, workbook.read(Path(current["workbook_path"])))
                except ValueError:
                    if not override:
                        raise
            lines = project(ledger, entity_id, as_of)
            decisions = _decisions(conn, entity_id)
            with TemporaryDirectory(dir=directory) as staging:
                staged = Path(staging) / path.name
                workbook.write(staged, run, lines, decisions)
                _record(conn, run, path, lines, decisions)
                os.link(staged, path)
                published = True
    except BaseException:
        if published:
            path.unlink(missing_ok=True)
        raise
    return path
