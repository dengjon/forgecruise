# Control-Plane Architecture & Sandbox

ForgeCruise separates **persistent engineering intent** from **ephemeral execution state** across every progressive layer:
- **L0 Zero-Config Solo** stores all state (`tasks/<ID>.json`, `trust.json`, `repo.lock`, `locks/<ID>.lock`, `worktrees/<ID>/`, `caches/<ID>/`) strictly outside the target repository under `~/.local/state/forgecruise/repos/<sha256(git_common_dir)[:16]>/` (`FORGECRUISE_SOLO_STATE_DIR`) with `0o700`/`0o600` permissions, zero repo pollution, and zero mutations to L1–L4 SQLite or `spec.md` files.
- **L1–L4 Spec & Multi-Project Control Plane** tracks `Spec` contracts in Git under `.forgecruise/config.yaml` and `specs/` (or inside a dedicated multi-project workspace via `.forgecruise/workspace.yaml` and `projects/<id>/`) while keeping ephemeral runtime state in gitignored `.forgecruise/state/` SQLite WAL (projected onto `SpecView` via `forgecruise/projections.py` without dirtying tracked `spec.md` files).

## Component Map

```mermaid
flowchart TD
    CLI["forgecruise/cli/main.py (Thin Typer + Rich CLI)"] --> Factory["forgecruise/factory.py (EngineFactory)"]
    CLI --> Scheduler["forgecruise/scheduler.py (ConcurrentScheduler + ProcessFileLock)"]
    CLI --> WsDaemon["forgecruise/workspace_daemon.py (WorkspaceDaemon)"]
    Scheduler --> Engine["forgecruise/engine/ (WorkflowEngine, Planner, Convergence, MergeQueue, Promotion, Reconciler)"]
    WsDaemon --> Scheduler
    Factory --> Engine
    CLI --> RepoMgr["forgecruise/repos.py (RepoManager)"]
    API["forgecruise/api/app.py (mode=ro FastAPI + Single-Poller Async SSE)"] --> Proj["forgecruise/projections.py (Read-Only Projections)"]
    API --> Store["forgecruise/store.py (SQLite WAL + control_intents)"]
    API --> Handoff["forgecruise/handoff.py (flock-Guarded fc/state CAS & Ephemeral Archival)"]
    Engine --> SpecStore["forgecruise/specs.py (Locked FilesystemSpecStore)"]
    Engine --> Store
    Engine --> Handoff
    Engine --> Sandbox["forgecruise/workspace.py (Hardened GitWorktreeSandbox)"]
    Sandbox --> VerifyExec["forgecruise/verify_executors.py (Host / DockerRun / DockerExec)"]
    Sandbox --> OrcaSandbox["forgecruise/ade/orca.py (OrcaWorktreeSandbox + OrcaWorktreeObserver)"]
    Engine --> ReviewOrch["forgecruise/review.py (Two-Layer ReviewOrchestrator)"]
    ReviewOrch --> Sandbox
    ReviewOrch --> Runner["forgecruise/ports.py :: AgentRunner + runners/_protocol.py"]
    Engine --> Runner
    Engine --> Host["forgecruise/ports.py :: GitHostAdapter + hosts/_common.py"]
    Engine --> Injector["forgecruise/harness/lessons.py (LessonInjector)"]
    Runner --> MockR["runners/mock.py (MockRunner)"]
    Runner --> CodexR["runners/codex.py (CodexRunner)"]
    Runner --> AgyR["runners/antigravity.py (AntigravityRunner)"]
    Runner --> OrcaR["ade/orca.py (Coding-Only OrcaAgentRunner)"]
    Host --> LocalH["hosts/local.py (LocalGitAdapter)"]
    Host --> GitHubH["hosts/github.py (GitHubCLIAdapter)"]
    Host --> GitLabH["hosts/gitlab.py (GitLabAdapter)"]
    Host --> BitbucketH["hosts/bitbucket.py (BitbucketAdapter)"]
```

## L0 Zero-Config Solo Core Modules

The L0 Solo path reuses the same hardened sandbox (`GitWorktreeSandbox`), 0-Lessons independent review (`ReviewOrchestrator`), process-group supervision (`_supervise.py`), and `ProcessFileLock` primitives as L1–L4 while adding four focused modules:

