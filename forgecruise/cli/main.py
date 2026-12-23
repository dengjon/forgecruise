"""Typer + Rich CLI for ForgeCruise supporting single-repo and multi-project workspaces."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise import __version__
from forgecruise.ade.orca import (
    OrcaAgentRunner,
    OrcaCLIClient,
    OrcaCLIError,
    OrcaWorktreeSandbox,
    resolve_orca_cli_bin,
)
from forgecruise.api.app import create_app, create_demo_workspace, create_workspace_app
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ENV_OWNER,
    ENV_WORKER_ROLE,
    ConfigError,
    GitHubAppConfig,
    HandoffMode,
    HostKind,
    LocalOverridesConfig,
    OrcaConfig,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    config_file_path,
    find_workspace_root,
    is_engine_version_compatible,
    list_workspace_projects,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    project_config_path,
    project_dir_path,
    read_default_workspace_hint,
    resolve_workspace,
    runtime_db_path,
    save_config,
    save_workspace_config,
    specs_root_path,
    validate_project_id,
    workspace_config_path,
)
from forgecruise.engine import PathBoundaryViolationError, WorkflowEngine
from forgecruise.handoff import (
    ClaimConflictError,
    ControlPlaneSyncer,
    GitStateChannel,
    HandoffError,
)
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
)
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppTokenProvider,
    GitHubAppVerification,
    GitHubCLIAdapter,
    decode_private_key_material,
)
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BaseSyncStrategy,
    DispatchMode,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    LessonStatus,
    MergeStrategy,
    NeedsHumanGate,
    RunRecord,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.repos import RepoManager
from forgecruise.review import ReadOnlyReviewViolationError
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner, RunnerExecutionError
from forgecruise.runners.mock import MockRunner
from forgecruise.scheduler import (
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    SchedulerSummary,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError, SpecValidationError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox, WorkspaceError
from forgecruise.workspace_daemon import WorkspaceDaemon

app = typer.Typer(
    name="forgecruise",
    help="Self-hosted, GitHub-first autonomous software engineering engine.",
    no_args_is_help=True,
    add_completion=False,
)
workspace_app = typer.Typer(
    help="Initialize and manage multi-project control-plane workspaces.",
    no_args_is_help=True,
)
project_app = typer.Typer(
    help="Register, list, and sync target repositories inside a multi-project workspace.",
    no_args_is_help=True,
)
spec_app = typer.Typer(help="Author and govern unified Spec contracts.", no_args_is_help=True)
check_app = typer.Typer(
    help="Run deterministic control-plane guard checks against a worktree.",
    no_args_is_help=True,
)
run_app = typer.Typer(help="Drive autonomous orchestration runs.", no_args_is_help=True)
pr_app = typer.Typer(help="Approve Pull Requests clearing human gates.", no_args_is_help=True)
harness_app = typer.Typer(
    help="Inspect execution telemetry, failure clusters, and improvement advisories.",
    no_args_is_help=True,
)
lesson_app = typer.Typer(
    help="Manage Git-persisted, Reviewer-isolated engineering lessons.",
    no_args_is_help=True,
)
bot_app = typer.Typer(
    help="Configure and verify GitHub App Bot credentials on local or remote machines.",
    no_args_is_help=True,
)

app.add_typer(workspace_app, name="workspace")
app.add_typer(project_app, name="project")
app.add_typer(spec_app, name="spec")
app.add_typer(check_app, name="check")
app.add_typer(run_app, name="run")
app.add_typer(pr_app, name="pr")
app.add_typer(harness_app, name="harness")
app.add_typer(lesson_app, name="lesson")
app.add_typer(bot_app, name="bot")

console = Console()
err_console = Console(stderr=True)

RepoPathOpt = Annotated[
    Path | None,
    typer.Option("--path", help="Target repository or multi-project workspace directory."),
]
ProjectOpt = Annotated[
    str | None,
    typer.Option("--project", "-p", help="Project ID inside a multi-project workspace."),
]
TargetRepoOpt = Annotated[
    Path | None,
    typer.Option("--repo", help="Override target Git repository path for this invocation."),
]
JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Emit deterministic machine-readable JSON output."),
]


def _emit_json(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _fail(message: str, *, json_mode: bool, exit_code: int = 1) -> None:
    if json_mode:
        _emit_json({"ok": False, "error": message, "exit_code": exit_code})
    else:
        err_console.print(f"[bold red]Error:[/bold red] {message}")
    raise typer.Exit(code=exit_code)


def _resolve_workspace_root_for_hub(path: Path | None, *, json_mode: bool) -> Path:
    explicit = path is not None
    start = (path or Path(".")).expanduser().resolve()
    ws_root = find_workspace_root(start)
    if ws_root is None and not explicit:
        hint = read_default_workspace_hint()
        if hint is not None and workspace_config_path(hint).is_file():
            ws_root = hint
    if ws_root is None:
        _fail(
            f"No multi-project workspace found at {start}. Run `forgecruise workspace init` first.",
            json_mode=json_mode,
            exit_code=2,
        )
        raise AssertionError("unreachable")
    return ws_root


def _load_workspace(
    repo_path: Path | None,
    *,
    project: str | None = None,
    repo_override: Path | None = None,
    json_mode: bool,
) -> tuple[WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore]:
    try:
        ctx = resolve_workspace(
            repo_path or Path("."),
            project=project,
            repo_override=repo_override,
            explicit_path=(repo_path is not None),
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    return ctx, spec_store, lesson_store


class VerifyStage(StrEnum):
    """Execution stage selector for `forgecruise verify`."""

    DISPATCH = "dispatch"
    CONVERGE = "converge"


def _build_sandbox(
    ctx: WorkspaceContext,
    *,
    author_name: str | None = None,
    author_email: str | None = None,
    repo_locks: GitRepoLocks | None = None,
    verify_semaphore: threading.Semaphore | None = None,
) -> WorkspaceSandbox:
    cfg = ctx.config
    resolved_author_name = (
        author_name
        or (cfg.github_app.bot_name if cfg.github_app else None)
        or (cfg.host_auth.bot_name if cfg.host_auth and cfg.host_auth.bot_name else None)
        or "ForgeCruise Agent"
    )
    resolved_author_email = (
        author_email
        or (cfg.github_app.bot_email if cfg.github_app and cfg.github_app.bot_email else None)
        or (cfg.host_auth.bot_email if cfg.host_auth and cfg.host_auth.bot_email else None)
        or "agent@forgecruise.local"
    )
    if cfg.sandbox == SandboxKind.ORCA:
        orca_sandbox = OrcaWorktreeSandbox(
            ctx.target_repo,
            protected_paths=cfg.protected_paths,
            orca_config=cfg.orca,
            worktrees_root=ctx.worktrees_dir,
            state_dir=ctx.state_dir,
            project_id=ctx.project_id,
            include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
            prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
            author_name=resolved_author_name,
            author_email=resolved_author_email,
        )
        if repo_locks is not None:
            orca_sandbox.repo_locks = repo_locks
        if verify_semaphore is not None:
            orca_sandbox.verify_semaphore = verify_semaphore
        return orca_sandbox
    return GitWorktreeSandbox(
        ctx.target_repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=ctx.worktrees_dir,
        state_dir=ctx.state_dir,
        project_id=ctx.project_id,
        include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
        author_name=resolved_author_name,
        author_email=resolved_author_email,
        repo_locks=repo_locks,
        verify_semaphore=verify_semaphore,
    )


def _build_runner(
    runner_kind: RunnerKind,
    *,
    antigravity_model: str | None = None,
    coding_timeout_sec: int | None = None,
    review_timeout_sec: int | None = None,
    orca_config: OrcaConfig | None = None,
    sandbox: WorkspaceSandbox | None = None,
) -> AgentRunner:
    if runner_kind == RunnerKind.ORCA:
        return OrcaAgentRunner(
            orca_config=orca_config,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
            sandbox=sandbox if isinstance(sandbox, OrcaWorktreeSandbox) else None,
        )
    if runner_kind == RunnerKind.ANTIGRAVITY:
        return AntigravityRunner(
            model=antigravity_model,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
        )
    if runner_kind == RunnerKind.CODEX:
        return CodexRunner(
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
        )
    return MockRunner()


def _build_github_token_provider(cfg: ProjectConfig) -> GitHubAppTokenProvider | None:
    if cfg.host == HostKind.GITHUB and cfg.github_app:
        return GitHubAppTokenProvider(cfg.github_app)
    return None


def _build_host(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    token_provider: GitHubAppTokenProvider | None = None,
    repo_locks: GitRepoLocks | None = None,
) -> GitHostAdapter:
    cfg = ctx.config
    if cfg.host == HostKind.GITHUB:
        resolved_provider = (
            token_provider if token_provider is not None else _build_github_token_provider(cfg)
        )
        return GitHubCLIAdapter(
            ctx.target_repo,
            token_provider=resolved_provider,
            repo_locks=repo_locks,
        )
    if cfg.host == HostKind.GITLAB:
        return GitLabAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
        )
    if cfg.host == HostKind.BITBUCKET:
        return BitbucketAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
        )
    if cfg.host == HostKind.LOCAL:
        return LocalGitAdapter(ctx.target_repo, store, repo_locks=repo_locks)
    raise GitHostError(
        f"Host adapter for {cfg.host.value!r} is not yet implemented in this engine version."
    )


def _build_engine(
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    store: RuntimeStore,
    *,
    ensure_repo: bool = False,
) -> WorkflowEngine:
    cfg = ctx.config
    token_provider = _build_github_token_provider(cfg)
    repo_locks = GitRepoLocks()
    verify_semaphore = (
        threading.Semaphore(cfg.max_concurrent_verify)
        if cfg.max_concurrent_verify is not None
        else None
    )
    agent_call_semaphore = (
        threading.Semaphore(cfg.max_concurrent_agent_calls)
        if cfg.max_concurrent_agent_calls is not None
        else None
    )

    if ensure_repo and ctx.is_managed_checkout:
        RepoManager(
            token_provider=token_provider,
            host_auth=cfg.host_auth,
            repo_locks=repo_locks,
        ).ensure_ready(
            ctx,
            fetch=True,
            run_setup=False,
            run_setup_on_clone=True,
        )

    sandbox = _build_sandbox(
        ctx,
        repo_locks=repo_locks,
        verify_semaphore=verify_semaphore,
    )
    runner = _build_runner(
        cfg.runner,
        antigravity_model=cfg.antigravity_model,
        coding_timeout_sec=cfg.coding_timeout_sec,
        review_timeout_sec=cfg.review_timeout_sec,
        orca_config=cfg.orca,
        sandbox=sandbox,
    )

    review_runner: AgentRunner | None = None
    if cfg.review_runner is not None:
        review_runner = _build_runner(
            cfg.review_runner,
            antigravity_model=cfg.review_antigravity_model or cfg.antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif (
        cfg.review_antigravity_model
        and cfg.review_antigravity_model != cfg.antigravity_model
        and cfg.runner == RunnerKind.ANTIGRAVITY
    ):
        review_runner = _build_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=cfg.review_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    converge_runner: AgentRunner | None = None
    if cfg.converge_runner is not None:
        converge_runner = _build_runner(
            cfg.converge_runner,
            antigravity_model=cfg.converge_antigravity_model or cfg.antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif (
        cfg.converge_antigravity_model
        and cfg.converge_antigravity_model != cfg.antigravity_model
        and cfg.runner == RunnerKind.ANTIGRAVITY
    ):
        converge_runner = _build_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=cfg.converge_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    skeptic_verifier_runner: AgentRunner | None = None
    review_policy = cfg.review_policy
    if review_policy.skeptic_verifier_runner is not None:
        skeptic_verifier_runner = _build_runner(
            review_policy.skeptic_verifier_runner,
            antigravity_model=(
                review_policy.skeptic_verifier_antigravity_model or cfg.antigravity_model
            ),
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif review_policy.skeptic_verifier_antigravity_model and cfg.runner == RunnerKind.ANTIGRAVITY:
        skeptic_verifier_runner = _build_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=review_policy.skeptic_verifier_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    handoff_channel: GitStateChannel | None = None
    control_plane_syncer: ControlPlaneSyncer | None = None
    if cfg.handoff_mode == HandoffMode.GIT_STATE:
        handoff_channel = GitStateChannel(
            ctx.workspace_root,
            handoff_branch=cfg.handoff_branch,
            single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        )
        control_plane_syncer = ControlPlaneSyncer(
            ctx.workspace_root,
            specs_root=ctx.specs_root,
        )

    host = _build_host(ctx, store, token_provider=token_provider, repo_locks=repo_locks)
    injector = LessonInjector(lesson_store)
    return WorkflowEngine(
        repo_root=ctx.target_repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=injector.select_for_coding,
        cli_project_flag=ctx.cli_project_flag,
        skeptic_verifier_runner=skeptic_verifier_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        handoff_channel=handoff_channel,
        control_plane_syncer=control_plane_syncer,
        project_id=ctx.project_id or cfg.project_name,
        repo_locks=repo_locks,
        agent_call_semaphore=agent_call_semaphore,
    )


def _ensure_gitignore_lines(repo_root: Path, required_lines: list[str]) -> None:
    gitignore = repo_root / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.is_file() else []
    existing_set = {line.strip() for line in existing}
    additions = [line for line in required_lines if line not in existing_set]
    if not additions:
        return
    if existing and existing[-1].strip():
        existing.append("")
    existing.extend(additions)
    gitignore.write_text("\n".join(existing).rstrip() + "\n", encoding="utf-8")


def _format_key_path_for_config(raw_path: Path, resolved_path: Path) -> str:
    raw_text = str(raw_path)
    if raw_text.startswith("~"):
        return raw_text
    return str(resolved_path)


def _merge_github_app_config(
    existing: GitHubAppConfig | None,
    *,
    app_id: int | None,
    installation_id: int | None,
    bot_name: str | None,
    bot_email: str | None,
    private_key_path: str | None,
    json_mode: bool,
) -> GitHubAppConfig | None:
    has_any = any(
        val is not None for val in (app_id, installation_id, bot_name, bot_email, private_key_path)
    )
    if not has_any:
        return existing

    if existing is None:
        if app_id is None or installation_id is None:
            _fail(
                "Provide both `--app-id` and `--installation-id` when configuring "
                "`github_app` for the first time.",
                json_mode=json_mode,
                exit_code=1,
            )
            raise AssertionError("unreachable")
        payload: dict[str, Any] = {
            "app_id": app_id,
            "installation_id": installation_id,
        }
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()
    else:
        payload = existing.model_dump(mode="python")
        if app_id is not None:
            payload["app_id"] = app_id
        if installation_id is not None:
            payload["installation_id"] = installation_id
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()

    try:
        return GitHubAppConfig.model_validate(payload)
    except ValidationError as exc:
        _fail(f"Invalid `github_app` configuration: {exc}", json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc


def _render_workspace_readme(workspace_name: str, projects_dir: str) -> str:
    return f"""# {workspace_name} — ForgeCruise Spec Control Plane

