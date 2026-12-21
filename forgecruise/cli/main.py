"""Typer + Rich CLI for ForgeCruise supporting `--json` output across all commands."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn
from rich.console import Console
from rich.table import Table

from forgecruise import __version__
from forgecruise.api.app import create_app, create_demo_workspace
from forgecruise.config import (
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
    GitHubCLIAdapter,
    resolve_github_app_provider,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import LessonStatus, SpecKind
from forgecruise.ports import AgentRunner, GitHostAdapter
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

app.add_typer(spec_app, name="spec")
app.add_typer(run_app, name="run")
app.add_typer(pr_app, name="pr")
app.add_typer(harness_app, name="harness")
app.add_typer(lesson_app, name="lesson")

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
    sandbox = GitWorktreeSandbox(root, protected_paths=cfg.protected_paths)
    runner: AgentRunner = CodexRunner() if cfg.runner == RunnerKind.CODEX else MockRunner()
    host: GitHostAdapter = (
        GitHubCLIAdapter(root, github_app=cfg.github_app)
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
    json_mode: JsonOpt = False,
) -> None:
    """Verify Python, Git, optional `gh`/`codex` availability, and config validity."""
    root = path.resolve()
    git_bin = shutil.which("git")
    gh_bin = shutil.which("gh")
    codex_bin = shutil.which("codex")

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

    github_app_configured = False
    github_app_ready = False
    github_app_id: str | None = None
    github_app_installation_id: str | None = None
    github_app_error: str | None = None
    try:
        provider = resolve_github_app_provider(
            github_app=cfg.github_app if cfg else None,
            repo_root=root,
        )
        if provider is not None:
            github_app_configured = True
            github_app_id = provider.app_id
            github_app_installation_id = provider.installation_id
            if provider.private_key_path is not None and not provider.private_key_path.is_file():
                github_app_error = f"Private key not found: {provider.private_key_path}"
            else:
                github_app_ready = True
    except GitHostError as exc:
        github_app_configured = True
        github_app_error = str(exc)

    py_ok = sys.version_info >= (3, 12)
    bot_ok = (not github_app_configured) or github_app_ready
    healthy = py_ok and git_ok and git_repo_ok and config_ok and bot_ok
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report = {
        "ok": healthy,
        "version": __version__,
        "python_version": py_ver,
        "python_ok": py_ok,
        "git_available": git_ok,
        "git_worktree_ok": git_repo_ok,
        "gh_available": gh_bin is not None,
        "codex_available": codex_bin is not None,
        "github_app_configured": github_app_configured,
        "github_app_ready": github_app_ready,
        "github_app_id": github_app_id,
        "github_app_installation_id": github_app_installation_id,
        "github_app_error": github_app_error,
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
        if github_app_configured:
            bot_status = (
                f"OK (app_id={github_app_id}, installation_id={github_app_installation_id})"
                if github_app_ready
                else f"FAIL ({github_app_error})"
            )
        else:
            bot_status = "Optional (not configured)"
        table.add_row("GitHub App Bot", bot_status)
        table.add_row("Codex CLI (codex)", "Available" if codex_bin else "Optional (not found)")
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
    with RuntimeStore(runtime_db_path(root)) as store:
        engine = _build_engine(root, cfg, spec_store, lesson_store, store)
        engine.reconcile_interrupted_runs()
        try:
            while True:
                runs = engine.tick()
                total_executed += len(runs)
                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                time.sleep(interval)
        except KeyboardInterrupt:
            pass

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


def main() -> None:
    """Entry point for `forgecruise` CLI console script."""
    app()


if __name__ == "__main__":
    main()
