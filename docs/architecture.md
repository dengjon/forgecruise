# Control-Plane Architecture & Sandbox

ForgeCruise separates **persistent engineering intent** (tracked in Git under `.forgecruise/config.yaml` and `specs/`, or inside a dedicated multi-project control-plane workspace via `.forgecruise/workspace.yaml` and `projects/<id>/`) from **ephemeral execution state** (stored in `.forgecruise/state/`, ignored by Git). During active runs and human-gate pauses, transient phases (`active`, `needs_human`) remain exclusively in SQLite WAL and are projected onto `SpecView` without dirtying tracked `spec.md` files.

## Component Map

```mermaid
flowchart TD
    CLI["forgecruise/cli/ (Typer + Rich)"] --> WsDaemon["forgecruise/workspace_daemon.py (WorkspaceDaemon)"]
    CLI --> Engine["forgecruise/engine/ (WorkflowEngine Package)"]
    WsDaemon --> Engine
    CLI --> RepoMgr["forgecruise/repos.py (RepoManager)"]
    API["forgecruise/api/ (Unified Read-Only FastAPI + SSE)"] --> Store["forgecruise/store/ (SQLite WAL + Event Broker)"]
    API --> Handoff["forgecruise/handoff.py (GitStateChannel fc/state)"]
    API --> Harness["forgecruise/harness/ (Telemetry, Evidence, AST Arch)"]
    Engine --> SpecStore["forgecruise/specs.py (FilesystemSpecStore)"]
    Engine --> Store
    Engine --> Handoff
    Engine --> Sandbox["forgecruise/workspace.py (GitWorktreeSandbox)"]
    Sandbox --> OrcaSandbox["forgecruise/ade/orca.py (OrcaWorktreeSandbox)"]
    Engine --> ReviewOrch["forgecruise/review/ (ReviewOrchestrator)"]
    ReviewOrch --> Sandbox
    ReviewOrch --> Runner["forgecruise/ports.py :: AgentRunner"]
    Engine --> Runner
    Engine --> Host["forgecruise/ports.py :: GitHostAdapter"]
    Engine --> Harness
    Runner --> MockR["runners/mock.py (MockRunner)"]
    Runner --> CodexR["runners/codex.py (CodexRunner)"]
    Runner --> AgyR["runners/antigravity.py (AntigravityRunner)"]
    Runner --> OrcaR["ade/orca.py (OrcaAgentRunner)"]
    Host --> LocalH["hosts/local.py (LocalGitAdapter)"]
    Host --> GitHubH["hosts/github.py (GitHubCLIAdapter)"]
    Host --> GitLabH["hosts/gitlab.py (GitLabAdapter)"]
    Host --> BitbucketH["hosts/bitbucket.py (BitbucketAdapter)"]
```

## Layered Package Boundaries & CI Architecture Guard

ForgeCruise enforces a strict acyclic **L0 -> L4** dependency hierarchy via pure-Python AST checks in `tests/hygiene/test_architecture_guard.py`:

- **L0 Foundation (`models/`, `ports.py`)**: Canonical Pydantic contracts (`enums`, `core`, `architecture`) and structural `Protocol` ports. `forgecruise.models` permits zero internal dependencies.
- **L1 Domain & State (`config/`, `specs.py`, `store/`, `workspace.py`, `handoff.py`, `harness/`)**: Configuration resolution, Spec parsing, SQLite WAL persistence, isolated worktree sandboxes, `fc/state` handoff, and deterministic Harness analyzers.
- **L2 Adapters & Independent Review (`hosts/`, `runners/`, `ade/`, `review/`)**: Platform adapters and the zero-lessons `ReviewOrchestrator`. Lateral imports between peer adapters (`hosts/{github,gitlab,bitbucket,local}` or `runners/{codex,antigravity,mock}`) are prohibited; shared logic lives in `hosts/common.py` and `runners/{base,prompts,parsing}.py`.
- **L3 Orchestration (`engine/`, `repos.py`, `scheduler.py`, `workspace_daemon.py`)**: Modular `WorkflowEngine` collaborators (`base`, `lifecycle`, `primitives`, `reconciler`, `selector`, `dispatch`, `merge_gate`, `promotion`, `converge`, `facade`) and concurrent schedulers.
- **L4 Interface (`api/`, `cli/`)**: Strictly read-only unified FastAPI console (`events`, `workspace_loader`, `routes`, `demo`, `app`) and modular Typer CLI subcommands.

