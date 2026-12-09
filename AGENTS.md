# AGENTS.md

Read [`CLAUDE.md`](CLAUDE.md) and [`PLAN.md`](PLAN.md) first — privacy rules (`~/invoice-private/` never read/listed; `python3 scripts/leak_scan.py` before fixtures/commits), `needs-user` (`NU-1..NU-16`), and the **Software Factory Trial Context** in `CLAUDE.md` apply to every session.

## Active harness: QualityLayer

Operator runs QualityLayer as `devagent` (CLI / `qualitylayer app` + Codex). Cursor coaches only. Two human approvals: **Plan** and **Verify**. Human merges the PR. Do **not** invent a Fusion board, mission cards, or digraph mid-task.

### Current slice: Step 5 `bank` (PLAN.md §8)

- Build on the committed Steps 1–4 path (`pipeline/` extract + ledger + statements + ingest). Do **not** re-litigate those steps.
- **In scope (this run only):**
  - Minimal **NAB CSV** import into the ledger.
  - Transaction identity: account + posted date + amount + bank reference + per-file occurrence number (re-import adds nothing).
  - Exact **per-invoice** amount/reference matching.
  - Selected **multi-invoice** allocation.
  - Ambiguous / unmatched / unsupported modes → **Exceptions** (no silent reallocations).
  - Deterministic tests with **synthetic CSV bytes** (or NU-16 owner-approved redacted fixture after redact → `leak_scan` → eye-check).
- **Out of scope (this run):**
  - Pay-run generator (Step 6), PAID-email evidence (Step 7), OCR (Step 8), ops/systemd (Step 9).
  - Live NAB downloads, live bank APIs, reading `~/invoice-private/`, live IMAP (NU-10 owner-only).
  - Direct-debit / statement-total / reversal modes beyond parking as exceptions.
  - Replacing or rewriting ingest/mailbox modules unless a bank touch truly requires a tiny additive hook.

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
