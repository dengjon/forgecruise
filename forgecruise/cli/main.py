"""Thin, lock-safe Typer + Rich root CLI assembly for ForgeCruise."""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import (
    UTC,
    datetime,
)
from pathlib import Path
from typing import (
    Annotated,
    Any,
)

import typer
import uvicorn
import yaml
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise.api.app import (
    create_app,
    create_workspace_app,
)
from forgecruise.bot_setup import (
    BotSetupError,
    render_bot_verification,
    run_bot_setup,
    run_bot_verify,
)
from forgecruise.cli._common import (
    PANEL_MULTI_TEAM,
    PANEL_SPEC_QUALITY,
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    _fail,
    _load_workspace,
    _resolve_workspace_root_for_hub,
    _resource_lock,
    console,
    err_console,
)
from forgecruise.cli.harness import (
    _extract_local_commit_change_context,
    _run_git_stdout_bounded,
    register_harness_commands,
)
from forgecruise.cli.research import register_research_commands
from forgecruise.cli.run import register_run_commands
from forgecruise.cli.solo import (
    PANEL_CORE_SOLO,
    register_solo_commands,
)
from forgecruise.cli.spec import (
    _format_spec_display_path,
    register_spec_commands,
)
from forgecruise.config import (
    ConfigError,
    HostKind,
    RunnerKind,
    find_workspace_root,
    list_workspace_projects,
    load_workspace_config,
    load_workspace_project_context,
    project_config_path,
    project_dir_path,
    read_default_workspace_hint,
    resolve_workspace,
    state_dir_path,
    validate_project_id,
    workspace_config_path,
)
from forgecruise.demo import create_demo_workspace
from forgecruise.doctor import (
    render_doctor_table,
    run_doctor,
)
from forgecruise.factory import build_github_token_provider
from forgecruise.hosts.github import GitHostError
from forgecruise.projections import redact_repo_url
from forgecruise.repos import RepoManager
from forgecruise.scaffold import (
    ScaffoldError,
    init_single_repo,
    init_workspace,
)
from forgecruise.scheduler import OrchestratorLockError
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import backup_runtime_db
from forgecruise.workspace import WorkspaceError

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
    help=(
        "Inspect execution telemetry, failure clusters, improvement advisories, "
        "and blinded offline review evaluations."
    ),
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

db_app = typer.Typer(
    help="Back up and inspect ForgeCruise SQLite runtime databases.",
    no_args_is_help=True,
)

research_app = typer.Typer(
    help="Inspect, preview, cancel, and decide opt-in exploratory research SPIKEs.",
    no_args_is_help=True,
)

register_solo_commands(app, help_panel=PANEL_CORE_SOLO)

app.add_typer(spec_app, name="spec", rich_help_panel=PANEL_SPEC_QUALITY)

app.add_typer(check_app, name="check", rich_help_panel=PANEL_SPEC_QUALITY)

app.add_typer(run_app, name="run", rich_help_panel=PANEL_SPEC_QUALITY)

app.add_typer(pr_app, name="pr", rich_help_panel=PANEL_SPEC_QUALITY)

app.add_typer(research_app, name="research", rich_help_panel=PANEL_SPEC_QUALITY)

app.add_typer(workspace_app, name="workspace", rich_help_panel=PANEL_MULTI_TEAM)

app.add_typer(project_app, name="project", rich_help_panel=PANEL_MULTI_TEAM)

app.add_typer(harness_app, name="harness", rich_help_panel=PANEL_MULTI_TEAM)

app.add_typer(lesson_app, name="lesson", rich_help_panel=PANEL_MULTI_TEAM)

app.add_typer(bot_app, name="bot", rich_help_panel=PANEL_MULTI_TEAM)

app.add_typer(db_app, name="db", rich_help_panel=PANEL_MULTI_TEAM)

_WILDCARD_BIND_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", "[::]"})