In addition to dependency direction and package-level acyclicity, `test_architecture_guard.py` enforces file-size ratchet ceilings (`<= 950` LOC for Python modules, `<= 900` LOC for non-generated Web modules) and statically asserts that `forgecruise/review/` and `AgentRunner.run_review` never import or accept `Lesson` inputs.

## Multi-Project Workspace Daemon & Team Console

`WorkspaceDaemon` (`forgecruise/workspace_daemon.py`) orchestrates every registered project under `.forgecruise/workspace.yaml` from a single host (`forgecruise run once --all-projects` / `forgecruise run daemon --all-projects`):

- **Per-Project Isolation**: Every project keeps its own SQLite WAL (`state/projects/<id>/runtime.db`), worktree root (`state/projects/<id>/worktrees/`), managed clone (`state/repos/<id>/`), and `GitHostAdapter` (allowing GitHub, GitLab, and Bitbucket projects to coexist in one workspace).
- **Single Control-Plane Sync per Cycle**: When `handoff_mode: git_state` is enabled, `WorkspaceDaemon` fast-forwards the Spec repository branch and pulls `fc/state` once per cycle before ticking projects.
- **Global & Per-Project Concurrency Caps**: Honors both workspace-level `max_concurrent_runs` and per-project limits while isolating per-project errors so one misconfigured or failing repository never stalls other projects.
- **Side-Effect-Free Precheck**: `WorkspaceDaemon.inspect_pending_work(worker_role=..., owner_filter=...)` aggregates each project's `WorkflowEngine.inspect_pending_work(...)` with `project_id` attached for zero-side-effect scheduling probes.

When `forgecruise serve` runs at a multi-project workspace root without `--project`, `create_workspace_app(workspace_root)` serves the strictly read-only Team Console (`GET /api/projects`, workspace-aggregated `/api/overview`, `/api/specs`, `/api/runs`, `/api/harness`, `/api/architecture`, and `/api/events` SSE with `?project=` and `?owner=` filtering) through a single unified route layer (`forgecruise/api/routes.py`). Deploy behind a standard reverse proxy or internal SSO—ForgeCruise requires no external database or custom auth backend.

## Dual Loops (`Dispatch` vs `Converge`) & `fc/state` Cross-Platform Handoff

`forgecruise/handoff.py` (`GitStateChannel` and `ControlPlaneSyncer`) enables split-stage execution across developer laptops and shared servers without relying on host-specific labels or external databases:

- **Orphan Branch Storage**: `GitStateChannel` stores per-Spec JSON envelopes at `projects/<id>/specs/<SPEC_ID>.json` (or `specs/<SPEC_ID>.json` in single-repo mode) on the orphan `fc/state` branch inside an isolated `.forgecruise/state/handoff-worktree`.
- **Optimistic Atomic Claims**: Workers claim a Spec via `git push`; non-fast-forward rejection guarantees at most one active executor per Spec.
- **Live Remote Failure Visibility**: Even when a laptop Dispatch run fails before opening a PR (`pr_number: null`), the `fc/state` envelope records `executor_host`, `gate`, `reason`, and `error_excerpt`. FastAPI reads cached `fc/state` refs strictly read-only (`pull_first=False`) and streams updates over `/api/events` SSE so remote failures appear directly in the Console's `Needs You` banner.
- **PR Metadata Fallback**: Pull Request descriptions embed both a deterministic **Evidence Brief** (with Risk & Downgrade Audit, 2-hop Blast Radius, and Layered File Diff Stats) and machine-readable `<!-- forgecruise:v1 {...} -->` HTML comments for cross-host auditability.

## Optional Orca ADE Backend & ADE-Agnostic Atomic Primitives

`forgecruise/ade/orca.py` implements an optional **Hybrid ADE Execution Backend (Approach A)** without adding any mandatory dependency or weakening control-plane invariants:

