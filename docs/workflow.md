# Workflows: Zero-Config Solo (L0) & Unified Spec Workflow (L1–L4)

ForgeCruise supports two complementary workflows sharing the same isolated Git worktree sandbox, path/test guards, and epistemically isolated independent review:

1. **Zero-Config Solo (L0)**: Run ad-hoc verified tasks directly in any local Git repository via `forgecruise do`, `tasks`, `diff`, `merge`, and `drop` with zero repository config files.
2. **Unified Spec Workflow (L1–L4)**: Author Git-native `Spec` contracts under `specs/active/<ID>-<slug>/spec.md` and archive them under `specs/archive/<ID>-<slug>/spec.md` upon PR merge.

---

## Zero-Config Solo Workflow (L0)

L0 Solo persists all state strictly outside the target repository under `~/.local/state/forgecruise/repos/<sha256(git_common_dir)[:16]>/` (overridable via `FORGECRUISE_SOLO_STATE_DIR`), with `0o700` directories and `0o600` atomic JSON files (`schema_version: 1`). Both main checkouts and linked `git worktree` checkouts resolve to the same `git_common_dir` lock domain.

### Frozen-Commit 6-Step Quality Loop (`forgecruise/solo.py`)

1. **Coding / Bounded Auto-Fix**: Runs a real headless runner (`codex` 0.178+ or `agy`, or `--agent mock` for non-mergeable dry-runs) inside an isolated worktree branched strictly from local `refs/heads/<base_branch>` tip (even when local commits are ahead of `origin`), guarded by an activity-based idle watchdog (`agent_idle_timeout_sec: 1200s`) and generous stage ceiling (`coding_timeout_sec: 14400s`; optionally capped by `--timeout`). Infrastructure, CLI, auth, and timeout errors (`idle`, `ceiling`, or `total_budget`) fail immediately to `needs_attention` without consuming `max_autofix_rounds`.
2. **Freeze Commit**: Commits candidate changes to produce a pinned `head_sha` before any gate executes. Zero-change round-0 runs exit cleanly as `no_changes`; Auto-Fix stagnation or `A -> B -> A` tree oscillation trips `needs_attention`.
3. **PathGuard**: Checks committed, staged, unstaged, and untracked files against `--allow`, `--protect`, and default `protected_paths` (`.github/`, `.forgecruise/`). `--allow` **never** bypasses `protected_paths`—explicit `--authorize-protected <path>` is required. Violations halt immediately as `boundary_blocked`.
4. **Operation-Aware Existing-Test & Verification-Control Guard**: Inspects `git diff --name-status --no-renames -z base_sha..head_sha`:
   - Newly added test files (`A`) are allowed and recorded in `added_test_files`.
   - Modified/deleted existing test files or any change to verification control files (`pyproject.toml`, `pytest.ini`, `conftest.py`, `package.json`, `Makefile`, `vitest.config.*`, `jest.config.*`, etc.) halt as `test_tamper_blocked` **before** running any verify command unless explicitly matched by `--authorize-protected`.