- **`forgecruise/detect.py`**: Strictly read-only, hook-disabled (`-c core.hooksPath=/dev/null --no-optional-locks`) repository precondition checker, raw `.forgecruise/config.yaml` inspector, static manifest verification candidate discovery, bounded cached CLI capability prober (`probe_runner_capabilities` for Codex 0.178+ `--sandbox workspace-write --approve-for-me` / `--sandbox read-only` and Antigravity `agy` consent detection), and Python editable-install import-shadowing detector (`check_python_import_shadowing`).
- **`forgecruise/solo_store.py`**: Out-of-repo versioned persistence (`schema_version: 1` `SoloTaskRecord` and `SoloTrustRecord`), symlink-safe `0o700`/`0o600` atomic writes, `git_common_dir`-keyed `ProcessFileLockSet` coordination (acquiring `<state>/repo.lock` alongside any existing L1 `.forgecruise/state/orchestrator.lock` in sorted canonical path order), per-task liveness `flock` (`locks/<ID>.lock`), and Git-truth crash reconciliation (`reconcile_tasks`).
- **`forgecruise/solo.py`**: Frozen-commit 6-step `SoloTaskRunner` (Coding -> Commit -> PathGuard -> Operation-Aware Existing-Test & Verification-Control Guard -> 0-Lessons Independent Review -> Frozen Verify with isolated per-task caches) and fail-closed zero-drift `SoloLander` (`diff`, two-phase `MERGING -> MERGED` `ff-only` `--no-overwrite-ignore` landing, and safe `drop`).
- **`forgecruise/cli/solo.py`**: Progressive L0 CLI commands (`do`, `tasks`, `diff`, `merge`, `drop`), transparent `stderr` startup summary and independent daemon-timer heartbeat (never mixed into `--json` `stdout`), explicit TTY/non-TTY Trust Gate, and clean `SIGINT`/`SIGTERM` stop-event wiring.

### Honest Same-UID Trust Boundary

L0 Solo protects against accidental branch clobbering, Git hook execution, leaked API tokens, host toolchain cache pollution, test tampering, and editable-install false greens. However, `verify_cmd` and runner CLIs execute under the engineer's local OS user UID rather than inside a VM or rootless container. Always treat the Trust Gate (`trust.json` / `--trust-repo`) as an explicit code-execution consent boundary for repository-defined verification scripts and auto-approving providers (`agy`).

## Decomposed Engine Package (`forgecruise/engine/`) & Shared Wiring

The orchestration core is decomposed into focused modules under `forgecruise/engine/`, wired consistently through `forgecruise/factory.py`:

- **`workflow.py` (`WorkflowEngine`)**: Top-level execution coordinator for single-repo and multi-project ticks, dispatch/converge loops, and runtime lifecycle hooks.
- **`planner.py`**: Spec scheduling rules, `depends_on` topological eligibility, `path_overlap_policy` conflict avoidance (best-effort coarse-scope concurrency under `allowed_paths_mode: advisory`, accounting for both `allowed_paths` and `authorized_protected_paths`), and side-effect-free `inspect_pending_work`.
- **`convergence.py`**: Bounded coding/review/autofix convergence loop, progress-aware coding continuations, and backend `ReviewFinding.delta` (`new`, `open`, `recurred`, `fixed`, `escalated`) + `previous_severity` tracking.
- **`merge_queue.py`**: Per-branch serialized Merge Queue (`MergeQueue.land()`) with `trial_merge_verify` freshness checks guaranteeing landing correctness even when concurrent Specs run under `allowed_paths_mode: advisory`.
- **`promotion.py`**: Integration branch Promotion Spec draining, drift checks (`base_sync_strategy`), independent boundary re-evaluation (per-Spec `BoundaryApprovalGrant` waivers never auto-carry across Promotion), and holistic zero-lessons `integration_review`.
- **`reconciler.py`**: Startup crash recovery reconciling interrupted transient runs (`coding`, `in_review`, `auto_fixing`, `verifying`, `merging`).
- **`_pr_guard.py`**: Shared PR branch-identity, live `head_sha`, and confirmed-merge validation guards used across landing and external-merge recovery.
- **Shared Cross-Cutting Modules**:
  - `forgecruise/_safe_files.py`: Directory-fd `O_NOFOLLOW` regular-file readers and atomic replacers for checkout-relative mutable files (`spec.md` immutability and `fc/state`).
  - `forgecruise/_supervise.py`: Linux `PR_SET_CHILD_SUBREAPER` subprocess wrapper used by `run_subprocess_bounded` so detached descendants (including grandchildren holding stdout open) terminate cleanly on timeout or `SIGINT`.
  - `forgecruise/factory.py`: Shared `EngineFactory` assembling runners, hosts, sandboxes (wired with `boundary_policy`), and `WorktreeObserver` instances identically across CLI, daemon, and tests.
  - `forgecruise/projections.py`: Pure read-only projection layer computing `SpecView` (`needs_you`, `is_live`, `project_default_branch`, bounded fail-closed `boundary_pause` with full-path `pause_digest`, and live `spec_controls` state `held`/`hold_reason`/`held_by`/`forced_verify_profile` with `mode=ro` v7 fallback), uniform secret redaction, and Harness summaries.
  - `forgecruise/hosts/_common.py`: Shared HTTP retry, pagination, PR comment metadata, protocol-exact pending self-context filtering helpers, and auth helpers reused by GitHub, GitLab, Local, and Bitbucket Cloud/Server adapters.
  - **Opt-In Non-Fatal Commit-Status Publication**: Controlled by tracked `publish_commit_status` (default `false`), `commit_status_context` (default `"forgecruise/verify"`), and `publish_pending_commit_status` (default `false`). When enabled, `EngineFactory.build_host` passes `ignored_pending_status_contexts=(config.commit_status_context,)` so each host check rollup excludes only ForgeCruise's own `PENDING`/`INPROGRESS` entry using exact protocol identifiers (`key` on Bitbucket Server/Cloud, `StatusContext.context` only on GitHub, latest-ID commit-status `name` on GitLab, merged `local_prs` + `local_commit_statuses` on Local)—never ignoring failures, CheckRuns, pipelines, unknown states, fetch errors, or external CI checks. `EngineRuntime.safe_publish_commit_status` publishes bounded redacted descriptions (`target=<branch> base=<target_sha[:12]> profile=<name>`) guarded by a per-runtime lock strictly after confirmed push and before remote PR check polling (as well as on `trial_merge_verify` completion), suppresses pre-push `pending`, never publishes final `success` from `fast_verify_cmd`, and logs/records redacted `run.commit_status_failed` events non-fatally on host errors.
  - `forgecruise/runners/_protocol.py`: Shared stdin prompt protocol, sanitized subprocess execution, unified `(model, effort)` mapping, and structured JSON output extraction for `agy` and `codex`.
  - `forgecruise/bot_setup.py`, `forgecruise/doctor.py`, `forgecruise/scaffold.py`, `forgecruise/demo.py`: Focused modules keeping `forgecruise/cli/main.py` thin.

## Unified `ConcurrentScheduler`, `ProcessFileLock` & `control_intents`

`forgecruise/scheduler.py` unifies single-project (`run once --drain`, `run daemon`) and multi-project (`WorkspaceDaemon` with `--all-projects`) execution:

