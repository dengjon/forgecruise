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
coding_timeout_sec: 1800
review_timeout_sec: 900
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

Keep Orca settings machine-local in gitignored `.forgecruise/local.yaml` so shared repositories stay 100% ADE-free. Recommended Hybrid Approach A pairs visible Orca Coding/Auto-Fix sessions with a decoupled headless OS-sandboxed `review_runner`:

```yaml
# .forgecruise/local.yaml (gitignored)
sandbox: orca                    # git | orca (env: FORGECRUISE_SANDBOX)
runner: orca                     # mock | codex | antigravity | orca
review_runner: antigravity       # headless OS-sandboxed reviewer (env: FORGECRUISE_REVIEW_RUNNER)
review_antigravity_model: null   # optional model override for headless Antigravity review
orca:
  cli_bin: null                  # auto-resolves ORCA_CLI_COMMAND -> orca-dev -> orca-ide (Linux) -> orca
  repo_selector: null            # optional explicit Orca repo selector (auto-matched/registered by default)
  coding_agent: antigravity      # Orca agent id for coding/auto-fix
  coding_model: null
  coding_effort: null
  surface: chat                  # chat | terminal (chat preserves session_ref across Auto-Fix)
  review_agent: null             # fallback when runner=orca is also used for review
  review_model: null
  review_effort: null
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
| `protected_paths` | `["tests/", ".github/", ".forgecruise/"]` | Repository prefixes blocked unless explicitly listed in a Spec's `authorized_protected_paths`. |
| `setup_cmd` | `null` | Optional language-agnostic shell command run by `project sync` or initial managed clone. |
| `default_verify_cmd` | `"pytest -q"` | Shell command run by the control plane during `verifying` when `spec.verify_cmd` is `null`. |
| `prepend_worktree_pythonpath` | `false` | Prepend active worktree path to `PYTHONPATH` during `verify_cmd` (essential for Python self-hosting). |
| `max_concurrent_runs` | `2` | Maximum simultaneous active Specs executed concurrently in the persistent event-driven worker pool (`1`–`32`; also caps global concurrency in `WorkspaceDaemon`). |
| `max_concurrent_verify` | `null` | Optional semaphore capping simultaneous `verify_cmd` executions across parallel workers (`1`–`32`; unlimited when `null`). |
| `max_concurrent_agent_calls` | `null` | Optional semaphore capping simultaneous coding/review agent invocations across parallel workers (`1`–`64`; unlimited when `null`). |
| `path_overlap_policy` | `"defer"` | Conflict-avoidance policy for concurrent Specs targeting the same branch: `defer` (hold overlapping `allowed_paths` and backfill free slots with disjoint Specs) or `allow`. |
| `merge_freshness_policy` | `"trial_merge_verify"` | Per-branch Merge Queue freshness policy when `target_branch` advances before merge: `trial_merge_verify` (re-verify against updated target tip) or `merge_if_clean`. |
| `shutdown_grace_sec` | `60` | Graceful shutdown wait budget in seconds on first `SIGINT`/`SIGTERM` for in-flight runs to finish (`0`–`3600`; a second signal forces immediate exit). |
| `max_autofix_rounds` | `2` | Maximum Auto-Fix repair iterations before tripping `circuit_breaker_tripped`. |
| `coding_timeout_sec` | `1800` | Per-invocation coding agent timeout in seconds (`30`–`7200`; env: `FORGECRUISE_CODING_TIMEOUT_SEC`). |
| `review_timeout_sec` | `900` | Per-invocation independent review timeout in seconds (`30`–`7200`; env: `FORGECRUISE_REVIEW_TIMEOUT_SEC`). |
| `max_coding_continuations` | `2` | Progress-aware coding continuations allowed after timeout when worktree diff advances (`0`–`5`; env: `FORGECRUISE_MAX_CODING_CONTINUATIONS`). |
| `spec_dir` | `"specs"` | Control-root-relative directory containing `active/`, `archive/`, and `lessons/`. |
| `sandbox` | `"git"` | Isolated worktree backend: `git` or `orca` (env: `FORGECRUISE_SANDBOX`). |
| `runner` | `"mock"` | Agent execution backend: `mock`, `codex`, `antigravity`, or `orca` (env: `FORGECRUISE_RUNNER`). |
| `review_runner` | `null` | Optional dedicated runner for Independent Review (e.g. headless `antigravity` or `codex` when `runner: orca`; env: `FORGECRUISE_REVIEW_RUNNER`). |
| `review_antigravity_model` | `null` | Optional model override when `review_runner` is `antigravity`. |
| `orca` | `null` | Optional `OrcaConfig` block (`cli_bin`, `coding_agent`, `surface`, `setup_policy`, `turn_timeout_sec`, `auto_register_repo`, etc.). |
| `host` | `"local"` | Pull Request backend: `local`, `github`, `gitlab`, or `bitbucket`. |
| `host_auth` | `null` | Structured auth settings for GitLab / Bitbucket (`provider`, `flavor`, `api_base_url`, `token_env`, `token_file`, `human_token_env`). |
| `worker_role` | `"all"` | Stage ownership: `all`, `dispatch` (local inner loop), or `converge` (shared outer loop); env: `FORGECRUISE_WORKER_ROLE`. |
| `handoff_mode` | `"none"` | Cross-machine coordination transport: `none` or `git_state` (`fc/state` orphan branch); env: `FORGECRUISE_HANDOFF_MODE`. |
| `handoff_branch` | `"fc/state"` | Orphan branch used by `GitStateChannel` to persist handoff envelopes. |
| `pr_creation_mode` | `"local_bot"` | Whether PRs are opened during local Dispatch (`local_bot`) or by the shared server (`shared_bot`). |
| `default_dispatch_mode` | `"any"` | Default Spec routing preference (`local`, `shared`, or `any`). |
| `dispatch_verify_cmd` | `null` | Optional fast verification command used during local Dispatch rounds. |
| `converge_verify_cmd` | `null` | Optional thorough verification command used during shared Converge rounds. |
| `converge_runner` | `null` | Optional dedicated runner override for shared Converge review/autofix. |
| `default_merge_strategy` | `"squash"` | Default merge strategy (`squash`, `merge`, `rebase`) for standard Specs. |
| `default_promotion_merge_strategy` | `"merge"` | Default merge strategy for Promotion Specs (`promote_from`). |
| `owner_filter` | `null` | Default owner handle filter (env: `FORGECRUISE_OWNER`). |
| `host_id` | `null` | Explicit machine identifier recorded in `fc/state` envelopes and runs (env: `FORGECRUISE_HOST_ID`). |
| `review_policy` | `ReviewPolicyConfig()` | Three-layer Convergent Review settings (frozen-delta scoping, sharding, Skeptic Verifier, and PoC verification gate; layered across `workspace.yaml` -> project `config.yaml` -> `local.yaml`). |

### Convergent Review Policy (`review_policy`)

Configure `review_policy` in `.forgecruise/workspace.yaml`, `projects/<id>/config.yaml`, single-repo `.forgecruise/config.yaml`, or `.forgecruise/local.yaml`:

```yaml
review_policy:
  # Layer 1: Frozen-delta scope & monotonic convergence guard
  scope_policy: frozen_delta              # frozen_delta | full
  require_evidence_trace: false           # require evidence_trace or file:line on blocking findings
  enforce_monotonic_convergence: true     # halt stagnant or oscillating review loops early
  max_stagnant_rounds: 1                  # 1..5 consecutive non-decreasing autofix rounds

  # Layer 2: Round-0 diff sharding & independent Skeptic Verifier
  shard_large_diffs: true
  shard_diff_threshold_bytes: 49152       # 8192..524288 bytes
  max_review_shards: 6                    # 1..16
  max_parallel_shards: 3                  # 1..8
  skeptic_verifier_mode: auto             # auto | off | blocking_only | all
  skeptic_verifier_runner: null           # optional runner override (mock | codex | antigravity | orca)
  skeptic_verifier_antigravity_model: null

  # Layer 3: Ephemeral sandbox PoC verification gate ("No Repro, No Block")
  poc_gate_mode: off                      # off | core_paths | blocking_only
  poc_path_globs: ["**"]                  # matched in core_paths mode
  poc_categories: ["correctness", "boundary", "security"]
  poc_inconclusive_policy: keep_blocking  # keep_blocking | downgrade
  poc_timeout_sec: 120                    # 10..600 seconds per PoC execution
  poc_max_findings_per_round: 5           # 1..20 findings audited per round
  poc_test_cmd_template: null             # supports {test_path}; auto-resolves pytest for .py paths
