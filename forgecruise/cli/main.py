"""Typer + Rich CLI for ForgeCruise supporting `--json` output across all commands."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise import __version__
from forgecruise.api.app import create_app, create_demo_workspace
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    ConfigError,
    HostKind,
    ProjectConfig,
    RunnerKind,
    config_file_path,
    load_config,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
)
from forgecruise.hosts.github import (
    GitHostError,
    GitHubAppTokenProvider,
    GitHubAppVerification,
    GitHubCLIAdapter,
    decode_private_key_material,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import LessonStatus, SpecKind
from forgecruise.ports import AgentRunner, GitHostAdapter
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError, SpecValidationError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox

app = typer.Typer(
    name="forgecruise",
    help="Self-hosted, GitHub-first autonomous software engineering engine.",
    no_args_is_help=True,
    add_completion=False,
)
spec_app = typer.Typer(help="Author and govern unified Spec contracts.", no_args_is_help=True)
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

app.add_typer(spec_app, name="spec")
app.add_typer(run_app, name="run")
app.add_typer(pr_app, name="pr")
app.add_typer(harness_app, name="harness")
app.add_typer(lesson_app, name="lesson")
app.add_typer(bot_app, name="bot")

console = Console()
err_console = Console(stderr=True)

RepoPathOpt = Annotated[
    Path,
    typer.Option("--path", help="Target repository root directory."),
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


def _load_workspace(
    repo_path: Path, *, json_mode: bool
) -> tuple[Path, ProjectConfig, FilesystemSpecStore, FilesystemLessonStore]:
    root = repo_path.resolve()
    try:
        cfg = load_config(root)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc
    specs_root = specs_root_path(root, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=root)
    lesson_store = FilesystemLessonStore(specs_root / "lessons")
    return root, cfg, spec_store, lesson_store


def _build_engine(
    root: Path,
    cfg: ProjectConfig,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    store: RuntimeStore,
) -> WorkflowEngine:
    author_name = cfg.github_app.bot_name if cfg.github_app else "ForgeCruise Agent"
    author_email = (
        cfg.github_app.bot_email
        if cfg.github_app and cfg.github_app.bot_email
        else "agent@forgecruise.local"
    )
    sandbox = GitWorktreeSandbox(
        root,
        protected_paths=cfg.protected_paths,
        author_name=author_name,
        author_email=author_email,
    )
    runner: AgentRunner
    if cfg.runner == RunnerKind.ANTIGRAVITY:
        runner = AntigravityRunner(model=cfg.antigravity_model)
    elif cfg.runner == RunnerKind.CODEX:
        runner = CodexRunner()
    else:
        runner = MockRunner()

    token_provider = GitHubAppTokenProvider(cfg.github_app) if cfg.github_app else None
    host: GitHostAdapter = (
        GitHubCLIAdapter(root, token_provider=token_provider)
        if cfg.host == HostKind.GITHUB
        else LocalGitAdapter(root, store)
    )
    injector = LessonInjector(lesson_store)
    return WorkflowEngine(
        repo_root=root,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=injector.select_for_coding,
    )


# ----------------------------------------------------------------------
# Root commands: `init`, `doctor`, `serve`
# ----------------------------------------------------------------------


@app.command("init")
def cmd_init(
    path: RepoPathOpt = Path("."),
    project_name: Annotated[str | None, typer.Option("--name")] = None,
    default_branch: Annotated[str, typer.Option("--default-branch")] = "main",
    json_mode: JsonOpt = False,
) -> None:
    """Initialize `.forgecruise/config.yaml` and `specs/{active,archive,lessons}`."""
    root = path.resolve()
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


@app.command("doctor")
def cmd_doctor(
    path: RepoPathOpt = Path("."),
    verify_bot: Annotated[
        bool,
        typer.Option(
            "--verify-bot",
            help="Verify live GitHub App token minting and accessible repositories.",
        ),
    ] = False,
    json_mode: JsonOpt = False,
) -> None:
    """Verify Python, Git, optional `gh`/`codex`/`agy`/`openssl`, and config validity."""
    root = path.resolve()
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    codex_bin = shutil.which("codex")
    agy_bin = shutil.which("agy")
    openssl_bin = shutil.which("openssl")

    git_ok = False
    git_repo_ok = False
    if git_bin:
        ver_proc = subprocess.run([git_bin, "--version"], capture_output=True, text=True)
        git_ok = ver_proc.returncode == 0
        rev_proc = subprocess.run(
            [git_bin, "-c", "core.hooksPath=/dev/null", "rev-parse", "--is-inside-work-tree"],
            cwd=root if root.is_dir() else Path("."),
            capture_output=True,
            text=True,
        )
        git_repo_ok = rev_proc.returncode == 0

    config_ok = False
    config_error = ""
    cfg: ProjectConfig | None = None
    try:
        cfg = load_config(root)
        config_ok = True
    except ConfigError as exc:
        config_error = str(exc)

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

    host_bin_ok = True
    if cfg and cfg.host == HostKind.GITHUB:
        host_bin_ok = gh_bin is not None

    github_app_verified: bool | None = None
    github_app_verify_error: str | None = None
    verification: GitHubAppVerification | None = None
    if verify_bot:
        if cfg is None or cfg.github_app is None:
            github_app_verified = False
            github_app_verify_error = (
                "No `github_app` section configured in .forgecruise/config.yaml"
            )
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
        and runner_bin_ok
        and host_bin_ok
        and github_app_key_ok
        and openssl_ok
        and (github_app_verified is not False)
    )
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report = {
        "ok": healthy,
        "version": __version__,
        "python_version": py_ver,
        "python_ok": py_ok,
        "git_available": git_ok,
        "git_worktree_ok": git_repo_ok,
        "gh_available": gh_bin is not None,
        "openssl_available": openssl_bin is not None,
        "codex_available": codex_bin is not None,
        "antigravity_available": agy_bin is not None,
        "github_app_configured": github_app_configured,
        "github_app_key_ok": github_app_key_ok,
        "github_app_key_source": github_app_key_source,
        "github_app_verified": github_app_verified,
        "github_app_repositories": verification.repositories if verification else None,
        "github_app_permissions": verification.permissions if verification else None,
        "github_app_verify_error": github_app_verify_error,
        "config_valid": config_ok,
        "config_error": config_error or None,
        "runner": cfg.runner.value if cfg else None,
        "host": cfg.host.value if cfg else None,
    }
    if json_mode:
        _emit_json(report)
    else:
        table = Table(title="ForgeCruise Environment Doctor")
        table.add_column("Check", style="bold")
        table.add_column("Status")
        table.add_row("Python >= 3.12", "OK" if py_ok else "FAIL")
        table.add_row("Git CLI & Worktree", "OK" if (git_ok and git_repo_ok) else "FAIL")
        table.add_row("Config (.forgecruise/config.yaml)", "OK" if config_ok else config_error)
        table.add_row("GitHub CLI (gh)", "Available" if gh_bin else "Optional (not found)")
        table.add_row(
            "OpenSSL CLI (openssl)",
            "Available"
            if openssl_bin
            else ("FAIL (required for GitHub App)" if github_app_configured else "Optional"),
        )
        table.add_row("Antigravity CLI (agy)", "Available" if agy_bin else "Optional (not found)")
        table.add_row("Codex CLI (codex)", "Available" if codex_bin else "Optional (not found)")
        if cfg and cfg.github_app is not None:
            app_status = (
                f"OK (app_id={cfg.github_app.app_id}, inst={cfg.github_app.installation_id}, "
                f"source={github_app_key_source})"
                if github_app_key_ok
                else f"FAIL (missing key: {github_app_key_source})"
            )
            table.add_row("GitHub App Auth", app_status)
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
    path: RepoPathOpt = Path("."),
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

    root, _cfg, _spec_store, _lesson_store = _load_workspace(path, json_mode=False)
    console.print(
        f"[green]Serving ForgeCruise Engineering Console[/green] at "
        f"[bold]http://{host}:{port}[/bold] (repo: {root})"
    )
    fastapi_app = create_app(root)
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


# ----------------------------------------------------------------------
# `spec` subcommands
# ----------------------------------------------------------------------


@spec_app.command("list")
def cmd_spec_list(
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """List all active and archived Specs with dependency and gate metadata."""
    root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    specs = spec_store.list_specs(include_archived=True)
    with RuntimeStore(runtime_db_path(root)) as store:
        store.sync_specs(specs)
        views = store.build_spec_views(specs)

    if json_mode:
        _emit_json([view.model_dump(mode="json") for view in views])
        return

    table = Table(title="ForgeCruise Spec Contracts")
    table.add_column("ID", style="bold cyan")
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Target")
    table.add_column("Gate")
    table.add_column("Title")
    for view in views:
        table.add_row(
            view.id,
            view.kind.value,
            view.status.value,
            view.target_branch,
            view.active_gate.value if view.active_gate else "-",
            view.title,
        )
    console.print(table)


@spec_app.command("show")
def cmd_spec_show(
    spec_id: str,
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Inspect a single Spec contract and its latest run status."""
    root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        target = spec_store.get_spec(spec_id)
    except SpecNotFoundError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    specs = spec_store.list_specs(include_archived=True)
    with RuntimeStore(runtime_db_path(root)) as store:
        store.sync_specs(specs)
        views = {v.id: v for v in store.build_spec_views(specs)}
    view = views[target.id]

    if json_mode:
        _emit_json(view.model_dump(mode="json"))
        return

    console.print(f"[bold]{view.id}[/bold] — {view.title}")
    console.print(
        f"Kind: [cyan]{view.kind.value}[/cyan] | Status: [bold]{view.status.value}[/bold] | "
        f"Target: `{view.target_branch}` | File: `{view.file_path}`"
    )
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
    depends_on: Annotated[list[str] | None, typer.Option("--depends-on")] = None,
    allowed_path: Annotated[list[str] | None, typer.Option("--allowed-path")] = None,
    spec_review: Annotated[bool | None, typer.Option("--spec-review/--no-spec-review")] = None,
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Create a new unified Spec contract under `specs/active/<ID>-<slug>/spec.md`."""
    root, cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        created = spec_store.create_spec(
            kind=kind,
            slug=slug,
            title=title,
            target_branch=target_branch or cfg.default_branch,
            depends_on=depends_on,
            allowed_paths=allowed_path,
            spec_review=spec_review,
        )
    except SpecValidationError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(runtime_db_path(root)) as store:
        store.sync_specs(spec_store.list_specs())
        store.append_event(
            "spec.created", f"Created {created.id} ({created.title}).", spec_id=created.id
        )

    if json_mode:
        _emit_json(created.model_dump(mode="json"))
    else:
        console.print(f"[green]Created[/green] [bold]{created.id}[/bold] at `{created.file_path}`")


@spec_app.command("check")
def cmd_spec_check(
    spec_id: str,
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Validate Spec frontmatter, markdown body, and dependency graph acyclicity."""
    _root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Mark a draft Spec ready (pauses at `review_required` when `spec_review: true`)."""
    root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        updated = spec_store.mark_ready(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(runtime_db_path(root)) as store:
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Approve a `review_required` Spec contract so autonomous execution can proceed."""
    root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        approved = spec_store.approve_spec(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(runtime_db_path(root)) as store:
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


# ----------------------------------------------------------------------
# `run` subcommands
# ----------------------------------------------------------------------


@run_app.command("once")
def cmd_run_once(
    spec: Annotated[str | None, typer.Option("--spec", help="Optional target Spec ID.")] = None,
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Reconcile interrupted runs and execute one synchronous orchestration pass."""
    root, cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        engine = _build_engine(root, cfg, spec_store, lesson_store, store)
        recovered = engine.reconcile_interrupted_runs()
        executed = engine.tick(spec_id=spec)

    payload = {
        "ok": True,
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Continuously poll and drive ready Specs as a single-writer local daemon."""
    root, cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    cycles = 0
    total_executed = 0
    stop_requested = False

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
    prev_sigint = signal.signal(signal.SIGINT, _handle_stop)

    try:
        with RuntimeStore(runtime_db_path(root)) as store:
            engine = _build_engine(root, cfg, spec_store, lesson_store, store)
            if not json_mode:
                console.print(
                    f"[green]Daemon started[/green] (project={cfg.project_name}, "
                    f"runner={cfg.runner.value}, host={cfg.host.value}, interval={interval}s)"
                )
                sys.stdout.flush()
            try:
                recovered = engine.reconcile_interrupted_runs()
                if recovered and not json_mode:
                    console.print(f"[cyan]Recovered {len(recovered)} interrupted run(s).[/cyan]")
                    sys.stdout.flush()
            except Exception as exc:
                err_msg = f"Startup reconciliation error: {exc}"
                if not json_mode:
                    err_console.print(f"[yellow]{err_msg}[/yellow]")
                store.append_event("daemon.error", err_msg)

            while not stop_requested:
                try:
                    runs = engine.tick()
                    total_executed += len(runs)
                    if not json_mode:
                        for run in runs:
                            console.print(
                                f"Run [bold]{run.id}[/bold] ({run.spec_id}) -> "
                                f"[cyan]{run.phase.value}[/cyan]"
                            )
                        if runs:
                            sys.stdout.flush()
                except Exception as exc:
                    err_msg = f"Daemon tick error: {exc}"
                    if not json_mode:
                        err_console.print(f"[yellow]{err_msg}[/yellow]")
                    store.append_event("daemon.error", err_msg)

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
        _emit_json({"ok": True, "cycles": cycles, "executed_runs": total_executed})
    else:
        console.print(f"[green]Daemon stopped[/green] after {cycles} cycle(s).")


@run_app.command("status")
def cmd_run_status(
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Display recent runs, active phases, and `Needs You` gates."""
    root, _cfg, spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        store.sync_specs(spec_store.list_specs())
        runs = store.list_runs()

    if json_mode:
        _emit_json([run.model_dump(mode="json") for run in runs])
        return

    table = Table(title="ForgeCruise Execution Runs")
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Reset a paused `needs_human` Spec back to `ready` for a fresh run."""
    root, cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        engine = _build_engine(root, cfg, spec_store, lesson_store, store)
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Abort the active or paused run for `spec_id` and mark the Spec `closed`."""
    root, cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        engine = _build_engine(root, cfg, spec_store, lesson_store, store)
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Approve a pending Pull Request to clear `awaiting_pr_approval` and merge."""
    root, cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        engine = _build_engine(root, cfg, spec_store, lesson_store, store)
        try:
            updated_run = engine.approve_pr(spec_id, approver=approver)
        except (SpecNotFoundError, ValueError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(updated_run.model_dump(mode="json"))
    else:
        console.print(
            f"[green]Approved PR for {updated_run.spec_id}[/green]; "
            f"run {updated_run.id} -> [bold]{updated_run.phase.value}[/bold]"
        )


# ----------------------------------------------------------------------
# `harness` subcommands
# ----------------------------------------------------------------------


@harness_app.command("report")
def cmd_harness_report(
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Report execution KPIs and stage latency percentiles."""
    root, _cfg, _spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
        )

    if json_mode:
        _emit_json(snapshot.telemetry.model_dump(mode="json"))
        return

    t = snapshot.telemetry
    console.print(
        f"[bold]Harness Telemetry[/bold] — Total Runs: {t.total_runs} | "
        f"Merged: {t.merged_runs} | First-Pass Review: {t.first_pass_review_rate:.0%} | "
        f"Avg Auto-Fix Rounds: {t.avg_autofix_rounds}"
    )


@harness_app.command("diagnose")
def cmd_harness_diagnose(
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Cluster recurring failures and emit read-only improvement suggestions."""
    root, _cfg, _spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
        snapshot = build_harness_snapshot(
            runs=store.list_runs(),
            findings=store.list_all_findings(),
            lessons=lesson_store.list_lessons(),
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """List Git-persisted engineering lessons under `specs/lessons/`."""
    _root, _cfg, _spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        lessons = lesson_store.list_lessons(status=status)
    except LessonValidationError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in lessons])
        return

    table = Table(title="ForgeCruise Engineering Lessons")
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Distill a `candidate` lesson YAML from a multi-round Auto-Fix or paused Run."""
    root, _cfg, spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    with RuntimeStore(runtime_db_path(root)) as store:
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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Promote a lesson to `active` so Coding and Auto-Fix runs inject it."""
    root, _cfg, _spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ACTIVE)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(runtime_db_path(root)) as store:
        store.append_event("lesson.updated", f"Activated lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[green]Activated lesson {updated.id}.[/green]")


@lesson_app.command("archive")
def cmd_lesson_archive(
    lesson_id: str,
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Archive a retired lesson so it is no longer injected into Coding runs."""
    root, _cfg, _spec_store, lesson_store = _load_workspace(path, json_mode=json_mode)
    try:
        updated = lesson_store.set_status(lesson_id, LessonStatus.ARCHIVED)
    except (LessonNotFoundError, LessonValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    with RuntimeStore(runtime_db_path(root)) as store:
        store.append_event("lesson.updated", f"Archived lesson {updated.id}.")

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[yellow]Archived lesson {updated.id}.[/yellow]")


# ----------------------------------------------------------------------
# `bot` subcommands
# ----------------------------------------------------------------------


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
    path: RepoPathOpt = Path("."),
    json_mode: JsonOpt = False,
) -> None:
    """Verify GitHub App Bot token minting and repository permissions (env var or file key)."""
    _root, cfg, _spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    if cfg.github_app is None:
        _fail(
            "No `github_app` section configured in `.forgecruise/config.yaml`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    try:
        verification = GitHubAppTokenProvider(cfg.github_app).verify_installation()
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
    path: RepoPathOpt = Path("."),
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

    root, cfg, _spec_store, _lesson_store = _load_workspace(path, json_mode=json_mode)
    if cfg.github_app is None:
        _fail(
            "No `github_app` section configured in `.forgecruise/config.yaml`.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    target_path = (
        dest.expanduser().resolve()
        if dest is not None
        else cfg.github_app.resolved_private_key_path().resolve()
    )
    if target_path.is_relative_to(root):
        _fail(
            f"Refusing to write private key inside repository {root}; "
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

    verification: GitHubAppVerification | None = None
    if verify:
        verify_cfg = cfg.github_app.model_copy(update={"private_key_path": str(target_path)})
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
        "verified": verification is not None,
        "verification": verification.model_dump(mode="json") if verification else None,
    }
    if json_mode:
        _emit_json(payload)
    else:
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
