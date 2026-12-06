# AGENTS.md

Read [`CLAUDE.md`](CLAUDE.md) and [`PLAN.md`](PLAN.md) first — privacy rules (`~/invoice-private/` never read/listed; `python3 scripts/leak_scan.py` before fixtures/commits), `needs-user` (`NU-1..NU-16`), and the **Software Factory Trial Context** in `CLAUDE.md` apply to every session.

## Active harness: oh-my-openagent

Operator runs OmO as `devagent`: `/ulw-plan` → `/ulw-execute`. Cursor coaches only; the harness owns plan/review/implement. Do **not** invent a Fusion board, mission cards, or digraph mid-task.

### Current slice: Step 4 IMAP ingest

- **Approved plan (Stage 1–2 artifact for this run):** [`.omo/plans/step-4-ingest.md`](.omo/plans/step-4-ingest.md)
- **Plan-reviewer receipt:** [`.omo/drafts/step-4-ingest.md`](.omo/drafts/step-4-ingest.md)
- Build on the committed Steps 1–3 path (`pipeline/` extract + ledger). Do **not** re-litigate those steps.

**In scope (this plan only):**

- Read-only IMAP → ledger ingest: config + secrets loading, TLS-verified mailbox client, attachment walk (incl. forward-as-attachment), crash-safe poll core with cursor/counts, recovery, and `invoice-ingest` CLI (`invoice-ingest --config <file.json>`).
- Four additive ingest tables + two ledger methods; watched-folder `invoice-extract` path and existing tests stay green.
- Deterministic offline tests only (fake mailbox / scripted IMAP, injected clock/faults, synthetic bytes). **No network in tests.**

**Out of scope (this run):**

- systemd timer, digest, schedule (Step 9); PAID-evidence / sender auth (Step 7); vendor matching, OCR, LLM, pack/rule changes; statement/Fred/`views.py` changes; mailbox mutation / IMAP IDLE; Spam/Trash; ZIP/TNEF/`.msg`; new third-party deps; real docs/credentials in tests or git.
- **First live mailbox poll** is owner-run only (NU-10 activation gate). The agent never runs it and never reads `~/invoice-private/`.

**N1 (executor):** when writing `FakeMailbox` tests, keep the default folder the literal `[Gmail]/All Mail` (plan todo 6).

### Verification / ship

Agent-run gates from repo root (see plan): `pytest -q`, `ruff check .`, `ubs -q .` (Critical 0; exit 2 tooling OK when the output documents it), `git diff --check`. Commit is **operator-only** on the trial branch; no push/merge unless the operator uses an explicit `--make-pr` delivery path.

### Token hygiene

Prefer rtk-wrapped `ls` / `grep` / `find`. Avoid dumping large files; read plan sections as needed (do not paste the whole plan into context).

## Other harnesses (not active)

CodeAF (Teams Planner/Reviewer/Implementer) and Fabro were earlier trial harnesses for this repo. They are **not** active for Step 4. Do not read or follow `.fabro/` or `tooling/fabro-skills/` unless the operator explicitly asks. Prefer `PLAN.md`, `CLAUDE.md`, this file, `pipeline/`, `scripts/`, and `.omo/plans/step-4-ingest.md`.

Log OmO trial notes in `../software-factory/trials/oh-my-openagent.md` (operator/Cursor may also update that file).