- **`OrcaCLIClient` & Safe Binary Resolution**: Resolves the Orca executable safely (`orca.cli_bin` -> `ORCA_CLI_COMMAND` -> `orca-dev` -> `orca-ide` on Linux outside Orca terminals -> `orca`), explicitly refusing Linux GNOME `/usr/bin/orca` and never invoking `orca open` (zero focus stealing). Preserves Orca IPC variables while stripping VCS/API secrets, and retries transient `runtime_unavailable` errors.
- **`OrcaWorktreeSandbox(GitWorktreeSandbox)`**: Creates background Orca-tracked worktrees (`--no-parent`, omitting `--activate`), aligns branch checkouts with `-c core.hooksPath=/dev/null`, projects lifecycle card status (`in-progress`, `in-review`, `completed`) plus `--unread` attention alerts on `Needs You` gates, attaches GitHub/GitLab/Bitbucket PR/MR URLs via `orca reference add`, and inherits every deterministic path-guard and `verify_cmd` check from `GitWorktreeSandbox`.
- **`OrcaAgentRunner` & Decoupled Headless Review**: Runs Coding and Auto-Fix rounds inside a continuous visible Orca chat session (`agent launch` -> `agent send` / `agent wait` / `agent read`, surfacing `RunnerTimeoutError` for progress-aware continuation). By configuring `review_runner: antigravity` (or `codex`), Independent Review remains in a headless OS-sandboxed subprocess with zero lessons injected; even when `runner: orca` is used for review, `OrcaAgentRunner.run_review` always launches a brand-new unlinked session guarded by `WorkflowEngine`'s `snapshot_worktree_state` read-only worktree check.
- **ADE-Agnostic Atomic Primitives (Approach B)**: `forgecruise/cli/` exposes `--json`-capable single-stage governance commands (`spec claim`, `check paths`, `verify`, `review`, `pr handoff`) and a zero-token `run precheck` probe (exit `0` when actionable work exists, `1` when idle) built directly on `WorkflowEngine` and `GitStateChannel`. When ADE metadata fields (`ade_provider`, `ade_workspace_ref`, `coding_session_ref`, `ade_session_ref`) are unused, they stay `null` and are omitted from the UI.

## Single-Writer SQLite (WAL) Store & SSE Broker

`RuntimeStore` (`forgecruise/store/`) manages `.forgecruise/state/runtime.db` with `PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`, and an in-process `threading.RLock`:

- **`specs_index`**: Cached projection of `specs/active/` and `specs/archive/` contracts joined with dependency edges.
- **`runs`**: Per-attempt state machine record (`phase`, `branch_name`, `base_sha`, `head_sha`, `autofix_round`, `pr_number`, `needs_human_gate`, stage timings, injected lesson IDs, plus deterministic `diff_stats_json`, `evidence_brief_json`, and `structural_diff_json` snapshots).
- **`timeline_steps`**: Ordered multi-round execution ledger (`coding`, `path_check`, `pr_sync`, `review`, `autofix`, `verify`, `merge`, `recovery`) with head+tail smart log excerpts and diff excerpts.
- **`review_findings`**: Structured reviewer verdicts (`blocker`, `major`, `minor`, `nit`) with full downgrade/PoC provenance (`original_severity`, `disposition`, `disposition_reason`, `poc_status`) indexed by run and round.
- **`events`**: Monotonic append-only audit log driving `/api/events` Server-Sent Events. In-process subscribers receive instant `asyncio.Queue` pushes, while cross-process CLI mutations are picked up via lightweight WAL cursor polling.
- **`local_prs`**: Durable offline Pull Request metadata powering `LocalGitAdapter`.

## Worktree Sandbox Hygiene

`GitWorktreeSandbox` (`forgecruise/workspace.py`) enforces three non-negotiable runtime invariants:

1. **Git Hook Disabling**: Every `git` subprocess passes `-c core.hooksPath=/dev/null` so untrusted or modified repository hooks inside a worktree cannot execute arbitrary host scripts during control-plane inspection or commits.
2. **Environment Whitelisting**: `build_sanitized_env()` strips host credentials (`GH_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `AWS_*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `SSH_AUTH_SOCK`, `GIT_DIR`, `GIT_WORK_TREE`) before invoking `verify_cmd`, ephemeral PoC tests, or Git subprocesses, while setting `GIT_TERMINAL_PROMPT=0`.
3. **Control-Plane Verification**: Python never trusts an agent's self-reported test summary. `check_path_boundaries` inspects `git diff` and `git ls-files --others --exclude-standard`, `run_verify` captures the exact subprocess exit code and duration of `verify_cmd`, and `run_ephemeral_poc_test` executes proposed PoC reproducers strictly inside an isolated detached scratch worktree (`<state_dir>/poc-scratch/<uuid>`) that is removed unconditionally in `finally:`.

