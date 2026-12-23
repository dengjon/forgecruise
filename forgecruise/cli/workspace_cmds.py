"""Workspace initialization, single-repo init, and multi-project registration/sync CLI commands."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError
from rich.table import Table

from forgecruise import __version__
from forgecruise.cli.runtime import (
    JsonOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _build_github_token_provider,
    _emit_json,
    _ensure_gitignore_lines,
    _fail,
    _merge_github_app_config,
    _resolve_workspace_root_for_hub,
    console,
)
from forgecruise.config import (
    ConfigError,
    HostKind,
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    config_file_path,
    list_workspace_projects,
    load_config,
    load_workspace_config,
    load_workspace_project_context,
    project_config_path,
    project_dir_path,
    runtime_db_path,
    save_config,
    save_workspace_config,
    specs_root_path,
    validate_project_id,
    workspace_config_path,
)
from forgecruise.hosts.github import GitHostError
from forgecruise.repos import RepoManager
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError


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


def register_workspace_commands(
    app: typer.Typer,
    workspace_app: typer.Typer,
    project_app: typer.Typer,
) -> None:
    """Register `init`, `workspace *`, and `project *` commands."""
    app.command("init")(cmd_init)
    workspace_app.command("init")(cmd_workspace_init)
    project_app.command("list")(cmd_project_list)
    project_app.command("add")(cmd_project_add)
    project_app.command("sync")(cmd_project_sync)