5. **0-Lessons Independent Review**: Runs `ReviewOrchestrator` strictly read-only against the frozen `head_sha` with zero lessons injected, guarded by `agent_idle_timeout_sec: 1200s` and `review_timeout_sec: 7200s` (clamped by `--timeout` when set). Blocking findings (`Blocker` / `Major`) trigger up to `--rounds` (default `2`) bounded Auto-Fix cycles.
6. **Frozen Verify (Isolated Cache & Import-Origin Guard)**: Runs `verify_cmd` inside the clean worktree with an isolated per-task cache (`XDG_CACHE_HOME`, `PIP_CACHE_DIR`, `GOCACHE`, `GOMODCACHE`, `CARGO_HOME`), scrubbed credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc.), scrubbed host toolchain overrides (`CARGO_HOME`, `GOPATH`, `RUSTUP_HOME`), and two-layer timeouts (`verify_idle_timeout_sec: 1800s`, `verify_timeout_sec: 7200s`, optionally clamped by `--timeout`). Verification timeouts are detected strictly via typed timeout signals (never inferring from a test suite's raw exit code `124`), preserve the exact `idle` / `ceiling` / `total_budget` reason in `failure_reason`, and finish cleanly in `needs_attention` without spending an Auto-Fix round. For Python verify commands, `check_python_import_shadowing` blocks `.venv` editable links pointing back to the main repo so verification cannot produce false PASS results.

### Explicit Trust Gate & Same-UID Boundary

- **What triggers the Trust Gate**: Repo-sourced verify commands (from `pyproject.toml`, `package.json`, `Makefile`, `.forgecruise/config.yaml`, etc.) or auto-approving providers (`agy`).
- **Behavior**: On interactive TTYs, `forgecruise do` prompts on `stderr` (`[y]es (this run) / [a]lways (save to trust.json) / [N]o`), printing the exact verify source, verify command, and provider(s). In non-TTY/CI or `--json` mode, it **fails closed** unless `--trust-repo` is passed or a matching `trust.json` fingerprint already exists.
- **Same-UID Boundary**: Repo-sourced `verify_cmd` executes under your local OS user UID (not a VM or rootless container); review the displayed command before approving trust.

### Zero-Drift `ff-only` Landing Contract (`forgecruise merge`)

`forgecruise merge <task_id>` requires an explicit task ID (never silently picks a task) and enforces strict fail-closed preconditions before running `git merge --ff-only --no-overwrite-ignore <head_sha>`:

- Refuses `SIMULATED` (`--agent mock`) tasks, `READY_UNVERIFIED` tasks (unless `--accept-unverified` is passed), and tasks with active per-task `flock` locks.
- Refuses landing—preserving both the main working tree byte-for-byte and the isolated worktree/branch intact—whenever:
  1. Local `base_branch` has advanced past `base_sha` (drift);
  2. The main checkout switched branches or is in detached `HEAD`;
  3. The main working tree has staged or unstaged modifications;
  4. An untracked or `.gitignore`-ignored file collides with incoming paths (`--no-overwrite-ignore`); or
  5. `MERGE_HEAD` or `REBASE_HEAD` is active.
- Uses two-phase durable recovery (`MERGING` -> `MERGED` with `cleanup_pending=True`). If a crash happens after `refs/heads/<base_branch>` advances, `forgecruise tasks` reconciles to `MERGED` via Git ancestry truth and re-running `forgecruise merge <task_id>` completes cleanup idempotently.

### Real-Runner Smoke Benchmark Protocol

Do **not** conflate deterministic fake-CLI or `--agent mock` integration tests with real-model convergence behavior or wall-clock speed. Before qualifying a real local runner upgrade (`codex` 0.178+ or `agy`), run this repeatable smoke benchmark checklist on a representative local repository and record real observed metrics:

1. **Runner Capability & Auth Probe**: Verify `codex --version`, `codex exec --help` (confirming coding flag `--approve-for-me` on Codex `0.178+`—or `--full-auto` on legacy `0.105–0.177`—and read-only review `--sandbox read-only`, plus probed optional flags), or `agy --version` (`1.6.x`) / `agy --help`, and confirm `forgecruise doctor --json` reports healthy binaries.
2. **Bounded Feature Task (Real Coding + Real Review + Real Verify)**:
   ```bash
   forgecruise do "Add a pure helper function and a brand-new unit test covering normal and edge inputs" \
     --agent codex --trust-repo --json
   ```
   Record: wall-clock `duration_ms`, `review_rounds`, `autofix_rounds`, `added_test_files`, `touched_existing_test_files`, and final `status` (`ready` vs `needs_attention`).
3. **Antigravity Explicit Consent Check (when evaluating `agy`)**: Confirm non-TTY invocation fails closed with `trust_required` until `--trust-repo` is supplied, then record real `duration_ms` and review/verify convergence separately from `codex`.
4. **End-to-End Landing & Hygiene Verification**: Run `forgecruise diff <ID> --stat`, `forgecruise merge <ID> --json`, and verify `git status --porcelain == ""`, `git worktree list` shows only the primary checkout, and zero `.forgecruise/` files were created inside an uninitialized repo.

---

## Unified Spec Workflow (L1–L4)

Every L1–L4 task in ForgeCruise begins as a Git-native `Spec` contract under `specs/active/<ID>-<slug>/spec.md` and finishes archived under `specs/archive/<ID>-<slug>/spec.md` upon squash-merge.

## Unified Spec Contract Schema

```markdown
---
id: FEAT-001
title: Add structured run timeline endpoint
kind: feat                  # feat | fix | refactor | perf
status: draft               # draft | review_required | ready | active | needs_human | merged | closed
target_branch: main
base_branch: null           # optional base branch to provision target_branch from
promote_from: null          # optional integration branch for Promotion Specs
wait_for_branch_specs: true # Promotion Specs wait until member Specs on promote_from merge
merge_strategy: null        # optional override: squash | merge | rebase
integration_review: true    # holistic 0-lessons review before Promotion merge
base_sync_strategy: trial_merge  # trial_merge | merge_base | none
depends_on: []              # e.g. ["FIX-001"]
spec_review: true           # defaults to true for kind=feat, false otherwise (false for Promotion)
allowed_paths:              # optional; empty list allows all non-protected paths
  - forgecruise/api/
  - forgecruise/models.py
authorized_protected_paths: []  # explicit human opt-in for specific protected files
verify_cmd: null            # optional override for ProjectConfig.default_verify_cmd
owner: null                 # optional engineer handle for team filtering / --owner me
reviewers: []               # optional reviewer handles requested on PRs
dispatch_mode: any          # local | shared | any
coding_model: null          # optional per-Spec coding model override
coding_effort: null         # none | low | medium | high | xhigh | max
review_model: null          # optional per-Spec independent review model override
review_effort: null         # none | low | medium | high | xhigh | max
coding_timeout_sec: null    # optional override (default 14400s; 30..86400)
review_timeout_sec: null    # optional override (default 7200s per invocation; 30..86400)
max_coding_continuations: null  # optional override (default 2)
---

## Goal
Describe the problem and intended engineering outcome concisely.

## Scope & Non-Goals
- In scope: ...
- Out of scope: ...

## Acceptance Criteria
- [ ] Criterion 1
- [ ] Criterion 2
```

### Key Contract Fields

- **`kind`**: Semantic tag (`feat`, `fix`, `refactor`, `perf`). By default, `feat` sets `spec_review: true` while `fix`, `refactor`, and `perf` default to `spec_review: false`. Engineers can override `spec_review` explicitly on any Spec.
- **`target_branch`, `base_branch`, & `depends_on`**: Multi-part work chains cleanly by pointing `depends_on` at upstream Spec IDs and targeting either `main` or a shared integration branch (setting `base_branch` auto-provisions a missing integration branch on the remote). Use `forgecruise spec retarget <ID...> --target-branch <branch> [--base-branch main]` to move mutable pre-execution Specs onto a shared integration branch atomically.
- **Integration Branches & Promotion Specs (`promote_from`)**: Create a Promotion Spec with `forgecruise spec promote <integration-branch> --into main [--merge-strategy merge]`. While `wait_for_branch_specs: true`, the Promotion Spec automatically drains all non-closed member Specs targeting `promote_from`, validates target-branch drift (`base_sync_strategy: trial_merge | merge_base | none`), runs an optional holistic zero-lessons `integration_review`, verifies the consolidated branch, and lands via `merge_strategy` (default `merge` for Promotion Specs, `squash` for normal Specs).
- **Team Routing (`owner`, `reviewers`, `dispatch_mode`)**: Assign `owner` (auto-populated from `FORGECRUISE_OWNER` or `git config user.name`), requested `reviewers`, and `dispatch_mode` (`local`, `shared`, or `any`) so engineer laptops (`--role dispatch --owner me`) and shared servers (`--role converge`) claim the exact Specs they own.
- **Unified Stage `(model, effort)` Overrides**: Specs can optionally declare `coding_model`, `coding_effort`, `review_model`, and `review_effort` (`none | low | medium | high | xhigh | max`) in frontmatter to override project/workspace stage defaults. ForgeCruise maps these uniformly across `agy`, `codex`, and `orca`.
- **Two-Layer Idle Watchdog, Relaxed Ceilings & Typed `verify_timeout`**: Subprocess execution combines an activity-based idle watchdog refreshed strictly on nonempty `stdout`/`stderr` reads (`agent_idle_timeout_sec: 1200`, `verify_idle_timeout_sec: 1800`; set `0` to disable) with generous finite safety ceilings (`coding_timeout_sec: 14400` / 4h single-stage deadline, `review_timeout_sec: 7200` / 2h per review invocation, `verify_timeout_sec: 7200` / 2h per attempt; all configurable `30..86400s`). Coding/Auto-Fix enforces one monotonic stage deadline across all attempts (rechecked after semaphore admission; `<30s` remaining refuses launch) and only triggers bounded continuation (`max_coding_continuations`, default `2`) on idle timeouts with remaining stage budget `>= 30s`, confirmed cleanup, intact boundaries, and real worktree diff progress—never renewing a hard ceiling. Verification timeouts across full, fast pre-review, and trial-merge checks record typed `verify_timeout` (`idle` vs `ceiling`) and pause cleanly via `Needs You` without spending Auto-Fix rounds.
- **`allowed_paths`, `authorized_protected_paths`, & Decoupled 4-Layer Governance (`boundary_policy`)**:
  - **Layer 1 — Hard Security Boundaries (`protected_paths` & `verification_control_paths`)**: `protected_paths` are always blocked from autonomous modification unless explicitly authorized in `authorized_protected_paths`. Changes to `verification_control_paths` (such as `conftest.py`, `pytest.ini`, `pyproject.toml`, `vitest.config.*`, `setupTests.*`) are always surfaced deterministically to the 0-Lesson Independent Reviewer.
  - **Layer 2 — Operation-Aware Test Integrity (`test_integrity_mode`: `audit` | `hard` | `off`)**: Distinguishes newly **added** test files from **modified or deleted** existing test files matching `test_paths`. New tests are allowed cleanly, while modified/deleted tests are audited by the 0-Lesson Independent Reviewer in `audit` mode (emitting `test_integrity` findings when assertions are weakened or deleted) or blocked at Gate #2 in `hard` mode unless listed in `authorized_protected_paths`.
  - **Layer 3 — Semantic Scope (`allowed_paths_mode`: `hard` | `advisory`)**: In `hard` mode, every touched file outside `allowed_paths` (when non-empty) pauses at Gate #2. In `advisory` mode, `allowed_paths` serves as a scope hint: edits outside `allowed_paths` (`advisory_outside_allowed`) proceed into 0-Lesson Review for `scope_drift` auditing instead of hard-blocking routine cross-file fixes. Under `advisory` mode, `path_overlap_policy: defer` operates as best-effort coarse-scope concurrency backed by branch-locked `MergeQueue.land()` `trial_merge_verify`.
  - **Layer 4 — Advisory Diff Budgets (`diff_stats`)**: Records aggregate diff telemetry (`files_changed`, `insertions`, `deletions`, `binary_files`, `exceeds_budget` against advisory `max_files_warning` / `max_lines_warning`).
  - **Fail-Closed Rollout vs Modern Scaffold Defaults**: Existing configurations without `boundary_policy` preserve strict hard defaults (`protected_paths: ["tests/", ".github/", ".forgecruise/"]`, `allowed_paths_mode: hard`, `test_integrity_mode: audit`) until engineers explicitly opt in. Freshly scaffolded projects default to `protected_paths: [".github/", ".forgecruise/"]` with `allowed_paths_mode: advisory` and `test_integrity_mode: audit`.
  - ForgeCruise **never** mutates `spec.md` mid-run to widen `allowed_paths` or `authorized_protected_paths`.

### Scoping `allowed_paths` Against a Pinned Target Ref (Read-Only Git Lookup)

When drafting a Spec against a specific `target_branch` (or pinned commit SHA) without checking out or mutating your working tree, resolve candidate files and tests directly from Git with hooks disabled:

```bash
PINNED_SHA=$(git -c core.hooksPath=/dev/null rev-parse --verify origin/<target_branch>)
git -c core.hooksPath=/dev/null ls-tree -r --name-only "$PINNED_SHA" -- forgecruise/ tests/
git -c core.hooksPath=/dev/null grep -n "<SymbolOrTerm>" "$PINNED_SHA" -- forgecruise/
git -c core.hooksPath=/dev/null grep -n "<SymbolOrTerm>" "$PINNED_SHA" -- tests/
```

## Five High-Leverage `Needs You` Gates

| Gate | Trigger | Resolution Command |
| --- | --- | --- |
| `spec_review_required` | `forgecruise spec ready <ID>` called when `spec_review: true` and not yet approved. | `forgecruise spec approve <ID>` |
| `path_boundary_violation` | Worktree diff touched unauthorized `protected_paths`, violated hard `allowed_paths`/`test_integrity_mode`, or hit a non-waivable integrity failure (caught before opening/updating PR). | Waivable on owner host: `forgecruise run approve-boundary <ID> --run-id <RUN_ID> --sha <FULL_SHA>` (lossless resume, zero `spec.md` mutation). Non-waivable or remote-host pause: remediate/update contract, then `forgecruise run retry <ID>`. |
| `circuit_breaker_tripped` | Blocking (`Blocker` / `Major`) review findings or `verify_cmd` failures persist after `max_autofix_rounds` (default `2`), PR has a Git merge conflict, or controller research replay infrastructure fails. | Refine Spec or resolve conflict, then `forgecruise run retry <ID>` |
| `awaiting_pr_approval` | All checks and Independent Review passed, and `target_branch` matches `protected_branches` (`main`, `master`, `release/*`). | Approve via GitHub PR review or `forgecruise pr approve <ID>` |
| `research_decision_required` | Opt-in L1–L4 `SPIKE` research attempt completed bounded exchange sealing and deterministic zero-reuse replay audit (`framed`, `supported`, `falsified`, `inconclusive`, or `invalid`). | Synthesize human decision (`PROMOTE` / `REWRITE` / `DROP` / `DEFER`; `invalid` permits `DROP`/`DEFER` only, and `stage_two: external_attestation_required` blocks `PROMOTE`/`reusable_patch` until attested). |

### Lossless Gate #2 Resume (`forgecruise run approve-boundary`)

When a Gate #2 pause is **waivable** (purely unauthorized `protected_paths` or hard `outside_allowed` paths with zero non-waivable integrity reasons), engineers can approve the exact paused commit in place without discarding worktree progress or editing `spec.md`:

- **Content-Addressed Literal Blob Pinning & Full-Path `pause_digest`**: `forgecruise run approve-boundary <ID> [--run-id <RUN_ID>] --sha <FULL_SHA> [--expected-pause-digest <sha256:...>] [--actor <ACTOR>] [--request-id <ID>]` validates `--actor` against `control_policy.boundary_approvers` (always rejecting `approval_policy.bot_accounts`), optionally pins `BoundaryPauseSummary.pause_digest` (computed over SQLite's full unredacted offending paths for both pre-PR and post-PR pauses and surfaced with one-click copy plus `--expected-pause-digest <digest>` in the read-only Web Console's `SpecsView` and `SpecDrawer`), supports idempotent `--request-id` retries without resurrecting failed intents, and records a `BoundaryApprovalGrant` pinned to the exact `run_id`, `base_sha`, 40-character `head_sha`, `spec_sha`, `policy_digest`, and literal per-file Git blob OIDs + modes (`approved_entries`) while emitting `actor` and `request_id` on `run.boundary_approved`.
- **Owner-Host-Only & Fail-Closed on Same-Path Edits**: Approval must execute on the owner host that retains the paused worktree and SQLite evidence; remote-host pauses from `fc/state` are never waivable remotely. Later descendant commits (such as Auto-Fix rounds) reuse the grant only while waived paths retain their exact approved blob OIDs and modes—any subsequent edit to a waived file fails closed back to Gate #2.
- **Non-Waivable Failures**: Security and integrity failures (`spec_tampered`, `spec_restore_failed`, `symlink_escape`, `unsafe_path`, `unsupported_git_entry`, `uncommitted_or_incomplete_tree`, `untrusted_ignored_input`, `missing_boundary_evidence`, `worktree_not_retained`) can never be waived and always require remediation plus `forgecruise run retry <ID>`.
- **Promotion Re-Authorization**: A per-Spec `BoundaryApprovalGrant` is scoped to that Spec's run and never silently carries over to a Promotion Spec; Promotion independently evaluates boundaries and requires explicit re-authorization or Promotion approval.

### Orthogonal Spec Hold (`forgecruise run hold` / `unhold`)

Operators or external SSO gateways can pause landing for any Spec (including Promotion Specs) without mutating `spec.md` or invalidating verified evidence:

- **Durable SQLite v8 `spec_controls` & Read-Only Console Visibility**: `forgecruise run hold <ID> --reason <TEXT> [--actor <ACTOR>] [--request-id <ID>]` and `forgecruise run unhold <ID> [--actor <ACTOR>] [--request-id <ID>]` enforce `control_policy.hold_operators` (at both CLI enqueue and daemon execution), apply atomically under `ProcessFileLock` or via FIFO `control_intents` drain, update only `held`/`hold_reason`/`held_by`/`updated_at`, and emit `run.held` / `run.unheld`. FastAPI projects live `spec_controls` read-only onto `SpecView` (degrading cleanly on `mode=ro` v7 DBs) and streams `run.held` / `run.unheld` over `/api/events` SSE so `SpecsView` and `SpecDrawer` display read-only `Held` badges, reasons, and copyable `forgecruise run unhold` commands without reconnect loops.
- **Pre-Merge, Pre-Cleanup Gate**: Inside `MergeQueue.land()` (under the target-branch lock, strictly before `RunPhase.MERGING` and `cleanup_worktrees()`), ForgeCruise checks both `spec_controls.held` and pending `HOLD` intents across auto-poll, manual `pr approve`, `retry`, and Promotion. When held, the worktree is retained and the run pauses cleanly at `awaiting_pr_approval` (`reason_code="spec_held"`), so `verify -> hold -> unhold -> approve` lands directly with zero re-verification.
- **Honest External Merges & Post-Merge Hygiene**: External merges remain honestly recorded even while held and atomically clear hold at `MERGED`; any `HOLD` intent drained after merge marks cleanly as failed (`already_merged`).

### Monotonic Verify-Profile Escalation (`forgecruise run set-verify-profile`)

Authorized operators or external gateways can monotonically raise a Spec's verification strictness without editing `spec.md`:

- **Strict Rank Ordering (`VerifyProfileRule.rank`, `0..100`)**: `forgecruise run set-verify-profile <ID> --profile <NAME> [--actor <ACTOR>] [--request-id <ID>]` enforces `control_policy.profile_escalators`, requires the target profile to define `converge_verify_cmd` or `default_verify_cmd`, computes the baseline as the stronger of the branch-matching `VerifyProfileRule` and current `forced_verify_profile` (unprofiled rank `-1`), treats same-name requests as idempotent no-ops, and rejects equal-rank different names, downgrades, or deleted/commandless active profiles fail-closed.
- **Independent Two-Command Supervised Execution**: When an escalated Spec also declares an explicit `spec.verify_cmd` differing from the escalated profile command, ForgeCruise runs `(spec.verify_cmd, escalated_profile_cmd)` as **two independently supervised verification commands** under a shared `max(spec_timeout, profile_timeout)` deadline—never shell-wrapping in `(<cmd1>) && (<cmd2>)`, which would silently disable POSIX `set -e` (`errexit`) and break trailing `#` comments. Command 2 runs only if Command 1 exits `0`, `stop_event` is unset, and shared deadline remains; the run qualifies only when both exit `0`.
- **Automatic Fingerprint Invalidation, Read-Only Visibility & Pre-Cleanup Landing Recheck**: Active `forced_verify_profile` and the exact ordered command tuple are hashed into `EngineRuntime.resolve_verify_profile` / `verification_fingerprint`. Escalation automatically invalidates stale lower-profile `verified_runs` and `HandoffEnvelope.verify_profile` proofs, rejects stale in-flight verification results before publishing commit status or recording `verified_runs`, triggers re-verification on `hold -> escalate -> unhold`, surfaces read-only `Verify Profile Escalated` badges in `SpecsView` and `SpecDrawer` with live `run.verify_profile_escalated` SSE refreshes, and gates `MergeQueue.land()` on pending `SET_VERIFY_PROFILE` intents strictly before `RunPhase.MERGING` and `cleanup_worktrees()`. Standalone `forgecruise verify` stays DB-free.

### Opt-In Exploratory Research Lane & Gate #5 Closeout (`forgecruise research`)

Opt-in `SPIKE` Specs declaring a `research:` contract (`spec_review: true` mandatory) route strictly through `ResearchLaneCoordinator` with zero production PR or merge bypasses:

- **Reservation-First Budget Accounting**: Before spawning, `forgecruise/research/budget.py` clamps `min(contract.budget, research_policy.max_budget)` fail-closed (rejecting missing `max_budget` or unmeterable dimensions), explicitly splits **search reserve** vs **paired baseline+candidate confirmation replay reserve**, enforces atomic aggregate ceilings across simultaneous claims in SQLite `research_budget_ledger`, settles supervisor/provider usage by deterministic `(allocation_id, settlement_id)`, and retains reservations whenever backend state is `unknown`.
- **Fenced Two-Step Prelaunch & Alternate-Path Isolation**: Every attempt reserves `substate="staging"` (`request_sha=NULL`), stages the bounded read-only exchange, transitions to `substate="launching"` strictly before spawning, and streams verified `research.trial_recorded` events. Both YAML `spec.research` and durable `research_attempts` membership block `pr handoff`, `pr approve`, `spec convert`, `spec retarget`, `spec ready`/`approve` once active or paused, `run retry`, `run approve-boundary`, `run abort`, `merge_queue.land`, Promotion membership/draining, and generic `fc/state` publication.
- **Research-First Startup Recovery & Crash-Idempotent Outbox**: `RunReconciler` reconciles pending terminal `research_outbox` rows (independent of `RunPhase`) and active `research_attempts` before any generic PR/step recovery—releasing proven never-launched `staging` reservations, taking over expired leases under single-writer lock when backend ownership confirms a live job, auditing exited bundles without re-auditing already-audited attempts, and pausing `ResearchLookupUncertainError` at `circuit_breaker_tripped` while retaining reservations.
- **Pinned Preview, Clean-Seed `PROMOTE`, Negative-Lesson `DROP` & Single-Writer Decision CLI**: Operators inspect `forgecruise research policy-sha <BACKEND>` and `forgecruise research show <ID>`, run strictly non-mutating `forgecruise research preview <ID> --action promote|rewrite|drop|defer [--to <kind>]` (requiring no `--revision` or `--decision-sha`) to compute rendered files and the exact per-choice `decision_sha`, cancel active/uncertain attempts bound to `(attempt_id, epoch)` via `forgecruise research cancel <ID>`, and apply `forgecruise research decide <ID> --action promote|rewrite|drop|defer [--to <kind>] --revision <N> --decision-sha <SHA>` (`DEFER` settles atomically in SQLite with zero outbox rows; `DROP`/`REWRITE`/`PROMOTE` write companion artifacts before `spec.md` via `research_outbox` + `proposal_writer.py`, then close through the unified `finalize_terminal_research_close` helper archiving the SPIKE as `CLOSED`—never `MERGED`—and transitioning to `research_closed`). Clean-seed `PROMOTE` (`--to feat|fix|perf|refactor`) requires `finding == "supported"`, `reusable_patch == True`, `stage_two == "none"`, completed deterministic + 0-Lessons Auditor & Skeptic reports, and clean `git apply --check` + zero-waiver hard boundaries against pinned `base_oid`; it materializes `spike-evidence.md`, `<experiments_docs_dir>/YYYY-MM-<ID>-<slug>.md` (`outcome: PROMOTED -> <NEW-ID>`), and a `review_required` delivery Spec bound by `seed_binding`, whose verified immutable seed patch is applied exactly once on fresh initial checkout before the first coding turn while preserving original `base_oid` for full-diff Independent Review. Confirmed `falsified` `DROP` outcomes with concrete counterexamples distill a create-only `candidate` `Lesson` (`review_after_days: 90`, anchored non-global globs, never auto-activating) via `research_outbox` + `proposal_writer.py`.
- **Strictly Read-Only Web Console & Live SSE Visibility**: The 3-view console (`Specs`, `Runs`, `Harness`) surfaces research runs with zero HTTP mutation routes: `SpecsView` tracks active `researching` runs in the Live strip, renders `Needs Decision` (`research_decision_required`) cards with `SpecView.research_summary` and copyable `forgecruise research preview` commands, `SpecDrawer` and `RunsView` fetch attempt-scoped `GET /api/specs/{spec_id}/research` (`?project=&run_id=&attempt_id=`) to render plain-language $H_0/H_1$ framing, inline SVG trial trajectories, budget burn, claimed-vs-observed replay comparisons, deterministic vetoes, 0-Lessons Auditor/Skeptic notes, immutable decision history, redacted Markdown report excerpts (raw HTML & remote images disabled), and copyable `preview`/`decide` commands, while `HarnessView` displays isolated `ResearchPortfolioSummary` telemetry without letting research runs of any phase contaminate delivery KPIs. Live `/api/events` SSE streams `research.trial_recorded`, `research.audited`, and `research.decided` with burst coalescing.

## Step-by-Step Execution Loop

1. **Author & Validate**: `forgecruise spec new fix guard-empty-yaml --allowed-path forgecruise/specs.py` followed by `forgecruise spec check FIX-002`.
2. **Entry Gate**: `forgecruise spec ready FIX-002` transitions straight to `ready` (or `review_required` if `spec_review: true`).
3. **Isolated Coding (or Split-Stage Dispatch -> Converge)**:
   - In **Solo / Shared-Host** (`worker_role: all`), `WorkflowEngine` creates `.forgecruise/state/worktrees/<ID>` on branch `fc/<ID>-<slug>`, injects matching `active` lessons from `specs/lessons/`, and invokes `AgentRunner.run_coding` (with progress-aware coding continuation when long runs make incremental diff progress).
   - In **Hybrid Split-Stage**, an engineer's laptop (`--role dispatch --owner me`) runs the fast inner **Dispatch** loop (coding, path guards, fast local verify/review, branch push, and `fc/state` handoff `ready_for_converge`), while the shared host (`--role converge --all-projects`) runs the **Converge** outer loop (independent review, full `converge_verify_cmd`, CI checks, and merge).
4. **Pre-PR Path Verification**: `GitWorktreeSandbox.check_path_boundaries` inspects committed, staged, unstaged, and untracked files before committing or pushing.
5. **Unified Discovery Review, Optional Skeptic/Council & Bounded Auto-Fix**: `ReviewOrchestrator` executes `AgentRunner.run_review` in read-only mode with zero lessons injected (verified via `snapshot_worktree_state`):
   - **Unified Discovery & Frozen-Delta Auto-Fix Scoping**: Round 0 runs a unified discovery review over the pinned diff and manifest; Auto-Fix re-reviews (`round >= 1`) under `scope_policy: frozen_delta` audit only the frozen Round-0 Issue Ledger plus `delta_changed_files`, downgrading out-of-scope blocking claims to `minor`.
   - **Optional Independent `SKEPTIC_VERIFY` & Blind Multi-Seat Council**: An independent `SKEPTIC_VERIFY` pass adversarially challenges blocking claims and refutes false positives (`refuted_by_verifier`) before Auto-Fix runs; protected branches and Promotion PRs can also run blind multi-seat Council reviews (`review_policy.council`).
   - Any confirmed blocking (`Blocker` or `Major`) finding triggers up to `max_autofix_rounds` repair cycles (unsandboxed host PoC execution is intentionally excluded so review never runs untrusted agent-authored code on the host).
6. **Control-Plane Verification, Optional Commit-Status Telemetry & Merge**: `GitWorktreeSandbox.run_verify` executes `verify_cmd` through the configured `verify_executor` (`host`, `docker_run`, or machine-local `docker_exec`) and checks `GitHostAdapter` CI status across GitHub, GitLab, Bitbucket, or Local. When opt-in `publish_commit_status: true` is configured (`commit_status_context`, default `forgecruise/verify`), ForgeCruise publishes non-fatal bounded verification statuses (`success`/`failure`, plus optional post-push `pending` when `publish_pending_commit_status: true`) strictly after confirmed branch push and before remote PR check polling (clearing stale self-authored `failure` on same-SHA retries) as well as on `trial_merge_verify` completion—never publishing final `success` from `fast_verify_cmd` and isolating only ForgeCruise's exact `PENDING`/`INPROGRESS` context in host check rollups. Non-protected branches land immediately via the configured `merge_strategy`; protected branches pause at `awaiting_pr_approval` until approved, then merge and archive the Spec to `specs/archive/`.
7. **Shared-Host Responsiveness & Owner-Aware Alert Routing**: Multi-project daemons configured with machine-local `webhook_trigger` extract `file://`-safe repository hints (`WebhookWakeupHint`) from verified GitHub, GitLab, Bitbucket Server (`pr:*`/`repo:*`), and Bitbucket Cloud webhooks so matched project(s) fetch and tick immediately while periodic full-workspace scans continue on an independent monotonic deadline, unsampled quiet projects retain their stall timers, global `control_intents` drain on every tick, and malformed JSON, ambiguity, partial mismatches, or cap-64 overflow collapse cleanly to a full-workspace scan. Outbound `notifications` (`WebhookSink` HTTP JSON and `CommandSink` stdin JSON) include sanitized `"spec_owner"` resolved from `specs_index` (degrading cleanly to `null` when unavailable) so external routers can notify the responsible engineer without team directories inside ForgeCruise.

### Host Coding Agents + Container Verification (`docker_run` / `docker_exec`)

ForgeCruise keeps Coding and Independent Review agents (`codex`, `agy`, `orca`) on the host while transparently delegating `verify_cmd` into a container—so you never have to install or authenticate agent CLIs inside build images:

1. **Choose the right executor for the trust boundary you need**:
   - **`host` (default)**: Same-UID sanitized subprocess when the host toolchain matches the repository.
   - **`docker_run` (recommended for reproducible isolation)**: Spins up a fresh hardened ephemeral container per verification attempt against a clean detached checkout with `.git` masked read-only and confirmed container cleanup on timeout/cancellation. Configure shared image/network/cache settings in tracked project config and keep host paths (`worktree_root`, `extra_ro_mounts`, `user`, `docker_bin`) in gitignored `.forgecruise/local.yaml`.
   - **`docker_exec` (machine-local trusted dev-container convenience)**: Runs inside an existing running dev container configured strictly in `.forgecruise/local.yaml`. It shares that dev container's trust domain (no ephemeral isolation) and unconditionally disables verification reuse, while still enforcing clean detached checkouts, live `docker inspect` verification of writable bind `Mounts`, supervised in-container process-group cancellation, and host-side `_verify_checkout` tamper checks.
2. **Validate before running**: Run `forgecruise doctor` to confirm Docker reachability, container/image availability, that `worktree_root` places `verify_scratch_root` (and `worktrees_dir` under `sandbox: git`) inside a verified writable bind mount, and—when `submodules` is set to `init` or `recursive`—that every machine-local `submodule_mirrors` path in `.forgecruise/local.yaml` exists and is a valid local Git repository. Under `sandbox: orca`, Orca continues managing task worktrees while `worktree_root` places verification checkouts inside the mounted directory.
3. **Read-Only Gitlink-Pinned Submodules**: When a repository uses Git submodules, set tracked `submodules: init` (or `recursive`) and configure machine-local `submodule_mirrors` in `.forgecruise/local.yaml`. ForgeCruise assembles submodules strictly to each commit's pinned `160000` gitlink OID (failing closed on missing mirrors or OIDs with zero `.gitmodules` remote URL fallback), uses metadata-free `git archive` exports inside detached verification and trial-merge checkouts (so `docker_run` never sees nested `.git` files/dirs, re-materializing after trial merges if the target branch updated a gitlink), and continues rejecting agent-authored `160000` gitlink edits as non-waivable `UNSUPPORTED_GIT_ENTRY`.
4. **Diff-Aware Verification Without `.git` (`FORGECRUISE_CHANGED_FILES_FILE`, Schema v1)**: ForgeCruise computes a deterministic JSON diff manifest on the host (`source_changes`, `target_drift`, `tested_tree_diff`, `tested_tree_oid`, and `complete`) and delivers it read-only across all executors—at the host temp path for `host`, mounted `:ro` at `/run/fc-meta/changed-files.json` for `docker_run` (keeping `<workdir>/.git:ro` masked), and staged under a verified `verify_scratch_root` sibling directory for `docker_exec`—cleaning it up unconditionally in `finally:`. Diff-aware `verify_cmd` scripts must fail closed to full verification whenever `FORGECRUISE_CHANGED_FILES_FILE` is absent, unreadable, or `complete != true` (which ForgeCruise emits honestly with `null` unprovable arrays on dirty host worktrees, non-Git dirs, missing `target_sha`, non-unique merge-bases, or unsupported Git statuses).
5. **Run identically from autonomous loops or interactive ADEs**: Both `forgecruise run once` / `daemon` and the atomic CLI primitive `forgecruise verify <ID> --worktree <dir> --json` automatically use the configured `verify_executor` (requiring a clean committed worktree whenever container verification is active).

## Structured PR Reports & Description CI Validator

ForgeCruise uses the same evidence-first 8-section Pull Request format across human contributions and autonomous PRs:

- **Repository Template & Fast CI Validator**: `.github/pull_request_template.md` defines the canonical 8-section structure (`Summary (ELI5)`, `Problem & Why`, `What Changed`, `Visual Proof`, `Verification & Testing`, `Performance`, `Risk & Rollback`, `Review & Checklist`). `.github/workflows/pr-description.yml` runs `python3 forgecruise/pr_report.py --check` via sparse checkout with zero package installation, rejecting missing, empty, or placeholder answers (`N/A`, `None`, `TODO`, unfinished `None, because`) in required sections while ignoring fenced code blocks and HTML comments. Target repositories can opt in via `forgecruise init --pr-template` (non-destructive; never overwrites an existing template).
- **Control-Plane Authority & Honest Two-Phase PR Lifecycle**: Under default `pr_report.format: structured`, pre-review PR sync renders honest `Pending` verification/review status grounded in Spec contracts, Git diff stats, and path-boundary audits. Right after Review + Verify pass, ForgeCruise refreshes the open PR body with final passed evidence (`force_push=False`, without pushing commits, though PR edits can trigger description checks) and emits zero legacy `<!-- forgecruise:... -->` HTML metadata comments (`fc/state` remains single source of truth).
- **Optional Non-Authoritative Coding Notes**: Coding runs may emit a fenced `forgecruise-pr-notes` JSON block in stdout (never written to the worktree) to enrich narrative prose only. Changed file counts, path-boundary audits, `verify_cmd` exit status/duration, CI status, Independent Review outcomes (`0 Lessons injected`), and Promotion `Included Specs` rollup tables always come strictly from the Python control plane, and `CodingPrNotes` are never passed to Independent Review prompts.

## Integrating with Orca & Interactive ADEs

ForgeCruise supports two complementary ADE workflows while keeping the Python control plane as the sole source of truth:

### Approach A: Hybrid Orca Backend (Recommended for Autonomous Local Dispatch)

Configure `.forgecruise/local.yaml` on an engineer workstation with `sandbox: orca`, `runner: orca`, and a decoupled headless `review_runner: antigravity` (or `codex`):

- ForgeCruise creates background Orca-tracked worktrees and drives **Coding and Auto-Fix rounds** inside one continuous visible Orca chat session (`session_ref`), so engineers can inspect live progress or take over immediately if `circuit_breaker_tripped` fires.
- Status transitions (`in-progress`, `in-review`, `completed`), cross-platform PR/MR links (GitHub, GitLab, Bitbucket via `orca reference add`), and `--unread` sidebar attention badges on `Needs You` gates project automatically through `OrcaWorktreeObserver` without ever stealing window focus (`orca open` is never invoked).
- Independent Review is strictly decoupled from Orca: `OrcaAgentRunner` is Coding-only, and Independent Review always runs via a headless OS-sandboxed `review_runner` (`antigravity` or `codex`) with zero lessons injected.

### Approach B: ADE-Agnostic Atomic CLI Primitives & Zero-Token Automations

Interactive sessions in Orca, Cursor, Claude Code, or Codex can drive individual control-plane stages deterministically with `--json`:

1. `forgecruise spec claim <ID> [--ade-provider orca --workspace-ref <ref> --session-ref <id>] --json` — validates readiness & `depends_on`, claims in `fc/state` when `handoff_mode: git_state`, and returns the contract, `spec_sha`, branch name, and active scoped lessons.
2. `forgecruise check paths <ID> --worktree <path> --json` — deterministic path-boundary guard (`0` clean, `1` violation).
3. `forgecruise verify <ID> --worktree <path> [--stage dispatch|converge] --json` — sanitized `verify_cmd` execution (`0` pass, `1` fail).
4. `forgecruise review <ID> --worktree <path> [--runner antigravity|codex] --json` — zero-lessons independent review with read-only worktree enforcement (`0` pass, `1` blocking findings).
5. `forgecruise pr handoff <ID> --worktree <path> --json` — verifies path boundaries before commit, pushes/opens the Bot PR, and publishes `ready_for_converge` to `fc/state` (or publishes a `path_boundary_violation` failure envelope without committing unauthorized files).

For scheduled Orca Automations, pair `--precheck` with `forgecruise run precheck` so idle ticks spend zero LLM tokens:

```bash
orca-ide automations create \
  --name forgecruise-dispatch \
  --precheck "forgecruise run precheck --role dispatch --owner me --all-projects" \
  --command "forgecruise run once --role dispatch --owner me --all-projects"
```