- **Single-Writer `ProcessFileLock`**: Uses fork-safe `fcntl.flock(LOCK_EX | LOCK_NB)` on `<state_dir>/orchestrator.lock` (never unlinking lock inodes and closing inherited fds in forked children) so only one orchestrator mutates runtime state at a time.
- **Transactional `control_intents` Queue, SQLite v8 `spec_controls` & SQLite v9 Research Ledger**: When an orchestrator daemon holds `ProcessFileLock`, CLI control mutations (`run retry`, `run abort`, `run approve-boundary`, `run hold`, `run unhold`, `run set-verify-profile`, `pr approve`) enqueue transactional `control_intents` in SQLite WAL (with unique `(kind, spec_id, request_id)` partial-index idempotency and optional `actor` auditing); `ConcurrentScheduler` drains them FIFO with expiry, CAS, per-action `ControlPolicyConfig` authorization, deduplication, and gate validation. Orthogonal per-Spec controls live in SQLite v8 `spec_controls` (`spec_id`, `held`, `hold_reason`, `held_by`, `forced_verify_profile`, `updated_at`), gated inside `MergeQueue.land()` strictly before `RunPhase.MERGING` and `cleanup_worktrees()` without touching `spec.md`. Holds preserve verified evidence and clear atomically on `RunPhase.MERGED` (including external merges); monotonic verify-profile escalation (`VerifyProfileRule.rank`, `0..100`) enforces strict upward rank progression (`target.rank > baseline_rank`, same-name idempotent no-op), executes explicit `spec.verify_cmd` and the escalated profile command as **two independently supervised verification commands** under a shared deadline budget (never shell-wrapping in `(...) && (...)`), and hashes active `forced_verify_profile` plus the ordered command tuple directly into `EngineRuntime.resolve_verify_profile` / `verification_fingerprint` to invalidate stale lower-profile evidence across reuse, in-flight verification, and pre-cleanup landing checks. SQLite v9 extends `specs_index` (`research_json`, `provenance_from`, `seed_binding_json`) and adds five normalized tables (`research_attempts`, `research_trials`, `research_budget_ledger`, `research_decisions`, `research_outbox`) with unique live-attempt and destination-reservation partial indexes, atomic `staging -> launching` prelaunch finalization, and strict `claim_and_create_run` protection against reclaiming `RunPhase.RESEARCHING` or dispatching `RunPhase.RESEARCH_CLOSED` / research-enabled `SPIKE`s.
- **Event-Driven Worker Pool**: Backfills freed concurrency slots immediately on completion callbacks (`wakeup_event`), enforces global and per-project `max_concurrent_runs`, `max_concurrent_verify`, and `max_concurrent_agent_calls` semaphores, and supports two-stage graceful shutdown (`shutdown_grace_sec`).
- **Signal-Only Project-Scoped Webhook Wakeup Hints & Owner-Aware Notifications**: `forgecruise/webhook.py` (`WebhookWakeupServer`) verifies signatures and event classes over size-bounded payloads (preserving `413`/`401`/`400`/`204` and keeping Bitbucket Server `pr:comment` excluded), then extracts `WebhookWakeupHint` records (`GitHub`, `GitLab`, `Bitbucket Server` `pr:*`/`repo:*`, `Bitbucket Cloud`) after rejecting `file://` and local paths before `normalize_git_url`, stripping credentials, and normalizing ports and `/scm/` prefixes. Hints coalesce during `debounce_sec` up to cap `64` (collapsing malformed JSON, overflow, ambiguity, or partial mismatches cleanly to full-workspace wakeup). `_WakeupPipe` remains a pure lock-free 1-byte signal pipe; webhook threads merge hints into a separate thread-safe bounded buffer before writing to `_WakeupPipe`, and `ConcurrentScheduler` routes matched hints across both `webhook_server` and `webhook_server_factory` binding paths while enforcing an independent monotonic periodic full-scan clock, retaining stall timers for unsampled quiet projects, and draining global `control_intents` on every tick. `forgecruise/notifications.py` appends sanitized `spec_owner: str | None = None` to `NotificationEvent` (resolved from `store.get_indexed_spec(spec_id)` with per-event exception isolation) and serializes `"spec_owner"` in `WebhookSink` HTTP JSON and `CommandSink` stdin JSON without altering `OrcaBotSink` routing.

## Read-Only `mode=ro` FastAPI & Single-Poller Async SSE

`forgecruise/api/app.py` serves both single-repo and multi-project Team Console modes with strict read-only guarantees:

