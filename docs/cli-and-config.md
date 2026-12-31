# CLI & Configuration Reference

All state-changing actions in ForgeCruise execute through the `forgecruise` CLI, Git commits, and Pull Request reviews. Every CLI command supports `--json` for automation and uses deterministic exit codes:

- `0`: Command succeeded.
- `1`: Validation, lookup, or gate check failed.
- `2`: Usage error or missing/invalid `.forgecruise/config.yaml`.

## Project Configuration (Single-Repo vs. Multi-Project Control Plane)

ForgeCruise supports two first-class topologies with identical Spec and Harness mechanics:

1. **Single-Repo Mode**: `forgecruise init` creates `.forgecruise/config.yaml` and `specs/{active,archive,lessons}` directly inside a repository.
2. **Multi-Project Workspace Mode**: `forgecruise workspace init` initializes a dedicated control-plane repository (such as `engineering-specs`) containing:
   - `.forgecruise/workspace.yaml`: shared defaults (`runner`, `host`, `github_app`, `min_engine_version`, `protected_branches`, `protected_paths`, `max_autofix_rounds`).
   - `.forgecruise/local.yaml` (gitignored): per-machine overrides such as local `projects.<id>.repo_path` or temporary `runner`.
   - `projects/<id>/config.yaml`: per-project `repo_url` (or `repo_path`), `default_branch`, `setup_cmd`, `default_verify_cmd`, `prepend_worktree_pythonpath`, and project-specific overrides.
   - `projects/<id>/specs/{active,archive,lessons}`: Git-versioned contracts and lessons isolated from target source trees.
   - `.forgecruise/state/` (gitignored): managed target clones (`repos/<id>/`) and per-project SQLite WAL + worktrees (`projects/<id>/`).
   - Starter `README.md`, `AGENTS.md`, and `.gitignore` entries (`.forgecruise/state/`, `.forgecruise/local.yaml`, `*.pem`) generated when absent (opt out of starter docs with `--no-docs`).

> **Mode-conflict guardrails**: `forgecruise init` exits `1` if `.forgecruise/workspace.yaml` already exists at the target path (directing you to `forgecruise project add <id> ...`), and `forgecruise workspace init` exits `1` if `.forgecruise/config.yaml` already exists at the target path. Re-running either command in its own matching workspace mode remains idempotent.

### Canonical Multi-Project Spec Repository Blueprint

```text
engineering-specs/
├── .gitignore
├── README.md
├── AGENTS.md
├── .forgecruise/
│   ├── workspace.yaml
│   ├── local.yaml                  # gitignored
│   └── state/                      # gitignored (repos/<id>/, projects/<id>/)
└── projects/
    └── my-service/
        ├── config.yaml
        └── specs/
            ├── active/
            ├── archive/
            └── lessons/
```

### Example Multi-Project `.forgecruise/workspace.yaml` & `projects/<id>/config.yaml`

```yaml
# .forgecruise/workspace.yaml
projects_dir: projects
min_engine_version: "1.1.0"
protected_branches:
  - main
  - master
  - "release/*"
protected_paths:
  - tests/
  - .github/
  - .forgecruise/
max_concurrent_runs: 2
max_concurrent_verify: null         # optional cap on simultaneous verify_cmd runs (1..32)
max_concurrent_agent_calls: null    # optional cap on simultaneous coding/review calls (1..64)
path_overlap_policy: defer          # defer | allow
merge_freshness_policy: trial_merge_verify  # trial_merge_verify | merge_if_clean
shutdown_grace_sec: 60              # graceful drain wait budget on SIGINT/SIGTERM (0..3600)
max_autofix_rounds: 2
coding_timeout_sec: 14400           # coding/auto-fix stage ceiling in seconds (30..86400)
review_timeout_sec: 7200            # per-invocation independent review ceiling in seconds (30..86400)
agent_idle_timeout_sec: 1200        # agent stdout/stderr inactivity watchdog in seconds (0 disables; 30..86400)
verify_timeout_sec: 7200            # per-attempt verify_cmd ceiling in seconds (30..86400)
verify_idle_timeout_sec: 1800       # verify_cmd stdout/stderr inactivity watchdog in seconds (0 disables; 30..86400)
max_coding_continuations: 2
runner: antigravity                 # mock | codex | antigravity
host: github                        # local | github | gitlab | bitbucket
worker_role: all                    # all | dispatch | converge
handoff_mode: git_state             # none | git_state
handoff_branch: fc/state
pr_creation_mode: local_bot         # local_bot | shared_bot
default_dispatch_mode: any          # local | shared | any
github_app:
  app_id: 123456
  installation_id: 789012
  private_key_path: ~/.config/forgecruise/bot.pem
  bot_name: forgecruise-bot[bot]
```

```yaml
# projects/my-service/config.yaml
project_name: my-service
repo_url: https://github.com/org/my-service.git
default_branch: main
setup_cmd: "python3 -m venv $FORGECRUISE_STATE_DIR/venv && $FORGECRUISE_STATE_DIR/venv/bin/pip install -e '.[dev]'"
default_verify_cmd: "$FORGECRUISE_STATE_DIR/venv/bin/pytest -q"
```

### Optional Orca ADE Backend (`.forgecruise/local.yaml`)

Keep Orca settings machine-local in gitignored `.forgecruise/local.yaml` so shared repositories stay 100% ADE-free. Orca ADE is **Coding-only** (`OrcaAgentRunner` + `OrcaWorktreeObserver`); always pair `runner: orca` with a decoupled headless OS-sandboxed `review_runner` (`antigravity` or `codex`):

```yaml
# .forgecruise/local.yaml (gitignored)
sandbox: orca                    # git | orca (env: FORGECRUISE_SANDBOX)
runner: orca                     # mock | codex | antigravity | orca
review_runner: antigravity       # headless OS-sandboxed reviewer (env: FORGECRUISE_REVIEW_RUNNER)
coding_model: null               # unified stage model (mapped to agy / codex / orca)
coding_effort: null              # none | low | medium | high | xhigh | max
review_model: null               # unified independent review model
review_effort: null              # none | low | medium | high | xhigh | max
converge_model: null             # optional model override for shared Converge stage
converge_effort: null            # optional effort override for shared Converge stage
orca:
  cli_bin: null                  # auto-resolves ORCA_CLI_COMMAND -> orca-dev -> orca-ide (Linux) -> orca
  repo_selector: null            # optional explicit Orca repo selector (auto-matched/registered by default)
  coding_agent: antigravity      # Orca agent id for coding/auto-fix
  surface: chat                  # chat | terminal (chat preserves session_ref across Auto-Fix)
  setup_policy: skip             # inherit | run | skip
  environment: null              # optional paired Orca environment selector
  turn_timeout_sec: null         # optional override (precedence: request > turn_timeout_sec > stage timeout)
  poll_interval_sec: 2.0
  keep_worktree_on_needs_human: true
  auto_register_repo: true
```

When `sandbox: orca` or `runner: orca` is enabled, `forgecruise doctor` validates safe Orca CLI resolution (explicitly avoiding Linux GNOME `/usr/bin/orca`) and reports `orca status --json` health without ever invoking `orca open`.

### Multi-Host Auth (`host_auth`) for GitLab & Bitbucket

Projects targeting GitLab or Bitbucket (Cloud or Data Center / Server) configure `host` and `host_auth` in `workspace.yaml` or `projects/<id>/config.yaml` (keeping bot tokens and human approval tokens strictly separated):

```yaml
# Example GitLab project config
project_name: payments-api
repo_url: https://gitlab.example.com/platform/payments-api.git
host: gitlab
host_auth:
  provider: gitlab
  api_base_url: https://gitlab.example.com/api/v4
  token_env: FORGECRUISE_GITLAB_TOKEN
  human_token_env: FORGECRUISE_GITLAB_HUMAN_TOKEN

# Example Bitbucket Server / Data Center project config
# host: bitbucket
# host_auth:
#   provider: bitbucket
#   flavor: server                    # cloud | server
#   api_base_url: https://bitbucket.example.com
#   project_key: PLAT
#   repo_slug: core-engine
#   token_env: FORGECRUISE_BITBUCKET_TOKEN
#   human_token_env: FORGECRUISE_BITBUCKET_HUMAN_TOKEN
```

### Resolution Precedence & Auto-Discovery

When invoked without `--path`, ForgeCruise discovers its context in order:
1. Nearest `.forgecruise/workspace.yaml` (auto-detecting `<id>` when inside `projects/<id>/`, or reading `--project` / `FORGECRUISE_PROJECT`).
2. Nearest `.forgecruise/config.yaml` (single-repo mode).
3. Machine-local default workspace from `FORGECRUISE_WORKSPACE` or `~/.config/forgecruise/workspace`, automatically matching the current pure Git repository's `origin` remote against `projects/*/config.yaml` `repo_url`.

Explicit `--path <dir>` never silently falls back to `FORGECRUISE_WORKSPACE`.

### Example Single-Repo `.forgecruise/config.yaml`

