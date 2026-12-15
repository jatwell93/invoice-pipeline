# AGENTS.md

Read [CLAUDE.md](CLAUDE.md) for project and privacy rules and [PLAN.md](PLAN.md) before editing. All development work runs through t3code.

## Scope

- Use PLAN.md section 8 as the source of truth for what is merged and what comes next. Read the relevant product requirements and owner gates before starting a slice. A merged step is not pilot acceptance or go-live approval.
- Build on the existing `pipeline/` and `tests/` paths. Keep product work focused on the requested slice; do not change CI or development tooling unless requested or needed for the task.
- Use synthetic inputs for development and tests. Live mailbox and bank checks are owner-run; follow the privacy and `needs-user` rules in CLAUDE.md and PLAN.md.

## Verify and Ship

- For product changes, run `pytest -q`, `ruff check .`, and `UBS_ALLOW_PARTIAL=1 ubs -q .` from the repo root. UBS must report zero Critical findings; exit 2 is acceptable only when the output documents a tooling limitation or partial coverage. Report the checks actually run and any limits.
- For documentation-only changes, review the diff and run `git diff --check`; do not require a product diff. For product work, confirm the final diff contains the intended implementation and any needed tests.
- Follow the owner-run privacy gate in CLAUDE.md before committing. Keep local agent scratch, run artefacts, and evidence notes out of commits; use local git exclusions for new scratch paths.
- If opening a PR, leave it for human review and merge. Do not enable auto-merge.
