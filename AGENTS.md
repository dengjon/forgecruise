# ForgeCruise Contributor & Coding-Agent Guidelines

ForgeCruise is a self-hosted, GitHub-first autonomous software engineering engine built on Python 3.12 (`forgecruise/`) and a read-only React + TypeScript engineering console (`web/`).

## Core Architectural Invariants

1. **Flat Package Layout & Pure Tool Repository**:
   - Python code lives at `forgecruise/` at the repository root (`import forgecruise.*`). Do not re-introduce a `src/` wrapper directory.
   - Keep this repository a clean, reusable open-source engine: never commit instance-specific `.forgecruise/config.yaml`, bot installation IDs, or operational `specs/` into the tool repository root (host operational specs in an external control-plane workspace).
2. **1 Spec = 1 Isolated Git Worktree & 1 Pull Request**:
   - Engineers author Markdown + YAML contracts in `specs/active/<ID>-<slug>/spec.md` (either inside a single target repository or inside an external multi-project control-plane workspace).
   - Multi-part changes compose through `target_branch` and `depends_on`.
   - Never mutate a `spec.md` contract automatically mid-run to widen `allowed_paths`; ephemeral runtime states (`active`, `needs_human`) live in SQLite WAL rather than dirtying `spec.md`.
3. **Four High-Leverage Human Gates (`Needs You`)**:
   - `spec_review_required`: Upfront spec approval when `spec_review: true` (default for `kind: feat`).
   - `path_boundary_violation`: Diff touched unauthorized `protected_paths` or escaped `allowed_paths`.
   - `circuit_breaker_tripped`: Review or verification failed after `max_autofix_rounds` (default `2`), or Git conflict occurred.
   - `awaiting_pr_approval`: Protected target branch (`main`, `master`, `release/*`) awaiting human PR approval after clean verification.
4. **Control-Plane Truth & Sandbox Hygiene**:
   - All `git` subprocesses inside `WorkspaceSandbox` must disable hooks (`-c core.hooksPath=/dev/null`).
   - Agent and verification subprocesses run with a minimal sanitized environment whitelist.
   - Path boundaries and `verify_cmd` exit status are verified deterministically by the Python control plane.
5. **Single Mutation Surface & Read-Only Web Console**:
   - All mutations flow through Git, `forgecruise` CLI commands, and native Pull Requests.
   - FastAPI `/api/*` exposes strictly read-only `GET` and SSE (`/api/events`) endpoints.
   - Keep `web/` focused on three precision views (`Board`, `Runs`, `Harness`).
6. **Epistemic Reviewer Isolation**:
   - Harness diagnostics and Improvement Suggestions are strictly read-only advisories.
   - Active Git-persisted `Lessons` (`specs/lessons/*.yaml`) are injected into Coding and Auto-Fix runs only, and must never be passed to the Independent Reviewer (`AgentRunner.run_review`).

## Verification Workflow

Activate `.venv` (`source .venv/bin/activate`) using CPython 3.12 and Node.js 22:

```bash
ruff check .
ruff format --check .
mypy forgecruise
pytest -q
(cd web && npm run generate && npm test && npm run build)
```

Whenever FastAPI routes or Pydantic response schemas change, regenerate `web/src/api/schema.d.ts` via `(cd web && npm run generate)` and include the updated schema in the same change.