```yaml
project_name: my-service
default_branch: main
protected_branches:
  - main
  - master
  - "release/*"
protected_paths:
  - tests/
  - .github/
  - .forgecruise/
default_verify_cmd: "pytest -q"
max_concurrent_runs: 2
max_concurrent_verify: null         # optional cap on simultaneous verify_cmd runs (1..32)
max_concurrent_agent_calls: null    # optional cap on simultaneous coding/review calls (1..64)
path_overlap_policy: defer          # defer | allow
merge_freshness_policy: trial_merge_verify  # trial_merge_verify | merge_if_clean
shutdown_grace_sec: 60              # graceful drain wait budget on SIGINT/SIGTERM (0..3600)
max_autofix_rounds: 2
spec_dir: specs
runner: mock          # mock | codex | antigravity
host: local           # local | github
```

### Configuration Fields

| Field | Default | Description |
| --- | --- | --- |
| `project_name` | `"forgecruise"` | Display name shown in CLI reports and Web Console header. |
| `repo_url` | `null` | Remote Git URL for managed clone checkout in multi-project mode. |
| `repo_path` | `null` | Optional local repository checkout path overriding managed clone. |
| `default_branch` | `"main"` | Default `target_branch` assigned by `forgecruise spec new`. |
| `protected_branches` | `["main", "master", "release/*"]` | Glob patterns requiring human PR approval (`awaiting_pr_approval`) before squash-merge. |
| `protected_paths` | `["tests/", ".github/", ".forgecruise/"]` (legacy/existing default); `[".github/", ".forgecruise/"]` (fresh scaffold) | Repository prefixes blocked unless explicitly listed in a Spec's `authorized_protected_paths`. Existing projects keep hard `tests/` protection until opting into decoupled `boundary_policy`. |
| `setup_cmd` | `null` | Optional language-agnostic shell command run by `project sync` or initial managed clone. |
| `default_verify_cmd` | `"pytest -q"` | Shell command run by the control plane during `verifying` when `spec.verify_cmd` is `null`. |
| `prepend_worktree_pythonpath` | `false` | Prepend active worktree path to `PYTHONPATH` during `verify_cmd` (essential for Python self-hosting). |
| `max_concurrent_runs` | `2` | Maximum simultaneous active Specs executed concurrently in the persistent event-driven worker pool (`1`–`32`; also caps global concurrency in `WorkspaceDaemon`). |
| `max_concurrent_verify` | `null` | Optional semaphore capping simultaneous `verify_cmd` executions across parallel workers (`1`–`32`; unlimited when `null`). |
| `max_concurrent_agent_calls` | `null` | Optional semaphore capping simultaneous coding/review agent invocations across parallel workers (`1`–`64`; unlimited when `null`). |
| `path_overlap_policy` | `"defer"` | Conflict-avoidance policy for concurrent Specs targeting the same branch: `defer` (best-effort coarse-scope overlap avoidance over `allowed_paths` and `authorized_protected_paths`, backed by `MergeQueue.land()` `trial_merge_verify` under `advisory` mode) or `allow`. |
| `merge_freshness_policy` | `"trial_merge_verify"` | Per-branch Merge Queue freshness policy when `target_branch` advances before merge: `trial_merge_verify` (re-verify against updated target tip) or `merge_if_clean`. |
| `shutdown_grace_sec` | `60` | Graceful shutdown wait budget in seconds on first `SIGINT`/`SIGTERM` for in-flight runs to finish (`0`–`3600`; a second signal forces immediate exit). |
| `max_autofix_rounds` | `2` | Maximum Auto-Fix repair iterations before tripping `circuit_breaker_tripped`. |
| `coding_timeout_sec` | `14400` | Single-stage monotonic Coding/Auto-Fix wall-clock safety ceiling in seconds (`30`–`86400`; env: `FORGECRUISE_CODING_TIMEOUT_SEC`). Shared across all continuation attempts of a stage; never renewed on hard-ceiling exhaustion. |
| `review_timeout_sec` | `7200` | Per-invocation Independent Review wall-clock safety ceiling in seconds (`30`–`86400`; env: `FORGECRUISE_REVIEW_TIMEOUT_SEC`). Applies per review invocation (each Council seat or Skeptic batch runs with its own invocation ceiling). |
| `agent_idle_timeout_sec` | `1200` | Activity-based idle watchdog in seconds for `codex` and `antigravity` subprocesses (`0` disables; otherwise `30`–`86400`). Refreshed strictly on nonempty `stdout`/`stderr` reads; `0` is persisted losslessly on config save. `orca` coding remains ceiling-only. |
| `verify_timeout_sec` | `7200` | Per-attempt `verify_cmd` wall-clock safety ceiling in seconds (`30`–`86400`; still capped by remaining `verify_total_budget_sec` when configured). Timeouts record `verify_timeout` and pause via `Needs You` without spending Auto-Fix rounds. Precedence: `workspace defaults -> project -> global local -> project local -> FORGECRUISE_VERIFY_TIMEOUT_SEC`. |
| `verify_idle_timeout_sec` | `1800` | Activity-based idle watchdog in seconds for `verify_cmd` across `host`, `docker_run`, and `docker_exec` (`0` disables; otherwise `30`–`86400`). Refreshed strictly on nonempty `stdout`/`stderr` reads; idle or ceiling timeouts record `verify_timeout` and skip Auto-Fix. |
| `worktree_root` | `null` | **Machine-local only (`.forgecruise/local.yaml`)**: canonical absolute host directory for isolated Git worktrees (`<root>/worktrees`) and ephemeral verification checkouts (`<root>/trial-merge-scratch`, namespaced per project under multi-project workspaces). Under `sandbox: orca`, Orca owns task worktrees while `worktree_root` governs verification checkouts. |
| `verify_executor` | `{mode: "host"}` | Pluggable verification backend (`host`, `docker_run`, or machine-local `docker_exec`). See **Container Verification Executors (`verify_executor`) & `worktree_root`** below for the tracked vs. machine-local security split and trust model. |
| `max_coding_continuations` | `2` | Progress-aware coding continuations allowed after timeout when worktree diff advances (`0`–`5`; env: `FORGECRUISE_MAX_CODING_CONTINUATIONS`). |
| `spec_dir` | `"specs"` | Control-root-relative directory containing `active/`, `archive/`, and `lessons/`. |
| `sandbox` | `"git"` | Isolated worktree backend: `git` or `orca` (env: `FORGECRUISE_SANDBOX`). |
| `runner` | `"mock"` | Agent execution backend: `mock`, `codex`, `antigravity`, or `orca` (Coding-only; env: `FORGECRUISE_RUNNER`). |
| `review_runner` | `null` | Optional dedicated headless runner for Independent Review (`antigravity` or `codex`, required when `runner: orca`; env: `FORGECRUISE_REVIEW_RUNNER`). |
| `coding_model` / `coding_effort` | `null` | Unified Coding/Auto-Fix `(model, effort)` defaults (`none \| low \| medium \| high \| xhigh \| max`) mapped uniformly to `agy`, `codex`, and `orca` (env: `FORGECRUISE_CODING_MODEL`, `FORGECRUISE_CODING_EFFORT`; overridable per Spec). |
| `review_model` / `review_effort` | `null` | Unified Independent Review `(model, effort)` defaults mapped uniformly across runners (env: `FORGECRUISE_REVIEW_MODEL`, `FORGECRUISE_REVIEW_EFFORT`; overridable per Spec). |
| `converge_model` / `converge_effort` | `null` | Unified Shared Converge `(model, effort)` defaults (env: `FORGECRUISE_CONVERGE_MODEL`, `FORGECRUISE_CONVERGE_EFFORT`). |
| `orca` | `null` | Optional `OrcaConfig` block (`cli_bin`, `coding_agent`, `surface`, `setup_policy`, `turn_timeout_sec`, `auto_register_repo`, etc.). |
| `host` | `"local"` | Pull Request backend: `local`, `github`, `gitlab`, or `bitbucket`. |
| `host_auth` | `null` | Structured auth settings for GitLab / Bitbucket (`provider`, `flavor`, `api_base_url`, `token_env`, `token_file`, `human_token_env`). |
| `worker_role` | `"all"` | Stage ownership: `all`, `dispatch` (local inner loop), or `converge` (shared outer loop); env: `FORGECRUISE_WORKER_ROLE`. |
| `handoff_mode` | `"none"` | Cross-machine coordination transport: `none` or `git_state` (`fc/state` orphan branch); env: `FORGECRUISE_HANDOFF_MODE`. |
| `handoff_branch` | `"fc/state"` | Orphan branch used by `GitStateChannel` to persist handoff envelopes. |
| `pr_creation_mode` | `"local_bot"` | Whether PRs are opened during local Dispatch (`local_bot`) or by the shared server (`shared_bot`). |
| `default_dispatch_mode` | `"any"` | Default Spec routing preference (`local`, `shared`, or `any`). |
| `spec_id_strategy` | `"sequential"` | Spec ID allocation strategy: `sequential` (`<KIND>-<NNN>`, zero-config solo default) or `scoped` (`<KIND>-<SCOPE>-<NNN>`, fail-closed multi-member differentiation; automated proposals allocate `<KIND>-AUTO-<NNN>`). |
| `spec_id_scope` | `null` | **Machine-local only (`.forgecruise/local.yaml` or `FORGECRUISE_SPEC_SCOPE`)**: optional raw ASCII `^[A-Za-z0-9]{2,8}$` member scope token (uppercased) used under `spec_id_strategy: scoped` for the local engineer; rejected in tracked `workspace.yaml` / `config.yaml`, stripped on tracked saves, and not stamped when explicitly authoring for another `--owner <teammate>`. |
| `dispatch_verify_cmd` | `null` | Optional fast verification command used during local Dispatch rounds. |
| `converge_verify_cmd` | `null` | Optional thorough verification command used during shared Converge rounds. |
| `converge_runner` | `null` | Optional dedicated runner override for shared Converge review/autofix. |
| `default_merge_strategy` | `"squash"` | Default merge strategy (`squash`, `merge`, `rebase`) for standard Specs. |
| `default_promotion_merge_strategy` | `"merge"` | Default merge strategy for Promotion Specs (`promote_from`). |
| `require_checks_on_unprotected` | `false` | Require host PR checks to be `passed` (not merely non-failing) before auto-merging into unprotected target branches. |
| `publish_commit_status` | `false` | Opt-in non-fatal publication of local verification and `trial_merge_verify` outcomes (`success`/`failure`) to the configured Git host commit status API (`GitHostAdapter.set_commit_status`). When enabled, host check rollups ignore only ForgeCruise's exact self-context in `PENDING`/`INPROGRESS` state to prevent self-blocking deadlocks while never ignoring failures, external CI checks, CheckRuns, or pipelines. |
| `commit_status_context` | `"forgecruise/verify"` | Exact commit-status context / build key used when `publish_commit_status: true` (strict safe token matching `^[A-Za-z0-9._:/-]+$`, at most 128 characters). |
| `publish_pending_commit_status` | `false` | When `publish_commit_status: true`, optionally emit `pending` commit status before local or `trial_merge_verify` execution strictly after `head_sha` is pushed (suppressed pre-push). |
| `owner_filter` | `null` | Default owner handle filter (env: `FORGECRUISE_OWNER`). |
| `host_id` | `null` | Explicit machine identifier recorded in `fc/state` envelopes and runs (env: `FORGECRUISE_HOST_ID`). |
| `review_policy` | `ReviewPolicyConfig()` | Unified discovery review settings: frozen-delta Auto-Fix scoping, optional independent Skeptic Verifier, and blind multi-seat Council policy (layered across `workspace.yaml` -> project `config.yaml` -> `local.yaml`). |
| `pr_report` | `PrReportConfig()` | Structured autonomous PR report rendering, diff summary limits, post-convergence body refresh, and optional coding-notes enrichment (layered across `workspace.yaml` -> project `config.yaml` -> `local.yaml`). |
| `boundary_policy` | `BoundaryPolicyConfig()` | Decoupled 4-layer semantic boundary governance (`allowed_paths_mode`, `test_integrity_mode`, `test_paths`, `verification_control_paths`, `max_files_warning`, `max_lines_warning`; layered across `workspace.yaml` -> project `config.yaml` -> `local.yaml`). |
| `lesson_policy` | `LessonPolicyConfig()` | Declarative Lesson injection budget (`max_injected_lessons`, `max_injected_bytes`) and read-only health thresholds (`dormant_min_runs`, `candidate_stale_days`, `high_churn_commits`, `churn_window_days`, `ineffective_min_injections`, `ineffective_recurrence_rate`, `graduation_min_injections`, `deprecation_observation_runs`; layered across `workspace.yaml` -> project `config.yaml` -> `local.yaml`). |

