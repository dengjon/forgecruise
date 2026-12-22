# Control-Plane Architecture & Sandbox

ForgeCruise separates **persistent engineering intent** (tracked in Git under `.forgecruise/config.yaml` and `specs/`, or inside a dedicated multi-project control-plane workspace via `.forgecruise/workspace.yaml` and `projects/<id>/`) from **ephemeral execution state** (stored in `.forgecruise/state/`, ignored by Git). During active runs and human-gate pauses, transient phases (`active`, `needs_human`) remain exclusively in SQLite WAL and are projected onto `SpecView` without dirtying tracked `spec.md` files.

## Component Map

```mermaid
flowchart TD
    CLI["forgecruise/cli/main.py (Typer + Rich)"] --> WsDaemon["forgecruise/workspace_daemon.py (WorkspaceDaemon)"]
    CLI --> Engine["forgecruise/engine.py (WorkflowEngine)"]
    WsDaemon --> Engine
    CLI --> RepoMgr["forgecruise/repos.py (RepoManager)"]
    API["forgecruise/api/app.py (Read-Only FastAPI + Aggregated SSE)"] --> Store["forgecruise/store.py (SQLite WAL + Event Broker)"]
    API --> Handoff["forgecruise/handoff.py (GitStateChannel fc/state)"]
    Engine --> SpecStore["forgecruise/specs.py (FilesystemSpecStore)"]
    Engine --> Store
    Engine --> Handoff
    Engine --> Sandbox["forgecruise/workspace.py (GitWorktreeSandbox)"]
    Sandbox --> OrcaSandbox["forgecruise/ade/orca.py (OrcaWorktreeSandbox)"]
    Engine --> Runner["forgecruise/ports.py :: AgentRunner"]
    Engine --> Host["forgecruise/ports.py :: GitHostAdapter"]
    Engine --> Injector["forgecruise/harness/lessons.py (LessonInjector)"]
    Runner --> MockR["runners/mock.py (MockRunner)"]
    Runner --> CodexR["runners/codex.py (CodexRunner)"]
    Runner --> AgyR["runners/antigravity.py (AntigravityRunner)"]
    Runner --> OrcaR["ade/orca.py (OrcaAgentRunner)"]
    Host --> LocalH["hosts/local.py (LocalGitAdapter)"]
    Host --> GitHubH["hosts/github.py (GitHubCLIAdapter)"]
    Host --> GitLabH["hosts/gitlab.py (GitLabAdapter)"]
    Host --> BitbucketH["hosts/bitbucket.py (BitbucketAdapter)"]
```

## Multi-Project Workspace Daemon & Team Console

`WorkspaceDaemon` (`forgecruise/workspace_daemon.py`) orchestrates every registered project under `.forgecruise/workspace.yaml` from a single host (`forgecruise run once --all-projects` / `forgecruise run daemon --all-projects`):

- **Per-Project Isolation**: Every project keeps its own SQLite WAL (`state/projects/<id>/runtime.db`), worktree root (`state/projects/<id>/worktrees/`), managed clone (`state/repos/<id>/`), and `GitHostAdapter` (allowing GitHub, GitLab, and Bitbucket projects to coexist in one workspace).
- **Single Control-Plane Sync per Cycle**: When `handoff_mode: git_state` is enabled, `WorkspaceDaemon` fast-forwards the Spec repository branch and pulls `fc/state` once per cycle before ticking projects.
- **Global & Per-Project Concurrency Caps**: Honors both workspace-level `max_concurrent_runs` and per-project limits while isolating per-project errors so one misconfigured or failing repository never stalls other projects.
- **Side-Effect-Free Precheck**: `WorkspaceDaemon.inspect_pending_work(worker_role=..., owner_filter=...)` aggregates each project's `WorkflowEngine.inspect_pending_work(...)` with `project_id` attached for zero-side-effect scheduling probes.