@app.command("init", rich_help_panel=PANEL_SPEC_QUALITY)
def cmd_init(
    path: RepoPathOpt = None,
    project_name: Annotated[str | None, typer.Option("--name")] = None,
    default_branch: Annotated[str, typer.Option("--default-branch")] = "main",
    pr_template: Annotated[
        bool,
        typer.Option(
            "--pr-template",
            help="Create `.github/pull_request_template.md` when absent (never overwrites).",
        ),
    ] = False,
    json_mode: JsonOpt = False,
) -> None:
    """Initialize standalone single-repo `.forgecruise/config.yaml` and `specs/`."""
    root = (path or Path(".")).expanduser().resolve()
    try:
        result = init_single_repo(
            root,
            project_name=project_name,
            default_branch=default_branch,
            pr_template=pr_template,
        )
    except (ScaffoldError, ConfigError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(result)
    else:
        cfg_rel = Path(result["config_path"]).relative_to(Path(result["repo_root"]))
        console.print(
            f"[green]Initialized ForgeCruise[/green] in [bold]{rich_escape(str(root))}[/bold] "
            f"(config: {rich_escape(str(cfg_rel))})"
        )
        if pr_template:
            status_word = "Created" if result.get("pr_template_created") else "Preserved existing"
            console.print(f"{status_word} `.github/pull_request_template.md`.")
        console.print(
            "[dim]Tip: Multi-repo Spec workspace? Run `forgecruise workspace init` "
            "in a dedicated specs repo.[/dim]"
        )


@app.command("doctor", rich_help_panel=PANEL_SPEC_QUALITY)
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
    """Verify Python, Git, runners, optional `gh`/`codex`/`agy`/`openssl`, and config validity."""
    result = run_doctor(
        path,
        project=project,
        repo=repo,
        verify_bot=verify_bot,
    )
    if json_mode:
        _emit_json(result.report)
    else:
        render_doctor_table(result, console, verify_bot=verify_bot)

    if result.exit_code != 0:
        raise typer.Exit(code=result.exit_code)


@app.command("serve", rich_help_panel=PANEL_MULTI_TEAM)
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
    """Start the strictly read-only FastAPI + SSE server (serving `web/dist` when built)."""
    if host.strip() in _WILDCARD_BIND_HOSTS:
        err_console.print(
            "[bold yellow]Warning:[/bold yellow] Binding ForgeCruise console to "
            f"[bold]{rich_escape(host)}[/bold] exposes the read-only API on all network "
            "interfaces. This is a visibility warning, not an authentication or access-control "
            "mechanism — place behind a VPN/reverse proxy with auth if reachable beyond localhost."
        )

    if demo_workspace:
        with tempfile.TemporaryDirectory(prefix="forgecruise-demo-") as tmp_dir:
            demo_repo = create_demo_workspace(Path(tmp_dir))
            console.print(
                f"[green]Serving ForgeCruise demo workspace[/green] at "
                f"[bold]http://{rich_escape(host)}:{port}[/bold] "
                f"(workspace: {rich_escape(str(demo_repo))})"
            )
            fastapi_app = create_app(demo_repo)
            uvicorn.run(fastapi_app, host=host, port=port, log_level="info")
        return

    if project is None and repo is None:
        start = (path or Path(".")).expanduser().resolve()
        ws_root = find_workspace_root(start)
        if ws_root is None and path is None:
            hint = read_default_workspace_hint()
            if hint is not None and workspace_config_path(hint).is_file():
                ws_root = hint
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
                    f"[bold]http://{rich_escape(host)}:{port}[/bold] "
                    f"(workspace={rich_escape(str(ws_root))}, all projects)"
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
        f"[bold]http://{rich_escape(host)}:{port}[/bold] ({rich_escape(label)})"
    )
    fastapi_app = create_app(ctx)
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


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
    try:
        result, ws_cfg = init_workspace(
            ws_root,
            projects_dir=projects_dir,
            runner=runner,
            host=host,
            docs=docs,
            app_id=app_id,
            installation_id=installation_id,
            bot_name=bot_name,
            bot_email=bot_email,
            private_key_path=private_key_path,
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return
    except (ScaffoldError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(result)
    else:
        cfg_rel = Path(result["workspace_config_path"]).relative_to(Path(result["workspace_root"]))
        console.print(
            f"[green]Initialized ForgeCruise workspace[/green] in "
            f"[bold]{rich_escape(str(ws_root))}[/bold] (config: {rich_escape(str(cfg_rel))})"
        )
        if result["created_docs"]:
            console.print(f"Created starter docs: {rich_escape(', '.join(result['created_docs']))}")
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
    try:
        proj_ids = list_workspace_projects(ws_root)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return
    records: list[dict[str, Any]] = []
    for proj_id in proj_ids:
        try:
            ctx = load_workspace_project_context(ws_root, proj_id)
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        repo_ready = (ctx.target_repo / ".git").exists()
        records.append(
            {
                "project_id": proj_id,
                "project_name": ctx.config.project_name,
                "repo_url": redact_repo_url(ctx.config.repo_url),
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

    table = Table(title=f"ForgeCruise Workspace Projects ({rich_escape(ws_root.name)})")
    table.add_column("Project", style="bold cyan")
    table.add_column("Branch")
    table.add_column("Checkout")
    table.add_column("Ready")
    table.add_column("Target Repo / URL")
    for rec in records:
        table.add_row(
            rich_escape(str(rec["project_id"])),
            rich_escape(str(rec["default_branch"])),
            rich_escape(str(rec["checkout_mode"])),
            "yes" if rec["repo_ready"] else "pending sync",
            rich_escape(str(rec["repo_url"] or rec["target_repo"])),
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

    lock_path = state_dir_path(ws_root) / "projects.lock"
    with _resource_lock(
        lock_path,
        mode="project_add",
        scope=f"workspace-projects:{ws_root.name}",
        json_mode=json_mode,
    ):
        proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
        cfg_file = project_config_path(proj_dir)
        if cfg_file.exists():
            _fail(f"Project {clean_id!r} already exists at {cfg_file}.", json_mode=json_mode)
            return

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
            token_provider = build_github_token_provider(ctx.config)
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
        "repo_url": redact_repo_url(ctx.config.repo_url),
        "target_repo": str(ctx.target_repo),
        "sync": sync_info,
    }
    if json_mode:
        _emit_json(payload)
    else:
        console.print(
            f"[green]Added project[/green] [bold]{rich_escape(clean_id)}[/bold] "
            f"(config: {rich_escape(str(cfg_file.relative_to(ws_root)))})"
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

    lock_path = ctx.state_dir / "repo-sync.lock"
    with _resource_lock(
        lock_path,
        mode="project_sync",
        scope=f"project-sync:{ctx.project_id}",
        json_mode=json_mode,
    ):
        token_provider = build_github_token_provider(ctx.config)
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
        "repo_url": redact_repo_url(res.repo_url),
        "setup_executed": res.setup_executed,
        "setup_duration_ms": res.setup_result.duration_ms if res.setup_result else 0,
    }
    if json_mode:
        _emit_json(payload)
    else:
        setup_note = " + setup_cmd OK" if res.setup_executed else ""
        console.print(
            f"[green]Synced {rich_escape(str(ctx.project_id))}[/green] "
            f"({rich_escape(res.action)}: {rich_escape(str(res.repo_path))}{setup_note})"
        )


@bot_app.command("verify")
def cmd_bot_verify(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Verify GitHub App Bot token minting and repository permissions (env var or file key)."""
    try:
        verification = run_bot_verify(path, project=project)
    except BotSetupError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=exc.exit_code)
        return

    if json_mode:
        _emit_json({"ok": True, **verification.model_dump(mode="json")})
    else:
        render_bot_verification(verification, console)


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
            help="Run live GitHub App token & repo verification before replacing key/config.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Install a GitHub App Bot private key atomically (`chmod 600`) and verify access."""

    def _prompt_for_key() -> str:
        entered = str(
            typer.prompt(
                "Path to GitHub App .pem file (leave empty to paste PEM/base64)",
                default="",
                show_default=False,
            )
        )
        if not entered.strip():
            console.print("Paste PEM or base64 private key, then press Ctrl-D on an empty line:")
        return entered

    try:
        payload, target, verification = run_bot_setup(
            path=path,
            project=project,
            key_file=key_file,
            from_env=from_env,
            from_stdin=from_stdin,
            dest=dest,
            app_id=app_id,
            installation_id=installation_id,
            bot_name=bot_name,
            bot_email=bot_email,
            force=force,
            verify=verify,
            prompt_fn=_prompt_for_key,
        )
    except BotSetupError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=exc.exit_code)
        return
    except OrchestratorLockError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(payload)
    else:
        if payload["config_updated"]:
            console.print(
                f"[green]Updated `github_app`[/green] in "
                f"[bold]{rich_escape(str(target.config_path))}[/bold]"
            )
        console.print(
            f"[green]Installed GitHub App private key[/green] at "
            f"[bold]{rich_escape(str(payload['key_path']))}[/bold] "
            f"(mode 0600, source: {rich_escape(str(payload['input_source']))})"
        )
        if verification is not None:
            render_bot_verification(verification, console)


@db_app.command("backup")
def cmd_db_backup(
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Destination path for the standalone SQLite backup file.",
        ),
    ] = None,
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite",
            help="Overwrite an existing regular file at `--output`.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Create a crash-consistent, integrity-checked WAL-safe backup of `runtime.db`."""
    ctx, _spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    if output is not None:
        dest_path = output
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dest_path = ctx.state_dir / "backups" / f"runtime-{stamp}.db"

    try:
        meta = backup_runtime_db(ctx.runtime_db, dest_path, overwrite=overwrite)
    except (FileNotFoundError, FileExistsError, ValueError, OSError, sqlite3.Error) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload: dict[str, Any] = {
        "ok": True,
        "project_id": ctx.project_id or ctx.config.project_name,
        **meta,
    }
    if json_mode:
        _emit_json(payload)
    else:
        console.print(
            f"[green]Backed up runtime.db[/green] -> "
            f"[bold]{rich_escape(str(meta['backup_path']))}[/bold] "
            f"({meta['size_bytes']} bytes, integrity_ok={meta['integrity_ok']})"
        )


register_spec_commands(
    app,
    spec_app=spec_app,
    check_app=check_app,
    pr_app=pr_app,
    help_panel=PANEL_SPEC_QUALITY,
)
register_run_commands(run_app)
register_harness_commands(harness_app=harness_app, lesson_app=lesson_app)
register_research_commands(research_app)


def main() -> None:
    """Entry point for `forgecruise` CLI console script."""
    app()


__all__ = [
    "_extract_local_commit_change_context",
    "_format_spec_display_path",
    "_run_git_stdout_bounded",
    "app",
    "main",
]


if __name__ == "__main__":
    main()