### Semantic Boundary Governance (`boundary_policy`) & Opt-In Migration

Configure `boundary_policy` in `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`, single-repo `.forgecruise/config.yaml`, or `.forgecruise/local.yaml`:

```yaml
# Modern scaffold default (opt-in migration target for existing repositories)
protected_paths:
  - .github/
  - .forgecruise/
boundary_policy:
  allowed_paths_mode: advisory            # hard | advisory (legacy default: hard; fresh scaffold: advisory)
  test_integrity_mode: audit              # audit | hard | off (default: audit)
  test_paths:
    - tests/
    - "web/src/**/*.test.*"
    - "**/*.spec.*"
  verification_control_paths:
    - "**/conftest.py"
    - conftest.py
    - pytest.ini
    - pyproject.toml
    - setup.cfg
    - tox.ini
    - "vite.config.*"
    - "vitest.config.*"
    - "web/vite.config.*"
    - "web/vitest.config.*"
    - "**/testSetup.*"
    - "**/setupTests.*"
  max_files_warning: 25                   # 1..500 advisory diff file budget
  max_lines_warning: 1200                 # 50..50000 advisory diff line budget
```

| Field | Default | Description |
| --- | --- | --- |
| `allowed_paths_mode` | `"hard"` (existing) / `"advisory"` (fresh scaffold) | `hard` pauses out-of-scope edits at Gate #2; `advisory` treats `allowed_paths` as a scope hint and routes `advisory_outside_allowed` paths to 0-Lesson Review (`scope_drift` audit). |
| `test_integrity_mode` | `"audit"` | Operation-aware test governance over `test_paths`: newly added tests are permitted; modified or deleted tests are audited by 0-Lesson Review (`audit`, emitting `test_integrity` findings if weakened), hard-blocked at Gate #2 unless authorized (`hard`), or skipped (`off`). |
| `test_paths` | `["tests/", "web/src/**/*.test.*", "**/*.spec.*"]` | Path prefixes/globs classified as test files for operation-aware `added` vs `modified`/`deleted` checks. |
| `verification_control_paths` | `conftest.py`, `pytest.ini`, `pyproject.toml`, `vitest.config.*`, `setupTests.*`, etc. | Verification/harness control files always flagged (`verification_control_files`) for deterministic inspection and 0-Lesson Review auditing. |
| `max_files_warning` / `max_lines_warning` | `25` / `1200` | Advisory diff-size thresholds powering `diff_stats.exceeds_budget` warnings in CLI, PR reports, and the `Runs` console strip. |

> **Fail-Closed Rollout & Migration**: Existing projects that do not configure `boundary_policy` keep hard defaults (`protected_paths: ["tests/", ".github/", ".forgecruise/"]`, `allowed_paths_mode: hard`) so upgrades never weaken enforcement silently. To adopt semantic boundaries on an existing repo, update `protected_paths` to `[".github/", ".forgecruise/"]` and set `boundary_policy.allowed_paths_mode: advisory` + `boundary_policy.test_integrity_mode: audit`. Under `advisory` mode, `path_overlap_policy: defer` remains best-effort coarse-scope concurrency backed by branch-serialized `MergeQueue.land()` `trial_merge_verify`.

### Owner-Host Control Authorization Policy (`control_policy`)

Configure per-action authorization for owner-host control mutations (`run approve-boundary`, `run hold`, `run unhold`, and `run set-verify-profile`) strictly decoupled from PR `approval_policy`:

```yaml
control_policy:
  boundary_approvers: []                  # allowlist for `run approve-boundary`
  hold_operators: []                      # allowlist for `run hold` / `run unhold`
  profile_escalators: []                  # allowlist for `run set-verify-profile`
  require_actor: false                    # when true, fail closed if an action's allowlist is empty
```

| Field | Default | Description |
| --- | --- | --- |
| `boundary_approvers` | `[]` | Authorized `--actor` identities for `forgecruise run approve-boundary`. |
| `hold_operators` | `[]` | Authorized `--actor` identities for `forgecruise run hold` / `unhold`. |
| `profile_escalators` | `[]` | Authorized `--actor` identities for `forgecruise run set-verify-profile`. |
| `require_actor` | `false` | When `true` and the action's allowlist is empty, fail closed rather than allowing unattributed local operator calls. |

> **Decoupled & Bot-Hardened Authorization**: `authorize_control_actor()` is enforced at both CLI enqueue and daemon execution. Actors matching `approval_policy.bot_accounts` (in bare, `<slug>[bot]`, or `app/<slug>` forms) are always rejected, and `approval_policy.authorized_approvers` is never reused for control actions.

### Ranked Branch Verification Profiles (`verify_profiles`)

Define declarative branch-aware verification profiles in `config.yaml` with optional `rank` (`0..100`, default `0`) to enable strict monotonic upward escalation via `forgecruise run set-verify-profile`:

```yaml
verify_profiles:
  - name: fast-dev
    branches: ["dev/*"]
    rank: 10                              # StrictInt 0..100 (default: 0)
    default_verify_cmd: "pytest -q -m unit"
    timeout_sec: 300
  - name: release-strict
    branches: ["release/*"]
    rank: 50
    converge_verify_cmd: "pytest -q && mypy forgecruise"
    timeout_sec: 900
```

| Field | Default | Description |
| --- | --- | --- |
| `name` | required | Unique profile identifier (also exported via `FORGECRUISE_VERIFY_PROFILE` and commit-status descriptions). |
| `branches` | required | Non-empty list of `fnmatchcase` target-branch patterns (first match wins). |
| `rank` | `0` | Optional strict integer (`0..100`) ordering profiles for monotonic escalation (`target.rank > baseline_rank`; unprofiled baseline has rank `-1`). |
| `default_verify_cmd` / `dispatch_verify_cmd` / `converge_verify_cmd` / `fast_verify_cmd` | `null` | Optional profile-scoped verification commands; escalation targets must define a non-empty `converge_verify_cmd` or `default_verify_cmd`. |
| `timeout_sec` | `null` | Optional profile timeout (`30..3600`s); escalated two-command runs share a combined deadline of `max(spec_timeout, profile_timeout)`. |