When `forgecruise serve` runs at a multi-project workspace root without `--project`, `create_workspace_app(workspace_root)` serves the strictly read-only Team Console (`GET /api/projects`, workspace-aggregated `/api/overview`, `/api/specs`, `/api/runs`, `/api/harness`, and `/api/events` SSE with `?project=` and `?owner=` filtering). Deploy behind a standard reverse proxy or internal SSO—ForgeCruise requires no external database or custom auth backend.

## Dual Loops (`Dispatch` vs `Converge`) & `fc/state` Cross-Platform Handoff

`forgecruise/handoff.py` (`GitStateChannel` and `ControlPlaneSyncer`) enables split-stage execution across developer laptops and shared servers without relying on host-specific labels or external databases:

- **Orphan Branch Storage**: `GitStateChannel` stores per-Spec JSON envelopes at `projects/<id>/specs/<SPEC_ID>.json` (or `specs/<SPEC_ID>.json` in single-repo mode) on the orphan `fc/state` branch inside an isolated `.forgecruise/state/handoff-worktree`.
- **Optimistic Atomic Claims**: Workers claim a Spec via `git push`; non-fast-forward rejection guarantees at most one active executor per Spec.
- **Live Remote Failure Visibility**: Even when a laptop Dispatch run fails before opening a PR (`pr_number: null`), the `fc/state` envelope records `executor_host`, `gate`, `reason`, and `error_excerpt`. FastAPI reads cached `fc/state` refs strictly read-only (`pull_first=False`) and streams updates over `/api/events` SSE so remote failures appear directly in the Console's `Needs You` banner.
- **PR Metadata Fallback**: Pull Request descriptions also embed deterministic `<!-- forgecruise:v1 {...} -->` HTML comments for cross-host auditability.

## Optional Orca ADE Backend & ADE-Agnostic Atomic Primitives

`forgecruise/ade/orca.py` implements an optional **Hybrid ADE Execution Backend (Approach A)** without adding any mandatory dependency or weakening control-plane invariants:

- **`OrcaCLIClient` & Safe Binary Resolution**: Resolves the Orca executable safely (`orca.cli_bin` -> `ORCA_CLI_COMMAND` -> `orca-dev` -> `orca-ide` on Linux outside Orca terminals -> `orca`), explicitly refusing Linux GNOME `/usr/bin/orca` and never invoking `orca open` (zero focus stealing). Preserves Orca IPC variables while stripping VCS/API secrets, and retries transient `runtime_unavailable` errors.
- **`OrcaWorktreeSandbox(GitWorktreeSandbox)`**: Creates background Orca-tracked worktrees (`--no-parent`, omitting `--activate`), aligns branch checkouts with `-c core.hooksPath=/dev/null`, projects lifecycle card status (`in-progress`, `in-review`, `completed`) plus `--unread` attention alerts on `Needs You` gates, attaches GitHub/GitLab/Bitbucket PR/MR URLs via `orca reference add`, and inherits every deterministic path-guard and `verify_cmd` check from `GitWorktreeSandbox`.
- **`OrcaAgentRunner` & Decoupled Headless Review**: Runs Coding and Auto-Fix rounds inside a continuous visible Orca chat session (`agent launch` -> `agent send` / `agent wait` / `agent read`, surfacing `RunnerTimeoutError` for progress-aware continuation). By configuring `review_runner: antigravity` (or `codex`), Independent Review remains in a headless OS-sandboxed subprocess with zero lessons injected; even when `runner: orca` is used for review, `OrcaAgentRunner.run_review` always launches a brand-new unlinked session guarded by `WorkflowEngine`'s `snapshot_worktree_state` read-only worktree check.
- **ADE-Agnostic Atomic Primitives (Approach B)**: `forgecruise/cli/main.py` exposes `--json`-capable single-stage governance commands (`spec claim`, `check paths`, `verify`, `review`, `pr handoff`) and a zero-token `run precheck` probe (exit `0` when actionable work exists, `1` when idle) built directly on `WorkflowEngine` and `GitStateChannel`. When ADE metadata fields (`ade_provider`, `ade_workspace_ref`, `coding_session_ref`, `ade_session_ref`) are unused, they stay `null` and are omitted from the UI.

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
