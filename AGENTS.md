# ForgeCruise Contributor & Coding-Agent Guidelines

ForgeCruise is a self-hosted, GitHub-first autonomous software engineering engine built on Python 3.12 (`forgecruise/`) and a read-only React + TypeScript engineering console (`web/`).

## Core Architectural Invariants

1. **Flat Package Layout & Pure Tool Repository**:
   - Python code lives at `forgecruise/` at the repository root (`import forgecruise.*`), with the L0 Zero-Config Solo core (`forgecruise/detect.py`, `forgecruise/solo_store.py`, `forgecruise/solo.py`, `forgecruise/cli/solo.py`), the decomposed L1–L4 engine package at `forgecruise/engine/` (`workflow.py`, `planner.py`, `convergence.py`, `merge_queue.py`, `promotion.py`, `reconciler.py`, `_pr_guard.py`), process/file safety helpers (`forgecruise/_safe_files.py`, `forgecruise/_supervise.py`), shared composition in `forgecruise/factory.py`, read-only projections in `forgecruise/projections.py`, shared host helpers in `forgecruise/hosts/_common.py`, and shared stdin runner protocol in `forgecruise/runners/_protocol.py`. Do not re-introduce a `src/` wrapper directory.
   - Keep this repository a clean, reusable open-source engine: never commit instance-specific `.forgecruise/config.yaml`, bot installation IDs, or operational `specs/` into the tool repository root (host operational specs in an external control-plane workspace).
   - For on-demand symbol-level navigation across engine helpers, verification executors, ops, webhooks/notifications, API, Web Console, and research modules, consult [docs/architecture.md#task-to-symbol-routing](docs/architecture.md#task-to-symbol-routing).
2. **1 Spec = 1 Isolated Git Worktree & 1 Pull Request**:
   - Engineers author Markdown + YAML contracts in `specs/active/<ID>-<slug>/spec.md` (either inside a single target repository or inside an external multi-project control-plane workspace).
   - Multi-part changes compose through `target_branch` and `depends_on`.
   - Never mutate a `spec.md` contract automatically mid-run to widen `allowed_paths`; ephemeral runtime states (`active`, `needs_human`) live in SQLite WAL rather than dirtying `spec.md`.
3. **Five High-Leverage Human Gates (`Needs You`)**:
   - `spec_review_required`: Upfront spec approval when `spec_review: true` (default for `kind: feat`, mandatory for research-enabled `SPIKE`s and seeded delivery Specs).
   - `path_boundary_violation`: Diff touched unauthorized `protected_paths`, failed hard `allowed_paths`/`test_integrity_mode`, or hit a non-waivable integrity guard (`spec_tampered`, `symlink_escape`, `untrusted_ignored_input`, etc.). Waivable owner-host pauses resume losslessly via content-addressed `forgecruise run approve-boundary <ID> --sha <FULL_SHA>` with zero `spec.md` mutation.
   - `circuit_breaker_tripped`: Review or verification failed after `max_autofix_rounds` (default `2`), or Git conflict occurred.
   - `awaiting_pr_approval`: Protected target branch (`main`, `master`, `release/*`) awaiting human PR approval after clean verification.
   - `research_decision_required`: Opt-in L1–L4 `SPIKE` research attempt awaiting human synthesis decision (`PROMOTE` / `REWRITE` / `DROP` / `DEFER`) after audited evidence collection (never triggered in L0 Solo or legacy SPIKEs).
4. **Control-Plane Truth & Sandbox Hygiene**:
   - All `git` subprocesses inside `WorkspaceSandbox` must disable hooks (`-c core.hooksPath=/dev/null`) and harden symlink/path-boundary checks.
   - Semantic boundary governance decouples hard `protected_paths`, `verification_control_paths`, operation-aware `test_integrity_mode` (`audit`/`hard`/`off`), `allowed_paths_mode` (`hard`/`advisory`), and advisory `diff_stats` budgets. Existing projects fail closed with hard defaults until opt-in; freshly scaffolded projects default to `protected_paths: [".github/", ".forgecruise/"]` with `advisory` / `audit`.
   - Agent and verification subprocesses run with a minimal sanitized environment whitelist; `fc/state` handoff CAS and ephemeral remote Spec archival are `flock`-guarded with zero `--autostash`.
   - Path boundaries and `verify_cmd` exit status are verified deterministically by the Python control plane (no unsandboxed host PoC execution gate).
5. **Single Mutation Surface & Read-Only Web Console**:
   - All mutations flow through Git, `forgecruise` CLI commands (or queued `control_intents` drained by the single-writer `ConcurrentScheduler` under `ProcessFileLock`), and native Pull Requests.
   - FastAPI `/api/*` opens SQLite in `mode=ro` and exposes strictly read-only `GET` and single-poller async SSE (`/api/events` with cursor/epoch/`reset` contract, including `run.boundary_approved`) endpoints.
   - Keep `web/` focused on three precision views (`Specs`, `Runs`, `Harness`), rendering backend-computed `ReviewFinding.delta`, `boundary_pause`, `boundary_check` / `boundary_approval` telemetry, `OverviewResponse` policy modes, and local structured `FailureCluster` incident evidence (delivery recovery counts separating later merge from underlying defect resolution, honest `measured_ms`/`measured_count` effort, and scoped `latest_evidence` failing-attempt drill-down into `Runs`) with `react-markdown` + `remark-gfm` (raw HTML disabled).
6. **Epistemic Reviewer Isolation**:
   - Harness diagnostics and Improvement Suggestions are strictly read-only advisories.
   - Active Git-persisted `Lessons` (`specs/lessons/*.yaml`) are injected into Coding and Auto-Fix runs only, and must never be passed to the Independent Reviewer (`AgentRunner.run_review`). Orca ADE is Coding-only (`OrcaAgentRunner` + `OrcaWorktreeObserver`); Independent Review always runs via a decoupled headless runner (`antigravity` or `codex`).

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