### Unified Review & Council Policy (`review_policy`)

Configure `review_policy` in `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`, single-repo `.forgecruise/config.yaml`, or `.forgecruise/local.yaml`:

```yaml
review_policy:
  scope_policy: frozen_delta              # frozen_delta | full
  skeptic_verifier_mode: auto             # auto | off | blocking_only | all
  skeptic_verifier_runner: null           # optional headless runner override (mock | codex | antigravity)
  skeptic_verifier_model: null            # unified Skeptic Verifier model override
  skeptic_verifier_effort: null           # none | low | medium | high | xhigh | max
  council:
    mode: auto                            # auto | blocking | advisory | off
    seats: 3                              # 1..5 blind review seats
    max_parallel_seats: 3                 # 1..5 concurrent seat workers
    on_protected_branches: true           # trigger Council on protected target branches
    on_promotion: true                    # trigger Council on Promotion PRs
    auto_detect_peer_runner: true         # automatically pair heterogeneous peer runner when available
    unavailable_seat_policy: peer_runner  # peer_runner | fail_closed
    members: []                           # optional explicit list of {runner, model, effort} seat overrides
```

| Field | Default | Description |
| --- | --- | --- |
| `scope_policy` | `"frozen_delta"` | Limits Round >= 1 blocking findings to the frozen Issue Ledger and `delta_changed_files` (`frozen_delta` or `full`). |
| `skeptic_verifier_mode` | `"auto"` | Controls optional independent `SKEPTIC_VERIFY` adversarial false-positive filtering (`auto` skips `MockRunner`, or `off`, `blocking_only`, `all`). |
| `skeptic_verifier_runner` / `skeptic_verifier_model` / `skeptic_verifier_effort` | `null` | Optional dedicated headless runner and unified `(model, effort)` overrides for independent Skeptic Verification. |
| `council.mode` | `"auto"` | Blind multi-seat Council policy for protected branches and Promotion PRs (`auto`, `blocking`, `advisory`, or `off`). |
| `council.seats` / `council.max_parallel_seats` | `3` / `3` | Total Council review seats (`1`–`5`) and parallel seat execution concurrency (`1`–`5`). |
| `council.on_protected_branches` / `council.on_promotion` | `true` / `true` | Enables Council review automatically on protected target branches and Promotion PRs. |
| `council.auto_detect_peer_runner` / `council.unavailable_seat_policy` | `true` / `"peer_runner"` | Controls heterogeneous peer-runner auto-detection and unavailable-seat handling (`peer_runner` reassignment vs. `fail_closed`). |
| `council.members` | `[]` | Optional explicit per-seat `{runner, model, effort}` overrides (length must not exceed `council.seats`). |

> **Deprecated review keys**: Legacy diff-byte sharding, `FINAL_BLOCKER_AUDIT`, and older convergence/evidence knobs (listed in `forgecruise.config.DEPRECATED_REVIEW_POLICY_KEYS`) have been retired by unified discovery review; existing configs carrying them emit a deprecation warning and ignore them safely.

### Structured PR Report Configuration (`pr_report`)

Configure `pr_report` in `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`, single-repo `.forgecruise/config.yaml`, or `.forgecruise/local.yaml`:

```yaml
pr_report:
  format: structured               # structured | minimal
  include_diff_summary: true       # embed control-plane per-file (+added/-removed) diff summary
  max_changed_files_listed: 30     # 5..200 files listed before truncation notice
  max_body_bytes: 49152            # 4096..61440 UTF-8 byte ceiling preserving required headings
  refresh_after_convergence: true  # update PR body with final passed Review/Verify evidence (no push)
  enable_coding_notes: true        # parse optional stdout ```forgecruise-pr-notes JSON for prose only
```

| Field | Default | Description |
| --- | --- | --- |
| `format` | `"structured"` | `structured` (8-section report passing `.github/workflows/pr-description.yml`) or `minimal` (legacy concise PR body). |
| `include_diff_summary` | `true` | Include deterministic control-plane changed-file statistics in `## What Changed`. |
| `max_changed_files_listed` | `30` | Maximum individual files listed before summarizing remaining files (`5`–`200`). |
| `max_body_bytes` | `49152` | Maximum UTF-8 byte size for rendered PR bodies (`4096`–`61440`) while keeping all required sections valid. |
| `refresh_after_convergence` | `true` | Refresh the open PR description right after Review + Verify pass using `force_push=False` (never pauses a passed run on transient refresh failure). |
| `enable_coding_notes` | `true` | Allow optional stdout `forgecruise-pr-notes` JSON blocks to enrich narrative prose (strictly scrubbed and never passed to Independent Review). |

### Lesson Injection Budget & Health Policy (`lesson_policy`)

Configure `lesson_policy` in `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`, single-repo `.forgecruise/config.yaml`, or `.forgecruise/local.yaml`:

```yaml
lesson_policy:
  max_injected_lessons: 8             # 1..50 active lessons packed into Coding/Auto-Fix prompts
  max_injected_bytes: 6144            # 512..32768 exact UTF-8 byte ceiling for rendered section
  dormant_min_runs: 15                # 1..500 runs without injection before flagging dormant
  candidate_stale_days: 30            # 1..365 days before flagging unreviewed candidate stale
  high_churn_commits: 20              # 1..1000 commits in churn_window_days for high_code_churn
  churn_window_days: 90               # 1..3650 day lookback window for opt-in Git churn audit
  ineffective_min_injections: 3       # 1..100 reviewed injections before evaluating recurrence
  ineffective_recurrence_rate: 0.5    # (0.0..1.0] recurrence threshold for ineffective flag
  graduation_min_injections: 6        # 1..200 clean reviewed injections for graduation_ready
  deprecation_observation_runs: 5     # 1..100 clean shadow-retirement runs before safe_to_archive
```

### Container Verification Executors (`verify_executor`) & `worktree_root`

ForgeCruise keeps coding agents (`codex`, `agy`, `orca`) on the host while allowing `verify_cmd` to execute transparently inside containers via `forgecruise verify <ID> --worktree <dir>` and autonomous `run` loops—so you never need to install coding agent CLIs inside Docker images.

#### Tracked vs. Machine-Local Security Split

To prevent shared repository commits from hijacking local containers, mounting arbitrary host directories, or changing container UIDs, ForgeCruise enforces a strict split across tracked configs vs. gitignored `.forgecruise/local.yaml`:

- **Allowed in tracked configs** (`.forgecruise/config.yaml`, `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`):
  - `submodules`: `none` (default, zero extra Git calls) | `init` | `recursive`
  - `verify_executor.mode`: `host` (default) or `docker_run`
  - `image`, `workdir`, `network` (`none` | `bridge`), `read_only_rootfs`, `cache_mounts`, `tmpfs_size_mb`, `shm_size_mb`, `shell`, `entrypoint_prefix`
- **Strictly machine-local (`.forgecruise/local.yaml` only; rejected in tracked configs)**:
  - `worktree_root`
  - `spec_id_scope` (optional `[A-Za-z0-9]{2,8}` member scope token; also configurable via `FORGECRUISE_SPEC_SCOPE`)
  - `submodule_mirrors` (canonical relative submodule path -> validated absolute local Git mirror directory; layered as a raw dict overlay with `{}` clear semantics)
  - `verify_executor.mode: docker_exec`
  - `verify_executor.container`, `mount_mappings`, `extra_ro_mounts`, `user`, `docker_bin`

#### Read-Only Gitlink-Pinned Submodules (`submodules` & `submodule_mirrors`)

To support repositories with Git submodules without weakening sandbox boundaries or relying on untrusted `.gitmodules` remote URLs, set `submodules` (`none` | `init` | `recursive`, default `none`) in tracked workspace/project config and map each required submodule path to a trusted local Git mirror (bare or non-bare) in gitignored `.forgecruise/local.yaml`:

```yaml
# projects/cpp-core/config.yaml (tracked in Git)
submodules: init                      # none | init | recursive (default: none)
```

```yaml
# .forgecruise/local.yaml (gitignored, machine-local trusted mirrors)
submodule_mirrors:
  vendor/libA: /srv/git-mirrors/libA.git
  vendor/libB: /srv/git-mirrors/libB.git
projects:
  cpp-core:
    submodule_mirrors:
      vendor/libB: /srv/git-mirrors/libB-custom.git
  no-submodules-svc:
    submodule_mirrors: {}             # explicit {} clears inherited global mirrors
```

Key guarantees:
- **Exact Gitlink OID Pinning & Fail-Closed**: ForgeCruise discovers `160000` gitlinks via `git ls-tree -r -z` (with `max_depth=4` and ancestry-OID cycle detection in `recursive` mode), verifies every pinned OID exists as a commit in the configured local mirror with hooks and `ext::` disabled, and fails closed if a mirror or OID is missing (zero `.gitmodules` remote URL fallback).
- **Zero Nested `.git` in Verification Containers**: Coding worktrees (`GitWorktreeSandbox` and `OrcaWorktreeSandbox`) check out each pinned OID detached locally (zero contention on shared `.git/modules`), while detached verification and trial-merge checkouts (`_verification_checkout` and `run_detached_trial_merge_verify`) export clean metadata-free trees via `git archive`—so `docker_run` sees zero nested `.git` pointers inside `/work`.
- **Read-Only Submodule Enforcement & Readiness**: Agent-authored `160000` gitlink mutations remain non-waivable `UNSUPPORTED_GIT_ENTRY`. `submodules` mode is folded into verification fingerprints (while local mirror paths are excluded so cross-host reuse works across hosts). `forgecruise doctor` validates all configured `submodule_mirrors` paths via `git rev-parse --git-dir` whenever `submodules != "none"` (zero overhead when `none`).