```

| Field | Default | Description |
| --- | --- | --- |
| `scope_policy` | `"frozen_delta"` | Limits Round >= 1 blocking findings to the frozen Issue Ledger and `delta_changed_files` (`frozen_delta` or `full`). |
| `require_evidence_trace` | `false` | Downgrades blocking findings lacking both `evidence_trace` and explicit `file_path:line` citation. |
| `enforce_monotonic_convergence` | `true` | Trips Gate 3 early when blocking counts fail to decrease or findings oscillate across rounds. |
| `max_stagnant_rounds` | `1` | Maximum consecutive Auto-Fix rounds allowed without reducing blocking finding count (`1`–`5`). |
| `shard_large_diffs` | `true` | Splits large Round-0 diffs by module affinity for parallel shard inspection and deterministic deduplication. |
| `shard_diff_threshold_bytes` | `49152` | Byte threshold above which Round-0 diffs shard (`8192`–`524288`). |
| `max_review_shards` / `max_parallel_shards` | `6` / `3` | Upper bounds on Round-0 shard count (`1`–`16`) and concurrent shard workers (`1`–`8`). |
| `skeptic_verifier_mode` | `"auto"` | Controls adversarial false-positive filtering (`auto` skips `MockRunner`, or `off`, `blocking_only`, `all`). |
| `skeptic_verifier_runner` / `skeptic_verifier_antigravity_model` | `null` | Optional dedicated runner and Antigravity model for independent Skeptic Verification. |
| `poc_gate_mode` | `"off"` | Enables Layer 3 ephemeral sandbox PoC execution (`off`, `core_paths`, or `blocking_only`). |
| `poc_path_globs` | `["**"]` | Repository globs selecting files eligible for PoC verification when `poc_gate_mode: core_paths`. |
| `poc_categories` | `["correctness", "boundary", "security"]` | Finding categories eligible for PoC verification. |
| `poc_inconclusive_policy` | `"keep_blocking"` | Handling for syntax/import/collection/timeout PoC errors: `keep_blocking` (safe default) or `downgrade` (strict mode). |
| `poc_timeout_sec` | `120` | Hard per-PoC execution timeout inside the detached scratch worktree (`10`–`600` seconds). |
| `poc_max_findings_per_round` | `5` | Maximum blocking findings verified by PoC execution per review round (`1`–`20`). |
| `poc_test_cmd_template` | `null` | Command template with `{test_path}` placeholder; auto-resolves `$FORGECRUISE_STATE_DIR/venv/bin/pytest -q {test_path}` (or `pytest -q {test_path}`) for `.py` test paths when unset. |

---

## CLI Command Reference

### Workspace Setup, Multi-Repo Onboarding & Health

```bash
forgecruise init [--path .] [--name my-service] [--default-branch main] [--json]
forgecruise workspace init [--path .] [--projects-dir projects] \
  [--runner mock|codex|antigravity] [--host local|github] [--docs/--no-docs] \
  [--app-id <id> --installation-id <id>] [--bot-name "forgecruise-bot[bot]"] \
  [--bot-email "bot@example.com"] [--private-key-path ~/.config/forgecruise/bot.pem] [--json]