This repository is a dedicated **ForgeCruise multi-project control plane** that stores
Git-versioned Spec contracts and engineering Lessons outside target source repositories.

## Control-Plane Layout

```text
.
├── .forgecruise/
│   ├── workspace.yaml        # Shared defaults (runner, host, github_app, branch/path guards)
│   ├── local.yaml            # Gitignored per-machine overrides (local repo_path, runner)
│   └── state/                # Gitignored managed clones, worktrees, and SQLite WAL DB
├── {projects_dir}/
│   └── <id>/
│       ├── config.yaml       # Target repo_url/repo_path, default_branch, setup/verify cmds
│       └── specs/
│           ├── active/       # In-flight Spec contracts (<ID>-<slug>/spec.md)
│           ├── archive/      # Merged/archived Spec contracts
│           └── lessons/      # Git-persisted Lessons (injected into Coding/Auto-Fix only)
├── AGENTS.md                 # Coding-agent guardrails for this control-plane repo
└── README.md                 # Workspace overview and operator commands
```

- `.forgecruise/workspace.yaml`: shared defaults (`runner`, `host`, `github_app`,
  protected branches and paths).
- `.forgecruise/local.yaml` (gitignored): per-machine overrides such as local `repo_path`
  or temporary `runner`.
- `{projects_dir}/<id>/config.yaml`: per-project `repo_url`/`repo_path`, `default_branch`,
  `setup_cmd`, and `default_verify_cmd`.
- `{projects_dir}/<id>/specs/{{active,archive,lessons}}`: Git-versioned Spec contracts and
  engineering Lessons.

## Core Lifecycle Commands

```bash
# Register and sync a target repository
forgecruise project add <id> --repo-url https://github.com/org/repo.git --sync
forgecruise project sync <id>

# Author, validate, and approve a Spec contract
forgecruise spec new feat my-change -p <id> --allowed-path src/
forgecruise spec check FEAT-001 -p <id>
forgecruise spec ready FEAT-001 -p <id>
forgecruise spec approve FEAT-001 -p <id>

# Execute autonomously (single pass or local daemon)
forgecruise run once -p <id> --spec FEAT-001
forgecruise run daemon -p <id>

# Configure GitHub App Bot credentials (key stored outside Git with chmod 600)
forgecruise bot setup --app-id <app-id> --installation-id <inst-id> --key-file /path/to/app.pem

# Inspect health and launch the read-only Web Engineering Console
forgecruise doctor -p <id>
forgecruise serve -p <id>
```

## Auto-Discovery via `FORGECRUISE_WORKSPACE`

Export `FORGECRUISE_WORKSPACE` (or write this workspace path to `~/.config/forgecruise/workspace`)
so running `forgecruise` inside any pure target repository clone automatically matches its project
via `git remote origin`:

```bash
export FORGECRUISE_WORKSPACE="/path/to/{workspace_name}"
```
"""


def _render_workspace_agents(projects_dir: str) -> str:
    return f"""# Control-Plane Agent Guidelines

This repository is a **ForgeCruise multi-project control-plane workspace**. Follow these
invariants whenever editing files or assisting engineers here:

1. **Specs & Lessons Only**:
   - Keep this repository limited to `.forgecruise/workspace.yaml`,
     `{projects_dir}/<id>/config.yaml`, Spec contracts
     (`{projects_dir}/<id>/specs/{{active,archive}}/`), and Lessons
     (`{projects_dir}/<id>/specs/lessons/`).
   - Do not commit target application source code into this control-plane repository.
2. **CLI-First Workflow**:
   - Prefer `forgecruise` CLI commands (`project add/sync`, `spec new/check/ready/approve`,
     `run once/daemon`, `pr approve`, `lesson distill/activate/archive`, `bot setup/verify`,
     `doctor`) over manual structural edits.
3. **Never Commit Secrets or Machine-Local State**:
   - Never commit `*.pem` private keys, API tokens, `.forgecruise/local.yaml`, or
     `.forgecruise/state/`.
   - Store GitHub App private keys outside Git (for example `~/.config/forgecruise/bot.pem`) via
     `forgecruise bot setup`.
4. **Never Hand-Write Ephemeral Runtime Statuses**:
   - Ephemeral runtime statuses (`active`, `needs_human`) live strictly in SQLite WAL under
     `.forgecruise/state/`.
   - Never hand-write `status: active` or `status: needs_human` into `spec.md`; only Git-persisted
     contract states (`draft`, `review_required`, `ready`, `merged`, `closed`) belong in `spec.md`.
5. **Preserve Path & Review Boundaries**:
   - Keep `allowed_paths` scoped narrowly and never widen `allowed_paths` or
     `authorized_protected_paths` without explicit human review.
