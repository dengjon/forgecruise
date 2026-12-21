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
max_autofix_rounds: 2
runner: antigravity                 # mock | codex | antigravity
host: github                        # local | github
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
| `max_concurrent_runs` | `2` | Maximum simultaneous active runs dispatched per orchestration tick. |
| `max_autofix_rounds` | `2` | Maximum Auto-Fix repair iterations before tripping `circuit_breaker_tripped`. |
| `spec_dir` | `"specs"` | Control-root-relative directory containing `active/`, `archive/`, and `lessons/`. |
| `runner` | `"mock"` | Agent execution backend: `mock`, `codex`, or `antigravity`. |
| `host` | `"local"` | Pull Request backend: `local` (offline Git two-tree squash merge) or `github` (`gh pr`). |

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

### Spec Contract Authoring & Entry Gates

```bash
forgecruise spec list [--path .] [--json]
forgecruise spec show <ID> [--path .] [--json]
forgecruise spec new <feat|fix|refactor|perf> <slug> \
  [--title "..."] [--target-branch main] [--depends-on FIX-001] \
  [--allowed-path forgecruise/api/] [--spec-review/--no-spec-review] [--json]
forgecruise spec check <ID> [--path .] [--json]
forgecruise spec ready <ID> [--path .] [--json]
forgecruise spec approve <ID> [--path .] [--json]
```

### Autonomous Execution & Recovery

```bash
forgecruise run once [--spec <ID>] [--path .] [--json]
forgecruise run daemon [--interval 5] [--max-cycles 10] [--path .] [--json]
forgecruise run status [--path .] [--json]
forgecruise run retry <ID> [--path .] [--json]
forgecruise run abort <ID> [--path .] [--json]
```

### Pull Request Approval Gate

```bash
forgecruise pr approve <ID> [--approver alice] [--path .] [--json]
```

### Harness Telemetry & Lessons

```bash
forgecruise harness report [--path .] [--json]
forgecruise harness diagnose [--path .] [--json]

forgecruise lesson list [--status active|candidate|archived] [--path .] [--json]
forgecruise lesson distill [--run run-001] [--path .] [--json]
forgecruise lesson activate <LES-ID> [--path .] [--json]
forgecruise lesson archive <LES-ID> [--path .] [--json]
```

### Read-Only Web Engineering Console Server

```bash
# Serve current repository
forgecruise serve --host 127.0.0.1 --port 8787

# Spin up an isolated temporary repository pre-populated across all states
forgecruise serve --demo-workspace --port 8787
```
