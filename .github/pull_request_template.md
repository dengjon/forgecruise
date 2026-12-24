## Summary (ELI5)

<!-- 1-2 plain-language sentences explaining what changes for users or operators. No jargon. -->

## Problem & Why

<!-- What goes wrong or what capability is missing, and why this design is better than alternatives considered? -->

## What Changed

<!-- Concise bullets covering user/operator behavior before vs after and the core mechanism changed. -->
-

## Visual Proof

<!-- Required for UI / web console changes: attach Before / After screenshots or recordings using demo/fixture data ONLY (never real user data, paths, accounts, or tokens). -->
<!-- If there is no visual or interaction change, write `N/A` and briefly say why. -->

N/A —

## Verification & Testing

<!-- Exact commands/checks run and results. Explicitly state what was NOT tested (e.g., live GitHub App, remote host, real LLM, other OS). -->

- [ ] Verification commands pass (`ruff check .`, `ruff format --check .`, `mypy forgecruise`, `pytest -q`, and web build/tests when `web/` or API schemas changed)
- [ ] Added/updated tests fail without this change (or explained below why no test was added)
- [ ] Unverified scope explicitly listed below

## Performance

<!-- Required. Does this change make anything run more often, do more work, or use more memory/subprocesses?
Consider hot paths: scheduler tick, SQLite queries, git subprocesses, SSE fan-out, diff/review prompt budgets.
If negligible, complete the sentence below with a concrete reason (bare `None` or `N/A` fails CI). -->

None, because

## Risk & Rollback

<!-- What could break, for whom, and what crosses a boundary (SQLite schema, `fc/state`, OpenAPI schema, config compatibility, cross-host)?
State how to roll back (plain `git revert`, or what a revert will NOT undo). -->

**Level:** <!-- Low | Medium | High -->

- **Blast radius:**
- **Rollback:**

## Review & Checklist

<!-- Optional concise self-review or agent review summary covering architectural invariants, security/sandbox hygiene, and compatibility. -->

- [ ] Small, focused diff respecting path boundaries and Core Architectural Invariants
- [ ] Epistemic Reviewer Isolation preserved (zero Lessons or coding self-notes passed to Independent Review)
- [ ] No secrets, workstation paths, or instance-specific `.forgecruise/config.yaml` / `specs/` committed