forgecruise project list [--path .] [--json]
forgecruise project add <id> --repo-url <url> [--default-branch main] [--setup-cmd "..."] [--verify-cmd "..."] [--sync] [--json]
forgecruise project sync <id> [--skip-setup] [--no-fetch] [--path .] [--repo <dir>] [--json]
forgecruise doctor [--path .] [--project <id>] [--repo <dir>] [--verify-bot] [--json]
```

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
  [--dispatch-mode local|shared|any] [--spec-review/--no-spec-review] [--json]
forgecruise spec retarget <ID...> --target-branch <branch> [--base-branch main] [--path .] [--json]
forgecruise spec promote <source-branch> --into <target-branch> \
  [--merge-strategy squash|merge|rebase] [--base-sync trial_merge|merge_base|none] \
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
forgecruise review <ID> --worktree <dir> [--base-sha <sha>] [--runner mock|codex|antigravity|orca] [--round 0] [--path .] [--project <id>] [--json]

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
forgecruise run daemon [--interval 5] [--max-cycles 10] [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]

# Drain an entire multi-wave parallel + dependent Spec DAG to completion in one batch invocation
forgecruise run once --drain [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]

# Multi-project shared-host or laptop daemon across all registered projects in workspace.yaml
forgecruise run once --all-projects [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]
forgecruise run daemon --all-projects [--interval 5] [--max-cycles 10] [--role all|dispatch|converge] [--owner <handle|me>] [--path .] [--json]

forgecruise run status [--path .] [--json]
forgecruise run retry <ID> [--path .] [--json]
forgecruise run abort <ID> [--path .] [--json]
```

### Pull Request Approval Gate

```bash
forgecruise pr approve <ID> [--approver alice] [--path .] [--json]
```

### Harness Telemetry, Architecture Map & Lessons

```bash
forgecruise harness report [--path .] [--project <id>] [--json]
forgecruise harness diagnose [--path .] [--project <id>] [--json]
forgecruise harness arch [--path .] [--project <id>] [--repo <dir>] [--json]

forgecruise lesson list [--status active|candidate|archived] [--path .] [--json]
forgecruise lesson distill [--run run-001] [--path .] [--json]
forgecruise lesson activate <LES-ID> [--path .] [--json]
forgecruise lesson archive <LES-ID> [--path .] [--json]
```

### Read-Only Web Engineering Console Server

```bash
# Serve single-repo or single-project (`-p <id>`)
forgecruise serve --host 127.0.0.1 --port 8787
forgecruise serve --path /path/to/engineering-specs -p my-service --port 8787

# Serve multi-project Team Console across all projects in workspace.yaml (read-only GET + SSE)
# Supports GET /api/projects, GET /api/architecture, and ?project=<id>&owner=<handle> filtering across Board, Runs, Harness
forgecruise serve --path /path/to/engineering-specs --host 0.0.0.0 --port 8787

# Spin up an isolated temporary repository pre-populated across all states, EvidenceBrief, StructuralDiff & Architecture Map
forgecruise serve --demo-workspace --port 8787
```