- **SQLite `mode=ro` Pool**: Opens runtime SQLite connections strictly read-only (`file:...?mode=ro`), making accidental HTTP-layer database writes impossible by construction.
- **Single-Poller Async SSE Broadcaster (`/api/events`)**: One background poller aggregates SQLite WAL event ledgers (including `run.boundary_approved`, `run.held`, `run.unheld`, and `run.verify_profile_escalated`) and cached `fc/state` handoff snapshots across projects into a bounded ring buffer and fans out to up to `max_clients` subscribers with explicit `epoch:seq` cursors (`since_id`, `epoch`, `Last-Event-ID`).
- **Clean Watermark, Policy Aggregation & `reset` Contract**: `GET /api/overview` returns `(latest_event_id, event_epoch)` captured before computing the snapshot along with aggregate `allowed_paths_mode` (`hard`/`advisory`/`mixed`) and `test_integrity_mode` (`audit`/`hard`/`off`/`mixed`). The Web Console opens `/api/events?since_id=<watermark>&epoch=<epoch>` once per scope without reconnect loops; on slow-client overflow, evicted history, or epoch mismatch, the broadcaster emits an explicit `event: reset` frame so the client reloads a clean snapshot and resumes from the new watermark.

## Dual Loops (`Dispatch` vs `Converge`) & `flock`-Guarded `fc/state` CAS

`forgecruise/handoff.py` (`GitStateChannel` and `ControlPlaneSyncer`) enables split-stage execution across developer laptops and shared servers without relying on host-specific labels or external databases:

- **OS `flock`-Guarded `fc/state` CAS**: Every `fc/state` fetch, claim, update, and push acquires a reentrant thread + OS `fcntl.flock` lock (`.forgecruise/state/handoff.lock`) before performing optimistic Compare-And-Swap `git push` against the orphan `fc/state` branch.
- **Ephemeral Remote Archival (Zero `--autostash`)**: When archiving merged Specs in remote control-plane mode, `ControlPlaneSyncer` checks out an ephemeral detached worktree rooted on `origin/<branch>`, moves `specs/active/<ID>-<slug>` to `specs/archive/`, commits, pushes, and removes the ephemeral worktree in `finally:`—never running `git pull --autostash` against an engineer's dirty working tree.
- **Live Remote Failure Visibility**: Pre-PR laptop Dispatch failures record `executor_host`, `gate`, `reason`, and `error_excerpt` in `fc/state`; FastAPI reads cached refs read-only and streams `handoff.updated` over `/api/events` SSE.

## Lightweight Orca ADE Integration & Atomic CLI Primitives

`forgecruise/ade/orca.py` provides an optional **Coding-only** Orca ADE backend paired with a non-fatal `WorktreeObserver` protocol:

- **`OrcaCLIClient` & Safe Binary Resolution**: Resolves the Orca executable safely (`orca.cli_bin` -> `ORCA_CLI_COMMAND` -> `orca-dev` -> `orca-ide` on Linux outside Orca terminals -> `orca`), explicitly refusing Linux GNOME `/usr/bin/orca` and never invoking `orca open`.
- **`OrcaWorktreeSandbox` & `OrcaWorktreeObserver`**: Creates background Orca-tracked worktrees (`--no-parent`, omitting `--activate`), aligns branch checkouts with `-c core.hooksPath=/dev/null`, and projects lifecycle status (`in-progress`, `in-review`, `completed`), PR/MR links (`orca reference add`), and `--unread` alerts on `Needs You` gates via the non-fatal `WorktreeObserver` interface.
- **Coding-Only `OrcaAgentRunner`**: Drives Coding and Auto-Fix rounds inside one continuous visible Orca chat session (`session_ref`), honoring unified `(coding_model, coding_effort)`. Independent Review never runs through Orca—it always runs through a decoupled headless OS-sandboxed `review_runner` (`antigravity` or `codex`) with zero lessons injected.
- **ADE-Agnostic Atomic CLI Primitives & Zero-Token Precheck**: `forgecruise/cli/main.py` exposes `--json`-capable single-stage governance commands (`spec claim`, `check paths`, `verify`, `review`, `pr handoff`) and a zero-token, side-effect-free `run precheck` probe (exit `0` when actionable work exists, `1` when idle).

## Hardened Worktree Sandbox Hygiene

`GitWorktreeSandbox` (`forgecruise/workspace.py`) enforces deterministic runtime isolation:

1. **Git Hook Disabling**: Every `git` subprocess passes `-c core.hooksPath=/dev/null` so untrusted repository hooks inside a worktree cannot execute arbitrary host scripts.
2. **Environment Whitelisting**: `build_sanitized_env()` strips host credentials (`GH_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `AWS_*`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `SSH_AUTH_SOCK`, `GIT_DIR`, `GIT_WORK_TREE`) before invoking `verify_cmd` or Git subprocesses, while setting `GIT_TERMINAL_PROMPT=0`.
3. **Decoupled 4-Layer Boundary Governance & Content-Addressed Grants**: `evaluate_path_boundaries` and `check_path_boundaries` inspect committed, staged, unstaged, and untracked files with operation-aware `FileChangeKind` (`added` / `modified` / `deleted`), separating hard `protected_paths`, `verification_control_paths`, `test_integrity_mode` (`audit`/`hard`/`off`), `allowed_paths_mode` (`hard`/`advisory`), `dot_typo_roots`, and advisory `diff_stats`. They canonicalize paths and fail closed with typed non-waivable `BoundaryNonWaivableReason` codes (`spec_tampered`, `spec_restore_failed`, `symlink_escape`, `unsafe_path`, `unsupported_git_entry`, `uncommitted_or_incomplete_tree`, `untrusted_ignored_input`, `missing_boundary_evidence`, `worktree_not_retained`). Waivable owner-host pauses can resume losslessly via a content-addressed `BoundaryApprovalGrant` pinned to `(run_id, base_sha, head_sha, spec_sha, policy_digest)` and literal per-path blob OIDs + modes (`approved_entries`), failing closed on any subsequent edit to a waived path.
4. **Control-Plane Verification Only**: Python captures the exact subprocess exit code and duration of `verify_cmd` inside a clean detached checkout. The legacy unsandboxed host PoC execution gate has been cleanly removed so review never executes untrusted agent-generated code on the host.

### Pluggable Verification Executors (`host`, `docker_run`, `docker_exec`) & Trust Boundaries

`forgecruise/verify_executors.py` decouples verification execution from coding agents so host coding runners (`codex`, `agy`, `orca`) never need to be installed inside Docker images while `verify_cmd` runs deterministically in the configured backend:

| Mode | Isolation & Trust Model | Where Configured | Verification Evidence Reuse |
| --- | --- | --- | --- |
| `host` (default) | **Same-UID host subprocess**: runs `verify_cmd` under the local OS user with sanitized env and isolated caches; zero Docker dependency. | Tracked or `.forgecruise/local.yaml` | Allowed (same-host and cross-host under matching verification fingerprint). |
| `docker_run` | **Ephemeral isolated container**: launches a fresh hardened container (`--rm --init --pull=never --cap-drop=ALL --security-opt=no-new-privileges:true`, default `--network none`, `--read-only` rootfs + bounded `/tmp` tmpfs, masked read-only `.git`, `0600` `--env-file`, confirmed `docker rm -f` + `docker inspect` cleanup) against a clean detached checkout. | Shared settings (`mode`, `image`, `workdir`, `network`, `read_only_rootfs`, `cache_mounts`, `shell`, `entrypoint_prefix`) allowed in tracked config; host bindings (`extra_ro_mounts`, `user`, `docker_bin`) strictly in `.forgecruise/local.yaml`. | Same-host allowed when `@sha256:` pinned or local image ID resolves; cross-host allowed **only** when `@sha256:` digest-pinned with no `extra_ro_mounts`. |
| `docker_exec` | **Trusted machine-local dev container** (convenience mode; does **not** claim ephemeral isolation): executes inside an existing running container **only** after live `docker inspect` confirms `State.Running == true` and declared `mount_mappings` match live writable bind `Mounts` with identical host-to-container paths and zero symlink escapes. Runs against a clean detached checkout with `0600` `--env-file`, explicit `-w`/`-u`, supervised in-container process-group cancellation (`TERM` -> `KILL` with nonce/start-marker PID-reuse guard and explicit termination confirmation), and host-side `_verify_checkout` tamper checks. | Strictly machine-local (`.forgecruise/local.yaml` only; rejected in tracked `workspace.yaml` / `config.yaml`). | **Unconditionally disabled** (same-host and cross-host) because a long-running dev container is mutable. |

- **Tracked vs. Machine-Local Security Split**: Host-specific paths and execution bindings (`worktree_root`, `submodule_mirrors`, `verify_executor.mode: docker_exec`, `container`, `mount_mappings`, `extra_ro_mounts`, `user`, `docker_bin`, `research_policy.backend_bindings`, `research_policy.experiments_docs_root`) are recursively rejected from tracked `.forgecruise/config.yaml`, `.forgecruise/workspace.yaml`, and `projects/<id>/config.yaml` and must live in gitignored `.forgecruise/local.yaml`. This prevents a shared repository commit from redirecting mounts, resolving untrusted remote submodule URLs, targeting an arbitrary local container, hijacking external research docs roots, or elevating container UIDs on another engineer's machine.

## Opt-In Research Foundation (`forgecruise/research/`)

L1–L4 `SPIKE` Specs may optionally declare a versioned `research:` contract (`ResearchContract`) covering three regimes — **Type A** (`DiscoveryTask`), **Type B** (`OptimizationTask`), and **Type C** (`FeasibilityTask`) — using strict, non-coercing Pydantic v2 `WireModel` types (`forgecruise/research/models.py`) and canonical UTF-8 JSON hashing (`compute_research_policy_sha`, `compute_research_request_sha`, `compute_research_bundle_sha`, `compute_research_decision_sha`).

- **5th Human Gate (`NeedsHumanGate.RESEARCH_DECISION_REQUIRED`)**: Classified alongside `spec_review_required` and `awaiting_pr_approval` as an expected `warning`-level pause in `notifications.py`, `harness/diagnostics.py`, and `ops/harness_brief.py` (never a failure cluster).
- **Clean-Seed Provenance**: Delivery Specs trace lineage to audited research SPIKEs via `provenance_from` and optional `seed_binding: ResearchSeedBinding` (requiring non-SPIKE kind, non-empty `allowed_paths`, and explicit `spec_review: true`), never via `depends_on`. A single shared deny-by-default predicate (`forgecruise/research/seed.py:is_seeded_spec_admissible`) gates seeded delivery admission across planner, controls, and scheduler.
- **External Docs Root Isolation**: `resolve_research_docs_paths(ctx, config)` resolves append-only `docs/experiments` and `docs/adr` destinations under the external control-plane root, rejecting absolute/traversing subdirs, symlink escapes, and any overlap with the ForgeCruise tool checkout, worktrees, or `.forgecruise/state/`.
- **Read-Only Gitlink-Pinned Submodules (`submodules` & `submodule_mirrors`)**: Tracked `submodules` (`none` | `init` | `recursive`, default `none` with zero extra Git calls) pairs with machine-local `submodule_mirrors` mapping canonical relative submodule paths to validated absolute local Git mirrors (rejecting relative paths, `..`, symlinks, and control characters). `GitWorktreeSandbox` and `OrcaWorktreeSandbox` discover `160000` gitlinks via `git ls-tree -r -z` (bounded to `max_depth=4` with ancestry-OID cycle detection in `recursive` mode) and fail closed whenever a required mirror or pinned commit OID is missing—never falling back to `.gitmodules` remote URLs. Coding worktrees check out each pinned OID detached locally (without racing on shared `.git/modules`), while detached verification and trial-merge checkouts export metadata-free trees via `git archive` (re-materialized after trial merges when the target branch updates a gitlink) so `DockerRunVerifyExecutor` remains 100% nested-`.git`-free. Agent-authored `160000` gitlink mutations remain non-waivable `UNSUPPORTED_GIT_ENTRY`, `submodules` mode is folded into verification fingerprints, and `forgecruise doctor` validates configured local mirrors when enabled.
- **Host-Computed Verification Diff Manifest (`FORGECRUISE_CHANGED_FILES_FILE`, Schema v1)**: Before launching `verify_cmd`, `GitWorktreeSandbox` computes a deterministic JSON diff manifest on the host from pinned commits via hook-disabled NUL `git diff --raw --no-renames --ignore-submodules=none -z` and `git merge-base --all`—separating `source_changes` (`merge_base..head`), `target_drift` (`merge_base..target`), `tested_tree_diff` (`target..tested_tree`), and `tested_tree_oid`. Whenever verification runs on a dirty worktree, non-Git directory, missing `target_sha`, zero or multiple merge-bases, or an unsupported Git status/diff error, `complete` is set to `false` with unprovable arrays left as `null` (never fabricated as `[]`), and consumers must fail closed to full verification whenever the file is absent, unreadable, or `complete != true`. Delivery preserves all sandbox guarantees: `HostVerifyExecutor` exports the host temp path, `DockerRunVerifyExecutor` reserves `/run/fc-meta/changed-files.json` (rejecting overlap with `workdir`, `cache_mounts`, or `extra_ro_mounts`), stages `0444` inside a traversable temp dir, and mounts it `:ro` while keeping `<workdir>/.git:ro` masked, and `DockerExecVerifyExecutor` stages a verified sibling path under `verify_scratch_root` via `resolve_verified_docker_exec_workdir` while preserving unconditional zero reuse. Ephemeral manifest files are written atomically outside the tested checkout, excluded from `verify_env_equivalence_snapshot`, and deleted unconditionally in `finally:`.
- **`worktree_root` & `verify_scratch_root`**: Setting machine-local `worktree_root` moves Git worktrees (`<root>/worktrees`) and ephemeral verification checkouts (`<root>/trial-merge-scratch`, namespaced per project in multi-project workspaces) onto a host directory visible to container bind mounts. When `sandbox: orca` is active, Orca continues to own task worktrees while `worktree_root` governs `verify_scratch_root` for container verification checkouts.

## Two-Layer Convergent Review Architecture

`ReviewOrchestrator` (`forgecruise/review.py`) wraps `AgentRunner.run_review` in a strictly zero-lessons, read-only (`snapshot_worktree_state`-verified) two-layer review pipeline governed by `review_policy`:

1. **Layer 1 — Frozen-Delta Scoping & Monotonic Convergence Guard**:
   - On Auto-Fix rounds (`round >= 1`), `scope_policy: frozen_delta` restricts blocking verdicts to unresolved items from the Round-0 Issue Ledger (`origin_finding_id` or normalized fingerprint match) or newly introduced defects in `delta_changed_files`; out-of-scope blocking claims on untouched files are deterministically downgraded to `minor` (`disposition: downgraded_out_of_scope`).
   - `enforce_monotonic_convergence` trips `circuit_breaker_tripped` early if blocking counts stagnate for `max_stagnant_rounds` consecutive Auto-Fix rounds or exhibit ping-pong oscillation.
2. **Layer 2 — Sharded Round-0 Review & Independent Skeptic Verifier**:
   - When Round-0 diffs exceed `shard_diff_threshold_bytes` (`48 KiB` default), `split_unified_diff_by_file` and `partition_diff_shards` group files by module affinity into up to `max_review_shards` bounded shards reviewed in parallel (`max_parallel_shards`), then merge and deduplicate findings deterministically.
   - An independent `ReviewMode.SKEPTIC_VERIFY` pass (optionally pinned via `skeptic_verifier_runner`, `skeptic_verifier_model`, and `skeptic_verifier_effort`) adversarially audits blocking findings against the read-only worktree, refuting false positives (`disposition: refuted_by_verifier`) without ever escalating severity or fabricating findings.

## Startup Crash Recovery

Whenever `forgecruise run once` or `forgecruise run daemon` starts, `reconciler.py` (`WorkflowEngine.reconcile_interrupted_runs()`) inspects any run left in a transient in-flight phase (`coding`, `in_review`, `auto_fixing`, `verifying`, `merging`):

- **Already Merged**: If `GitHostAdapter.get_pull_request` reports `MERGED`, the run transitions to `merged` and archives the Spec to `specs/archive/`.
- **Interrupted Pre-PR**: If interrupted during initial `coding` before opening a PR, the stale run is marked `aborted` and the Spec resets cleanly to `ready` with a `recovery` timeline step.
- **Interrupted Mid-PR**: If an open PR or review round was already in progress, the run pauses safely at `needs_human` (`circuit_breaker_tripped`) with `forgecruise run retry <ID>` and a `run.recovered` audit event.
