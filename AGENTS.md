# AGENTS.md

Read [`CLAUDE.md`](CLAUDE.md) and [`PLAN.md`](PLAN.md) first — privacy rules (`~/invoice-private/` never read/listed; `python3 scripts/leak_scan.py` before fixtures/commits), `needs-user` (`NU-1..NU-16`), and the **Software Factory Trial Context** in `CLAUDE.md` apply to every session.

## Primary harness (Trial 1): CodeAF — lean Fusion-style loop

Operator-led stages (CodeAF Teams groups chats; **it does not enforce order**). You are the human coordinator.

| Stage | Role chat | Artifact | Gate before next |
|---|---|---|---|
| 1. Plan | **Planner** | `.scratch/<slice>-plan.md` | Operator OK |
| 2. Spec | **Planner** (same chat or Spec) | `.scratch/<slice>-spec.md` (acceptance tests + file list) | **Reviewer** plan/spec review |
| 3. Execute | **Implementer** | product diff only | Operator-run: `pytest -q`, `ubs -q .` (Critical 0; exit 2 tooling OK if documented), `git diff --check`, non-empty product diff; owner `leak_scan` when touching fixtures |
| 4. Review | **Reviewer** | approve / changes-requested | If changes: one Implementer repair + re-gate |
| 5. Commit | **Operator** (not the agent) | local commit on trial branch | No push/merge in this trial |

### Current slice: `ledger` (PLAN.md §8 Step 2)

- Artifacts: `.scratch/ledger-plan.md` → `.scratch/ledger-spec.md`
- Build on the committed extract path (`pipeline/` extract modules). Do **not** re-litigate Step 1.
- In scope (Step 2 only): SQLite schema (Invoices, Statements, StatementLines, Payments, PaymentAllocations, Exceptions) + xlsx view generator + archive writer + transactional processing states and crash recovery.
- Out of scope this run: statement reconciliation logic, Fred variance jobs, IMAP ingest, bank matching, pay-run Y/N import, OCR, ops/systemd, live LLM.
- Synthetic tests only unless operator has completed redact→`leak_scan`→eye-check for any persistent fixture. Prefer in-memory/temp DB and temp archive dirs.
- Do **not** invent a Fusion board, mission cards, or digraph mid-task.
- **Merge agent:** not used unless operator adds one for worktree handoff.

Project `.codeaf/config.json` requests tool approval; it is not a filesystem sandbox. Run product chats as user `devagent` (Layer 1 / NU-2).

Log runs in `../software-factory/trials/codeaf.md`.

## Context hygiene (important)

For CodeAF Trial 1, **do not read or follow**:

- `.fabro/` (Fabro project config — optional alternate harness)
- `tooling/fabro-skills/` (parked `to-spec` / `to-graph-viz` — kept out of `.agents/skills` so CodeAF does not auto-load them)

Prefer `PLAN.md`, `CLAUDE.md`, this file, `pipeline/`, `scripts/`, and `.scratch/`.

## Optional Fabro path (only if operator explicitly asks)

Skills live under `tooling/fabro-skills/` (not on the CodeAF shelf). If you explicitly run Fabro:

1. `to-spec` → slice spec  
2. `to-graph-viz` → `.fabro/workflows/<slug>/`  
3. `fabro run` → implement → review+UBS → verify → ship  