## Three-Layer Convergent Review Architecture

`ReviewOrchestrator` (`forgecruise/review/`) wraps `AgentRunner.run_review` in a strictly zero-lessons, read-only (`snapshot_worktree_state`-verified) three-layer review pipeline governed by `review_policy`:

1. **Layer 1 — Frozen-Delta Scoping & Monotonic Convergence Guard**:
   - On Auto-Fix rounds (`round >= 1`), `scope_policy: frozen_delta` restricts blocking verdicts to unresolved items from the Round-0 Issue Ledger (`origin_finding_id` or normalized fingerprint match) or newly introduced defects in `delta_changed_files`; out-of-scope blocking claims on untouched files are deterministically downgraded to `minor` (`disposition: downgraded_out_of_scope`).
   - `enforce_monotonic_convergence` trips `circuit_breaker_tripped` early if blocking counts stagnate for `max_stagnant_rounds` consecutive Auto-Fix rounds or exhibit ping-pong oscillation, preventing unbounded churn.
2. **Layer 2 — Sharded Round-0 Review & Independent Skeptic Verifier**:
   - When Round-0 diffs exceed `shard_diff_threshold_bytes` (`48 KiB` default), `split_unified_diff_by_file` and `partition_diff_shards` group files by module affinity into up to `max_review_shards` bounded shards reviewed in parallel (`max_parallel_shards`), then merge and deduplicate findings deterministically.
   - An independent `ReviewMode.SKEPTIC_VERIFY` pass (optionally pinned to a separate `skeptic_verifier_runner` / `skeptic_verifier_antigravity_model`) adversarially audits blocking findings against the read-only worktree, refuting false positives (`disposition: refuted_by_verifier`) without ever escalating severity or fabricating findings.
3. **Layer 3 — Ephemeral Sandbox PoC Verification Gate ("No Repro, No Block")**:
   - When `poc_gate_mode` is `core_paths` or `blocking_only`, up to `poc_max_findings_per_round` eligible blocking findings matching `poc_categories` (and `poc_path_globs` for `core_paths`) enter a zero-lessons `ReviewMode.POC_GENERATION` pass that proposes minimal reproducer tests without touching the primary worktree.
   - Each proposal executes in `GitWorktreeSandbox.run_ephemeral_poc_test` inside a detached scratch worktree with path-traversal/symlink/`.git` guards, disabled Git hooks, sanitized env, and `poc_timeout_sec` bounds:
     - **Exit `0` (or `repro_possible: false`)**: deterministically **refuted** (`poc_status: refuted`, `disposition: refuted_by_poc`, downgraded to `minor`).
     - **Exit `1` with genuine assertion/runtime failure**: **confirmed** (`poc_status: confirmed`, `disposition: confirmed_by_poc`), remaining blocking with its bounded `poc_test_excerpt` injected into the next Auto-Fix `CodingRequest` prompt.
     - **Exit `2`/`3`/`4`/`5`/`124`/`127` or syntax/import/collection/setup/timeout error**: classified **inconclusive** (`poc_status: inconclusive`) and governed by `poc_inconclusive_policy` (`keep_blocking` default for safety, or `downgrade` for strict mode).

## Startup Crash Recovery

Whenever `forgecruise run once` or `forgecruise run daemon` starts, `WorkflowEngine.reconcile_interrupted_runs()` inspects any run left in a transient in-flight phase (`coding`, `in_review`, `auto_fixing`, `verifying`, `merging`):

- **Already Merged**: If `GitHostAdapter.get_pull_request` reports `MERGED`, the run transitions to `merged` and archives the Spec to `specs/archive/`.
- **Interrupted Pre-PR**: If interrupted during initial `coding` before opening a PR, the stale run is marked `aborted` and the Spec resets cleanly to `ready` with a `recovery` timeline step.
- **Interrupted Mid-PR**: If an open PR or review round was already in progress, the run pauses safely at `needs_human` (`circuit_breaker_tripped`) with `forgecruise run retry <ID>` and a `run.recovered` audit event.
