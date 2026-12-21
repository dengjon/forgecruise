# Control-Plane Architecture & Sandbox

ForgeCruise separates **persistent engineering intent** (tracked in Git under `.forgecruise/config.yaml` and `specs/`, or inside a dedicated multi-project control-plane workspace via `.forgecruise/workspace.yaml` and `projects/<id>/`) from **ephemeral execution state** (stored in `.forgecruise/state/`, ignored by Git). During active runs and human-gate pauses, transient phases (`active`, `needs_human`) remain exclusively in SQLite WAL and are projected onto `SpecView` without dirtying tracked `spec.md` files.

## Component Map

```mermaid
flowchart TD
    CLI["forgecruise/cli/main.py (Typer + Rich)"] --> Engine["forgecruise/engine.py (WorkflowEngine)"]
    CLI --> RepoMgr["forgecruise/repos.py (RepoManager)"]
    API["forgecruise/api/app.py (Read-Only FastAPI + SSE)"] --> Store["forgecruise/store.py (SQLite WAL + Event Broker)"]
    Engine --> SpecStore["forgecruise/specs.py (FilesystemSpecStore)"]
    Engine --> Store
    Engine --> Sandbox["forgecruise/workspace.py (GitWorktreeSandbox)"]
    Engine --> Runner["forgecruise/ports.py :: AgentRunner"]
    Engine --> Host["forgecruise/ports.py :: GitHostAdapter"]
    Engine --> Injector["forgecruise/harness/lessons.py (LessonInjector)"]
    Runner --> MockR["runners/mock.py (MockRunner)"]
    Runner --> CodexR["runners/codex.py (CodexRunner)"]
    Runner --> AgyR["runners/antigravity.py (AntigravityRunner)"]
    Host --> LocalH["hosts/local.py (LocalGitAdapter)"]
    Host --> GitHubH["hosts/github.py (GitHubCLIAdapter)"]
```

## Single-Writer SQLite (WAL) Store & SSE Broker

`RuntimeStore` (`forgecruise/store.py`) manages `.forgecruise/state/runtime.db` with `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, and an in-process `threading.RLock`:

- **`specs_index`**: Cached projection of `specs/active/` and `specs/archive/` contracts joined with dependency edges.
- **`runs`**: Per-attempt state machine record (`phase`, `branch_name`, `base_sha`, `head_sha`, `autofix_round`, `pr_number`, `needs_human_gate`, stage timings, and injected lesson IDs).
- **`timeline_steps`**: Ordered multi-round execution ledger (`coding`, `path_check`, `pr_sync`, `review`, `autofix`, `verify`, `merge`, `recovery`) with diff and log excerpts.
- **`review_findings`**: Structured reviewer verdicts (`blocker`, `major`, `minor`, `nit`) indexed by run and round.
- **`events`**: Monotonic append-only audit log driving `/api/events` Server-Sent Events. In-process subscribers receive instant `asyncio.Queue` pushes, while cross-process CLI mutations are picked up via lightweight WAL cursor polling.
- **`local_prs`**: Durable offline Pull Request metadata powering `LocalGitAdapter`.

## Worktree Sandbox Hygiene

`GitWorktreeSandbox` (`forgecruise/workspace.py`) enforces three non-negotiable runtime invariants:

1. **Git Hook Disabling**: Every `git` subprocess passes `-c core.hooksPath=/dev/null` so untrusted or modified repository hooks inside a worktree cannot execute arbitrary host scripts during control-plane inspection or commits.
2. **Environment Whitelisting**: `build_sanitized_env()` strips host credentials (`GH_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `AWS_*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `SSH_AUTH_SOCK`, `GIT_DIR`, `GIT_WORK_TREE`) before invoking `verify_cmd` or Git subprocesses, while setting `GIT_TERMINAL_PROMPT=0`.
3. **Control-Plane Verification**: Python never trusts an agent's self-reported test summary. `check_path_boundaries` inspects `git diff` and `git ls-files --others --exclude-standard`, and `run_verify` captures the exact subprocess exit code and duration of `verify_cmd`.

## Startup Crash Recovery

Whenever `forgecruise run once` or `forgecruise run daemon` starts, `WorkflowEngine.reconcile_interrupted_runs()` inspects any run left in a transient in-flight phase (`coding`, `in_review`, `auto_fixing`, `verifying`, `merging`):

- **Already Merged**: If `GitHostAdapter.get_pull_request` reports `MERGED`, the run transitions to `merged` and archives the Spec to `specs/archive/`.
- **Interrupted Pre-PR**: If interrupted during initial `coding` before opening a PR, the stale run is marked `aborted` and the Spec resets cleanly to `ready` with a `recovery` timeline step.
- **Interrupted Mid-PR**: If an open PR or review round was already in progress, the run pauses safely at `needs_human` (`circuit_breaker_tripped`) with `forgecruise run retry <ID>` and a `run.recovered` audit event.
