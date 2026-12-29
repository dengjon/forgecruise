# Overview & First Principles

ForgeCruise is a self-hosted, multi-host autonomous software engineering engine (supporting local Git solo runs plus GitHub, GitLab, and Bitbucket Cloud & Server) designed around a clear division of responsibility: **engineers define intent, architectural boundaries, and merge sign-off; autonomous agents handle isolated coding, independent review, bounded repair, and deterministic verification.**

## Progressive Layering (`L0` -> `L1–L4`)

ForgeCruise layers capabilities progressively so you pay zero ceremony upfront and adopt team governance only when needed:

1. **L0 — Zero-Config Solo Core (`do`, `tasks`, `diff`, `merge`, `drop`)**:
   Run directly inside any existing Git repository with zero `.forgecruise/` config files and zero working-tree pollution. Out-of-repo versioned state lives under `~/.local/state/forgecruise/repos/<sha256(git_common_dir)[:16]>/` (`FORGECRUISE_SOLO_STATE_DIR`). Every task executes a frozen-commit quality loop (Coding -> Commit -> PathGuard -> Existing-Test & Verification-Control Guard -> 0-Lessons Independent Review -> Frozen Verify) and lands strictly via fail-closed, zero-drift `git merge --ff-only --no-overwrite-ignore`.
   - **Honest Same-UID Boundary**: L0 Solo hardens Git hooks, credentials, caches, and path guards, but `verify_cmd` still runs under the local OS user UID; an explicit Trust Gate prevents unapproved repo-sourced commands or auto-approving providers (`agy`) from executing silently.
   - **Activity-Based Timeouts & Optional Total Budget**: L0 Solo uses the same two-layer timeout model (`agent_idle_timeout_sec: 1200s`, `verify_idle_timeout_sec: 1800s`; ceilings `coding: 14400s`, `review: 7200s`, `verify: 7200s`) with no default `3600s` outer wall-clock choke (`--timeout` remains an optional total budget cap), typed verify timeout detection (never misclassifying raw exit code `124`), and exact `idle` / `ceiling` / `total_budget` diagnostics.
   - **Real-Runner Prerequisite**: Landing requires a real coding runner (`codex` 0.178+ or `agy`); `--agent mock` marks receipts `SIMULATED` and is rejected by `merge`.
2. **L1–L2 — Single-Repo Spec & Quality Workflow**:
   Add `.forgecruise/config.yaml` and Git-tracked `specs/` contracts (`1 Spec = 1 Worktree = 1 PR`), four `Needs You` human gates, Git-tracked coding lessons (`specs/lessons/`), and PR/CI convergence.
3. **L3–L4 — Multi-Repo Control Plane & Read-Only Team Console**:
   Manage multiple repositories from a dedicated `engineering-specs` control-plane repo (`WorkspaceDaemon`, split-stage `fc/state` handoff across laptops and shared hosts, Promotion Specs, and the read-only 3-view Web Engineering Console).

## Core Mental Model

1. **One Unified Spec Contract (`1 Spec = 1 Isolated Git Worktree = 1 Pull Request`)**
   Every unit of engineering work—whether a new capability (`feat`), defect repair (`fix`), structural cleanup (`refactor`), or optimization (`perf`)—is expressed in one unified Markdown + YAML file at `specs/active/<ID>-<slug>/spec.md`. Multi-step initiatives compose naturally through Git branches (`target_branch`, `base_branch`), explicit upstream edges (`depends_on`), and **Promotion Specs** (`promote_from`) that consolidate an integration branch into `main` or `release/*`.
2. **Minimal, High-Leverage Human-in-the-Loop (`Needs You`)**
   Routine changes on feature branches run end-to-end without manual babysitting. ForgeCruise pauses for an engineer only at four high-leverage decision points:
   - `spec_review_required`: Upfront contract sign-off before spending tokens on high-impact changes.
   - `path_boundary_violation`: Worktree diff touched unauthorized `protected_paths`, violated hard `allowed_paths`/`test_integrity_mode`, or triggered a non-waivable integrity failure (`spec_tampered`, `symlink_escape`, `untrusted_ignored_input`, etc.). Waivable owner-host pauses resume losslessly via content-addressed `forgecruise run approve-boundary <ID> --sha <FULL_SHA>` with zero `spec.md` edits.
   - `circuit_breaker_tripped`: Review findings or verification failures remained unresolved after `max_autofix_rounds` (default `2`), or a real Git merge conflict occurred.
   - `awaiting_pr_approval`: All verification checks and independent review passed on a protected branch (`main`, `master`, `release/*`), awaiting final human Pull Request approval.
3. **Single Mutation Surface & Read-Only Multi-Project Team Console**
   Every state mutation happens through Git files, `forgecruise` CLI commands (coordinated with the single-writer `ConcurrentScheduler` via `ProcessFileLock` and SQLite `control_intents`), or native Pull Requests / Merge Requests. The FastAPI HTTP layer (`/api/*`) opens SQLite strictly in `mode=ro` and exposes read-only `GET` endpoints (including `GET /api/projects` and `?project=` / `?owner=` filters) plus a single-poller async Server-Sent Events stream (`/api/events` with cursor/epoch/`reset` semantics), eliminating dual-write drift, authentication form complexity, and stale browser state conflicts.