"""


def _write_workspace_starter_docs(ws_root: Path, ws_cfg: WorkspaceConfig) -> list[str]:
    """Create starter README.md and AGENTS.md only when absent; never overwrite existing files."""
    created: list[str] = []
    workspace_name = ws_root.name or "forgecruise-workspace"
    doc_specs = [
        ("README.md", _render_workspace_readme(workspace_name, ws_cfg.projects_dir)),
        ("AGENTS.md", _render_workspace_agents(ws_cfg.projects_dir)),
    ]
    for filename, content in doc_specs:
        target = ws_root / filename
        if not target.exists():
            target.write_text(content, encoding="utf-8")
            created.append(filename)
    return created


# ----------------------------------------------------------------------
# Root commands: `init`, `doctor`, `serve`
# ----------------------------------------------------------------------


@app.command("init")
def cmd_init(
    path: RepoPathOpt = None,
    project_name: Annotated[str | None, typer.Option("--name")] = None,
    default_branch: Annotated[str, typer.Option("--default-branch")] = "main",
    json_mode: JsonOpt = False,
) -> None:
    """Initialize standalone single-repo `.forgecruise/config.yaml` and `specs/`."""
    root = (path or Path(".")).expanduser().resolve()
    if workspace_config_path(root).is_file():
        _fail(
            f"Multi-project workspace already initialized at {root} "
            "(`.forgecruise/workspace.yaml` exists). "
            "Use `forgecruise project add <id> --repo-url <url>` to register a repository "
            "instead of mixing single-repo and multi-project configurations.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    root.mkdir(parents=True, exist_ok=True)
    cfg_file = config_file_path(root)
    if cfg_file.is_file():
        cfg = load_config(root)
    else:
        cfg = ProjectConfig(
            project_name=project_name or root.name or "forgecruise-project",
            default_branch=default_branch,
        )
        save_config(root, cfg)

    specs_root = specs_root_path(root, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=root)
    spec_store.ensure_dirs()
    with RuntimeStore(runtime_db_path(root)) as store:
        store.sync_specs(spec_store.list_specs())

    result = {
        "ok": True,
        "repo_root": str(root),
        "config_path": str(cfg_file),
        "specs_dir": str(specs_root),
        "project_name": cfg.project_name,
        "default_branch": cfg.default_branch,
    }
    if json_mode:
        _emit_json(result)
    else:
        console.print(
            f"[green]Initialized ForgeCruise[/green] in [bold]{root}[/bold] "
            f"(config: {cfg_file.relative_to(root)})"
        )
        console.print(
            "[dim]Tip: Multi-repo Spec workspace? Run `forgecruise workspace init` "
            "in a dedicated specs repo.[/dim]"
        )


@app.command("doctor")
def cmd_doctor(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    verify_bot: Annotated[
        bool,
        typer.Option(
            "--verify-bot",
            help="Verify live GitHub App token minting and accessible repositories.",
        ),
    ] = False,
    json_mode: JsonOpt = False,
) -> None:
    """Verify Python, Git, optional `gh`/`codex`/`agy`/`openssl`, and workspace config validity."""
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    codex_bin = shutil.which("codex")
    agy_bin = shutil.which("agy")
    openssl_bin = shutil.which("openssl")

    config_ok = False
    config_error = ""
    ctx: WorkspaceContext | None = None
    cfg: ProjectConfig | None = None
    try:
        ctx = resolve_workspace(
            path or Path("."),
            project=project,
            repo_override=repo,
            explicit_path=(path is not None),
        )
        cfg = ctx.config
        config_ok = True
    except ConfigError as exc:
        config_error = str(exc)

    engine_version_ok = True
    min_engine_version: str | None = None
    if ctx is not None and ctx.workspace_config and ctx.workspace_config.min_engine_version:
        min_engine_version = ctx.workspace_config.min_engine_version
        engine_version_ok = is_engine_version_compatible(__version__, min_engine_version)

    git_ok = False
    git_repo_ok = False
    managed_repo_synced: bool | None = None
    target_check_dir = ctx.target_repo if ctx is not None else (path or Path(".")).resolve()
    if git_bin:
        ver_proc = subprocess.run([git_bin, "--version"], capture_output=True, text=True)
        git_ok = ver_proc.returncode == 0

        if ctx is not None and ctx.is_managed_checkout:
            if (target_check_dir / ".git").exists():
                rev_proc = subprocess.run(
                    [
                        git_bin,
                        "-c",
                        "core.hooksPath=/dev/null",
                        "rev-parse",
                        "--is-inside-work-tree",
                    ],
                    cwd=target_check_dir,
                    capture_output=True,
                    text=True,
                )
                git_repo_ok = rev_proc.returncode == 0
                managed_repo_synced = git_repo_ok
            else:
                # Managed clone not yet synced; do not block `doctor --verify-bot` pre-sync
                managed_repo_synced = False
                git_repo_ok = True
        elif target_check_dir.is_dir():
            rev_proc = subprocess.run(
                [git_bin, "-c", "core.hooksPath=/dev/null", "rev-parse", "--is-inside-work-tree"],
                cwd=target_check_dir,
                capture_output=True,
                text=True,
            )
            git_repo_ok = rev_proc.returncode == 0

    py_ok = sys.version_info >= (3, 12)
    github_app_configured = bool(cfg and cfg.github_app is not None)
    github_app_key_ok = True
    github_app_key_source: str | None = None
    if cfg and cfg.github_app is not None:
        github_app_key_ok, github_app_key_source = cfg.github_app.key_source_status()

    openssl_ok = (openssl_bin is not None) if github_app_configured else True

    runner_bin_ok = True
    if cfg and cfg.runner == RunnerKind.ANTIGRAVITY:
        runner_bin_ok = agy_bin is not None
    elif cfg and cfg.runner == RunnerKind.CODEX:
        runner_bin_ok = codex_bin is not None

    review_runner_bin_ok = True
    if cfg and cfg.review_runner == RunnerKind.ANTIGRAVITY:
        review_runner_bin_ok = agy_bin is not None
    elif cfg and cfg.review_runner == RunnerKind.CODEX:
        review_runner_bin_ok = codex_bin is not None

    orca_required = bool(
        cfg
        and (
            cfg.sandbox == SandboxKind.ORCA
            or cfg.runner == RunnerKind.ORCA
            or cfg.review_runner == RunnerKind.ORCA
        )
    )
    orca_cli_bin: str | None = None
    orca_available: bool | None = None
    orca_status_ok: bool | None = None
    orca_status_payload: dict[str, Any] | None = None
    orca_error: str | None = None
    orca_ok = True
    if orca_required and cfg is not None:
        orca_cfg = cfg.orca or OrcaConfig()
        try:
            orca_cli_bin = resolve_orca_cli_bin(orca_cfg.cli_bin)
            resolved_path = shutil.which(orca_cli_bin) or (
                orca_cli_bin if Path(orca_cli_bin).is_file() else None
            )
            orca_available = resolved_path is not None
            if not orca_available:
                orca_status_ok = False
                orca_error = f"Orca CLI binary not found: {orca_cli_bin}"
            else:
                client = OrcaCLIClient(
                    cli_bin=orca_cli_bin,
                    environment=orca_cfg.environment,
                    max_retries=0,
                )
                status_payload = client.status()
                orca_status_payload = status_payload
                raw_result = status_payload.get("result")
                inner: dict[str, Any] = (
                    raw_result if isinstance(raw_result, dict) else status_payload
                )
                raw_app_info = inner.get("app")
                app_info = raw_app_info if isinstance(raw_app_info, dict) else None
                if app_info is not None and app_info.get("running") is False:
                    orca_status_ok = False
                    orca_error = "Orca runtime reports app.running=false"
                else:
                    orca_status_ok = True
        except OrcaCLIError as exc:
            if orca_available is None:
                orca_available = False
            orca_status_ok = False
            orca_error = str(exc)
        orca_ok = bool(orca_available and orca_status_ok)

    host_bin_ok = True
    if cfg and cfg.host == HostKind.GITHUB:
        host_bin_ok = gh_bin is not None

    host_auth_configured = bool(cfg and cfg.host_auth is not None)
    host_auth_provider: str | None = cfg.host_auth.provider if (cfg and cfg.host_auth) else None
    host_auth_flavor: str | None = cfg.host_auth.flavor if (cfg and cfg.host_auth) else None
    host_auth_token_ok = True
    host_auth_token_source: str | None = None
    host_auth_human_token_ok = False
    host_auth_human_token_source: str | None = None
    host_auth_error: str | None = None
    host_auth_ok = True
    if cfg and cfg.host_auth is not None:
        host_auth_token_ok, host_auth_token_source = cfg.host_auth.token_source_status()
        host_auth_human_token_ok, host_auth_human_token_source = (
            cfg.host_auth.human_token_source_status()
        )

    if cfg and cfg.host in {HostKind.GITLAB, HostKind.BITBUCKET}:
        if cfg.host_auth is None:
            host_auth_ok = False
            host_auth_token_ok = False
            host_auth_token_source = "unconfigured"
            host_auth_error = f"`host_auth` must be configured when host={cfg.host.value!r}"
        elif cfg.host_auth.provider != cfg.host.value:
            host_auth_ok = False
            host_auth_error = (
                f"`host_auth.provider` ({cfg.host_auth.provider!r}) does not match "
                f"`host` ({cfg.host.value!r})"
            )
        elif not host_auth_token_ok:
            host_auth_ok = False
            host_auth_error = f"Bot token unavailable ({host_auth_token_source})"
        elif (
            cfg.host == HostKind.BITBUCKET
            and cfg.host_auth.flavor == "server"
            and not cfg.host_auth.api_base_url
            and not cfg.repo_url
        ):
            host_auth_ok = False
            host_auth_error = "Bitbucket Server requires `host_auth.api_base_url` or `repo_url`"

    github_app_verified: bool | None = None
    github_app_verify_error: str | None = None
    verification: GitHubAppVerification | None = None
    if verify_bot:
        if cfg is None or cfg.github_app is None:
            github_app_verified = False
            github_app_verify_error = "No `github_app` section configured"
        elif not github_app_key_ok:
            github_app_verified = False
            github_app_verify_error = (
                f"GitHub App private key unavailable ({github_app_key_source})"
            )
        elif not openssl_ok:
            github_app_verified = False
            github_app_verify_error = "openssl CLI not found in PATH"
        else:
            try:
                verification = GitHubAppTokenProvider(cfg.github_app).verify_installation()
                github_app_verified = True
            except GitHostError as exc:
                github_app_verified = False
                github_app_verify_error = str(exc)

    healthy = (
        py_ok
        and git_ok
        and git_repo_ok
        and config_ok
        and engine_version_ok
        and runner_bin_ok
        and review_runner_bin_ok
        and orca_ok
        and host_bin_ok
        and host_auth_ok
        and github_app_key_ok
        and openssl_ok
        and (github_app_verified is not False)
    )
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report = {
        "ok": healthy,
        "version": __version__,
        "min_engine_version": min_engine_version,
        "engine_version_ok": engine_version_ok,
        "workspace_mode": ctx.mode.value if ctx else None,
        "project_id": ctx.project_id if ctx else None,
        "target_repo": str(ctx.target_repo) if ctx else None,
        "is_managed_checkout": ctx.is_managed_checkout if ctx else None,
        "managed_repo_synced": managed_repo_synced,
        "python_version": py_ver,
        "python_ok": py_ok,
        "git_available": git_ok,
        "git_worktree_ok": git_repo_ok,
        "gh_available": gh_bin is not None,
        "openssl_available": openssl_bin is not None,
        "codex_available": codex_bin is not None,
        "antigravity_available": agy_bin is not None,
        "orca_required": orca_required,
        "orca_cli_bin": orca_cli_bin,
        "orca_available": orca_available,
        "orca_status_ok": orca_status_ok,
        "orca_status": orca_status_payload,
        "orca_error": orca_error,
        "github_app_configured": github_app_configured,
        "github_app_key_ok": github_app_key_ok,
        "github_app_key_source": github_app_key_source,
        "github_app_verified": github_app_verified,
        "github_app_repositories": verification.repositories if verification else None,
        "github_app_permissions": verification.permissions if verification else None,
        "github_app_verify_error": github_app_verify_error,
        "host_auth_configured": host_auth_configured,
        "host_auth_provider": host_auth_provider,
        "host_auth_flavor": host_auth_flavor,
        "host_auth_token_ok": host_auth_token_ok,
        "host_auth_token_source": host_auth_token_source,
        "host_auth_human_token_ok": host_auth_human_token_ok,
        "host_auth_human_token_source": host_auth_human_token_source,
        "host_auth_error": host_auth_error,
        "config_valid": config_ok,
        "config_error": config_error or None,
        "sandbox": cfg.sandbox.value if cfg else None,
        "runner": cfg.runner.value if cfg else None,
        "review_runner": cfg.review_runner.value if (cfg and cfg.review_runner) else None,
        "host": cfg.host.value if cfg else None,
    }
    if json_mode:
        _emit_json(report)
    else:
        table = Table(title="ForgeCruise Environment Doctor")
        table.add_column("Check", style="bold")
        table.add_column("Status")
        table.add_row("Python >= 3.12", "OK" if py_ok else "FAIL")
        if ctx is not None:
            mode_label = (
                f"{ctx.mode.value} (project={ctx.project_id})" if ctx.project_id else ctx.mode.value
            )
            table.add_row("Workspace Mode", rich_escape(mode_label))
            table.add_row("Target Repository", rich_escape(str(ctx.target_repo)))
        if min_engine_version:
            ver_status = (
                f"OK ({__version__} >= {min_engine_version})"
                if engine_version_ok
                else f"FAIL ({__version__} < {min_engine_version})"
            )
            table.add_row("Engine Version", ver_status)
        if managed_repo_synced is False and ctx is not None:
            sync_hint = f"forgecruise project sync {ctx.project_id}"
            table.add_row("Git CLI & Target Repo", f"OK (pending sync: {sync_hint})")
        else:
            table.add_row("Git CLI & Worktree", "OK" if (git_ok and git_repo_ok) else "FAIL")
        table.add_row("Configuration", "OK" if config_ok else rich_escape(config_error))
        table.add_row("GitHub CLI (gh)", "Available" if gh_bin else "Optional (not found)")
        table.add_row(
            "OpenSSL CLI (openssl)",
            "Available"
            if openssl_bin
            else ("FAIL (required for GitHub App)" if github_app_configured else "Optional"),
        )
        table.add_row("Antigravity CLI (agy)", "Available" if agy_bin else "Optional (not found)")
        table.add_row("Codex CLI (codex)", "Available" if codex_bin else "Optional (not found)")
        if orca_required:
            table.add_row(
                "Orca CLI",
                f"OK ({rich_escape(str(orca_cli_bin))})"
                if orca_available
                else f"FAIL ({rich_escape(str(orca_error or orca_cli_bin))})",
            )
            table.add_row(
                "Orca Runtime Status",
                "OK"
                if orca_status_ok
                else f"FAIL ({rich_escape(str(orca_error or 'unavailable'))})",
            )
        if cfg and cfg.github_app is not None:
            app_status = (
                f"OK (app_id={cfg.github_app.app_id}, inst={cfg.github_app.installation_id}, "
                f"source={github_app_key_source})"
                if github_app_key_ok
                else f"FAIL (missing key: {github_app_key_source})"
            )
            table.add_row("GitHub App Auth", app_status)
        if cfg and (cfg.host in {HostKind.GITLAB, HostKind.BITBUCKET} or cfg.host_auth is not None):
            flavor_note = f", flavor={host_auth_flavor}" if host_auth_flavor else ""
            if host_auth_ok:
                auth_status = (
                    f"OK (provider={host_auth_provider}{flavor_note}, "
                    f"bot_token={host_auth_token_source})"
                )
            else:
                auth_status = (
                    f"FAIL ({rich_escape(host_auth_error or str(host_auth_token_source))})"
                )
            table.add_row("Host Auth", auth_status)
            if host_auth_human_token_ok:
                human_status = f"Available ({host_auth_human_token_source})"
            elif cfg.host_auth and cfg.host_auth.human_token_env:
                human_status = f"Optional (unset: {host_auth_human_token_source})"
            else:
                human_status = "Optional (unconfigured)"
            table.add_row("Human Approval Token", human_status)
        if verify_bot:
            if github_app_verified and verification is not None:
                repos = ", ".join(verification.repositories) or "(none)"
                table.add_row(
                    "GitHub App Live Verify",
                    f"OK ({rich_escape(verification.bot_name)}; repos: {rich_escape(repos)})",
                )
            else:
                table.add_row(
                    "GitHub App Live Verify",
                    f"FAIL ({rich_escape(str(github_app_verify_error))})",
                )
        console.print(table)

    if not healthy:
        raise typer.Exit(code=1 if git_ok else 2)


@app.command("serve")
def cmd_serve(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8787,
    demo_workspace: Annotated[
        bool,
        typer.Option(
            "--demo-workspace",
            help="Spin up a realistic temporary demo workspace populated across all states.",
        ),
    ] = False,
) -> None:
    """Start the read-only FastAPI + SSE server (serving `web/dist` when built)."""
    if demo_workspace:
        with tempfile.TemporaryDirectory(prefix="forgecruise-demo-") as tmp_dir:
            demo_repo = create_demo_workspace(Path(tmp_dir))
            console.print(
                f"[green]Serving ForgeCruise demo workspace[/green] at "
                f"[bold]http://{host}:{port}[/bold] (workspace: {demo_repo})"
            )
            fastapi_app = create_app(demo_repo)
            uvicorn.run(fastapi_app, host=host, port=port, log_level="info")
        return

    if project is None and repo is None:
        start = (path or Path(".")).expanduser().resolve()
        ws_root = find_workspace_root(start)
        if ws_root is not None:
            try:
                resolve_workspace(
                    start,
                    project=None,
                    repo_override=None,
                    explicit_path=(path is not None),
                )
            except ConfigError:
                try:
                    fastapi_app = create_workspace_app(ws_root)
                except ConfigError as exc:
                    _fail(str(exc), json_mode=False, exit_code=2)
                    return
                console.print(
                    f"[green]Serving ForgeCruise Workspace Console[/green] at "
                    f"[bold]http://{host}:{port}[/bold] (workspace={ws_root}, all projects)"
                )
                uvicorn.run(fastapi_app, host=host, port=port, log_level="info")
                return

    ctx, _spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=False
    )
    label = (
        f"project={ctx.project_id}, workspace={ctx.workspace_root}"
        if ctx.project_id
        else f"repo={ctx.target_repo}"
    )
    console.print(
        f"[green]Serving ForgeCruise Engineering Console[/green] at "
        f"[bold]http://{host}:{port}[/bold] ({label})"
    )
    fastapi_app = create_app(ctx)
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


# ----------------------------------------------------------------------
# `workspace` & `project` subcommands (Multi-Project Control Plane)
# ----------------------------------------------------------------------


@workspace_app.command("init")
def cmd_workspace_init(
    path: RepoPathOpt = None,
    projects_dir: Annotated[str, typer.Option("--projects-dir")] = "projects",
    runner: Annotated[RunnerKind, typer.Option("--runner")] = RunnerKind.MOCK,
    host: Annotated[HostKind, typer.Option("--host")] = HostKind.LOCAL,
    docs: Annotated[
        bool,
        typer.Option(
            "--docs/--no-docs",
            help="Generate starter README.md and AGENTS.md at workspace root when absent.",
        ),
    ] = True,
    app_id: Annotated[
        int | None,
        typer.Option("--app-id", help="GitHub App ID to persist under `github_app`."),
    ] = None,
    installation_id: Annotated[
        int | None,
        typer.Option(
            "--installation-id",
            help="GitHub App installation ID to persist under `github_app`.",
        ),
    ] = None,
    bot_name: Annotated[
        str | None,
        typer.Option("--bot-name", help="GitHub App Bot display name for `github_app`."),
    ] = None,
    bot_email: Annotated[
        str | None,
        typer.Option("--bot-email", help="GitHub App Bot commit email for `github_app`."),
    ] = None,
    private_key_path: Annotated[
        str | None,
        typer.Option(
            "--private-key-path",
            help="Path to the external GitHub App .pem private key (outside Git).",
        ),
    ] = None,
    json_mode: JsonOpt = False,
) -> None:
    """Initialize a multi-project control-plane workspace (`.forgecruise/workspace.yaml`)."""
    ws_root = (path or Path(".")).expanduser().resolve()
    if config_file_path(ws_root).is_file():
        _fail(
            f"Single-repo ForgeCruise workspace already initialized at {ws_root} "
            "(`.forgecruise/config.yaml` exists). "
            "Initialize multi-project workspaces in a separate control-plane directory.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    if (app_id is None) != (installation_id is None):
        _fail(
            "Provide both `--app-id` and `--installation-id` together when configuring "
            "`github_app`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    ws_file = workspace_config_path(ws_root)
    existing_cfg: WorkspaceConfig | None = None
    if ws_file.is_file():
        try:
            existing_cfg = load_workspace_config(ws_root)
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return

    merged_gh_app = _merge_github_app_config(
        existing_cfg.github_app if existing_cfg is not None else None,
        app_id=app_id,
        installation_id=installation_id,
        bot_name=bot_name,
        bot_email=bot_email,
        private_key_path=private_key_path,
        json_mode=json_mode,
    )

    if existing_cfg is not None:
        ws_cfg = existing_cfg
        if merged_gh_app != existing_cfg.github_app:
            ws_cfg = existing_cfg.model_copy(update={"github_app": merged_gh_app})
            save_workspace_config(ws_root, ws_cfg)
    else:
        try:
            ws_cfg = WorkspaceConfig(
                projects_dir=projects_dir,
                min_engine_version=__version__,
                runner=runner,
                host=host,
                github_app=merged_gh_app,
            )
        except ValidationError as exc:
            _fail(
                f"Invalid workspace configuration: {exc}",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        ws_root.mkdir(parents=True, exist_ok=True)
        save_workspace_config(ws_root, ws_cfg)

    _ensure_gitignore_lines(ws_root, [".forgecruise/state/", ".forgecruise/local.yaml", "*.pem"])
    created_docs = _write_workspace_starter_docs(ws_root, ws_cfg) if docs else []

    result = {
        "ok": True,
        "workspace_root": str(ws_root),
        "workspace_config_path": str(ws_file),
        "projects_dir": str(ws_root / ws_cfg.projects_dir),
        "min_engine_version": ws_cfg.min_engine_version,
        "runner": ws_cfg.runner.value,
        "host": ws_cfg.host.value,
        "created_docs": created_docs,
    }
    if json_mode:
        _emit_json(result)
    else:
        console.print(
            f"[green]Initialized ForgeCruise workspace[/green] in [bold]{ws_root}[/bold] "
            f"(config: {ws_file.relative_to(ws_root)})"
        )
        if created_docs:
            console.print(f"Created starter docs: {', '.join(created_docs)}")
        console.print("\n[bold]Next steps:[/bold]")
        console.print(
            "  1. Register a target repo: `forgecruise project add <id> --repo-url <url> --sync`"
        )
        step_idx = 2
        if ws_cfg.host == HostKind.GITHUB:
            if ws_cfg.github_app is not None:
                bot_cmd = "forgecruise bot setup --key-file /path/to/app.pem"
            else:
                bot_cmd = (
                    "forgecruise bot setup --app-id <id> --installation-id <id> "
                    "--key-file /path/to/app.pem"
                )
            console.print(f"  {step_idx}. Configure GitHub App Bot: `{bot_cmd}`")
            step_idx += 1
        console.print(f"  {step_idx}. Verify environment: `forgecruise doctor --project <id>`")


@project_app.command("list")
def cmd_project_list(
    path: RepoPathOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List all repositories registered in the multi-project workspace."""
    ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
    proj_ids = list_workspace_projects(ws_root)
    records: list[dict[str, Any]] = []
    for proj_id in proj_ids:
        ctx = load_workspace_project_context(ws_root, proj_id)
        repo_ready = (ctx.target_repo / ".git").exists()
        records.append(
            {
                "project_id": proj_id,
                "project_name": ctx.config.project_name,
                "repo_url": ctx.config.repo_url,
                "target_repo": str(ctx.target_repo),
                "checkout_mode": "managed" if ctx.is_managed_checkout else "local",
                "repo_ready": repo_ready,
                "default_branch": ctx.config.default_branch,
                "runner": ctx.config.runner.value,
                "host": ctx.config.host.value,
            }
        )

    if json_mode:
        _emit_json(records)
        return

    table = Table(title=f"ForgeCruise Workspace Projects ({ws_root.name})")
    table.add_column("Project", style="bold cyan")
    table.add_column("Branch")
    table.add_column("Checkout")
    table.add_column("Ready")
    table.add_column("Target Repo / URL")
    for rec in records:
        table.add_row(
            str(rec["project_id"]),
            str(rec["default_branch"]),
            str(rec["checkout_mode"]),
            "yes" if rec["repo_ready"] else "pending sync",
            str(rec["repo_url"] or rec["target_repo"]),
        )
    console.print(table)


