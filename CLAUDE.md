# Invoice Pipeline

A single Python service reads supplier invoices and statements, validates extracted fields, keeps a SQLite ledger, and generates Excel views and monthly pay-run workbooks for one owner on one machine. Read [PLAN.md](PLAN.md) for scope and status and [AGENTS.md](AGENTS.md) for the t3code workflow and verification rules.

## Privacy Rules (Non-Negotiable)

- Real supplier documents, the real ledger, the archive, and the private deny-list live in `~/invoice-private/`, outside the repository. Agents must never read, open, list, copy, or commit anything from that folder. If real data is needed, ask the owner for an approved redacted file or a safe aggregate result.
- Do not put real document content or credentials in git, chat, or an assistant prompt. Public supplier names and ABNs may stay in approved fixtures. The only planned production LLM use is the extraction fallback in PLAN.md section 2; do not enable it on real data before the owner confirms a paid Australian-region tier and its data-use terms (NU-11).
- Follow PLAN.md section 12.4 before adding any fixture or using a local redacted fixture. Redacted real-layout fixtures and their review manifest stay git-ignored in `fixtures/redacted/`; never force-add them. The owner must inspect the content, metadata and images and record visual approval. Only wholly synthetic fixtures may enter `fixtures/synthetic/` and git. A file listed in `fixtures/redacted/manifest.json` with a reviewer and review date is approved: use it read-only. Never edit, add, rename or delete files in `fixtures/redacted/`.
- The owner runs the leak scanner against the private deny-list and shares only the safe result. Require a passing scan before adding fixtures and before committing: `python3 scripts/leak_scan.py`, plus `python3 scripts/leak_scan.py fixtures/synthetic` for the synthetic fixtures gate in PLAN.md section 12.4. In a T3 factory run the workflow server runs both scans as a gate and reports only the summary; that is the owner-run scan, so commit without waiting. Never run the scanner or open the deny-list yourself, and do not treat the scan as a substitute for visual review.

## Owner-Only Tasks

PLAN.md section 13 records the `needs-user` tasks and done-checks, including live mailbox validation, credentials, fixture approval, backups, and pilot sign-off. When one blocks work, state its `NU-*` ID, what the owner must do, and what proves it is done. Do not invent replacement business data. The pilot store and the three big wholesalers are still an owner decision (NU-3).

Build steps in PLAN.md section 8 are either an agent run or an owner step, never both. An agent run lists its owner preconditions as "Needs before run: NU-x (done DATE)" or "(open)". Treat a dated item as satisfied and do not wait for the owner during a run. If any precondition is open, stop at the plan: name the NU ID, what the owner must do, and its done-check, then build nothing. Never fold an owner task into an agent step, and never substitute a synthetic stand-in for an owner deliverable.

## Working Rules

- SQLite is the source of truth; Excel workbooks are generated views. Store and calculate money as `Decimal` or integer cents, never float.
- A failed validation check creates an exception, not a ledger row. Low confidence means the row passed validation on weaker evidence.
- Vendor packs are versioned JSON data, not executable code. Add supplier layouts by extending the packs.
- Bank allocations are authoritative for payment confirmation. Owner `PAID` email is evidence, not bank confirmation; pay-run Y/N and notes are review decisions, not payment evidence.
- Keep daily operation non-technical: the owner opens a file or sends an email, rather than running commands.
