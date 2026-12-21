# CLI & Configuration Reference

All state-changing actions in ForgeCruise execute through the `forgecruise` CLI, Git commits, and Pull Request reviews. Every CLI command supports `--json` for automation and uses deterministic exit codes:

- `0`: Command succeeded.
- `1`: Validation, lookup, or gate check failed.
- `2`: Usage error or missing/invalid `.forgecruise/config.yaml`.

## Project Configuration (`.forgecruise/config.yaml`)

`forgecruise init` creates `.forgecruise/config.yaml` (safe to commit to Git) and `.forgecruise/state/` (gitignored local SQLite WAL and worktrees):

```yaml
project_name: forgecruise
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
runner: mock          # mock | codex
host: local           # local | github
```

### Configuration Fields

| Field | Default | Description |
| --- | --- | --- |
| `project_name` | `"forgecruise"` | Display name shown in CLI reports and Web Console header. |
| `default_branch` | `"main"` | Default `target_branch` assigned by `forgecruise spec new`. |
| `protected_branches` | `["main", "master", "release/*"]` | Glob patterns requiring human PR approval (`awaiting_pr_approval`) before squash-merge. |
| `protected_paths` | `["tests/", ".github/", ".forgecruise/"]` | Repository prefixes blocked unless explicitly listed in a Spec's `authorized_protected_paths`. |
| `default_verify_cmd` | `"pytest -q"` | Shell command run by the control plane during `verifying` when `spec.verify_cmd` is `null`. |
| `max_concurrent_runs` | `2` | Maximum simultaneous active runs dispatched per orchestration tick. |
| `max_autofix_rounds` | `2` | Maximum Auto-Fix repair iterations before tripping `circuit_breaker_tripped`. |
| `spec_dir` | `"specs"` | Repository-relative directory containing `active/`, `archive/`, and `lessons/`. |
| `runner` | `"mock"` | Agent execution backend: `mock` (offline deterministic) or `codex` (`codex exec --json`). |
| `host` | `"local"` | Pull Request backend: `local` (offline Git two-tree squash merge) or `github` (`gh pr`). |

---

## CLI Command Reference

### Workspace Setup & Health

```bash
forgecruise init [--path .] [--name my-service] [--default-branch main] [--json]
forgecruise doctor [--path .] [--json]
```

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