4. **Harness Advisor & Epistemically Isolated Lessons**
   ForgeCruise captures structured stage timings and failure clusters, generates read-only advisory suggestions, and curates Git-tracked lessons (`specs/lessons/*.yaml`) injected exclusively into Coding and Auto-Fix prompts—never into Independent Code Review.

## Three Collaboration Modes (Solo, Shared-Host, Hybrid Split-Stage)

- **Solo Mode**: One workstation runs `worker_role: all` against a single repository or local multi-project workspace.
- **Shared-Host Mode**: One team server runs `WorkspaceDaemon` (`forgecruise run daemon --all-projects`) and the workspace-level read-only console (`forgecruise serve`) across all registered GitHub, GitLab, and Bitbucket projects with per-project isolated SQLite WAL stores and worktrees.
- **Hybrid Split-Stage Mode (Dual Loops)**: Engineer laptops execute the fast **Dispatch** inner loop (`--role dispatch --owner me`) and coordinate with a shared **Converge** server (`--role converge --all-projects`) through platform-agnostic `fc/state` orphan-branch handoff envelopes (`handoff_mode: git_state`). Both active laptop runs and pre-PR Dispatch failures surface immediately in the Team Console's `Needs You` banner.

## Deliberate System Boundaries

ForgeCruise intentionally omits heavyweight distributed machinery that adds operational friction without improving code quality:

- **Flat Python package (`forgecruise/`)**: Direct `1:1` mapping between repository paths and `import forgecruise.*`, with the L0 Solo modules (`detect.py`, `solo_store.py`, `solo.py`, `cli/solo.py`), the decomposed L1–L4 orchestration core in `forgecruise/engine/` (`workflow.py`, `planner.py`, `convergence.py`, `merge_queue.py`, `promotion.py`, `reconciler.py`, `_pr_guard.py`), process/file safety helpers (`_safe_files.py`, `_supervise.py`), and shared wiring in `forgecruise/factory.py` and `forgecruise/projections.py`.
- **Per-project single-writer SQLite WAL + `flock`-guarded Git `fc/state` handoff**: Deterministic local crash recovery, transactional `control_intents`, and `flock`-guarded optimistic Git CAS claims + ephemeral-worktree archival (zero `--autostash`) instead of external databases or message brokers.
- **Decoupled 4-layer semantic boundary governance & fail-closed rollout**: Security boundaries (`protected_paths` and `verification_control_paths`), operation-aware test integrity (`test_integrity_mode`: `audit`/`hard`/`off`), semantic scope (`allowed_paths_mode`: `hard`/`advisory`), and hygiene telemetry (`dot_typo_roots`, `diff_stats`) are independently configurable under `boundary_policy`. Existing projects preserve hard enforcement until explicit opt-in, while freshly scaffolded projects default to `protected_paths: [".github/", ".forgecruise/"]` with `advisory` scope and `audit` test integrity. Under `advisory` mode, `path_overlap_policy: defer` remains best-effort coarse-scope concurrency backed by branch-serialized `MergeQueue.land()` `trial_merge_verify`.
- **Hardened isolated worktree verification & unified stage `(model, effort)` controls**: Path guards (with symlink, gitlink, and untrusted-ignored-input sealing) and `verify_cmd` run directly inside the task's isolated `git worktree` with hooks disabled and sensitive environment variables scrubbed. Long coding, review, and verification runs use a two-layer timeout model combining activity-based idle watchdogs (`agent_idle_timeout_sec` default `1200s`, `verify_idle_timeout_sec` default `1800s`; `0` disables) with generous finite safety ceilings (`coding_timeout_sec` default `14400s`, per-invocation `review_timeout_sec` default `7200s`, `verify_timeout_sec` default `7200s`, configurable `30..86400s`), `max_coding_continuations` (default `2`), and typed `verify_timeout` pauses that skip wasted Auto-Fix rounds, while unified `(model, effort)` stage settings (`coding_model`/`coding_effort`, `review_model`/`review_effort`, `converge_model`/`converge_effort`, `skeptic_verifier_model`/`skeptic_verifier_effort`) map uniformly to `agy`, `codex`, and `orca`.
- **Extensible Port Hooks & Multi-Host Adapters**: Thin typed adapters over GitHub (`gh`), GitLab REST, Bitbucket Cloud/Server REST (sharing `forgecruise/hosts/_common.py`), and offline `LocalGitAdapter`, plus a clean `WorktreeObserver` protocol (`OrcaWorktreeObserver`) and Coding-only `OrcaAgentRunner` for optional external ADE integrations.

Continue to [Unified Spec Workflow & Human Gates](workflow.md) for the complete contract lifecycle.
