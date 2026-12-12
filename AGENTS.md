# AGENTS.md

Read [`CLAUDE.md`](CLAUDE.md) and [`PLAN.md`](PLAN.md) first — privacy rules (`~/invoice-private/` never read/listed; `python3 scripts/leak_scan.py` before fixtures/commits), `needs-user` (`NU-1..NU-16`), and the **Software Factory Trial Context** in `CLAUDE.md` apply to every session.

## Active harness: QualityLayer

Operator runs QualityLayer as `devagent` (CLI / `qualitylayer app`). Cursor coaches only. Two human approvals: **Plan** and **Verify**. Human merges the PR. Do **not** invent a Fusion board, mission cards, or digraph mid-task.

### Current slice: Step 6 `payrun` (PLAN.md §8)

- Build on committed Steps 1–5 (`pipeline/` extract, ledger, statements, ingest, bank matching). Do not rewrite them. Make only tiny additive changes where payrun truly needs one.
- **In scope (this run only):**
  - Monthly pay-run generator per entity, Dext-style sheet, with an `output_dir` parameter (tests use temp paths).
  - Per-supplier payment terms. Default EOM+30; net30 and net14 overrides. Add the smallest possible terms field.
  - Recommend an invoice only if outstanding cents > 0 and it is not Low confidence, unconfirmed, duplicate-suspected, disputed or owner-evidenced-paid. Medium is recommended, shown with Band and Why. Missing confidence is treated as Low.
  - Window: due on or before the last day of the run month plus `grace_days` (default 3), plus all overdue.
  - Amount: full outstanding integer cents.
  - "Check first" and "paid awaiting bank" sections per PLAN §4.
  - Immutable run ID. A re-run keeps the same ID only while the latest run is open; otherwise it gets a new ID.
  - Stale-import rejection.
  - Owner Y/N + notes import that never overwrites owner edits.
  - Boundary tests: EOM+30 across February, net14 near the window edge, `grace_days` in and out, overdue, stale-ID import, owner Y/N preserved on regenerate.
- **Out of scope (this run):**
  - PAID-email evidence (Step 7), OCR (Step 8), ops/systemd (Step 9).
  - Part payments, discounts, credit-note netting.
  - Live IMAP/NAB, reading `~/invoice-private/`, any private paths.
  - Replacing or rewriting ingest, mailbox or bank modules.
- **Done means:** `pytest -q`; `ruff check .`; `UBS_ALLOW_PARTIAL=1 ubs -q .` (Critical 0); `git diff --check`; non-empty product under `pipeline/` + `tests/`. Human merge is not part of the agent run.

### Verification / ship

Agent-run gates from repo root:

- `pytest -q`
- `ruff check .`
- `UBS_ALLOW_PARTIAL=1 ubs -q .` (Critical **0**; exit 2 tooling/partial OK when the output documents it)
- `git diff --check`

Before claiming done: non-empty **product** diff under `pipeline/` + `tests/` (not AGENTS-only). Do **not** commit harness dirs (`.qualitylayer/`, `.omo/`, `.fusion/`, `.codeaf/`, `.scratch/`, task `agents/` evidence trees). Prefer `.git/info/exclude` / `.ubsignore` over product commits for those paths.

Pull request: open for human review; **human merges**. No auto-merge / Autonomous landing for this trial.

### Token hygiene

Prefer `rtk`-wrapped `ls` / `rg` / `find` / bulky test output. Avoid dumping large files; read PLAN.md §4 bank matching + §8 item 5 as needed.

## Other harnesses (not active)

CodeAF, Fabro, and oh-my-openagent were earlier trial harnesses for this repo. They are **not** active for Step 5. Do not read or follow `.fabro/`, `tooling/fabro-skills/`, or `.omo/plans/` unless the operator explicitly asks. Prefer `PLAN.md`, `CLAUDE.md`, this file, `pipeline/`, `scripts/`, and `tests/`.

Log the trial in `/home/ja/projects/software-factory/trials/qualitylayer.md`.
