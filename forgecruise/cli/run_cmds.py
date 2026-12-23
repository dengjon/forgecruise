"""Autonomous execution (`run *`) and read-only console server (`serve`) CLI commands."""

from __future__ import annotations

import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.table import Table

from forgecruise.api.app import create_app, create_demo_workspace, create_workspace_app
from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _build_github_token_provider,
    _emit_json,
    _fail,
    _load_workspace,
    _resolve_owner_option,
    _resolve_workspace_banner_role,
    _resolve_workspace_owner_option,
    _resolve_workspace_root_for_hub,
    console,
    err_console,
    resolve_build_engine,
    resolve_uvicorn,
)
from forgecruise.config import (
    ConfigError,
    HandoffMode,
    WorkerRole,
    find_workspace_root,
    load_local_overrides,
    load_workspace_config,
    resolve_workspace,
)
from forgecruise.handoff import HandoffError
from forgecruise.hosts.github import GitHostError
from forgecruise.models import RunRecord
from forgecruise.repos import RepoManager
from forgecruise.scheduler import (
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    SchedulerSummary,
)
from forgecruise.specs import SpecNotFoundError, SpecValidationError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError
from forgecruise.workspace_daemon import WorkspaceDaemon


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
            resolve_uvicorn().run(fastapi_app, host=host, port=port, log_level="info")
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
                resolve_uvicorn().run(fastapi_app, host=host, port=port, log_level="info")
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
    resolve_uvicorn().run(fastapi_app, host=host, port=port, log_level="info")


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
            daemon = WorkspaceDaemon(
                ws_root, engine_factory=resolve_build_engine(), ensure_repos=False
            )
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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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
            daemon = WorkspaceDaemon(ws_root, engine_factory=resolve_build_engine())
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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=True)
            if ctx.config.handoff_mode == HandoffMode.GIT_STATE:
                engine.sync_control_plane()
            recovered = engine.reconcile_interrupted_runs()
            if drain and spec is None:
                scheduler = ConcurrentScheduler(
                    engine,
                    interval=0.5,
                    worker_role=resolved_role,
                    owner_filter=resolved_owner,
                )
                drain_stop_requested = False

                def _handle_drain_stop(_signum: int, _frame: Any) -> None:
                    nonlocal drain_stop_requested
                    if not drain_stop_requested:
                        drain_stop_requested = True
                        scheduler.request_stop(force=False)
                    else:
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
            daemon = WorkspaceDaemon(ws_root, engine_factory=resolve_build_engine())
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
    stop_requested = False
    force_stop_requested = False
    scheduler_ref: list[ConcurrentScheduler] = []

    def _handle_stop(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested, force_stop_requested
        if not stop_requested:
            stop_requested = True
            if scheduler_ref:
                scheduler_ref[0].request_stop(force=False)
        else:
            force_stop_requested = True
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
                    engine = resolve_build_engine()(
                        ctx, spec_store, lesson_store, store, ensure_repo=False
                    )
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
                        if not json_mode and stop_requested:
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
                    )
                    scheduler_ref.append(scheduler)
                    if stop_requested:
                        scheduler.request_stop(force=force_stop_requested)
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
        engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
        try:
            updated = engine.retry_spec(spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(f"[green]Reset {updated.id}[/green] to `ready`.")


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
        engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
        try:
            closed = engine.abort_spec(spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if json_mode:
        _emit_json(closed.model_dump(mode="json"))
    else:
        console.print(f"[yellow]Aborted and closed {closed.id}.[/yellow]")


def register_run_commands(app: typer.Typer, run_app: typer.Typer) -> None:
    """Register `serve` and `run *` subcommands."""
    app.command("serve")(cmd_serve)
    run_app.command("precheck")(cmd_run_precheck)
    run_app.command("once")(cmd_run_once)
    run_app.command("daemon")(cmd_run_daemon)
    run_app.command("status")(cmd_run_status)
    run_app.command("retry")(cmd_run_retry)
    run_app.command("abort")(cmd_run_abort)