#### Trust Boundary Comparison

- **`host` (default)**: Same-UID sanitized host subprocess. Zero Docker overhead; best when the host already has the toolchain installed.
- **`docker_run` (ephemeral isolated container)**: Runs each verification attempt against a clean detached Git-free checkout (`.git` masked read-only) inside a fresh hardened container (`--rm --init --pull=never --cap-drop=ALL --security-opt=no-new-privileges:true`, default `--network none`, `--read-only` rootfs, `0600` `--env-file`, confirmed `docker rm -f` + `docker inspect` cleanup). Cross-host verification reuse is enabled only when `image` is `@sha256:` digest-pinned and no `extra_ro_mounts` are configured.
- **`docker_exec` (trusted machine-local dev container)**: Convenience mode for engineers working against a pre-existing long-running dev container. **Does not claim ephemeral container isolation** (shares the existing dev container's trust domain) and **unconditionally disables verification evidence reuse**. Before every run, ForgeCruise runs bounded `docker inspect` to confirm `State.Running == true` and verify that the clean detached checkout resolves inside a declared `mount_mappings` prefix backed by a live writable (`Type == "bind"`, `RW == true`) container mount with zero symlink escapes. On timeout or cancellation, ForgeCruise executes supervised in-container process-group cleanup (`SIGTERM` -> `SIGKILL` with nonce + start-marker PID-reuse protection and explicit confirmation), then runs host-side `_verify_checkout` tamper verification on passing runs.

#### Host-Computed Verification Diff Manifest (`FORGECRUISE_CHANGED_FILES_FILE`, Schema v1)

To let diff-aware verification scripts run cleanly inside Git-free containers (`docker_run`) as well as `host` and `docker_exec` without exposing `.git`, ForgeCruise computes a deterministic schema v1 JSON diff manifest on the host from pinned commits via hook-disabled NUL `git diff --raw --no-renames --ignore-submodules=none -z` and `git merge-base --all`, writes it atomically outside the tested checkout, exports its path in `FORGECRUISE_CHANGED_FILES_FILE`, and deletes it unconditionally in `finally:`:

```json
{
  "schema_version": 1,
  "complete": true,
  "verify_stage": "dispatch | converge | merge_trial | promotion | cli",
  "verify_profile": "<profile-name-or-null>",
  "target_branch": "<branch-or-null>",
  "merge_base_sha": "<40-hex-or-null>",
  "target_sha": "<40-hex-or-null>",
  "head_sha": "<40-hex-or-null>",
  "tested_tree_oid": "<40-hex-or-null>",
  "source_changes": [{"path": "src/foo.py", "change_kind": "added|modified|deleted"}],
  "target_drift": [{"path": "src/bar.py", "change_kind": "added|modified|deleted"}],
  "tested_tree_diff": [{"path": "src/foo.py", "change_kind": "added|modified|deleted"}]
}
```

- **Separated Diff Views**: `source_changes` reports `merge_base..head` (candidate changes), `target_drift` reports `merge_base..target` (upstream target-branch drift), and `tested_tree_diff` reports `target..tested_tree` (exact diff between `target_sha` and the tested checkout's `tested_tree_oid`, distinguishing direct verification from trial-merge verification).
- **Fail-Closed Consumer Rule (Required)**: Whenever verification runs on a dirty host worktree, non-Git directory, missing `target_sha`, zero or multiple merge-bases, or an unsupported Git status/diff error, ForgeCruise sets `"complete": false` and leaves unprovable diff arrays as `null` (never fabricating `[]`). **Verification scripts must fall back to full verification whenever `FORGECRUISE_CHANGED_FILES_FILE` is unset, absent, unreadable, invalid JSON, `schema_version != 1`, or `complete != true`.**
- **Executor Delivery**:
  - `host`: exports `FORGECRUISE_CHANGED_FILES_FILE=<host_manifest_path>` in sanitized verify env (ephemeral temp path excluded from `verify_env_equivalence_snapshot`).
  - `docker_run`: reserves `/run/fc-meta/changed-files.json` (rejecting overlap with `workdir`, `cache_mounts`, or `extra_ro_mounts`), stages the file `0444` inside a traversable temp dir for non-root UID readability under `--read-only` rootfs, mounts it read-only (`:ro`), and exports `FORGECRUISE_CHANGED_FILES_FILE=/run/fc-meta/changed-files.json` in the `0600` `--env-file` while keeping `<workdir>/.git:ro` masked.
  - `docker_exec`: stages the file in a sibling directory under `verify_scratch_root` validated via `resolve_verified_docker_exec_workdir`, exports the translated container path in the `0600` `--env-file`, removes it unconditionally in `finally:`, and keeps verification reuse disabled.

#### Slot-Scoped Verification Cache Mounts & `FORGECRUISE_VERIFY_SLOT_ID`

To enable safe high-concurrency incremental build caches (CMake, Cargo, Gradle, Bazel, etc.) without concurrent writers colliding in a shared build directory, `GitWorktreeSandbox` leases a deterministic lowest-free non-negative verification slot ID (`0, 1, 2, ...`, bounded by `max_concurrent_verify`) per verification attempt and exports `FORGECRUISE_VERIFY_SLOT_ID` across all executors (`host`, `docker_run`, `docker_exec`), excluding it from `verify_env_equivalence_snapshot` and stripping any spoofed host value:

- **`verify_executor.cache_mounts[].scope` (`shared` | `per_slot`, default `shared`)**:
  - `shared` (default): preserves the legacy host path `<cache_root>/<name>` and byte-identical executor fingerprints.
  - `per_slot`: mounts `<cache_root>/.per-slot/<name>/slot-<id>` (or `<cache_root>/.per-slot/<name>/proj-<project_id>-<state_hash>/slot-<id>` / `ctx-<state_hash>/slot-<id>` when explicit `verify_cache_dir` is shared across projects or workspaces). The reserved `.per-slot/` prefix guarantees zero overlap with `shared` mounts, while every component is validated fail-closed against symlinks and root escapes.
- **Write-Ahead Unconfirmed-Cleanup Slot Quarantine**: Before launching `docker run`, `DockerRunVerifyExecutor` persists a `0600` marker outside the container mount at `<per_slot_base>/.slot-<id>.quarantined.json` (`container_name`, `nonce`, `slot_id`), clearing it only on normal exit or confirmed container absence (`docker rm -f` + `docker inspect`). If cleanup is unconfirmed (or the process is killed), subsequent runs—including fresh `forgecruise run once` invocations—fail closed until `docker inspect` confirms container absence (automatically clearing stale markers once confirmed absent; otherwise recover with `docker rm -f <container_name>`). `forgecruise doctor` probes `per_slot` mounts (`slot-0` and quarantine markers) read-only without mutating disk.

#### Example 1: Reproducible Ephemeral `docker_run` (C++/CMake Toolchain)

```yaml
# projects/cpp-core/config.yaml (tracked in Git)
project_name: cpp-core
default_branch: main
default_verify_cmd: "cmake -S . -B /cache/build -G Ninja && cmake --build /cache/build && ctest --test-dir /cache/build --output-on-failure"
verify_executor:
  mode: docker_run
  image: ghcr.io/example/cpp-cmake-toolchain@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  workdir: /work
  network: none                       # none | bridge
  read_only_rootfs: true
  tmpfs_size_mb: 1024
  cache_mounts:
    - name: ccache
      target: /cache/ccache
      scope: shared                   # default: shared across concurrent slots
    - name: cmake-build
      target: /cache/build
      scope: per_slot                 # isolated per concurrent verification slot
  shell: /bin/bash
```

```yaml
# .forgecruise/local.yaml (gitignored, optional machine-local overlay)
worktree_root: /srv/workspace/fc-worktrees
verify_executor:
  user: "1000:1000"                   # defaults to host uid:gid when omitted
  extra_ro_mounts:
    - host_path: /opt/local-certs
      container_path: /ro/certs
```

#### Example 2: Machine-Local Trusted Dev Container `docker_exec` (Python / C++ Toolchain)

```yaml
# .forgecruise/local.yaml (gitignored; never committed to Git)
worktree_root: /srv/workspace/fc-worktrees
verify_executor:
  mode: docker_exec
  container: dev-toolchain-box
  mount_mappings:
    - host_prefix: /srv/workspace
      container_prefix: /workspace
  shell: /bin/bash
  entrypoint_prefix:
    - /usr/bin/env
    - "--"
  user: "1000:1000"                   # explicit -u <uid>:<gid>; defaults to host uid:gid
```

Run `forgecruise doctor` (read-only; never pulls images or mutates directories) to validate Docker daemon reachability, local image presence (`docker_run`), running container liveness (`docker_exec`), live `Mounts` alignment with `mount_mappings` and `verify_scratch_root` (plus `worktrees_dir` when `sandbox: git`), and the trust-boundary summary.

---

## CLI Command Reference

Top-level `forgecruise --help` organizes commands progressively across three panels: **Core Solo (Zero-Config)** (`L0`), **Spec & Quality Workflow (`L1–L2`)**, and **Multi-Project & Team (`L3–L4`)**.

### Core Solo — Zero-Config Local Execution (L0)

Run directly inside any existing Git repository with zero `.forgecruise/` config files. State is stored outside the repo under `~/.local/state/forgecruise/repos/<sha256(git_common_dir)[:16]>/` (override via `FORGECRUISE_SOLO_STATE_DIR`):

```bash
# Run an isolated, verified solo task (GOAL and --file are mutually exclusive; --file never auto-executes embedded commands)
forgecruise do "<goal>" \
  [--file <path>] \
  [--allow <rel-path>]... \
  [--authorize-protected <rel-path>]... \
  [--protect <rel-path>]... \
  [--verify "<cmd>" | --no-verify] \
  [--agent codex|antigravity|agy|mock] \
  [--reviewer codex|antigravity|agy|mock] \
  [--model <id>] [--effort low|medium|high] \
  [--rounds 2] [--timeout <sec>] [--branch <local-branch>] \
  [--trust-repo] [--path <repo-dir>] [--json]

# Reconcile interrupted tasks via Git truth and list active (or --all) solo tasks
forgecruise tasks [--all] [--path <repo-dir>] [--json]

# Inspect deterministic pinned base_sha..head_sha patch (--binary --full-index) or --stat summary
forgecruise diff <SOLO-ID> [--stat] [--path <repo-dir>]

# Fail-closed zero-drift ff-only landing onto local base_branch (explicit task ID required; rejects SIMULATED)
forgecruise merge <SOLO-ID> [--accept-unverified] [--path <repo-dir>] [--json]

# Safely discard a non-active solo worktree, temp branch, and isolated cache (--force required for manual edits)
forgecruise drop <SOLO-ID> [--force] [--path <repo-dir>] [--json]
```

Key L0 CLI & Trust Guarantees:
- **Activity-based timeouts & optional `--timeout` total budget**: Solo shares the two-layer timeout model—activity-based idle watchdogs (`agent_idle_timeout_sec: 1200s`, `verify_idle_timeout_sec: 1800s`; `0` disables) paired with generous finite per-stage ceilings (`coding: 14400s`, `review: 7200s`, `verify: 7200s`, clamped up to `86400s`). There is **no default `3600s` outer wall-clock choke**: omitting `--timeout` runs stages against their own idle watchdogs and ceilings and renders elapsed-only `stderr` heartbeats (`elapsed=12s`), while passing `--timeout <sec>` clamps each stage ceiling to `min(stage_ceiling, remaining_total)` and renders a countdown (`elapsed=12s/120s (rem 108s)`). Verification timeouts use typed `timed_out` signals (never inferring from raw exit code `124`), preserve exact `idle` / `ceiling` / `total_budget` reasons in attention diagnostics, and finish in `needs_attention` without spending Auto-Fix rounds.
- **Strict `--json` stdout discipline**: Startup summaries, Trust Gate prompts, and independent `stderr` progress heartbeats (`[solo] SOLO-001 | stage=... | elapsed=... | changed=...`) write exclusively to `stderr`; `--json` emits strictly one redacted JSON object on `stdout` across both success and error paths.
- **Separate path & tamper guards**: `--allow` narrows editable scope but **never** bypasses `protected_paths` (`.github/`, `.forgecruise/`) or existing-test / verification-control tamper guards (`pyproject.toml`, `pytest.ini`, `conftest.py`, `package.json`, `Makefile`, `vitest.config.*`, `jest.config.*`). Use `--authorize-protected <path>` explicitly when intentional edits to those files are required.
- **Trust Gate & `trust.json`**: Repo-sourced verify commands and auto-approving providers (`agy`) prompt on interactive TTY (`[y]es / [a]lways / [N]o`) and fail closed (`error_code: "trust_required"`) in non-TTY/CI unless `--trust-repo` is passed or a matching config fingerprint exists in out-of-repo `trust.json`.
- **Real-Runner Smoke Benchmark Checklist (`codex` 0.178+ / `agy`)**: Never equate `--agent mock` or fake-CLI test timings with live model convergence. To qualify a real runner environment:
  1. Confirm `forgecruise doctor --json` and capability probing (`codex exec --help` advertising coding flag `--approve-for-me` on `0.178+`—or `--full-auto` on legacy `0.105–0.177`—separately from read-only review `--sandbox read-only` plus probed optional flags, or `agy --version` `1.6.x` / `agy --help`).
  2. Run a scoped real-runner `forgecruise do "..." --agent codex --trust-repo --json` (and separately with `--agent agy --trust-repo --json`) against a local repo with real unit tests; record observed `duration_ms`, `review_rounds`, `autofix_rounds`, `added_test_files`, and final `status`.
  3. Inspect `forgecruise diff <ID> --stat`, land with `forgecruise merge <ID> --json`, and confirm zero working-tree or worktree residuals.

### Workspace Setup, Multi-Repo Onboarding & Health (L1–L4)

```bash
forgecruise init [--path .] [--name my-service] [--default-branch main] [--pr-template] [--json]
forgecruise workspace init [--path .] [--projects-dir projects] \
  [--runner mock|codex|antigravity] [--host local|github] [--docs/--no-docs] \
  [--app-id <id> --installation-id <id>] [--bot-name "forgecruise-bot[bot]"] \
  [--bot-email "bot@example.com"] [--private-key-path ~/.config/forgecruise/bot.pem] [--json]
forgecruise project list [--path .] [--json]
forgecruise project add <id> --repo-url <url> [--default-branch main] [--setup-cmd "..."] [--verify-cmd "..."] [--sync] [--json]
forgecruise project sync <id> [--skip-setup] [--no-fetch] [--path .] [--repo <dir>] [--json]
forgecruise doctor [--path .] [--project <id>] [--repo <dir>] [--verify-bot] [--json]
```

> **`forgecruise doctor --json` runner readiness fields**: Top-level `codex_available` and `antigravity_available` indicate CLI binary discovery on `PATH` only. Role-level CLI compatibility lives under `runner_capabilities.<runner>`: `available` indicates coding flag readiness (`--approve-for-me` on Codex `0.178+`, `--full-auto` on legacy `0.105–0.177`, or `--dangerously-skip-permissions` on `agy 1.6.x`) and `supports_readonly_review` indicates read-only review flag readiness (`--sandbox read-only` on Codex or `--sandbox` on `agy 1.6.x`, plus probed optional flags). These are bounded offline `--version`/`--help` flag probes, not live authentication checks.

### GitHub App Bot Setup & Verification

```bash
# One-step setup: persist github_app into workspace.yaml or config.yaml, install chmod 600 key, and verify
forgecruise bot setup --app-id <id> --installation-id <id> \
  [--bot-name "forgecruise-bot[bot]"] [--bot-email "bot@example.com"] \
  [--key-file /path/to/app.pem | --from-env | --stdin] \
  [--dest ~/.config/forgecruise/bot.pem] [--force] [--verify/--no-verify] \
  [--path .] [--project <id>] [--json]

# Verify token minting and repository permissions
forgecruise bot verify [--path .] [--project <id>] [--json]
```

> All `spec`, `run`, `pr`, `harness`, `lesson`, `bot`, and `serve` commands accept `--project <id>` (`-p`) when operating inside a multi-project workspace. Execution commands (`run`, `pr`, `project sync`, `doctor`, `serve`) also accept `--repo <dir>` to override the target repository path.

### Spec Contract Authoring, Integration Branches & Entry Gates

```bash
forgecruise spec list [--owner <handle|me>] [--target-branch <branch>] [--path .] [--json]
forgecruise spec show <ID> [--path .] [--json]
forgecruise spec new <feat|fix|refactor|perf> <slug> \
  [--title "..."] [--target-branch main] [--base-branch main] [--depends-on FIX-001] \
  [--allowed-path forgecruise/api/] [--owner <handle|me>] [--reviewer <handle>] \
  [--dispatch-mode local|shared|any] [--id <SPEC-ID> | --scope <TOKEN>] \
  [--spec-review/--no-spec-review] [--json]
forgecruise spec retarget <ID...> --target-branch <branch> [--base-branch main] [--path .] [--json]
forgecruise spec promote <source-branch> --into <target-branch> \
  [--merge-strategy squash|merge|rebase] [--base-sync trial_merge|merge_base|none] \
  [--id <SPEC-ID> | --scope <TOKEN>] [--owner <handle|me>] \
  [--integration-review/--no-integration-review] [--ready] [--path .] [--json]
forgecruise spec check <ID> [--path .] [--json]
forgecruise spec ready <ID> [--path .] [--json]
forgecruise spec approve <ID> [--path .] [--json]
forgecruise spec claim <ID> [--ade-provider orca] [--workspace-ref <ref>] [--session-ref <id>] [--path .] [--project <id>] [--json]
```

### ADE-Agnostic Atomic CLI Primitives & Automation Precheck

Drive individual deterministic control-plane stages from interactive ADE sessions (Orca, Cursor, Claude Code, Codex) or zero-token scheduled automations:

```bash
# Deterministic path boundary guard (exit 0 clean, 1 violation)
forgecruise check paths <ID> --worktree <dir> [--base-sha <sha>] [--path .] [--project <id>] [--json]

# Deterministic sanitized verification command (exit 0 pass, 1 fail)
forgecruise verify <ID> --worktree <dir> [--stage dispatch|converge] [--cmd "..."] [--path .] [--project <id>] [--json]

# Epistemically isolated 0-lessons review with read-only worktree check (exit 0 pass, 1 blocking findings)
forgecruise review <ID> --worktree <dir> [--base-sha <sha>] [--runner mock|codex|antigravity] [--round 0] [--path .] [--project <id>] [--json]

# Path-guarded commit, Bot PR creation/update, and fc/state ready_for_converge handoff
forgecruise pr handoff <ID> --worktree <dir> [--base-sha <sha>] [--message "..."] \
  [--coding-ms 0] [--review-ms 0] [--rounds 0] [--reviewed-head-sha <sha>] \
  [--ade-provider orca] [--workspace-ref <ref>] [--session-ref <id>] [--path .] [--project <id>] [--json]

# Zero-token, side-effect-free readiness probe (exit 0 actionable work exists, 1 idle)
forgecruise run precheck [--role all|dispatch|converge] [--owner <handle|me>] [--all-projects] [--path .] [--project <id>] [--json]
```

Example zero-token Orca Automation registration:

```bash
orca-ide automations create \
  --name forgecruise-dispatch \
  --precheck "forgecruise run precheck --role dispatch --owner me --all-projects" \
  --command "forgecruise run once --role dispatch --owner me --all-projects"
```

### Autonomous Execution, Multi-Project Daemon & Recovery

```bash
# Single-project or single-repo execution (protected by single-writer ProcessFileLock on <state_dir>/orchestrator.lock)
forgecruise run once [--spec <ID>] [--drain] [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]
forgecruise run daemon [--interval 5] [--max-cycles 10] [--role all|dispatch|converge] [--owner <handle|me>] [--webhook-listen <host:port>] [--path .] [--json]

# Drain an entire multi-wave parallel + dependent Spec DAG to completion in one batch invocation
forgecruise run once --drain [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]

# Multi-project shared-host or laptop daemon across all registered projects in workspace.yaml
forgecruise run once --all-projects [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]
forgecruise run daemon --all-projects [--interval 5] [--max-cycles 10] [--role all|dispatch|converge] [--owner <handle|me>] [--webhook-listen <host:port>] [--path .] [--json]

forgecruise run status [--path .] [--json]
forgecruise run approve-boundary <ID> --sha <FULL_SHA> [--run-id <RUN_ID>] \
  [--expected-pause-digest <sha256:...>] [--actor <ACTOR>] [--request-id <ID>] \
  [--wait <SEC>] [--path .] [--project <id>] [--json]
forgecruise run hold <ID> --reason <TEXT> [--actor <ACTOR>] [--request-id <ID>] \
  [--wait <SEC>] [--path .] [--project <id>] [--json]
forgecruise run unhold <ID> [--actor <ACTOR>] [--request-id <ID>] \
  [--wait <SEC>] [--path .] [--project <id>] [--json]
forgecruise run set-verify-profile <ID> --profile <NAME> [--actor <ACTOR>] [--request-id <ID>] \
  [--wait <SEC>] [--path .] [--project <id>] [--json]
forgecruise run retry <ID> [--path .] [--json]
forgecruise run abort <ID> [--path .] [--json]
```

> **`run approve-boundary` guarantees**: Must run on the owner host retaining the paused worktree and SQLite evidence, requires the full 40-character commit SHA (`--sha`), optionally pins `--expected-pause-digest` against `BoundaryPauseSummary.pause_digest` (computed deterministically over SQLite's full unredacted `run.boundary_check` offending paths, covering both pre-PR and post-PR pauses), enforces `control_policy.boundary_approvers` via `--actor`, replays existing `(kind, spec_id, request_id)` intents idempotently when `--request-id` is supplied (never resurrecting failed/expired intents), records a content-addressed `BoundaryApprovalGrant` pinned to `(run_id, base_sha, head_sha, spec_sha, policy_digest, approved_entries)` with zero `spec.md` mutation, fails closed if any waived path is later modified, refuses all non-waivable integrity failures (`spec_tampered`, `symlink_escape`, `untrusted_ignored_input`, etc.), emits `run.boundary_approved` (with `actor` and `request_id`) over `/api/events` SSE, and never transfers across Promotion Specs.
>
> **Orthogonal `run hold` / `run unhold`**: Persists hold state solely in SQLite v8 `spec_controls` (`held`, `hold_reason`, `held_by`, `updated_at`), emits `run.held` / `run.unheld`, and gates `MergeQueue.land()` inside the target-branch lock strictly before `RunPhase.MERGING` and `cleanup_worktrees()` (pausing cleanly at `awaiting_pr_approval` with `reason_code="spec_held"`, retaining the worktree, and preserving verified evidence so `verify -> hold -> unhold -> approve` lands directly with zero re-verification). External merges remain honestly recorded and atomically clear hold at `MERGED`; any `HOLD` intent drained after merge marks cleanly as failed (`already_merged`).
>
> **Monotonic `run set-verify-profile`**: Enforces `control_policy.profile_escalators`, validates target profile existence and non-empty `converge_verify_cmd`/`default_verify_cmd`, checks strict upward `VerifyProfileRule.rank` progression (`target.rank > baseline_rank` against the stronger of the branch-matching rule and active `forced_verify_profile`, with same-name idempotent no-op and fail-closed rejection on equal-rank different names, downgrades, or deleted/commandless active profiles), persists `forced_verify_profile` and emits `run.verify_profile_escalated` in one SQLite transaction, and executes distinct `(spec.verify_cmd, escalated_profile_cmd)` as **two independently supervised commands** under a shared `max(spec_timeout, profile_timeout)` deadline (never shell-wrapping in `(...) && (...)`). Active `forced_verify_profile` and the ordered command tuple are hashed directly into `resolve_verify_profile` / `verification_fingerprint` to automatically invalidate stale evidence across reuse, in-flight verification, `hold -> escalate -> unhold`, and pre-cleanup `MergeQueue.land()` checks. Standalone `forgecruise verify` remains strictly DB-free.
>
> **Machine-Local `webhook_trigger` Wakeup Hints & Owner-Aware `notifications`**: Configured strictly in gitignored `.forgecruise/local.yaml` (never in tracked configs). `webhook_trigger` (optionally overridden via `--webhook-listen <host:port>`) verifies raw-byte signatures and wakeable events across GitHub, GitLab, Bitbucket Server (`pr:*`/`repo:*`; `pr:comment` excluded), and Bitbucket Cloud, then extracts `file://`-safe `WebhookWakeupHint` repository hints (stripping credentials and normalizing ports and `/scm/` prefixes) so `--all-projects` daemons fetch and tick matched project(s) immediately while keeping periodic full-workspace scans on an independent monotonic clock, retaining stall timers for unsampled quiet projects, draining global `control_intents` on every tick, and collapsing malformed JSON, ambiguity, partial mismatches, or cap-64 overflow cleanly to a full-workspace tick. Outbound `notifications` (`WebhookSink` HTTP JSON and `CommandSink` stdin JSON) include optional sanitized `"spec_owner"` (resolved per-event from SQLite `specs_index`, degrading cleanly to `null` when missing or on lookup error) so external routers can direct alerts to the owning engineer without embedding team directories in ForgeCruise (`OrcaBotSink` routing is unchanged).
>
For Type B and C, place the controller-owned `ReplayEvaluationPlan` JSON at
`<state_dir>/research/plans/<evaluation_plan_sha>.json` before dispatch. Serialize the
full plan with `json.dumps(dataclasses.asdict(plan))` and pin `plan.compute_seal_sha()`
in the Spec. Keep the file and its holdout labels out of worker mounts. The controller
checks the seal before use and sends only the public plan to search workers.

> **Trust-Split `research_policy` & `control_policy` Research Actors**: Tracked `.forgecruise/config.yaml` / `.forgecruise/workspace.yaml` may configure `research_policy` (`enabled`, `allowed_backends`, `max_budget`, `require_isolated_for_untrusted`, `experiments_docs_subdir`, `adr_docs_subdir`) and `control_policy` (`research_deciders`, `research_operators`, enforcing `require_actor` fail-closed semantics and rejecting `approval_policy.bot_accounts`). Machine-local execution bindings (`research_policy.backend_bindings`) and external docs base override (`research_policy.experiments_docs_root`) are strictly `local.yaml`-only and rejected in tracked configs. Append-only experiment/ADR docs default to the external control-plane root and never overlap the ForgeCruise tool checkout, worktrees, or `.forgecruise/state/`.
>
> **Registered Research Adapters, Multi-Worker Accounting & `doctor` Readiness**: `forgecruise/factory.py` registers `local_process`, `container`, `autoresearch`, `openevolve`, `shinkaevolve`, and `discovery` adapters resolved strictly from `local.yaml` `research_policy.backend_bindings` (aliased names may set `resource_limits.adapter`). Evolutionary adapters (`openevolve`, `shinkaevolve`) require reviewed preset pins (`resource_limits.preset` + 64-hex `preset_sha256`), reject arbitrary overrides or unmanaged child schedulers, and charge aggregate concurrent workers together against the attempt's reserved `parallelism` ceiling. `discovery` enforces Type A read-only execution, verified citation normalization, `finalist_patch_sha is None`, and default-denied egress (`--network none` / `isolated_container`). For all Type B/C research, both the search backend and paired confirmation replay `VerifyExecutor` are isolation-qualified fail-closed before dispatch, and an attempt's absolute `deadline_at` strictly dominates `PROMOTE-018` idle-timeout extensions. When `research_policy.enabled: true`, `forgecruise doctor` (Rich table and `--json`, zero overhead when disabled) validates configured bindings (binary/`@sha256:` image digest pin, isolation & paired replay capability match, `policy_sha` consistency, non-world-writable permissions) and external `experiments_docs_root` accessibility via `resolve_research_docs_paths`.

Container research adapters use the same machine-local `verify_executor.docker_bin` as `doctor`. For evolutionary runners, the largest worker count declared in `resource_limits.max_workers`, `resource_limits.parallelism` or fixed worker flags must fit the reservation. When a Spec omits the trial count, a positive `research_policy.max_budget.trials` still limits the run.

Example machine-local `.forgecruise/local.yaml` research bindings:

```yaml
research_policy:
  experiments_docs_root: /abs/path/to/external-research-docs
  backend_bindings:
    autoresearch:
      isolation_mode: isolated_container
      image_digest: ghcr.io/example/autoresearch@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
      fixed_argv: ["python3", "/opt/autoresearch/run.py"]
      resource_limits:
        cpus: "4"
        memory: "8g"
        pids_limit: 256
    openevolve:
      isolation_mode: isolated_container
      image_digest: ghcr.io/example/openevolve@sha256:fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210
      fixed_argv: ["openevolve-run.py"]
      resource_limits:
        preset: reviewed/openevolve-v1.yaml
        preset_sha256: 1111111111111111111111111111111111111111111111111111111111111111
        max_workers: 4
    discovery:
      isolation_mode: isolated_container
      image_digest: ghcr.io/example/scholar-readonly@sha256:2222222222222222222222222222222222222222222222222222222222222222
      fixed_argv: ["scholar-cli", "--readonly"]
```

### Pull Request Approval Gate

```bash
forgecruise pr approve <ID> [--approver alice] [--path .] [--json]
```

### Opt-In Research Lane (`research`)

```bash
# Compute trusted policy_sha for a backend from tracked research_policy + local.yaml binding
forgecruise research policy-sha <BACKEND> [--path .] [--project <id>] [--json]

# Read-only status of attempts, audit verdict, budget ledger, and decisions
forgecruise research show <ID> [--path .] [--project <id>] [--json]

# Strictly non-mutating preview computing rendered artifacts, reserved Spec ID, revision, and decision_sha
forgecruise research preview <ID> --action rewrite|drop|defer \
  [--to feat|fix|perf|refactor|spike] [--reason "<TEXT>"] [--adr] \
  [--path .] [--project <id>] [--json]

# Confirmed cancellation bound to (attempt_id, epoch) (honors control_policy.research_operators)
forgecruise research cancel <ID> [--attempt <ATTEMPT_ID>] [--epoch <N>] [--reason "<TEXT>"] \
  [--actor <ACTOR>] [--request-id <ID>] [--wait <SEC>] [--path .] [--project <id>] [--json]

# Commit & materialize a pinned synthesis decision (honors control_policy.research_deciders)
# DROP supports both audited Gate #5 attempts and infra-aborted circuit-breaker attempts once no live job exists.
# DEFER settles atomically in SQLite with zero outbox rows; PROMOTE fails closed until FEAT-087.
forgecruise research decide <ID> --action rewrite|drop|defer [--to feat|fix|perf|refactor|spike] \
  --revision <N> --decision-sha <SHA> [--reason "<TEXT>"] [--adr] \
  [--actor <ACTOR>] [--request-id <ID>] [--wait <SEC>] [--path .] [--project <id>] [--json]
```

### Harness Telemetry, Offline Review Eval & Lessons

```bash
forgecruise harness report [--path .] [--json]
forgecruise harness diagnose [--path .] [--json]
forgecruise harness eval --suite <path> [--runner mock|codex|antigravity] [--model <id>] \
  [--effort <level>] [--policy-profile <label>] [--case <case-id>]... \
  [--out <report.json>] [--baseline <report.json>] [--path .] [--project <id>] [--json]

forgecruise lesson list [--status active|candidate|deprecated|archived] [--path .] [--json]
forgecruise lesson stats [--owner <handle|me>] [--path .] [--project <id>] [--json]
forgecruise lesson audit [--owner <handle|me>] [--path .] [--project <id>] [--json]
forgecruise lesson distill [--run run-001] [--path .] [--project <id>] [--json]
forgecruise lesson activate <LES-ID> [--path .] [--project <id>] [--json]
forgecruise lesson deprecate <LES-ID> [--path .] [--project <id>] [--json]
forgecruise lesson validate <LES-ID> [--path .] [--project <id>] [--json]
forgecruise lesson promote <LES-ID> --to "<guardrail-ref>" [--path .] [--project <id>] [--json]
forgecruise lesson supersede <OLD-ID...> --by <NEW-ID> [--activate-new/--no-activate-new] [--path .] [--project <id>] [--json]
forgecruise lesson archive <LES-ID> [--path .] [--project <id>] [--json]

# Opt-in decoupled read-only LessonCurator gardening pass inside the ops self-evolve loop
python scripts/self_evolve_loop.py --workspace-path . --engine-repo /path/to/forgecruise \
  --garden-lessons [--garden-interval 86400] [--min-merges-for-garden 5] [--force-garden] \
  [--no-auto-propose] [--dry-run] [--json]
```

`forgecruise lesson distill` filters out `refuted_by_verifier` and `downgraded_out_of_scope` findings before selecting the primary blocker. It skips partial clones and redacts complete local-commit `--numstat -z` records before formatting a bounded, unverified summary. Hooks, external diffs and text conversion are disabled. `scripts/self_evolve_loop.py --garden-lessons` runs the read-only `LessonCurator` with an independent bounded checkpoint (`.forgecruise/state/self_evolve/garden_state.json`, <= 32 KiB). Per-project `garden_errors` leave completed evaluations on cooldown. Lesson bodies stay isolated from `SubprocessHarnessEvaluator` and `AgentRunner.run_review`.

`forgecruise harness eval` runs blinded, 0-Lessons reviews in temporary repositories pinned to the suite’s Git refs. Standalone runs default to `mock`. In a workspace, same-backend verifiers inherit `--model` and `--effort` unless explicitly configured. Invalid configuration, ambiguous project selection, and `orca` exit with code `2`. Empty suites, blank `--case` values, and metric regressions against `--baseline` exit with code `1`. Top-level `forgecruise review <ID> --worktree <dir>` remains dedicated to live worktree review.

> **`harness diagnose --json` & `GET /api/harness` parity**: Both surfaces emit the same read-only `HarnessSnapshot` schema containing `telemetry`, `clusters`, `suggestions`, `lessons`, and `lesson_health` (`LessonHealthSummary` badges in the Web Console's `Harness` view). Each `FailureCluster` carries local structured step outcome counts (`occurrence_count`, `affected_attempts`), delivery recovery counts (`affected_deliveries` vs. `merged_deliveries`—explicitly distinct from underlying defect resolution, with percentages omitted whenever denominators are absent or zero), honest measured effort (`measured_ms` over `measured_count` steps with `duration_measured: true`, displayed as `Unmeasured` when `measured_count == 0`), and bounded redacted `latest_evidence` items (`run_id`, `spec_id`, `project_id`, `step_kind`, `outcome_code`, `summary`, `excerpt`) powering direct failing-attempt drill-down into `Runs` in the read-only Web Console.

### Read-Only Web Engineering Console Server

```bash
# Serve single-repo or single-project (`-p <id>`)
forgecruise serve --host 127.0.0.1 --port 8787
forgecruise serve --path /path/to/engineering-specs -p my-service --port 8787

# Serve multi-project Team Console across all projects in workspace.yaml (read-only GET + SSE)
# Supports GET /api/projects and ?project=<id>&owner=<handle> filtering across Specs, Runs, Harness
forgecruise serve --path /path/to/engineering-specs --host 0.0.0.0 --port 8787

# Spin up an isolated temporary repository pre-populated across all states
forgecruise serve --demo-workspace --port 8787
```


## Upgrade from the monolithic engine

Stop old workers before upgrading and back up the runtime database together with its WAL.
Finish outstanding local simulated PRs first. Local PRs and statuses now live in
`local_host.db` and are not imported from the old runtime tables. Open the upgraded
writer before serving the read-only API to migrate the runtime database to schema v3.
Retry pending approvals without verification fingerprints to review the current contract.

Remove all `poc_*` settings. The host PoC gate was removed and those keys are rejected.
Move model settings to `coding_model`, `review_model`, `converge_model` and
`review_policy.skeptic_verifier_model`. Replace `FORGECRUISE_ANTIGRAVITY_MODEL`
with `FORGECRUISE_CODING_MODEL`. Move Orca coding model and effort to the top
level and remove Orca review settings. Choose a headless reviewer for Orca coding.