@project_app.command("add")
def cmd_project_add(
    project_id: str,
    repo_url: Annotated[str | None, typer.Option("--repo-url")] = None,
    repo_path: Annotated[str | None, typer.Option("--repo-path")] = None,
    project_name: Annotated[str | None, typer.Option("--name")] = None,
    default_branch: Annotated[str, typer.Option("--default-branch")] = "main",
    verify_cmd: Annotated[str, typer.Option("--verify-cmd")] = "pytest -q",
    setup_cmd: Annotated[str | None, typer.Option("--setup-cmd")] = None,
    prepend_worktree_pythonpath: Annotated[
        bool,
        typer.Option(
            "--prepend-worktree-pythonpath",
            help="Prepend worktree path to PYTHONPATH during verify_cmd (useful for Python repos).",
        ),
    ] = False,
    sync: Annotated[
        bool,
        typer.Option("--sync", help="Clone/fetch the target repo and run setup_cmd immediately."),
    ] = False,
    path: RepoPathOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Register a target repository under `projects/<project_id>/`."""
    ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
    if not repo_url and not repo_path:
        _fail(
            "Provide at least one of `--repo-url` or `--repo-path`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    try:
        clean_id = validate_project_id(project_id)
        ws_cfg = load_workspace_config(ws_root)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
    cfg_file = project_config_path(proj_dir)
    if cfg_file.exists():
        _fail(f"Project {clean_id!r} already exists at {cfg_file}.", json_mode=json_mode)
        return

    # Write only project-specific fields so shared workspace defaults stay inherited
    proj_payload: dict[str, Any] = {
        "project_name": (project_name or clean_id).strip(),
    }
    if repo_url:
        proj_payload["repo_url"] = repo_url.strip()
    if repo_path:
        proj_payload["repo_path"] = repo_path.strip()
    proj_payload["default_branch"] = default_branch.strip()
    if setup_cmd:
        proj_payload["setup_cmd"] = setup_cmd.strip()
    proj_payload["default_verify_cmd"] = verify_cmd.strip()
    if prepend_worktree_pythonpath:
        proj_payload["prepend_worktree_pythonpath"] = True

    proj_dir.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        yaml.safe_dump(proj_payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    try:
        ctx = load_workspace_project_context(ws_root, clean_id)
    except ConfigError as exc:
        cfg_file.unlink(missing_ok=True)
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec_store.ensure_dirs()
    gitkeep = spec_store.active_dir / ".gitkeep"
    if not gitkeep.exists():
        gitkeep.write_text("", encoding="utf-8")

    sync_info: dict[str, Any] | None = None
    if sync:
        token_provider = _build_github_token_provider(ctx.config)
        try:
            sync_res = RepoManager(
                token_provider=token_provider, host_auth=ctx.config.host_auth
            ).ensure_ready(ctx, fetch=True, run_setup=True)
            sync_info = {
                "action": sync_res.action,
                "repo_path": str(sync_res.repo_path),
                "setup_executed": sync_res.setup_executed,
            }
        except (WorkspaceError, GitHostError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    payload = {
        "ok": True,
        "project_id": clean_id,
        "config_path": str(cfg_file),
        "specs_dir": str(ctx.specs_root),
        "repo_url": ctx.config.repo_url,
        "target_repo": str(ctx.target_repo),
        "sync": sync_info,
    }
    if json_mode:
        _emit_json(payload)
    else:
        console.print(
            f"[green]Added project[/green] [bold]{clean_id}[/bold] "
            f"(config: {cfg_file.relative_to(ws_root)})"
        )


@project_app.command("sync")
def cmd_project_sync(
    project_id: str,
    skip_setup: Annotated[
        bool,
        typer.Option("--skip-setup", help="Skip executing project `setup_cmd`."),
    ] = False,
    no_fetch: Annotated[
        bool,
        typer.Option("--no-fetch", help="Skip `git fetch` when the managed clone already exists."),
    ] = False,
    path: RepoPathOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Clone or fetch the managed repository for `project_id` and run its `setup_cmd`."""
    ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
    try:
        ctx = load_workspace_project_context(ws_root, project_id, repo_override=repo)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return

    token_provider = _build_github_token_provider(ctx.config)
    try:
        res = RepoManager(
            token_provider=token_provider, host_auth=ctx.config.host_auth
        ).ensure_ready(
            ctx,
            fetch=not no_fetch,
            run_setup=not skip_setup,
            run_setup_on_clone=not skip_setup,
        )
    except (WorkspaceError, GitHostError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": True,
        "project_id": ctx.project_id,
        "action": res.action,
        "repo_path": str(res.repo_path),
        "repo_url": res.repo_url,
        "setup_executed": res.setup_executed,
        "setup_duration_ms": res.setup_result.duration_ms if res.setup_result else 0,
    }
    if json_mode:
        _emit_json(payload)
    else:
        setup_note = " + setup_cmd OK" if res.setup_executed else ""
        console.print(
            f"[green]Synced {ctx.project_id}[/green] ({res.action}: {res.repo_path}{setup_note})"
        )


# ----------------------------------------------------------------------
# `spec` subcommands
# ----------------------------------------------------------------------


def _git_config_user_name(search_dirs: list[Path]) -> str | None:
    """Read `git config --get user.name` without running Git hooks."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd: Path | None = None
    for candidate in search_dirs:
        if candidate.is_dir():
            cwd = candidate
            break
    proc = subprocess.run(
        [git_bin, "-c", "core.hooksPath=/dev/null", "config", "--get", "user.name"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _resolve_current_owner(ctx: WorkspaceContext) -> str | None:
    """Resolve current engineer handle from `FORGECRUISE_OWNER`, config, or `git user.name`."""
    env_owner = os.environ.get(ENV_OWNER, "").strip()
    if env_owner:
        return env_owner
    if ctx.config.owner_filter:
        return ctx.config.owner_filter
    return _git_config_user_name([ctx.target_repo, ctx.workspace_root, Path.cwd()])


@spec_app.command("list")
def cmd_spec_list(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter specs by owner handle (or 'me')."),
    ] = None,
    target_branch: Annotated[
        str | None,
        typer.Option(
            "--target-branch",
            help="Filter specs by target_branch (or promote_from for Promotion Specs).",
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List all active and archived Specs with dependency and gate metadata."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    specs = spec_store.list_specs(include_archived=True)
    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(specs)
        views = store.build_spec_views(
            specs,
            cli_project_flag=ctx.cli_project_flag,
            default_branch=ctx.config.default_branch,
        )

    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            resolved_owner = _resolve_current_owner(ctx)
            if not resolved_owner:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
        else:
            resolved_owner = raw_owner
        target_owner = resolved_owner.lower()
        views = [
            view
            for view in views
            if view.owner is not None and view.owner.strip().lower() == target_owner
        ]

    if target_branch is not None and target_branch.strip():
        branch_name = target_branch.strip()
        views = [
            view
            for view in views
            if view.target_branch == branch_name or view.promote_from == branch_name
        ]

    if json_mode:
        _emit_json([view.model_dump(mode="json") for view in views])
        return

    table = Table(title=f"ForgeCruise Spec Contracts ({ctx.config.project_name})")
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Owner")
    table.add_column("Dispatch")
    table.add_column("Target")
    table.add_column("Gate")
    table.add_column("Title")
    for view in views:
        if view.promote_from:
            target_display = (
                f"promote:{view.promote_from} -> {view.target_branch} "
                f"({view.branch_merged_count}/{view.branch_total_count})"
            )
        else:
            target_display = view.target_branch
        table.add_row(
            view.id,
            view.kind.value,
            view.status.value,
            view.owner or "-",
            view.dispatch_mode.value,
            target_display,
            view.active_gate.value if view.active_gate else "-",
            view.title,
        )
    console.print(table)


@spec_app.command("show")
def cmd_spec_show(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Inspect a single Spec contract and its latest run status."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        target = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    specs = spec_store.list_specs(include_archived=True)
    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(specs)
        views = {
            v.id: v
            for v in store.build_spec_views(
                specs,
                cli_project_flag=ctx.cli_project_flag,
                default_branch=ctx.config.default_branch,
            )
        }
    view = views[target.id]

    if json_mode:
        _emit_json(view.model_dump(mode="json"))
        return

    console.print(f"[bold]{view.id}[/bold] — {view.title}")
    console.print(
        f"Kind: [cyan]{view.kind.value}[/cyan] | Status: [bold]{view.status.value}[/bold] | "
        f"Owner: {view.owner or '-'} | Dispatch: {view.dispatch_mode.value} | "
        f"Target: `{view.target_branch}` | File: `{view.file_path}`"
    )
    if view.promote_from:
        promo_parts = [
            f"Promote: `{view.promote_from}` -> `{view.target_branch}`",
            f"Progress: {view.branch_merged_count}/{view.branch_total_count} merged",
        ]
        if view.merge_strategy:
            promo_parts.append(f"Merge Strategy: {view.merge_strategy.value}")
        console.print(" | ".join(promo_parts))
        if view.branch_member_ids:
            console.print(f"Members: {', '.join(view.branch_member_ids)}")
        if view.pending_branch_specs:
            console.print(f"Pending Branch Specs: {', '.join(view.pending_branch_specs)}")
    else:
        meta_parts: list[str] = []
        if view.base_branch:
            meta_parts.append(f"Base Branch: `{view.base_branch}`")
        if view.merge_strategy:
            meta_parts.append(f"Merge Strategy: {view.merge_strategy.value}")
        if view.promotion_spec_id:
            meta_parts.append(f"Promotion Spec: {view.promotion_spec_id}")
        if view.status == SpecStatus.MERGED and not view.landed_on_default_branch:
            meta_parts.append("Pending promotion")
        if meta_parts:
            console.print(" | ".join(meta_parts))
    if view.reviewers:
        console.print(f"Reviewers: {', '.join(view.reviewers)}")
    if view.active_gate:
        console.print(f"[yellow]Needs You ({view.active_gate.value}):[/yellow] {view.gate_reason}")
    if view.suggested_cli:
        console.print(f"Action: [bold]{view.suggested_cli}[/bold]")
    console.print("\n" + view.body_markdown.strip())


@spec_app.command("new")
def cmd_spec_new(
    kind: SpecKind,
    slug: str,
    title: Annotated[str | None, typer.Option("--title")] = None,
    target_branch: Annotated[str | None, typer.Option("--target-branch")] = None,
    base_branch: Annotated[
        str | None,
        typer.Option(
            "--base-branch",
            help="Base branch to provision target_branch from when starting an integration branch.",
        ),
    ] = None,
    depends_on: Annotated[list[str] | None, typer.Option("--depends-on")] = None,
    allowed_path: Annotated[list[str] | None, typer.Option("--allowed-path")] = None,
    spec_review: Annotated[bool | None, typer.Option("--spec-review/--no-spec-review")] = None,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Spec owner handle (defaults to FORGECRUISE_OWNER or git)."),
    ] = None,
    reviewer: Annotated[
        list[str] | None,
        typer.Option("--reviewer", help="Suggested reviewer handle (repeatable)."),
    ] = None,
    dispatch_mode: Annotated[
        DispatchMode | None,
        typer.Option("--dispatch-mode", help="Dispatch routing preference (local, shared, any)."),
    ] = None,
    spec_id: Annotated[
        str | None,
        typer.Option("--id", help="Explicit Spec ID override (e.g. FEAT-DS-001)."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Create a new unified Spec contract under `specs/active/<ID>-<slug>/spec.md`."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    if owner is None or owner.strip().lower() == "me":
        resolved_owner = _resolve_current_owner(ctx)
    else:
        resolved_owner = owner.strip() or None

    resolved_dispatch = (
        dispatch_mode if dispatch_mode is not None else ctx.config.default_dispatch_mode
    )
    try:
        created = spec_store.create_spec(
            kind=kind,
            slug=slug,
            title=title,
            target_branch=target_branch or ctx.config.default_branch,
            base_branch=base_branch,
            spec_id=spec_id,
            spec_id_strategy=ctx.config.spec_id_strategy,
            owner=resolved_owner,
            reviewers=reviewer,
            dispatch_mode=resolved_dispatch,
            depends_on=depends_on,
            allowed_paths=allowed_path,
            spec_review=spec_review,
        )
    except SpecValidationError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs())
        store.append_event(
            "spec.created", f"Created {created.id} ({created.title}).", spec_id=created.id
        )

    if json_mode:
        _emit_json(created.model_dump(mode="json"))
    else:
        console.print(f"[green]Created[/green] [bold]{created.id}[/bold] at `{created.file_path}`")


@spec_app.command("retarget")
def cmd_spec_retarget(
    spec_ids: Annotated[
        list[str],
        typer.Argument(help="One or more Spec IDs to retarget onto `--target-branch`."),
    ],
    target_branch: Annotated[
        str,
        typer.Option("--target-branch", help="Destination target branch for the selected Specs."),
    ],
    base_branch: Annotated[
        str | None,
        typer.Option(
            "--base-branch",
            help="Optional base branch used to provision `--target-branch`.",
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Atomically retarget mutable pre-execution Specs onto a shared development branch."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    normalized_ids = list(dict.fromkeys(sid.strip().upper() for sid in spec_ids if sid.strip()))
    if not normalized_ids:
        _fail("Provide at least one Spec ID to retarget.", json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        for sid in normalized_ids:
            for run in store.list_runs(spec_id=sid):
                if run.phase.is_transient:
                    _fail(
                        f"Cannot retarget {sid}: active run {run.id} is in phase "
                        f"{run.phase.value!r}.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
                if run.pr_number is not None:
                    _fail(
                        f"Cannot retarget {sid}: run {run.id} already has PR #{run.pr_number}.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return

        try:
            updated = spec_store.retarget_specs(
                normalized_ids,
                target_branch=target_branch,
                base_branch=base_branch,
            )
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        store.sync_specs(spec_store.list_specs(include_archived=True))
        for spec in updated:
            store.append_event(
                "spec.updated",
                f"Retargeted {spec.id} to target_branch={spec.target_branch!r}.",
                spec_id=spec.id,
                payload={
                    "target_branch": spec.target_branch,
                    "base_branch": spec.base_branch,
                },
            )

    if json_mode:
        _emit_json([spec.model_dump(mode="json") for spec in updated])
    else:
        for spec in updated:
            base_note = f" (base: `{spec.base_branch}`)" if spec.base_branch else ""
            console.print(
                f"[green]Retargeted[/green] [bold]{spec.id}[/bold] -> "
                f"`{spec.target_branch}`{base_note}"
            )


@spec_app.command("promote")
def cmd_spec_promote(
    source_branch: Annotated[
        str,
        typer.Argument(help="Integration branch to promote (`promote_from`)."),
    ],
    into: Annotated[
        str,
        typer.Option("--into", help="Destination target branch to promote into."),
    ],
    title: Annotated[str | None, typer.Option("--title")] = None,
    slug: Annotated[str | None, typer.Option("--slug")] = None,
    kind: Annotated[SpecKind, typer.Option("--kind")] = SpecKind.FEAT,
    spec_id: Annotated[str | None, typer.Option("--id")] = None,
    merge_strategy: Annotated[
        MergeStrategy | None,
        typer.Option("--merge-strategy", help="PR merge strategy (squash, merge, rebase)."),
    ] = None,
    base_sync: Annotated[
        BaseSyncStrategy,
        typer.Option(
            "--base-sync",
            help="Target-branch drift verification strategy (trial_merge, merge_base, none).",
        ),
    ] = BaseSyncStrategy.TRIAL_MERGE,
    verify_cmd: Annotated[str | None, typer.Option("--verify-cmd")] = None,
    integration_review: Annotated[
        bool,
        typer.Option(
            "--integration-review/--no-integration-review",
            help="Run holistic 0-lessons Independent Review before Promotion merge.",
        ),
    ] = True,
    wait_for_branch_specs: Annotated[
        bool,
        typer.Option(
            "--wait-for-branch-specs/--no-wait-for-branch-specs",
            help="Wait for all non-closed Specs targeting source_branch to merge first.",
        ),
    ] = True,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Spec owner handle (defaults to FORGECRUISE_OWNER or git)."),
    ] = None,
    ready: Annotated[
        bool,
        typer.Option("--ready", help="Immediately mark the Promotion Spec ready."),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Create a Promotion Spec consolidating an integration branch into `--into`."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    if owner is None or owner.strip().lower() == "me":
        resolved_owner = _resolve_current_owner(ctx)
    else:
        resolved_owner = owner.strip() or None

    try:
        created = spec_store.create_promotion_spec(
            promote_from=source_branch,
            target_branch=into,
            kind=kind,
            title=title,
            slug=slug,
            spec_id=spec_id,
            merge_strategy=merge_strategy,
            integration_review=integration_review,
            wait_for_branch_specs=wait_for_branch_specs,
            base_sync_strategy=base_sync,
            verify_cmd=verify_cmd,
            owner=resolved_owner,
            dispatch_mode=ctx.config.default_dispatch_mode,
        )
        if ready:
            created = spec_store.mark_ready(created.id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        store.append_event(
            "spec.created",
            f"Created Promotion Spec {created.id} ({created.promote_from} -> "
            f"{created.target_branch}).",
            spec_id=created.id,
        )

    if json_mode:
        _emit_json(created.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Created Promotion Spec[/green] [bold]{created.id}[/bold] "
            f"(`{created.promote_from}` -> `{created.target_branch}`, "
            f"status={created.status.value}, members={len(created.depends_on)}) "
            f"at `{created.file_path}`"
        )


@spec_app.command("check")
def cmd_spec_check(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Validate Spec frontmatter, markdown body, and dependency graph acyclicity."""
    _ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        issues = spec_store.check_spec(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    ok = len(issues) == 0
    if json_mode:
        _emit_json({"ok": ok, "spec_id": spec_id.strip().upper(), "issues": issues})
    elif ok:
        console.print(f"[green]Spec {spec_id.strip().upper()} is valid.[/green]")
    else:
        for issue in issues:
            err_console.print(f"- {issue}")

    if not ok:
        raise typer.Exit(code=1)


@spec_app.command("ready")
def cmd_spec_ready(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Mark a draft Spec ready (pauses at `review_required` when `spec_review: true`)."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        updated = spec_store.mark_ready(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs())
        store.append_event(
            "spec.updated",
            f"Spec {updated.id} transitioned to {updated.status.value}.",
            spec_id=updated.id,
        )

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Spec {updated.id}[/green] status -> [bold]{updated.status.value}[/bold]"
        )


@spec_app.command("approve")
def cmd_spec_approve(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Approve a `review_required` Spec contract so autonomous execution can proceed."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        approved = spec_store.approve_spec(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs())
        store.append_event(
            "spec.approved",
            f"Spec {approved.id} approved and marked ready.",
            spec_id=approved.id,
        )

    if json_mode:
        _emit_json(approved.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Approved {approved.id}[/green]; status -> [bold]{approved.status.value}[/bold]"
        )


@spec_app.command("claim")
def cmd_spec_claim(
    spec_id: str,
    ade_provider: Annotated[
        str | None,
        typer.Option("--ade-provider", help="Optional ADE provider identifier (e.g. orca)."),
    ] = None,
    workspace_ref: Annotated[
        str | None,
        typer.Option("--workspace-ref", help="Optional ADE workspace reference."),
    ] = None,
    session_ref: Annotated[
        str | None,
        typer.Option("--session-ref", help="Optional ADE agent session reference."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Validate readiness & dependencies, claim a Spec in `fc/state`, and return its contract."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if spec.archived or spec.status != SpecStatus.READY:
        _fail(
            f"Spec {spec.id} is not claimable (status={spec.status.value}, "
            f"archived={spec.archived}).",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    if spec.spec_review and not spec.spec_approved:
        _fail(
            f"Spec {spec.id} requires upfront spec approval (`spec_approved: true`) before claim.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    all_specs = spec_store.list_specs(include_archived=True)
    specs_by_id = {item.id: item for item in all_specs}
    unmet_deps = [
        dep
        for dep in spec.depends_on
        if dep not in specs_by_id or specs_by_id[dep].status != SpecStatus.MERGED
    ]
    if unmet_deps:
        _fail(
            f"Spec {spec.id} has unmet dependencies: {', '.join(unmet_deps)}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    spec_sha = compute_spec_sha(spec)
    branch_name = (
        spec.promote_from
        if spec.is_promotion and spec.promote_from
        else f"fc/{spec.id}-{spec.slug}"
    )
    lessons = LessonInjector(lesson_store).select_for_coding(spec)

    claimed_envelope: HandoffEnvelope | None = None
    if ctx.config.handoff_mode == HandoffMode.GIT_STATE:
        channel = GitStateChannel(
            ctx.workspace_root,
            handoff_branch=ctx.config.handoff_branch,
            single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        )
        envelope = HandoffEnvelope(
            project_id=ctx.project_id or ctx.config.project_name,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=ctx.config.resolved_host_id(),
            stage=HandoffStage.DISPATCH,
            state=HandoffState.CLAIMING,
            branch_name=branch_name,
            lessons_used=[lesson.id for lesson in lessons],
            ade_provider=ade_provider,
            ade_workspace_ref=workspace_ref,
            ade_session_ref=session_ref,
        )
        try:
            claimed_envelope = channel.claim_spec(envelope, allow_same_host_reclaim=True)
        except (ClaimConflictError, HandoffError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    payload = {
        "ok": True,
        "spec_id": spec.id,
        "spec_sha": spec_sha,
        "branch_name": branch_name,
        "target_branch": spec.target_branch,
        "spec": spec.model_dump(mode="json"),
        "lessons": [lesson.model_dump(mode="json") for lesson in lessons],
        "claimed_in_handoff": claimed_envelope is not None,
        "envelope": claimed_envelope.model_dump(mode="json") if claimed_envelope else None,
    }
    if json_mode:
        _emit_json(payload)
    else:
        claim_note = " (claimed in fc/state)" if claimed_envelope is not None else ""
        console.print(
            f"[green]Claimed {spec.id}[/green]{claim_note} — branch `{branch_name}`, "
            f"lessons={len(lessons)}, spec_sha=`{spec_sha[:12]}`"
        )


# ----------------------------------------------------------------------
# ADE-Agnostic Atomic Primitives: `check paths`, `verify`, `review`
# ----------------------------------------------------------------------


@check_app.command("paths")
def cmd_check_paths(
    spec_id: str,
    worktree: Annotated[
        Path,
        typer.Option("--worktree", help="Path to the isolated Git worktree to inspect."),
    ],
    base_sha: Annotated[
        str | None,
        typer.Option("--base-sha", help="Explicit base commit SHA (defaults to merge-base)."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Deterministically verify worktree changes against `allowed_paths` and `protected_paths`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    wt_path = worktree.expanduser().resolve()
    if not wt_path.is_dir():
        _fail(f"Worktree directory not found: {wt_path}", json_mode=json_mode, exit_code=1)
        return

    try:
        with RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            boundary = engine.check_worktree_paths(spec, wt_path, base_sha=base_sha)
    except (WorkspaceError, GitHostError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": boundary.passed,
        "spec_id": spec.id,
        "worktree": str(wt_path),
        **boundary.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    elif boundary.passed:
        console.print(
            f"[green]Path boundaries clean[/green] for [bold]{spec.id}[/bold] "
            f"({len(boundary.changed_files)} changed file(s))."
        )
    else:
        err_console.print(
            f"[bold red]Path boundary violation[/bold red] for [bold]{spec.id}[/bold]: "
            f"{boundary.reason}"
        )

    if not boundary.passed:
        raise typer.Exit(code=1)


@app.command("verify")
def cmd_verify(
    spec_id: str,
    worktree: Annotated[
        Path,
        typer.Option("--worktree", help="Path to the isolated Git worktree to verify."),
    ],
    stage: Annotated[
        VerifyStage,
        typer.Option("--stage", help="Verification stage profile (dispatch or converge)."),
    ] = VerifyStage.DISPATCH,
    cmd: Annotated[
        str | None,
        typer.Option("--cmd", help="Optional explicit verification command override."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Execute deterministic verification in a sanitized environment inside `--worktree`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    wt_path = worktree.expanduser().resolve()
    if not wt_path.is_dir():
        _fail(f"Worktree directory not found: {wt_path}", json_mode=json_mode, exit_code=1)
        return

    try:
        with RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            result = engine.verify_worktree(
                spec,
                wt_path,
                stage=stage.value,
                verify_cmd=cmd,
            )
    except (WorkspaceError, GitHostError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": result.succeeded,
        "spec_id": spec.id,
        "stage": stage.value,
        "worktree": str(wt_path),
        **result.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    elif result.succeeded:
        console.print(
            f"[green]Verification passed[/green] for [bold]{spec.id}[/bold] "
            f"(`{result.command}`, {result.duration_ms}ms)."
        )
    else:
        err_console.print(
            f"[bold red]Verification failed[/bold red] for [bold]{spec.id}[/bold] "
            f"(exit={result.exit_code}, `{result.command}`)."
        )
        if result.combined_output:
            err_console.print(result.combined_output)

    if not result.succeeded:
        raise typer.Exit(code=1)


@app.command("review")
def cmd_review(
    spec_id: str,
    worktree: Annotated[
        Path,
        typer.Option("--worktree", help="Path to the isolated Git worktree to review."),
    ],
    base_sha: Annotated[
        str | None,
        typer.Option("--base-sha", help="Explicit base commit SHA (defaults to merge-base)."),
    ] = None,
    runner: Annotated[
        RunnerKind | None,
        typer.Option("--runner", help="Optional reviewer backend override."),
    ] = None,
    round_num: Annotated[
        int,
        typer.Option("--round", min=0, help="Review round index (default 0)."),
    ] = 0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Execute epistemically isolated independent review (0 Lessons + read-only worktree)."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    wt_path = worktree.expanduser().resolve()
    if not wt_path.is_dir():
        _fail(f"Worktree directory not found: {wt_path}", json_mode=json_mode, exit_code=1)
        return

    try:
        with RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            override_runner: AgentRunner | None = None
            if runner is not None:
                override_runner = _build_runner(
                    runner,
                    antigravity_model=(
                        ctx.config.review_antigravity_model or ctx.config.antigravity_model
                    ),
                    coding_timeout_sec=ctx.config.coding_timeout_sec,
                    review_timeout_sec=ctx.config.review_timeout_sec,
                    orca_config=ctx.config.orca,
                    sandbox=engine.sandbox,
                )
            review_res = engine.review_worktree(
                spec,
                wt_path,
                base_sha=base_sha,
                round_num=round_num,
                runner=override_runner,
            )
    except (
        WorkspaceError,
        GitHostError,
        ReadOnlyReviewViolationError,
        RunnerExecutionError,
    ) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": review_res.passed,
        "passed": review_res.passed,
        "spec_id": spec.id,
        "round": round_num,
        "worktree": str(wt_path),
        **review_res.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    elif review_res.passed:
        console.print(
            f"[green]Independent review passed[/green] for [bold]{spec.id}[/bold] "
            f"(round {round_num}, {len(review_res.findings)} finding(s)): {review_res.summary}"
        )
    else:
        blocking = [f for f in review_res.findings if f.severity.blocks_merge]
        err_console.print(
            f"[bold red]Independent review blocked[/bold red] for [bold]{spec.id}[/bold] "
            f"({len(blocking)} blocking finding(s)): {review_res.summary}"
        )
        for item in blocking:
            loc = f" ({item.file_path}:{item.line})" if item.file_path else ""
            err_console.print(f"- [{item.severity.value.upper()}] {item.title}{loc}: {item.detail}")

    if not review_res.passed:
        raise typer.Exit(code=1)


# ----------------------------------------------------------------------
# `run` subcommands
# ----------------------------------------------------------------------


def _resolve_owner_option(
    ctx: WorkspaceContext,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            resolved = _resolve_current_owner(ctx)
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return ctx.config.owner_filter


def _resolve_workspace_banner_role(
    ws_cfg: WorkspaceConfig,
    local_cfg: LocalOverridesConfig,
    cli_role: WorkerRole | None,
) -> WorkerRole:
    """Resolve effective workspace default role for startup banner display."""
    if cli_role is not None:
        return cli_role
    raw_env = os.environ.get(ENV_WORKER_ROLE, "").strip().lower()
    if raw_env:
        try:
            return WorkerRole(raw_env)
        except ValueError as exc:
            valid = ", ".join(item.value for item in WorkerRole)
            raise ConfigError(
                f"Invalid {ENV_WORKER_ROLE}={raw_env!r}; expected one of: {valid}"
            ) from exc
    if local_cfg.worker_role is not None:
        return local_cfg.worker_role
    return ws_cfg.worker_role


def _resolve_workspace_owner_option(
    ws_root: Path,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            env_owner = os.environ.get(ENV_OWNER, "").strip()
            if env_owner:
                return env_owner
            ws_cfg = load_workspace_config(ws_root)
            local_cfg = load_local_overrides(ws_root)
            configured = local_cfg.owner_filter or ws_cfg.owner_filter
            if configured:
                return configured
            resolved = _git_config_user_name([ws_root, Path.cwd()])
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return None


@run_app.command("precheck")
def cmd_run_precheck(
    role: Annotated[
        WorkerRole | None,
        typer.Option("--role", help="Worker role filter (all, dispatch, converge)."),
    ] = None,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter specs by owner handle (or 'me')."),
    ] = None,
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Probe actionable work across all projects in a multi-project workspace.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Zero-token, side-effect-free readiness probe (exit 0 if actionable work exists, 1 idle)."""
    if all_projects:
        if project is not None:
            _fail(
                "Cannot combine `--all-projects` with `--project`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        if repo is not None:
            _fail(
                "Cannot combine `--all-projects` with `--repo`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return

        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            daemon = WorkspaceDaemon(ws_root, engine_factory=_build_engine, ensure_repos=False)
            pending = daemon.inspect_pending_work(
                worker_role=role,
                owner_filter=resolved_owner,
            )
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        except (WorkspaceError, GitHostError, HandoffError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        actionable = len(pending) > 0
        payload: dict[str, Any] = {
            "ok": actionable,
            "actionable": actionable,
            "all_projects": True,
            "workspace_root": str(ws_root),
            "role": role.value if role is not None else None,
            "owner": resolved_owner,
            "count": len(pending),
            "pending": pending,
        }
        if json_mode:
            _emit_json(payload)
        elif actionable:
            console.print(
                f"[green]Actionable work found[/green] ({len(pending)} item(s) across workspace)."
            )
            for item in pending:
                proj_label = f"[{item.get('project_id')}] " if item.get("project_id") else ""
                console.print(
                    f"  - {proj_label}{item.get('spec_id')} ({item.get('action')}, "
                    f"stage={item.get('stage')})"
                )
        else:
            console.print("[dim]Idle: no actionable Specs found across workspace.[/dim]")

        if not actionable:
            raise typer.Exit(code=1)
        return

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    resolved_role = role if role is not None else ctx.config.worker_role
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
    try:
        with RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            pending = engine.inspect_pending_work(
                worker_role=resolved_role,
                owner_filter=resolved_owner,
            )
    except (WorkspaceError, GitHostError, HandoffError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    actionable = len(pending) > 0
    payload = {
        "ok": actionable,
        "actionable": actionable,
        "all_projects": False,
        "project_id": ctx.project_id,
        "role": resolved_role.value,
        "owner": resolved_owner,
        "count": len(pending),
        "pending": pending,
    }
    if json_mode:
        _emit_json(payload)
    elif actionable:
        console.print(f"[green]Actionable work found[/green] ({len(pending)} item(s)).")
        for item in pending:
            console.print(
                f"  - {item.get('spec_id')} ({item.get('action')}, stage={item.get('stage')})"
            )
    else:
        console.print("[dim]Idle: no actionable Specs found.[/dim]")

    if not actionable:
        raise typer.Exit(code=1)


@run_app.command("once")
def cmd_run_once(
    spec: Annotated[str | None, typer.Option("--spec", help="Optional target Spec ID.")] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain",
            help="Continuously drain all parallel and dependent ready Specs to completion.",
        ),
    ] = False,
    role: Annotated[
        WorkerRole | None,
        typer.Option("--role", help="Worker role for this pass (all, dispatch, converge)."),
    ] = None,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter specs by owner handle (or 'me')."),
    ] = None,
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Orchestrate all registered projects in a multi-project workspace.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Reconcile interrupted runs and execute one synchronous orchestration pass."""
    if all_projects:
        if project is not None:
            _fail(
                "Cannot combine `--all-projects` with `--project`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        if spec is not None:
            _fail(
                "Cannot combine `--all-projects` with `--spec`; pass `--project <id> --spec <ID>`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        if repo is not None:
            _fail(
                "Cannot combine `--all-projects` with `--repo`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        if drain:
            _fail(
                "Cannot combine `--all-projects` with `--drain`; "
                "use `--project <id> --drain` or `forgecruise run daemon --all-projects`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return

        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            daemon = WorkspaceDaemon(ws_root, engine_factory=_build_engine)
            tick_result = daemon.tick(
                worker_role=role,
                owner_filter=resolved_owner,
                reconcile=True,
            )
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        except (WorkspaceError, GitHostError, HandoffError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        payload = {
            "ok": len(tick_result.errors) == 0,
            "all_projects": True,
            "workspace_root": tick_result.workspace_root,
            "role": tick_result.role,
            "owner": tick_result.owner,
            "control_plane_synced": tick_result.control_plane_synced,
            "control_plane_error": tick_result.control_plane_error,
            "projects": [p.model_dump(mode="json") for p in tick_result.projects],
            "recovered_runs": [r.model_dump(mode="json") for r in tick_result.recovered_runs],
            "executed_runs": [r.model_dump(mode="json") for r in tick_result.executed_runs],
            "errors": tick_result.errors,
        }
        if json_mode:
            _emit_json(payload)
        else:
            if tick_result.control_plane_error:
                err_console.print(
                    f"[yellow]Control-plane sync warning:[/yellow] "
                    f"{tick_result.control_plane_error}"
                )
            for proj_id, err_msg in tick_result.errors.items():
                err_console.print(f"[yellow][{proj_id}] Error:[/yellow] {err_msg}")
            if not tick_result.executed_runs:
                console.print("[dim]No dispatchable ready Specs found across workspace.[/dim]")
            for run in tick_result.executed_runs:
                proj_label = f"[{run.project_id}] " if run.project_id else ""
                console.print(
                    f"{proj_label}Run [bold]{run.id}[/bold] ({run.spec_id}) -> "
                    f"[cyan]{run.phase.value}[/cyan]"
                )
        return

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    resolved_role = role if role is not None else ctx.config.worker_role
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
    lock_path = ctx.state_dir / "orchestrator.lock"
    try:
        with ProcessFileLock(lock_path, mode="run_once"), RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=True)
            if ctx.config.handoff_mode == HandoffMode.GIT_STATE:
                engine.sync_control_plane()
            recovered = engine.reconcile_interrupted_runs()
            if drain and spec is None:
                stop_event = threading.Event()
                force_stop_event = threading.Event()
                scheduler = ConcurrentScheduler(
                    engine,
                    interval=0.5,
                    worker_role=resolved_role,
                    owner_filter=resolved_owner,
                    stop_event=stop_event,
                    force_stop_event=force_stop_event,
                )

                def _handle_drain_stop(_signum: int, _frame: Any) -> None:
                    if not stop_event.is_set():
                        stop_event.set()
                        scheduler.request_stop(force=False)
                    else:
                        force_stop_event.set()
                        scheduler.request_stop(force=True)

                is_main = threading.current_thread() is threading.main_thread()
                prev_sigterm = (
                    signal.signal(signal.SIGTERM, _handle_drain_stop) if is_main else None
                )
                prev_sigint = signal.signal(signal.SIGINT, _handle_drain_stop) if is_main else None
                try:
                    scheduler.run_forever(drain=True)
                finally:
                    if is_main:
                        signal.signal(signal.SIGTERM, prev_sigterm)
                        signal.signal(signal.SIGINT, prev_sigint)
                executed = scheduler.completed_runs
            else:
                executed = engine.tick(
                    spec_id=spec,
                    worker_role=resolved_role,
                    owner_filter=resolved_owner,
                )
    except (OrchestratorLockError, WorkspaceError, GitHostError, HandoffError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": True,
        "role": resolved_role.value,
        "owner": resolved_owner,
        "recovered_runs": [r.model_dump(mode="json") for r in recovered],
        "executed_runs": [r.model_dump(mode="json") for r in executed],
    }
    if json_mode:
        _emit_json(payload)
    else:
        if not executed:
            console.print("[dim]No dispatchable ready Specs found.[/dim]")
        for run in executed:
            console.print(
                f"Run [bold]{run.id}[/bold] ({run.spec_id}) -> [cyan]{run.phase.value}[/cyan]"
            )


@run_app.command("daemon")
def cmd_run_daemon(
    interval: Annotated[float, typer.Option("--interval", min=0.2)] = 5.0,
    max_cycles: Annotated[int | None, typer.Option("--max-cycles", min=1)] = None,
    role: Annotated[
        WorkerRole | None,
        typer.Option("--role", help="Worker role for this daemon (all, dispatch, converge)."),
    ] = None,
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter specs by owner handle (or 'me')."),
    ] = None,
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Continuously orchestrate all registered projects in a multi-project workspace.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Continuously poll and drive ready Specs as a single-writer local daemon."""
    if all_projects:
        if project is not None:
            _fail(
                "Cannot combine `--all-projects` with `--project`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
        if repo is not None:
            _fail(
                "Cannot combine `--all-projects` with `--repo`.",
                json_mode=json_mode,
                exit_code=2,
            )
            return

        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            ws_cfg = load_workspace_config(ws_root)
            local_cfg = load_local_overrides(ws_root)
            banner_role = _resolve_workspace_banner_role(ws_cfg, local_cfg, role)
            daemon = WorkspaceDaemon(ws_root, engine_factory=_build_engine)
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return

        cycles = 0
        total_executed = 0
        last_errors: dict[str, str] = {}
        stop_requested = False

        def _handle_ws_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            stop_requested = True

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_ws_stop)
        prev_sigint = signal.signal(signal.SIGINT, _handle_ws_stop)

        try:
            if not json_mode:
                owner_note = f", owner={resolved_owner}" if resolved_owner else ""
                console.print(
                    f"[green]Workspace daemon started[/green] (workspace={ws_root.name}, "
                    f"role={banner_role.value}{owner_note}, "
                    f"max_concurrent_runs={ws_cfg.max_concurrent_runs}, interval={interval}s)"
                )
                sys.stdout.flush()

            try:
                recovered, rec_errors = daemon.reconcile_interrupted_runs()
                if recovered and not json_mode:
                    console.print(
                        f"[cyan]Recovered {len(recovered)} interrupted run(s) "
                        "across workspace.[/cyan]"
                    )
                    sys.stdout.flush()
                for proj_id, err_msg in rec_errors.items():
                    if not json_mode:
                        err_console.print(
                            f"[yellow][{proj_id}] Startup reconciliation error:[/yellow] {err_msg}"
                        )
            except Exception as exc:
                if not json_mode:
                    err_console.print(f"[yellow]Startup reconciliation error: {exc}[/yellow]")

            while not stop_requested:
                try:
                    tick_result = daemon.tick(
                        worker_role=role,
                        owner_filter=resolved_owner,
                        reconcile=False,
                        start_index=cycles,
                    )
                    total_executed += len(tick_result.executed_runs)
                    last_errors = dict(tick_result.errors)
                    if not json_mode:
                        if tick_result.control_plane_error:
                            err_console.print(
                                f"[yellow]Control-plane sync warning:[/yellow] "
                                f"{tick_result.control_plane_error}"
                            )
                        for proj_id, err_msg in tick_result.errors.items():
                            err_console.print(f"[yellow][{proj_id}] Tick error:[/yellow] {err_msg}")
                        for run in tick_result.executed_runs:
                            proj_label = f"[{run.project_id}] " if run.project_id else ""
                            console.print(
                                f"{proj_label}Run [bold]{run.id}[/bold] ({run.spec_id}) -> "
                                f"[cyan]{run.phase.value}[/cyan]"
                            )
                        if tick_result.executed_runs or tick_result.errors:
                            sys.stdout.flush()
                except Exception as exc:
                    last_errors = {"_workspace": str(exc)}
                    if not json_mode:
                        err_console.print(f"[yellow]Workspace daemon tick error: {exc}[/yellow]")

                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break

                deadline = time.monotonic() + interval
                while not stop_requested and time.monotonic() < deadline:
                    time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

        if json_mode:
            _emit_json(
                {
                    "ok": True,
                    "all_projects": True,
                    "cycles": cycles,
                    "executed_runs": total_executed,
                    "errors": last_errors,
                }
            )
        else:
            console.print(f"[green]Workspace daemon stopped[/green] after {cycles} cycle(s).")
        return

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    cfg = ctx.config
    resolved_role = role if role is not None else cfg.worker_role
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
    lock_path = ctx.state_dir / "orchestrator.lock"

    console_lock = threading.Lock()
    stop_event = threading.Event()
    force_stop_event = threading.Event()
    scheduler_ref: list[ConcurrentScheduler] = []

    def _handle_stop(_signum: int, _frame: Any) -> None:
        if not stop_event.is_set():
            stop_event.set()
            if scheduler_ref:
                scheduler_ref[0].request_stop(force=False)
        else:
            force_stop_event.set()
            if scheduler_ref:
                scheduler_ref[0].request_stop(force=True)

    token_provider = _build_github_token_provider(cfg)
    summary = SchedulerSummary()

    try:
        with ProcessFileLock(lock_path, mode="daemon"):
            is_main = threading.current_thread() is threading.main_thread()
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop) if is_main else None
            prev_sigint = signal.signal(signal.SIGINT, _handle_stop) if is_main else None
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                    repo_manager = RepoManager(
                        token_provider=token_provider,
                        host_auth=cfg.host_auth,
                        repo_locks=engine.repo_locks,
                    )

                    def _on_run_complete(run: RunRecord) -> None:
                        if not json_mode:
                            with console_lock:
                                console.print(
                                    f"Run [bold]{run.id}[/bold] ({run.spec_id}) -> "
                                    f"[cyan]{run.phase.value}[/cyan]"
                                )
                                sys.stdout.flush()

                    def _on_error(err_msg: str) -> None:
                        if not json_mode:
                            with console_lock:
                                err_console.print(f"[yellow]{err_msg}[/yellow]")
                                sys.stderr.flush()

                    def _on_draining(in_flight_count: int, grace_sec: float) -> None:
                        if not json_mode and stop_event.is_set():
                            with console_lock:
                                console.print(
                                    f"[yellow]Graceful shutdown:[/yellow] waiting up to "
                                    f"{grace_sec:g}s for {in_flight_count} in-flight run(s) "
                                    "(send SIGINT/SIGTERM again to force stop)."
                                )
                                sys.stdout.flush()

                    if not json_mode:
                        owner_note = f", owner={resolved_owner}" if resolved_owner else ""
                        with console_lock:
                            console.print(
                                f"[green]Daemon started[/green] (project={cfg.project_name}, "
                                f"role={resolved_role.value}{owner_note}, "
                                f"concurrency={cfg.max_concurrent_runs}, "
                                f"runner={cfg.runner.value}, host={cfg.host.value}, "
                                f"interval={interval}s)"
                            )
                            sys.stdout.flush()

                    try:
                        if ctx.is_managed_checkout:
                            repo_manager.ensure_ready(ctx, fetch=True, run_setup=False)
                        if cfg.handoff_mode == HandoffMode.GIT_STATE:
                            engine.sync_control_plane()
                        recovered = engine.reconcile_interrupted_runs()
                        if recovered and not json_mode:
                            with console_lock:
                                console.print(
                                    f"[cyan]Recovered {len(recovered)} interrupted run(s).[/cyan]"
                                )
                                sys.stdout.flush()
                    except Exception as exc:
                        err_msg = f"Startup reconciliation error: {exc}"
                        _on_error(err_msg)
                        store.append_event("daemon.error", err_msg)

                    def _fetch_remotes() -> None:
                        if ctx.is_managed_checkout:
                            repo_manager.ensure_ready(ctx, fetch=True, run_setup=False)
                        if cfg.handoff_mode == HandoffMode.GIT_STATE:
                            engine.sync_control_plane()
                            engine._fetch_target_origin()

                    fetch_cb = (
                        _fetch_remotes
                        if (ctx.is_managed_checkout or cfg.handoff_mode == HandoffMode.GIT_STATE)
                        else None
                    )
                    scheduler = ConcurrentScheduler(
                        engine,
                        interval=interval,
                        fetch_fn=fetch_cb,
                        worker_role=resolved_role,
                        owner_filter=resolved_owner,
                        on_run_complete=_on_run_complete,
                        on_error=_on_error,
                        on_draining=_on_draining,
                        stop_event=stop_event,
                        force_stop_event=force_stop_event,
                    )
                    scheduler_ref.append(scheduler)
                    summary = scheduler.run_forever(max_cycles=max_cycles, drain=False)
            finally:
                if is_main:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                    signal.signal(signal.SIGINT, prev_sigint)
    except OrchestratorLockError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(
            {
                "ok": True,
                "role": resolved_role.value,
                "owner": resolved_owner,
                "cycles": summary.cycles,
                "executed_runs": summary.executed_runs,
                "interrupted_in_flight": summary.interrupted_in_flight,
            }
        )
    else:
        interrupted_note = (
            f" ({summary.interrupted_in_flight} in-flight interrupted)"
            if summary.interrupted_in_flight
            else ""
        )
        console.print(
            f"[green]Daemon stopped[/green] after {summary.cycles} cycle(s){interrupted_note}."
        )


@run_app.command("status")
def cmd_run_status(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Display recent runs, active phases, and `Needs You` gates."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs())
        runs = store.list_runs()

    if json_mode:
        _emit_json([run.model_dump(mode="json") for run in runs])
        return

    table = Table(title=f"ForgeCruise Execution Runs ({ctx.config.project_name})")
    table.add_column("Run ID", style="bold")
    table.add_column("Spec")
    table.add_column("Phase")
    table.add_column("Round")
    table.add_column("PR")
    table.add_column("Reason / Gate")
    for run in runs:
        pr_str = f"#{run.pr_number}" if run.pr_number else "-"
        table.add_row(
            run.id,
            run.spec_id,
            run.phase.value,
            str(run.autofix_round),
            pr_str,
            run.status_reason or "-",
        )
    console.print(table)


@run_app.command("retry")
def cmd_run_retry(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Reset a paused `needs_human` Spec back to `ready` for a fresh run."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    with RuntimeStore(ctx.runtime_db) as store:
        engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
        try:
            updated = engine.retry_spec(spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[green]Reset {updated.id}[/green] to `ready`.")


@run_app.command("abort")
def cmd_run_abort(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Abort the active or paused run for `spec_id` and mark the Spec `closed`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    with RuntimeStore(ctx.runtime_db) as store:
        engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
        try:
            closed = engine.abort_spec(spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(closed.model_dump(mode="json"))
    else:
        console.print(f"[yellow]Aborted and closed {closed.id}.[/yellow]")


# ----------------------------------------------------------------------
# `pr` subcommands
# ----------------------------------------------------------------------


@pr_app.command("approve")
def cmd_pr_approve(
    spec_id: str,
    approver: Annotated[str, typer.Option("--approver")] = "engineer",
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Approve a pending Pull Request to clear `awaiting_pr_approval` and merge."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    with RuntimeStore(ctx.runtime_db) as store:
        engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
        try:
            updated_run = engine.approve_pr(spec_id, approver=approver)
        except (SpecNotFoundError, ValueError, GitHostError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(updated_run.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Approved PR for {updated_run.spec_id}[/green]; "
            f"run {updated_run.id} -> [bold]{updated_run.phase.value}[/bold]"
        )


@pr_app.command("handoff")
def cmd_pr_handoff(
    spec_id: str,
    worktree: Annotated[
        Path,
        typer.Option("--worktree", help="Path to the isolated Git worktree to hand off."),
    ],
    base_sha: Annotated[
        str | None,
        typer.Option("--base-sha", help="Explicit base commit SHA (defaults to merge-base)."),
    ] = None,
    message: Annotated[
        str | None,
        typer.Option("--message", help="Optional commit message override."),
    ] = None,
    coding_ms: Annotated[
        int,
        typer.Option("--coding-ms", min=0, help="Elapsed coding duration in milliseconds."),
    ] = 0,
    review_ms: Annotated[
        int,
        typer.Option("--review-ms", min=0, help="Elapsed local review duration in milliseconds."),
    ] = 0,
    rounds: Annotated[
        int,
        typer.Option("--rounds", min=0, help="Dispatch Auto-Fix rounds completed."),
    ] = 0,
    reviewed_head_sha: Annotated[
        str | None,
        typer.Option("--reviewed-head-sha", help="Optional HEAD SHA already reviewed locally."),
    ] = None,
    ade_provider: Annotated[
        str | None,
        typer.Option("--ade-provider", help="Optional ADE provider identifier (e.g. orca)."),
    ] = None,
    workspace_ref: Annotated[
        str | None,
        typer.Option("--workspace-ref", help="Optional ADE workspace reference."),
    ] = None,
    session_ref: Annotated[
        str | None,
        typer.Option("--session-ref", help="Optional ADE agent session reference."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Check path boundaries, commit, open/update Bot PR, and publish `ready_for_converge`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    wt_path = worktree.expanduser().resolve()
    if not wt_path.is_dir():
        _fail(f"Worktree directory not found: {wt_path}", json_mode=json_mode, exit_code=1)
        return

    lessons = LessonInjector(lesson_store).select_for_coding(spec)
    lesson_ids = [item.id for item in lessons]

    try:
        with RuntimeStore(ctx.runtime_db) as store:
            engine = _build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            try:
                envelope = engine.handoff_worktree(
                    spec,
                    wt_path,
                    base_sha=base_sha,
                    commit_message=message,
                    coding_ms=coding_ms,
                    local_review_ms=review_ms,
                    dispatch_rounds=rounds,
                    lessons_used=lesson_ids,
                    ade_provider=ade_provider,
                    ade_workspace_ref=workspace_ref,
                    ade_session_ref=session_ref,
                    reviewed_head_sha=reviewed_head_sha,
                )
            except PathBoundaryViolationError as exc:
                failure_envelope: HandoffEnvelope | None = None
                if (
                    ctx.config.handoff_mode == HandoffMode.GIT_STATE
                    and engine.handoff_channel is not None
                ):
                    branch_name = (
                        spec.promote_from
                        if spec.is_promotion and spec.promote_from
                        else f"fc/{spec.id}-{spec.slug}"
                    )
                    failure_envelope = HandoffEnvelope(
                        project_id=ctx.project_id or ctx.config.project_name,
                        spec_id=spec.id,
                        spec_sha=compute_spec_sha(spec),
                        owner=spec.owner,
                        executor_host=ctx.config.resolved_host_id(),
                        stage=HandoffStage.HANDOFF,
                        state=HandoffState.NEEDS_HUMAN,
                        gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                        reason=exc.boundary.reason,
                        error_excerpt=exc.boundary.reason,
                        branch_name=branch_name,
                        dispatch_rounds=rounds,
                        coding_ms=coding_ms,
                        local_review_ms=review_ms,
                        lessons_used=lesson_ids,
                        ade_provider=ade_provider,
                        ade_workspace_ref=workspace_ref,
                        ade_session_ref=session_ref,
                    )
                    with contextlib.suppress(HandoffError):
                        failure_envelope = engine.handoff_channel.publish_envelope(failure_envelope)

                if json_mode:
                    _emit_json(
                        {
                            "ok": False,
                            "spec_id": spec.id,
                            "error": str(exc),
                            "gate": NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value,
                            "boundary": exc.boundary.model_dump(mode="json"),
                            "envelope": (
                                failure_envelope.model_dump(mode="json")
                                if failure_envelope is not None
                                else None
                            ),
                        }
                    )
                else:
                    err_console.print(
                        f"[bold red]Handoff blocked by path boundary guard[/bold red] for "
                        f"[bold]{spec.id}[/bold]: {exc.boundary.reason}"
                    )
                raise typer.Exit(code=1) from exc
    except typer.Exit:
        raise
    except (WorkspaceError, GitHostError, HandoffError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": True,
        "spec_id": spec.id,
        "envelope": envelope.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    else:
        pr_note = f", PR #{envelope.pr_number} ({envelope.pr_url})" if envelope.pr_number else ""
        console.print(
            f"[green]Handed off {spec.id}[/green] -> `{envelope.state.value}` "
            f"(branch `{envelope.branch_name}`, head `{str(envelope.head_sha)[:8]}`{pr_note})"
        )


# ----------------------------------------------------------------------
# `harness` subcommands
# ----------------------------------------------------------------------


@harness_app.command("report")
def cmd_harness_report(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Report execution KPIs and stage latency percentiles."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
            cli_project_flag=ctx.cli_project_flag,
        )

    if json_mode:
        _emit_json(snapshot.telemetry.model_dump(mode="json"))
        return

    t = snapshot.telemetry
    proj = ctx.config.project_name
    console.print(
        f"[bold]Harness Telemetry ({proj})[/bold] — Total Runs: {t.total_runs} | "
        f"Merged: {t.merged_runs} | First-Pass Review: {t.first_pass_review_rate:.0%} | "
        f"Avg Auto-Fix Rounds: {t.avg_autofix_rounds}"
    )


@harness_app.command("diagnose")
def cmd_harness_diagnose(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Cluster recurring failures and emit read-only improvement suggestions."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
            cli_project_flag=ctx.cli_project_flag,
        )

    if json_mode:
        _emit_json(snapshot.model_dump(mode="json"))
        return

    if not snapshot.suggestions:
        console.print(
            "[green]No recurring failure clusters or latency bottlenecks detected.[/green]"
        )
        return

    for sug in snapshot.suggestions:
        console.print(
            f"[bold]{sug.id}[/bold] [{sug.severity.value.upper()}] {sug.title}\n"
            f"  Evidence: {sug.evidence}\n"
            f"  Command:  `{sug.cli_command}`"
        )


# ----------------------------------------------------------------------
# `lesson` subcommands
# ----------------------------------------------------------------------


@lesson_app.command("list")
def cmd_lesson_list(
    status: Annotated[LessonStatus | None, typer.Option("--status")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List Git-persisted engineering lessons under `specs/lessons/`."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        lessons = lesson_store.list_lessons(status=status)
    except LessonValidationError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in lessons])
        return

    table = Table(title=f"ForgeCruise Engineering Lessons ({ctx.config.project_name})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Kinds")
    table.add_column("Globs")
    table.add_column("Title")
    for item in lessons:
        table.add_row(
            item.id,
            item.status.value,
            ",".join(k.value for k in item.applies_to_kinds),
            ",".join(item.path_globs),
            item.title,
        )
    console.print(table)


@lesson_app.command("distill")
def cmd_lesson_distill(
    run_id: Annotated[str | None, typer.Option("--run", help="Target Run ID.")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Distill a `candidate` lesson YAML from a multi-round Auto-Fix or paused Run."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with RuntimeStore(ctx.runtime_db) as store:
        target_detail = None
        if run_id is not None:
            target_detail = store.get_run_detail(run_id)
            if target_detail is None:
                _fail(f"Run {run_id!r} not found", json_mode=json_mode, exit_code=1)
                return
        else:
            candidates = [r for r in store.list_runs() if r.autofix_round > 0 or r.needs_human_gate]
            if not candidates:
                _fail(
                    "No Auto-Fix or paused runs available to distill",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            target_detail = store.get_run_detail(candidates[0].id)

        assert target_detail is not None
        spec = spec_store.get_spec(target_detail.spec_id)
        lesson = lesson_store.distill_from_run(target_detail, spec)
        store.append_event(
            "lesson.updated",
            f"Distilled candidate lesson {lesson.id} from {target_detail.id}.",
            spec_id=spec.id,
            run_id=target_detail.id,
        )

    if json_mode:
        _emit_json(lesson.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Distilled candidate lesson[/green] [bold]{lesson.id}[/bold]: {lesson.title}"
        )


@lesson_app.command("activate")
def cmd_lesson_activate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Promote a lesson to `active` so Coding and Auto-Fix runs inject it."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ACTIVE)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.append_event("lesson.updated", f"Activated lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[green]Activated lesson {updated.id}.[/green]")


@lesson_app.command("archive")
def cmd_lesson_archive(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive a retired lesson so it is no longer injected into Coding runs."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ARCHIVED)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(ctx.runtime_db) as store:
        store.append_event("lesson.updated", f"Archived lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[yellow]Archived lesson {updated.id}.[/yellow]")


# ----------------------------------------------------------------------
# `bot` subcommands
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class _BotSetupTarget:
    mode: WorkspaceMode
    config_root: Path
    config_path: Path
    workspace_config: WorkspaceConfig | None
    single_config: ProjectConfig | None
    effective_github_app: GitHubAppConfig | None
    persisted_github_app: GitHubAppConfig | None
    forbidden_roots: list[Path]


def _resolve_bot_setup_target(
    path: Path | None,
    *,
    project: str | None,
    json_mode: bool,
) -> _BotSetupTarget:
    """Locate single-repo or multi-project config target for `bot setup`."""
    try:
        ctx = resolve_workspace(
            path or Path("."),
            project=project,
            explicit_path=(path is not None),
        )
        forbidden = list(dict.fromkeys([ctx.workspace_root, ctx.target_repo]))
        if ctx.mode == WorkspaceMode.MULTI_PROJECT:
            ws_cfg = load_workspace_config(ctx.workspace_root)
            return _BotSetupTarget(
                mode=WorkspaceMode.MULTI_PROJECT,
                config_root=ctx.workspace_root,
                config_path=workspace_config_path(ctx.workspace_root),
                workspace_config=ws_cfg,
                single_config=None,
                effective_github_app=ctx.config.github_app,
                persisted_github_app=ws_cfg.github_app,
                forbidden_roots=forbidden,
            )
        raw_cfg = load_config(ctx.workspace_root, apply_overrides=False)
        return _BotSetupTarget(
            mode=WorkspaceMode.SINGLE_REPO,
            config_root=ctx.workspace_root,
            config_path=config_file_path(ctx.workspace_root),
            workspace_config=None,
            single_config=raw_cfg,
            effective_github_app=raw_cfg.github_app,
            persisted_github_app=raw_cfg.github_app,
            forbidden_roots=forbidden,
        )
    except ConfigError as exc:
        # Allow running `forgecruise bot setup` at workspace root without `--project`
        if project is None:
            start = (path or Path(".")).expanduser().resolve()
            ws_root = find_workspace_root(start)
            if ws_root is None and path is None:
                hint = read_default_workspace_hint()
                if hint is not None and workspace_config_path(hint).is_file():
                    ws_root = hint
            if ws_root is not None:
                ws_cfg = load_workspace_config(ws_root)
                local_cfg = load_local_overrides(ws_root)
                return _BotSetupTarget(
                    mode=WorkspaceMode.MULTI_PROJECT,
                    config_root=ws_root,
                    config_path=workspace_config_path(ws_root),
                    workspace_config=ws_cfg,
                    single_config=None,
                    effective_github_app=local_cfg.github_app or ws_cfg.github_app,
                    persisted_github_app=ws_cfg.github_app,
                    forbidden_roots=[ws_root],
                )
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc


def _resolve_bot_config_and_roots(
    path: Path | None,
    *,
    project: str | None,
    json_mode: bool,
) -> tuple[GitHubAppConfig, list[Path]]:
    """Resolve `github_app` from a project context OR top-level `workspace.yaml`."""
    target = _resolve_bot_setup_target(path, project=project, json_mode=json_mode)
    if target.effective_github_app is None:
        _fail(
            f"No `github_app` section configured in `{target.config_path}`.",
            json_mode=json_mode,
            exit_code=1,
        )
        raise AssertionError("unreachable")
    return target.effective_github_app, target.forbidden_roots


def _write_private_key_atomically(dest_path: Path, pem_bytes: bytes) -> None:
    """Atomically persist a private key file with strict `0600` permissions."""
    parent_existed = dest_path.parent.exists()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        os.chmod(dest_path.parent, 0o700)

    tmp_path = dest_path.parent / f".{dest_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _render_bot_verification(verification: GitHubAppVerification) -> None:
    table = Table(title="ForgeCruise GitHub App Bot Verification")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    identity = (
        f"{verification.bot_name} <{verification.bot_email}>"
        if verification.bot_email
        else verification.bot_name
    )
    perms = ", ".join(f"{k}:{v}" for k, v in verification.permissions.items()) or "(none)"
    repos = ", ".join(verification.repositories) or "(none)"
    table.add_row("Bot Identity", rich_escape(identity))
    table.add_row("App ID", str(verification.app_id))
    table.add_row("Installation ID", str(verification.installation_id))
    table.add_row("Key Source", rich_escape(verification.key_source))
    table.add_row("Token Expires At", rich_escape(verification.expires_at or "-"))
    table.add_row("Permissions", rich_escape(perms))
    table.add_row("Repositories", rich_escape(repos))
    console.print(table)


@bot_app.command("verify")
def cmd_bot_verify(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Verify GitHub App Bot token minting and repository permissions (env var or file key)."""
    gh_app, _forbidden_roots = _resolve_bot_config_and_roots(
        path, project=project, json_mode=json_mode
    )
    try:
        verification = GitHubAppTokenProvider(gh_app).verify_installation()
    except GitHostError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json({"ok": True, **verification.model_dump(mode="json")})
    else:
        _render_bot_verification(verification)


@bot_app.command("setup")
def cmd_bot_setup(
    key_file: Annotated[
        Path | None,
        typer.Option("--key-file", help="Import an existing GitHub App .pem file."),
    ] = None,
    from_env: Annotated[
        bool,
        typer.Option(
            "--from-env",
            help="Import key from FORGECRUISE_GITHUB_APP_PRIVATE_KEY(_B64) into local disk.",
        ),
    ] = False,
    from_stdin: Annotated[
        bool,
        typer.Option("--stdin", help="Read raw PEM or base64-encoded PEM from stdin."),
    ] = False,
    dest: Annotated[
        Path | None,
        typer.Option(
            "--dest",
            help="Destination key path (defaults to `github_app.private_key_path`).",
        ),
    ] = None,
    app_id: Annotated[
        int | None,
        typer.Option("--app-id", help="GitHub App ID to create/update in `github_app` config."),
    ] = None,
    installation_id: Annotated[
        int | None,
        typer.Option(
            "--installation-id",
            help="GitHub App installation ID to create/update in `github_app` config.",
        ),
    ] = None,
    bot_name: Annotated[
        str | None,
        typer.Option("--bot-name", help="GitHub App Bot display name for `github_app` config."),
    ] = None,
    bot_email: Annotated[
        str | None,
        typer.Option("--bot-email", help="GitHub App Bot commit email for `github_app` config."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing private key file at destination."),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify/--no-verify",
            help="Run live GitHub App token & repo verification after saving the key.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Install a GitHub App Bot private key securely (`chmod 600`) and verify access."""
    source_count = int(key_file is not None) + int(from_env) + int(from_stdin)
    if source_count > 1:
        _fail(
            "Specify at most one of `--key-file`, `--from-env`, or `--stdin`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    target = _resolve_bot_setup_target(path, project=project, json_mode=json_mode)
    has_metadata_flags = any(
        val is not None for val in (app_id, installation_id, bot_name, bot_email)
    )

    if has_metadata_flags:
        dest_config_str = (
            _format_key_path_for_config(dest, dest.expanduser().resolve())
            if dest is not None
            else None
        )
        merged_gh_app = _merge_github_app_config(
            target.persisted_github_app,
            app_id=app_id,
            installation_id=installation_id,
            bot_name=bot_name,
            bot_email=bot_email,
            private_key_path=dest_config_str,
            json_mode=json_mode,
        )
        assert merged_gh_app is not None
        gh_app = merged_gh_app
        config_updated = True
    else:
        if target.effective_github_app is None:
            _fail(
                f"No `github_app` section configured in `{target.config_path}`. "
                "Pass `--app-id` and `--installation-id` to configure it in one step.",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        gh_app = target.effective_github_app
        config_updated = False

    target_path = (
        dest.expanduser().resolve()
        if dest is not None
        else gh_app.resolved_private_key_path().resolve()
    )
    for forbidden in target.forbidden_roots:
        if target_path.is_relative_to(forbidden):
            _fail(
                f"Refusing to write private key inside repository {forbidden}; "
                "store keys outside Git (e.g. ~/.config/forgecruise/bot.pem).",
                json_mode=json_mode,
                exit_code=1,
            )
            return
    if target_path.exists() and not force:
        _fail(
            f"Private key already exists at {target_path}. Pass `--force` to overwrite.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    try:
        if key_file is not None:
            src_path = key_file.expanduser()
            if not src_path.is_file():
                _fail(f"Key file not found: {src_path}", json_mode=json_mode, exit_code=1)
                return
            pem_bytes = decode_private_key_material(
                src_path.read_text(encoding="utf-8"), encoding="auto"
            )
            input_source = f"file:{src_path}"
        elif from_env:
            raw_pem = os.environ.get(ENV_GITHUB_APP_PRIVATE_KEY, "").strip()
            raw_b64 = os.environ.get(ENV_GITHUB_APP_PRIVATE_KEY_B64, "").strip()
            if raw_pem:
                pem_bytes = decode_private_key_material(raw_pem, encoding="pem")
                input_source = f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"
            elif raw_b64:
                pem_bytes = decode_private_key_material(raw_b64, encoding="base64")
                input_source = f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
            else:
                _fail(
                    f"Neither {ENV_GITHUB_APP_PRIVATE_KEY} nor "
                    f"{ENV_GITHUB_APP_PRIVATE_KEY_B64} is set.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
        elif from_stdin or not sys.stdin.isatty():
            pem_bytes = decode_private_key_material(sys.stdin.read(), encoding="auto")
            input_source = "stdin"
        else:
            entered = typer.prompt(
                "Path to GitHub App .pem file (leave empty to paste PEM/base64)",
                default="",
                show_default=False,
            ).strip()
            if entered:
                src_path = Path(entered).expanduser()
                if not src_path.is_file():
                    _fail(f"Key file not found: {src_path}", json_mode=json_mode, exit_code=1)
                    return
                pem_bytes = decode_private_key_material(
                    src_path.read_text(encoding="utf-8"), encoding="auto"
                )
                input_source = f"file:{src_path}"
            else:
                console.print(
                    "Paste PEM or base64 private key, then press Ctrl-D on an empty line:"
                )
                pem_bytes = decode_private_key_material(sys.stdin.read(), encoding="auto")
                input_source = "stdin"
    except (GitHostError, OSError, UnicodeDecodeError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    try:
        _write_private_key_atomically(target_path, pem_bytes)
    except OSError as exc:
        _fail(f"Failed to write private key to {target_path}: {exc}", json_mode=json_mode)
        return

    if config_updated:
        if target.mode == WorkspaceMode.MULTI_PROJECT:
            assert target.workspace_config is not None
            updated_ws = target.workspace_config.model_copy(update={"github_app": gh_app})
            save_workspace_config(target.config_root, updated_ws)
        else:
            assert target.single_config is not None
            updated_single = target.single_config.model_copy(update={"github_app": gh_app})
            save_config(target.config_root, updated_single)

    verification: GitHubAppVerification | None = None
    if verify:
        verify_cfg = gh_app.model_copy(update={"private_key_path": str(target_path)})
        verify_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                ENV_GITHUB_APP_PRIVATE_KEY,
                ENV_GITHUB_APP_PRIVATE_KEY_B64,
                ENV_GITHUB_APP_PRIVATE_KEY_PATH,
            }
        }
        try:
            verification = GitHubAppTokenProvider(verify_cfg, env=verify_env).verify_installation()
        except GitHostError as exc:
            _fail(
                f"Saved key to {target_path}, but live verification failed: {exc}",
                json_mode=json_mode,
                exit_code=1,
            )
            return

    payload: dict[str, Any] = {
        "ok": True,
        "key_path": str(target_path),
        "mode": "0600",
        "input_source": input_source,
        "config_updated": config_updated,
        "verified": verification is not None,
        "verification": verification.model_dump(mode="json") if verification else None,
    }
    if json_mode:
        _emit_json(payload)
    else:
        if config_updated:
            console.print(
                f"[green]Updated `github_app`[/green] in [bold]{target.config_path}[/bold]"
            )
        console.print(
            f"[green]Installed GitHub App private key[/green] at [bold]{target_path}[/bold] "
            f"(mode 0600, source: {input_source})"
        )
        if verification is not None:
            _render_bot_verification(verification)


def main() -> None:
    """Entry point for `forgecruise` CLI console script."""
    app()


if __name__ == "__main__":
    main()
