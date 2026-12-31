"""Autonomous orchestration run commands and daemon control-intent helpers."""

from __future__ import annotations

import os
import secrets
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import (
    Callable,
    Iterator,
)
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Annotated,
    Any,
)

import typer
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise.cli._common import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    _enqueue_and_maybe_wait_intent,
    _fail,
    _load_workspace,
    _poll_intent_until_settled,
    _require_daemon_lock_holder,
    _resolve_owner_option,
    _resolve_workspace_owner_option,
    _resolve_workspace_root_for_hub,
    _resource_lock,
    console,
    err_console,
)
from forgecruise.config import (
    ENV_WORKER_ROLE,
    ConfigError,
    HandoffMode,
    LocalOverridesConfig,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    authorize_control_actor,
    list_workspace_projects,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    state_dir_path,
)
from forgecruise.engine._controls import (
    run_hold_spec,
    run_set_verify_profile,
    run_unhold_spec,
)
from forgecruise.engine._helpers import (
    VerifyProfileError,
    validate_verify_profile_escalation,
)
from forgecruise.factory import (
    build_engine,
    build_event_notifier,
    build_github_token_provider,
    build_webhook_wakeup_server,
)
from forgecruise.handoff import HandoffError
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.hosts.github import GitHostError
from forgecruise.models import (
    ControlIntentKind,
    ControlIntentStatus,
    RunPhase,
    RunRecord,
    SpecStatus,
)
from forgecruise.projections import (
    open_readonly_runtime_store,
    redact_run_record,
    redact_text,
)
from forgecruise.repos import RepoManager
from forgecruise.scheduler import (
    DAEMON_CONTROL_SPEC_ID,
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    SchedulerSummary,
    daemon_artifact_paths,
    inspect_daemon_status,
)
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecNotFoundError,
    SpecValidationError,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError
from forgecruise.workspace_daemon import WorkspaceDaemon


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


def _reject_all_projects_conflicts(
    *,
    project: str | None,
    repo: Path | None,
    json_mode: bool,
    spec: str | None = None,
    drain: bool = False,
) -> None:
    if project is not None:
        _fail("Cannot combine `--all-projects` with `--project`.", json_mode=json_mode, exit_code=2)
    if spec is not None:
        _fail(
            "Cannot combine `--all-projects` with `--spec`; pass `--project <id> --spec <ID>`.",
            json_mode=json_mode,
            exit_code=2,
        )
    if repo is not None:
        _fail("Cannot combine `--all-projects` with `--repo`.", json_mode=json_mode, exit_code=2)
    if drain:
        _fail(
            "Cannot combine `--all-projects` with `--drain`; "
            "use `--project <id> --drain` or `forgecruise run daemon --all-projects`.",
            json_mode=json_mode,
            exit_code=2,
        )


@dataclass(frozen=True)
class _DaemonScopeTarget:
    all_projects: bool
    lock_path: Path
    state_path: Path
    receipt_path: Path
    expected_mode: str
    ws_root: Path | None = None
    ctx: WorkspaceContext | None = None


def _resolve_daemon_scope_target(
    *,
    all_projects: bool,
    path: Path | None,
    project: str | None,
    repo: Path | None,
    json_mode: bool,
) -> _DaemonScopeTarget:
    """Resolve daemon lock/state/receipt strictly from the selected launch scope (LES-006)."""
    if all_projects:
        _reject_all_projects_conflicts(project=project, repo=repo, json_mode=json_mode)
        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        lock_path, state_path, receipt_path = daemon_artifact_paths(
            state_dir_path(ws_root), workspace_scope=True
        )
        return _DaemonScopeTarget(
            all_projects=True,
            lock_path=lock_path,
            state_path=state_path,
            receipt_path=receipt_path,
            expected_mode="workspace_daemon",
            ws_root=ws_root,
        )
    ctx, _spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    lock_path, state_path, receipt_path = daemon_artifact_paths(
        ctx.state_dir, workspace_scope=False
    )
    return _DaemonScopeTarget(
        all_projects=False,
        lock_path=lock_path,
        state_path=state_path,
        receipt_path=receipt_path,
        expected_mode="daemon",
        ctx=ctx,
    )


@dataclass
class _DaemonSignalState:
    scheduler_ref: list[ConcurrentScheduler]
    stop_requested: bool = False
    force_requested: bool = False
    drain_requested: bool = False

    def bind_scheduler(self, sched: ConcurrentScheduler) -> None:
        self.scheduler_ref.append(sched)
        if self.drain_requested:
            sched.request_drain()
        if self.stop_requested:
            sched.request_stop(force=self.force_requested)


@contextmanager
def _daemon_signal_scope(*, handle_drain: bool = True) -> Iterator[_DaemonSignalState]:
    """Install SIGTERM/SIGINT (and optional SIGUSR1) handlers and restore them on exit."""
    state = _DaemonSignalState(scheduler_ref=[])

    def _on_stop(_signum: int, _frame: Any) -> None:
        if not state.stop_requested:
            state.stop_requested = True
            if state.scheduler_ref:
                state.scheduler_ref[0].request_stop(force=False)
        else:
            state.force_requested = True
            if state.scheduler_ref:
                state.scheduler_ref[0].request_stop(force=True)

    def _on_drain(_signum: int, _frame: Any) -> None:
        state.drain_requested = True
        if state.scheduler_ref:
            state.scheduler_ref[0].request_drain()

    is_main = threading.current_thread() is threading.main_thread()
    sigusr1 = getattr(signal, "SIGUSR1", None) if handle_drain else None
    prev_sigterm = signal.signal(signal.SIGTERM, _on_stop) if is_main else None
    prev_sigint = signal.signal(signal.SIGINT, _on_stop) if is_main else None
    prev_sigusr1 = signal.signal(sigusr1, _on_drain) if (is_main and sigusr1 is not None) else None
    try:
        yield state
    finally:
        if is_main:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
            if sigusr1 is not None:
                signal.signal(sigusr1, prev_sigusr1)


def _format_run_line(run: RunRecord, *, include_project: bool = False) -> str:
    proj_label = f"[{rich_escape(run.project_id)}] " if include_project and run.project_id else ""
    return (
        f"{proj_label}Run [bold]{rich_escape(run.id)}[/bold] "
        f"({rich_escape(run.spec_id)}) -> [cyan]{rich_escape(run.phase.value)}[/cyan]"
    )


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
    inspect_errors: dict[str, str] = {}
    if all_projects:
        _reject_all_projects_conflicts(project=project, repo=repo, json_mode=json_mode)
        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            daemon = WorkspaceDaemon(ws_root, engine_factory=build_engine, ensure_repos=False)
            pending, inspect_errors = daemon.inspect_pending_work_with_errors(
                worker_role=role, owner_filter=resolved_owner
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
            "errors": {k: redact_text(v) for k, v in inspect_errors.items()},
        }
    else:
        ctx, spec_store, lesson_store = _load_workspace(
            path, project=project, repo_override=repo, json_mode=json_mode
        )
        resolved_role = role if role is not None else ctx.config.worker_role
        resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
        try:
            with RuntimeStore.for_inspection(ctx.runtime_db) as store:
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                pending = engine.inspect_pending_work(
                    worker_role=resolved_role, owner_filter=resolved_owner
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
    else:
        for proj_id, err_msg in inspect_errors.items():
            err_console.print(
                f"[yellow][{rich_escape(proj_id)}] Precheck error:[/yellow] "
                f"{rich_escape(redact_text(err_msg))}"
            )
        scope_note = " across workspace" if all_projects else ""
        if actionable:
            console.print(
                f"[green]Actionable work found[/green] ({len(pending)} item(s){scope_note})."
            )
            for item in pending:
                proj_label = (
                    f"[{rich_escape(str(item.get('project_id')))}] "
                    if all_projects and item.get("project_id")
                    else ""
                )
                console.print(
                    f"  - {proj_label}{rich_escape(str(item.get('spec_id')))} "
                    f"({rich_escape(str(item.get('action')))}, "
                    f"stage={rich_escape(str(item.get('stage')))})"
                )
        else:
            console.print(f"[dim]Idle: no actionable Specs found{scope_note}.[/dim]")

    if not actionable:
        raise typer.Exit(code=1)


def _emit_locked_skip(
    *,
    action: str,
    lock: ProcessFileLock,
    role: WorkerRole,
    owner: str | None,
    extra: dict[str, Any],
    json_mode: bool,
) -> None:
    skip_msg = f"Skipped {action} because {lock.scope} is locked" + (
        f" ({lock.holder_details})" if lock.holder_details else ""
    )
    if json_mode:
        _emit_json(
            {
                "ok": True,
                "skipped": True,
                "skipped_locked": True,
                "skipped_scope": lock.scope,
                "skip_reason": skip_msg,
                "role": role.value,
                "owner": owner,
                **extra,
            }
        )
    else:
        console.print(f"[dim]{rich_escape(skip_msg)}[/dim]")


def _emit_daemon_completion(
    *,
    label: str,
    cycles: int,
    drained: bool,
    interrupted_in_flight: int,
    payload: dict[str, Any],
    json_mode: bool,
    skipped: bool = False,
    skip_reason: str = "",
) -> None:
    if json_mode:
        _emit_json(payload)
    elif skipped:
        console.print(f"[dim]{rich_escape(skip_reason)}[/dim]")
    elif drained:
        console.print(f"[green]{label} drained cleanly[/green] after {cycles} cycle(s).")
    else:
        interrupted_note = (
            f" ({interrupted_in_flight} in-flight interrupted)" if interrupted_in_flight else ""
        )
        console.print(f"[green]{label} stopped[/green] after {cycles} cycle(s){interrupted_note}.")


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
    skip_if_locked: Annotated[
        bool,
        typer.Option(
            "--skip-if-locked",
            help="Exit cleanly without error if another orchestrator already holds the lock.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Reconcile interrupted runs and execute one synchronous orchestration pass."""
    if drain and spec is not None:
        _fail(
            "Cannot combine `--drain` with `--spec`; pass `--spec <ID>` alone or `--drain` alone.",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    if all_projects:
        _reject_all_projects_conflicts(
            project=project, repo=repo, spec=spec, drain=drain, json_mode=json_mode
        )
        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            daemon = WorkspaceDaemon(ws_root, engine_factory=build_engine)
            tick_result = daemon.tick(
                worker_role=role,
                owner_filter=resolved_owner,
                reconcile=True,
                skip_if_locked=skip_if_locked,
            )
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        except (OrchestratorLockError, WorkspaceError, GitHostError, HandoffError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        has_errors = len(tick_result.errors) > 0
        payload = {
            "ok": not has_errors,
            "all_projects": True,
            "workspace_root": tick_result.workspace_root,
            "role": tick_result.role,
            "owner": tick_result.owner,
            "skipped": tick_result.skipped,
            "skipped_locked": tick_result.skipped,
            "skipped_scope": tick_result.skipped_scope,
            "skip_reason": tick_result.skip_reason,
            "control_plane_synced": tick_result.control_plane_synced,
            "control_plane_error": (
                redact_text(tick_result.control_plane_error)
                if tick_result.control_plane_error
                else None
            ),
            "projects": [
                p.model_copy(
                    update={
                        "error": redact_text(p.error) if p.error else None,
                        "recovered_runs": [redact_run_record(r) for r in p.recovered_runs],
                        "executed_runs": [redact_run_record(r) for r in p.executed_runs],
                    }
                ).model_dump(mode="json")
                for p in tick_result.projects
            ],
            "recovered_runs": [
                redact_run_record(r).model_dump(mode="json") for r in tick_result.recovered_runs
            ],
            "executed_runs": [
                redact_run_record(r).model_dump(mode="json") for r in tick_result.executed_runs
            ],
            "errors": {k: redact_text(v) for k, v in tick_result.errors.items()},
        }
        if json_mode:
            _emit_json(payload)
        elif tick_result.skipped:
            console.print(f"[dim]{rich_escape(tick_result.skip_reason)}[/dim]")
        else:
            if tick_result.control_plane_error:
                err_console.print(
                    f"[yellow]Control-plane sync warning:[/yellow] "
                    f"{rich_escape(redact_text(tick_result.control_plane_error))}"
                )
            for proj_id, err_msg in tick_result.errors.items():
                err_console.print(
                    f"[yellow][{rich_escape(proj_id)}] Error:[/yellow] "
                    f"{rich_escape(redact_text(err_msg))}"
                )
            if not tick_result.executed_runs:
                console.print("[dim]No dispatchable ready Specs found across workspace.[/dim]")
            for run in tick_result.executed_runs:
                console.print(_format_run_line(run, include_project=True))
        if has_errors and not tick_result.skipped:
            raise typer.Exit(code=1)
        return

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    resolved_role = role if role is not None else ctx.config.worker_role
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
    try:
        with ProcessFileLock(
            ctx.state_dir / "orchestrator.lock",
            mode="run_once",
            skip_if_locked=skip_if_locked,
            scope=f"project:{ctx.project_id or ctx.config.project_name}",
        ) as lock:
            if lock.skipped:
                _emit_locked_skip(
                    action="run once",
                    lock=lock,
                    role=resolved_role,
                    owner=resolved_owner,
                    extra={"recovered_runs": [], "executed_runs": []},
                    json_mode=json_mode,
                )
                return
            with RuntimeStore(ctx.runtime_db) as store:
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=True)
                if ctx.config.handoff_mode == HandoffMode.GIT_STATE:
                    engine.sync_control_plane()
                recovered = engine.reconcile_interrupted_runs()
                if drain:
                    scheduler = ConcurrentScheduler(
                        engine,
                        interval=0.5,
                        worker_role=resolved_role,
                        owner_filter=resolved_owner,
                    )
                    with _daemon_signal_scope(handle_drain=False) as sig_state:
                        sig_state.bind_scheduler(scheduler)
                        scheduler.run_forever(drain=True)
                    executed = scheduler.completed_runs
                else:
                    executed = engine.tick(
                        spec_id=spec, worker_role=resolved_role, owner_filter=resolved_owner
                    )
    except (
        OrchestratorLockError,
        WorkspaceError,
        GitHostError,
        HandoffError,
        SpecNotFoundError,
        SpecValidationError,
    ) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "ok": True,
        "role": resolved_role.value,
        "owner": resolved_owner,
        "recovered_runs": [redact_run_record(r).model_dump(mode="json") for r in recovered],
        "executed_runs": [redact_run_record(r).model_dump(mode="json") for r in executed],
    }
    if json_mode:
        _emit_json(payload)
    else:
        if not executed:
            console.print("[dim]No dispatchable ready Specs found.[/dim]")
        for run in executed:
            console.print(_format_run_line(run))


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
    skip_if_locked: Annotated[
        bool,
        typer.Option(
            "--skip-if-locked",
            help="Exit cleanly without error if another orchestrator already holds the lock.",
        ),
    ] = False,
    webhook_listen: Annotated[
        str | None,
        typer.Option(
            "--webhook-listen",
            help=(
                "Bind signal-only webhook wakeup listener at `<host:port>` "
                "(requires `webhook_trigger` provider & secret_env in `.forgecruise/local.yaml`)."
            ),
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Continuously poll and drive ready Specs as a single-writer local daemon."""
    console_lock = threading.Lock()

    def _on_run_complete(run: RunRecord) -> None:
        if not json_mode:
            with console_lock:
                console.print(_format_run_line(run, include_project=all_projects))
                sys.stdout.flush()

    def _on_error(err_msg: str) -> None:
        if not json_mode:
            with console_lock:
                err_console.print(f"[yellow]{rich_escape(redact_text(err_msg))}[/yellow]")
                sys.stderr.flush()

    if all_projects:
        _reject_all_projects_conflicts(project=project, repo=repo, json_mode=json_mode)
        ws_root = _resolve_workspace_root_for_hub(path, json_mode=json_mode)
        resolved_owner = _resolve_workspace_owner_option(ws_root, owner, json_mode=json_mode)
        try:
            ws_cfg = load_workspace_config(ws_root)
            local_cfg = load_local_overrides(ws_root)
            banner_role = _resolve_workspace_banner_role(ws_cfg, local_cfg, role)
            daemon = WorkspaceDaemon(ws_root, engine_factory=build_engine)
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return

        def _on_ws_project_error(proj_id: str, err_msg: str) -> None:
            if not json_mode:
                with console_lock:
                    err_console.print(
                        f"[yellow][{rich_escape(proj_id)}] Tick error:[/yellow] "
                        f"{rich_escape(redact_text(err_msg))}"
                    )
                    sys.stderr.flush()

        try:
            with _daemon_signal_scope(handle_drain=True) as sig_state:
                if not json_mode:
                    owner_note = f", owner={rich_escape(resolved_owner)}" if resolved_owner else ""
                    eff_cap = local_cfg.max_concurrent_runs or ws_cfg.max_concurrent_runs
                    console.print(
                        f"[green]Workspace daemon started[/green] "
                        f"(workspace={rich_escape(ws_root.name)}, "
                        f"role={banner_role.value}{owner_note}, "
                        f"max_concurrent_runs={eff_cap}, interval={interval}s)"
                    )
                    sys.stdout.flush()
                ws_summary, ws_skipped, ws_skip_reason = daemon.run_forever(
                    interval=interval,
                    max_cycles=max_cycles,
                    worker_role=role,
                    owner_filter=resolved_owner,
                    reconcile=True,
                    skip_if_locked=skip_if_locked,
                    on_run_complete=_on_run_complete,
                    on_error=_on_error,
                    on_project_error=_on_ws_project_error,
                    on_scheduler_ready=sig_state.bind_scheduler,
                    webhook_listen=webhook_listen,
                )
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        except OrchestratorLockError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        has_errors = len(ws_summary.project_errors) > 0
        _emit_daemon_completion(
            label="Workspace daemon",
            cycles=ws_summary.cycles,
            drained=ws_summary.drained,
            interrupted_in_flight=ws_summary.interrupted_in_flight,
            skipped=ws_skipped,
            skip_reason=ws_skip_reason,
            json_mode=json_mode,
            payload={
                "ok": not has_errors,
                "all_projects": True,
                "skipped": ws_skipped,
                "skipped_locked": ws_skipped,
                "skip_reason": ws_skip_reason,
                "cycles": ws_summary.cycles,
                "executed_runs": ws_summary.executed_runs,
                "interrupted_in_flight": ws_summary.interrupted_in_flight,
                "drained": ws_summary.drained,
                "daemon_nonce": ws_summary.daemon_nonce,
                "errors": {k: redact_text(v) for k, v in ws_summary.project_errors.items()},
            },
        )
        if has_errors and not ws_skipped:
            raise typer.Exit(code=1)
        return

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    cfg = ctx.config
    resolved_role = role if role is not None else cfg.worker_role
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode)
    lock_path, state_path, receipt_path = daemon_artifact_paths(
        ctx.state_dir, workspace_scope=False
    )
    daemon_nonce = secrets.token_hex(16)
    token_provider = build_github_token_provider(cfg)
    summary = SchedulerSummary()

    # Validate webhook_trigger config & runtime secret fail-closed BEFORE acquiring locks.
    try:
        webhook_server = build_webhook_wakeup_server(
            cfg.webhook_trigger,
            listen_override=webhook_listen,
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return

    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    notifier = build_event_notifier(
        cfg.notifications,
        cwd=ctx.state_dir,
        orca_config=cfg.orca,
        extra_forbidden_env_keys=cfg.configured_credential_env_keys(),
    )
    stall_threshold = (
        float(cfg.notifications.stall_threshold_sec) if cfg.notifications is not None else None
    )
    scheduler_started = False

    try:
        with (
            _daemon_signal_scope(handle_drain=True) as sig_state,
            ProcessFileLock(
                lock_path,
                mode="daemon",
                skip_if_locked=skip_if_locked,
                scope=f"project:{ctx.project_id or cfg.project_name}",
                daemon_nonce=daemon_nonce,
            ) as lock,
        ):
            if lock.skipped:
                if notifier is not None:
                    with suppress(Exception):
                        notifier.close(timeout_sec=5.0)
                _emit_locked_skip(
                    action="daemon",
                    lock=lock,
                    role=resolved_role,
                    owner=resolved_owner,
                    extra={
                        "cycles": 0,
                        "executed_runs": 0,
                        "interrupted_in_flight": 0,
                        "drained": False,
                    },
                    json_mode=json_mode,
                )
                return

            with RuntimeStore(ctx.runtime_db) as store:
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                repo_manager = RepoManager(
                    token_provider=token_provider,
                    host_auth=cfg.host_auth,
                    repo_locks=engine.repo_locks,
                )

                def _on_draining(in_flight_count: int, grace_sec: float) -> None:
                    if not json_mode and sig_state.stop_requested:
                        with console_lock:
                            console.print(
                                f"[yellow]Graceful shutdown:[/yellow] waiting up to "
                                f"{grace_sec:g}s for {in_flight_count} in-flight run(s) "
                                "(send SIGINT/SIGTERM again to force stop)."
                            )
                            sys.stdout.flush()

                if not json_mode:
                    owner_note = f", owner={rich_escape(resolved_owner)}" if resolved_owner else ""
                    with console_lock:
                        console.print(
                            f"[green]Daemon started[/green] "
                            f"(project={rich_escape(cfg.project_name)}, "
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
                    err_msg = f"Startup reconciliation error: {redact_text(str(exc))}"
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
                    daemon_nonce=daemon_nonce,
                    daemon_mode="daemon",
                    state_path=state_path,
                    receipt_path=receipt_path,
                    state_dir=ctx.state_dir,
                    notifier=notifier,
                    stall_threshold_sec=stall_threshold,
                    webhook_server=webhook_server,
                )
                sig_state.bind_scheduler(scheduler)
                scheduler_started = True
                summary = scheduler.run_forever(max_cycles=max_cycles, drain=False)
    except OrchestratorLockError as exc:
        if not scheduler_started and notifier is not None:
            with suppress(Exception):
                notifier.close(timeout_sec=5.0)
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    except BaseException:
        if not scheduler_started and notifier is not None:
            with suppress(Exception):
                notifier.close(timeout_sec=5.0)
        raise

    _emit_daemon_completion(
        label="Daemon",
        cycles=summary.cycles,
        drained=summary.drained,
        interrupted_in_flight=summary.interrupted_in_flight,
        json_mode=json_mode,
        payload={
            "ok": True,
            "role": resolved_role.value,
            "owner": resolved_owner,
            "cycles": summary.cycles,
            "executed_runs": summary.executed_runs,
            "interrupted_in_flight": summary.interrupted_in_flight,
            "drained": summary.drained,
            "daemon_nonce": summary.daemon_nonce,
        },
    )


def _count_active_runs_readonly(db_path: Path) -> int:
    store_res = open_readonly_runtime_store(db_path)
    if store_res.store is None:
        return 0
    try:
        return sum(1 for run in store_res.store.list_runs() if run.phase.is_transient)
    finally:
        store_res.store.close()


def cmd_run_daemon_status(
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Inspect the multi-project workspace daemon bound to `scheduler.lock`.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Inspect live daemon liveness, heartbeat metadata, and active run counts (read-only)."""
    target = _resolve_daemon_scope_target(
        all_projects=all_projects, path=path, project=project, repo=repo, json_mode=json_mode
    )
    status = inspect_daemon_status(target.lock_path, target.state_path, target.receipt_path)
    if target.all_projects:
        assert target.ws_root is not None
        active_by_project: dict[str, int] = {}
        try:
            proj_ids = list_workspace_projects(target.ws_root)
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return
        for proj_id in proj_ids:
            try:
                proj_ctx = load_workspace_project_context(target.ws_root, proj_id)
                active_by_project[proj_id] = _count_active_runs_readonly(proj_ctx.runtime_db)
            except (ConfigError, OSError, sqlite3.Error):
                active_by_project[proj_id] = 0
        payload: dict[str, Any] = {
            "ok": status.get("error") is None,
            "all_projects": True,
            "workspace_root": str(target.ws_root),
            **status,
            "active_runs_count": sum(active_by_project.values()),
            "active_runs_by_project": active_by_project,
        }
    else:
        assert target.ctx is not None
        payload = {
            "ok": status.get("error") is None,
            "all_projects": False,
            "project_id": target.ctx.project_id or target.ctx.config.project_name,
            **status,
            "active_runs_count": _count_active_runs_readonly(target.ctx.runtime_db),
        }

    if json_mode:
        _emit_json(payload)
        return

    state_str = str(payload["state"])
    mode_str = str(payload["holder_mode"] or "-")
    pid_str = str(payload["pid"]) if payload["pid"] is not None else "-"
    console.print(
        f"[bold]Daemon Status[/bold]: state=[cyan]{rich_escape(state_str)}[/cyan] | "
        f"alive={payload['alive']} | holder_mode={rich_escape(mode_str)} | "
        f"pid={rich_escape(pid_str)} | in_flight={payload['in_flight_count']} | "
        f"active_runs={payload['active_runs_count']} | "
        f"stale_state_file={payload['stale_state_file']}"
    )
    if payload.get("in_flight_specs"):
        console.print(
            f"In-flight specs: {rich_escape(', '.join(str(s) for s in payload['in_flight_specs']))}"
        )
    if payload.get("error"):
        err_console.print(f"[yellow]Warning:[/yellow] {rich_escape(str(payload['error']))}")


def cmd_run_drain(
    all_projects: Annotated[
        bool,
        typer.Option(
            "--all-projects",
            help="Gracefully drain the multi-project workspace daemon.",
        ),
    ] = False,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait",
            help="Wait for the daemon to finish in-flight work, write a clean receipt, and exit.",
        ),
    ] = False,
    timeout_sec: Annotated[
        float,
        typer.Option("--timeout-sec", min=0.1, help="Maximum seconds to wait with `--wait`."),
    ] = 1800.0,
    poll_interval: Annotated[
        float,
        typer.Option("--poll-interval", min=0.05, help="Poll interval in seconds with `--wait`."),
    ] = 1.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Gracefully drain a live daemon without cancelling already-in-flight workers."""
    target = _resolve_daemon_scope_target(
        all_projects=all_projects, path=path, project=project, repo=repo, json_mode=json_mode
    )
    lock_path, state_path, receipt_path = target.lock_path, target.state_path, target.receipt_path
    expected_mode = target.expected_mode
    status = inspect_daemon_status(lock_path, state_path, receipt_path)
    if status.get("error"):
        _fail(str(status["error"]), json_mode=json_mode, exit_code=1)
        return

    if not status["lock_held"]:
        if json_mode:
            _emit_json(
                {
                    "ok": True,
                    "already_stopped": True,
                    "drained": True,
                    "all_projects": all_projects,
                    "mode": expected_mode,
                }
            )
        else:
            console.print("[dim]Daemon is already stopped (no lock held).[/dim]")
        return

    holder_mode = status.get("holder_mode")
    if not all_projects and holder_mode == "workspace_daemon":
        _fail(
            "Refusing implicit workspace shutdown: project lock is held by a `workspace_daemon`. "
            "Run `forgecruise run drain --all-projects` instead.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    if not status["alive"] or holder_mode != expected_mode:
        _fail(
            f"Cannot drain: lock {lock_path} is held by a non-daemon or ambiguous holder "
            f"(mode={holder_mode!r}).",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    lock_holder = status["lock_holder"]
    assert isinstance(lock_holder, dict)
    target_pid = int(lock_holder["pid"])
    daemon_nonce = str(lock_holder["daemon_nonce"])
    target_mode = str(holder_mode)

    target_db: Path | None = None
    target_project_id: str | None = None
    if all_projects:
        assert target.ws_root is not None
        admitted_projects = list(status.get("projects") or [])
        if not admitted_projects:
            retry_deadline = time.monotonic() + 0.5
            while time.monotonic() < retry_deadline and not admitted_projects:
                time.sleep(0.05)
                admitted_projects = list(
                    inspect_daemon_status(lock_path, state_path, receipt_path).get("projects") or []
                )
        if not admitted_projects:
            with suppress(ConfigError):
                admitted_projects = list_workspace_projects(target.ws_root)
        if admitted_projects:
            first_proj_id = admitted_projects[0]
            try:
                first_ctx = load_workspace_project_context(target.ws_root, first_proj_id)
                target_db = first_ctx.runtime_db
                target_project_id = first_ctx.project_id or first_ctx.config.project_name
            except ConfigError as exc:
                _fail(
                    f"Failed resolving admitted project {first_proj_id!r} for drain intent: {exc}",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
    else:
        assert target.ctx is not None
        target_db = target.ctx.runtime_db
        target_project_id = target.ctx.project_id or target.ctx.config.project_name

    intent_id: int | None = None
    if target_db is not None:
        with (
            _resource_lock(
                target_db.parent / "intents.lock",
                mode="control",
                scope="intents",
                json_mode=json_mode,
            ),
            RuntimeStore(target_db) as store,
        ):
            intent_id = store.enqueue_intent(
                kind=ControlIntentKind.DRAIN,
                spec_id=DAEMON_CONTROL_SPEC_ID,
                project_id=target_project_id,
                payload={
                    "target_pid": target_pid,
                    "daemon_nonce": daemon_nonce,
                    "target_mode": target_mode,
                },
            ).id

    signaled = False
    sigusr1 = getattr(signal, "SIGUSR1", None)
    if sigusr1 is not None:
        recheck = inspect_daemon_status(lock_path, state_path, receipt_path)
        recheck_holder = recheck.get("lock_holder") or {}
        if (
            recheck.get("alive")
            and recheck_holder.get("pid") == target_pid
            and recheck_holder.get("daemon_nonce") == daemon_nonce
            and recheck.get("holder_mode") == target_mode
        ):
            try:
                os.kill(target_pid, sigusr1)
                signaled = True
            except (ProcessLookupError, PermissionError):
                signaled = False

    if target_db is None and not signaled:
        _fail(
            "Unable to deliver drain request: no admitted project runtime.db found and SIGUSR1 "
            "could not be delivered.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    base_payload: dict[str, Any] = {
        "already_stopped": False,
        "all_projects": all_projects,
        "mode": target_mode,
        "pid": target_pid,
        "daemon_nonce": daemon_nonce,
        "intent_id": intent_id,
        "signaled": signaled,
    }
    if not wait:
        if json_mode:
            _emit_json({"ok": True, "drained": False, "draining": True, **base_payload})
        else:
            console.print(
                f"[cyan]Requested graceful drain[/cyan] for {rich_escape(target_mode)} "
                f"(pid={target_pid}, intent_id={intent_id}, signaled={signaled})."
            )
        return

    def _fail_drain(err_msg: str, *, exit_code: int = 1, **extra: Any) -> None:
        if json_mode:
            _emit_json(
                {
                    "ok": False,
                    "drained": False,
                    **base_payload,
                    **extra,
                    "error": err_msg,
                    "exit_code": exit_code,
                }
            )
        else:
            prefix = (
                "[bold yellow]Timeout:[/bold yellow]"
                if exit_code == 124
                else "[bold red]Error:[/bold red]"
            )
            err_console.print(f"{prefix} {rich_escape(err_msg)}")
        raise typer.Exit(code=exit_code)

    deadline = time.monotonic() + timeout_sec
    current = inspect_daemon_status(lock_path, state_path, receipt_path)
    while (
        bool(current.get("lock_held"))
        and (cur_holder := current.get("lock_holder") or {}).get("pid") == target_pid
        and cur_holder.get("daemon_nonce") == daemon_nonce
    ):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _fail_drain(
                f"Timed out after {timeout_sec:g}s waiting for {target_mode} (pid={target_pid}) "
                "to drain; daemon was left running.",
                exit_code=124,
                timed_out=True,
                in_flight_count=current.get("in_flight_count", 0),
                in_flight_specs=current.get("in_flight_specs", []),
            )
        time.sleep(min(poll_interval, remaining))
        current = inspect_daemon_status(lock_path, state_path, receipt_path)

    receipt = current.get("last_receipt")
    receipt_ok = (
        isinstance(receipt, dict)
        and receipt.get("daemon_nonce") == daemon_nonce
        and receipt.get("pid") == target_pid
        and str(receipt.get("mode") or "").strip().lower() == target_mode
        and receipt.get("exit_reason") == "drained"
        and receipt.get("interrupted_in_flight") == 0
    )
    if not receipt_ok:
        _fail_drain(
            f"Daemon {target_mode} (pid={target_pid}) exited without a matching clean drain "
            "receipt (it may have crashed or been terminated via SIGTERM).",
            receipt=receipt,
        )

    if json_mode:
        _emit_json({"ok": True, "drained": True, **base_payload, "receipt": receipt})
    else:
        console.print(
            f"[green]Drained {rich_escape(target_mode)} cleanly[/green] "
            f"(pid={target_pid}, interrupted_in_flight=0)."
        )


def cmd_run_status(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Display recent runs, active phases, and `Needs You` gates strictly read-only."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        if store_res.store is not None:
            runs = [redact_run_record(r) for r in store_res.store.list_runs()]
        else:
            runs = []
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json([run.model_dump(mode="json") for run in runs])
        return

    table = Table(title=f"ForgeCruise Execution Runs ({rich_escape(ctx.config.project_name)})")
    table.add_column("Run ID", style="bold")
    table.add_column("Spec")
    table.add_column("Phase")
    table.add_column("Round")
    table.add_column("PR")
    table.add_column("Reason / Gate")
    for run in runs:
        pr_str = f"#{run.pr_number}" if run.pr_number else "-"
        table.add_row(
            rich_escape(run.id),
            rich_escape(run.spec_id),
            rich_escape(run.phase.value),
            str(run.autofix_round),
            pr_str,
            rich_escape(run.status_reason or "-"),
        )
    console.print(table)


def _dispatch_control_intent_command(
    *,
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    spec_id: str,
    kind: ControlIntentKind,
    action_verb: str,
    intent_label: str,
    applied_style: str,
    wait: float,
    json_mode: bool,
    direct_fn: Callable[[Any, RuntimeStore], tuple[dict[str, Any], str]],
    payload_fn: Callable[[str], dict[str, Any]] | None = None,
) -> None:
    """Execute a control mutation directly when unlocked or enqueue a daemon ControlIntent."""
    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if not lock.skipped:
            with RuntimeStore(ctx.runtime_db) as store:
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                try:
                    direct_json, direct_msg = direct_fn(engine, store)
                except (
                    sqlite3.Error,
                    SpecNotFoundError,
                    SpecValidationError,
                    ValueError,
                    GitHostError,
                    WorkspaceError,
                    HandoffError,
                ) as exc:
                    _fail(str(exc), json_mode=json_mode, exit_code=1)
                    return
            if json_mode:
                _emit_json(direct_json)
            else:
                console.print(direct_msg)
            return

        if not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"{action_verb} {spec_id.strip().upper()}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        try:
            from forgecruise.engine._controls import research_delivery_control_error

            spec = spec_store.get_spec(spec_id)
            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                latest_for_guard = inspect_store.get_latest_run_for_spec(spec.id)
                res_err = research_delivery_control_error(
                    spec,
                    latest_for_guard,
                    action=action_verb,
                    store=inspect_store,
                    project_id=ctx.project_id or ctx.config.project_name,
                )
            if res_err:
                raise ValueError(res_err)
            if kind == ControlIntentKind.APPROVE_PR and spec.seed_binding is not None:
                from forgecruise.research.seed import is_seeded_spec_admissible

                with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                    if not is_seeded_spec_admissible(
                        spec,
                        inspect_store,
                        project_id=ctx.project_id or ctx.config.project_name,
                    ):
                        raise ValueError(
                            f"Cannot approve PR for {spec.id}: seeded delivery Spec is "
                            "not admissible."
                        )
            extra_payload = payload_fn(spec.id) if payload_fn is not None else None
        except (sqlite3.Error, OSError, SpecNotFoundError, SpecValidationError, ValueError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        intent, _still_pending = _enqueue_and_maybe_wait_intent(
            ctx,
            kind=kind,
            spec_id=spec.id,
            payload=extra_payload,
            wait_sec=wait,
            json_mode=json_mode,
        )

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error
            or f"Daemon failed to apply {kind.value} intent {intent.id} for {spec.id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    resp: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "intent_id": intent.id,
        "kind": intent.kind.value,
        "spec_id": intent.spec_id,
        "status": intent.status.value,
        "completed": intent.status == ControlIntentStatus.APPLIED,
    }
    if json_mode:
        _emit_json(resp)
    elif intent.status == ControlIntentStatus.APPLIED:
        console.print(
            f"[{applied_style}]Applied {intent_label} intent #{intent.id}[/{applied_style}] "
            f"for {rich_escape(spec.id)}."
        )
    else:
        console.print(
            f"[cyan]Accepted {intent_label} intent #{intent.id}[/cyan] for {rich_escape(spec.id)} "
            "(status: pending daemon execution)."
        )


def cmd_run_retry(
    spec_id: str,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Reset a paused `needs_human` Spec back to `ready` (or enqueue intent to a live daemon)."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )

    def _direct(engine: Any, _store: RuntimeStore) -> tuple[dict[str, Any], str]:
        updated = engine.retry_spec(spec_id)
        return (
            updated.model_dump(mode="json"),
            f"[green]Reset {rich_escape(updated.id)}[/green] to `ready`.",
        )

    _dispatch_control_intent_command(
        ctx=ctx,
        spec_store=spec_store,
        lesson_store=lesson_store,
        spec_id=spec_id,
        kind=ControlIntentKind.RETRY,
        action_verb="retry",
        intent_label="retry",
        applied_style="green",
        wait=wait,
        json_mode=json_mode,
        direct_fn=_direct,
    )


def cmd_run_approve_boundary(
    spec_id: str,
    sha: Annotated[
        str,
        typer.Option(
            "--sha",
            help="Exact full 40-character hexadecimal commit SHA to approve.",
        ),
    ],
    run_id: Annotated[
        str | None,
        typer.Option(
            "--run-id",
            help="Optional expected paused Run ID (defaults to latest run).",
        ),
    ] = None,
    expected_pause_digest: Annotated[
        str | None,
        typer.Option(
            "--expected-pause-digest",
            help="Optional canonical sha256:<64-hex> BoundaryPauseSummary.pause_digest to pin.",
        ),
    ] = None,
    actor: Annotated[
        str | None,
        typer.Option(
            "--actor",
            help="Operator identity validated against control_policy.boundary_approvers.",
        ),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option(
            "--request-id",
            help="Optional idempotency key for safe gateway retries.",
        ),
    ] = None,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Queue a content-addressed Gate #2 boundary approval for atomic worker pickup."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        authorize_control_actor(ctx.config, ControlIntentKind.APPROVE_BOUNDARY, actor)
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        daemon_locked = False
        if lock.skipped:
            if not _require_daemon_lock_holder(
                lock_path,
                lock,
                action_label=f"approve boundary for {spec_id.strip().upper()}",
                scope=scope,
                json_mode=json_mode,
            ):
                return
            daemon_locked = True

        with (
            _resource_lock(
                ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
            ),
            RuntimeStore(ctx.runtime_db) as store,
        ):
            engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
            try:
                intent = engine.request_boundary_approval(
                    spec_id,
                    run_id=run_id,
                    expected_sha=sha,
                    expected_pause_digest=expected_pause_digest,
                    actor=actor,
                    request_id=request_id,
                )
            except (
                sqlite3.Error,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                WorkspaceError,
                HandoffError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return

        if daemon_locked and wait > 0 and intent.status == ControlIntentStatus.PENDING:
            with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                intent, _ = _poll_intent_until_settled(reader, intent, wait)

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error
            or f"Daemon failed to apply approve_boundary intent {intent.id} for {intent.spec_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    approved_run_id = intent.payload.get("run_id")
    approved_sha = intent.payload.get("head_sha")
    if json_mode:
        _emit_json(
            {
                "ok": True,
                "accepted": True,
                "intent_id": intent.id,
                "kind": intent.kind.value,
                "spec_id": intent.spec_id,
                "run_id": approved_run_id,
                "head_sha": approved_sha,
                "pause_digest": intent.payload.get("pause_digest"),
                "actor": intent.actor,
                "request_id": intent.request_id,
                "status": intent.status.value,
                "completed": intent.status == ControlIntentStatus.APPLIED,
            }
        )
        return

    ref_label = f"{rich_escape(str(approved_run_id))} at {rich_escape(str(approved_sha)[:8])}"
    if intent.status == ControlIntentStatus.APPLIED:
        console.print(
            f"[green]Applied boundary approval intent #{intent.id}[/green] for "
            f"{rich_escape(intent.spec_id)} ({ref_label})."
        )
    elif daemon_locked:
        console.print(
            f"[cyan]Accepted boundary approval intent #{intent.id}[/cyan] for "
            f"{rich_escape(intent.spec_id)} ({ref_label}; pending daemon pickup)."
        )
    else:
        console.print(
            f"[green]Queued boundary approval intent #{intent.id}[/green] for "
            f"{rich_escape(intent.spec_id)} ({ref_label}). Run "
            f"`forgecruise run once --spec {rich_escape(intent.spec_id)}{ctx.cli_project_flag}` "
            "or start the daemon to resume."
        )


def cmd_run_hold(
    spec_id: str,
    reason: Annotated[
        str,
        typer.Option(
            "--reason",
            help="Human-readable reason for holding landing of this Spec.",
        ),
    ],
    actor: Annotated[
        str | None,
        typer.Option(
            "--actor",
            help="Operator identity validated against control_policy.hold_operators.",
        ),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option(
            "--request-id",
            help="Optional idempotency key for safe gateway retries.",
        ),
    ] = None,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Durably hold landing for `spec_id` without mutating `spec.md` or verification evidence."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        authorized_actor = authorize_control_actor(ctx.config, ControlIntentKind.HOLD, actor)
        if not reason.strip():
            raise ValueError("Hold --reason cannot be empty or whitespace-only.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in reason.strip()):
            raise ValueError("Hold --reason cannot contain control characters.")
        clean_reason = reason.strip()
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if not lock.skipped:
            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                try:
                    controls, intent = run_hold_spec(
                        engine.runtime,
                        normalized_spec_id,
                        reason=clean_reason,
                        actor=authorized_actor,
                        request_id=request_id,
                    )
                except (
                    sqlite3.Error,
                    SpecNotFoundError,
                    SpecValidationError,
                    ValueError,
                ) as exc:
                    _fail(str(exc), json_mode=json_mode, exit_code=1)
                    return

            if intent is not None and intent.status == ControlIntentStatus.FAILED:
                _fail(
                    intent.error or f"Hold intent {intent.id} failed for {intent.spec_id}.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return

            if json_mode:
                _emit_json(
                    {
                        "ok": True,
                        "spec_id": controls.spec_id,
                        "held": controls.held,
                        "hold_reason": controls.hold_reason,
                        "held_by": controls.held_by,
                        "updated_at": controls.updated_at,
                        "intent_id": intent.id if intent is not None else None,
                        "actor": intent.actor if intent is not None else authorized_actor,
                        "request_id": intent.request_id if intent is not None else request_id,
                        "status": (
                            intent.status.value
                            if intent is not None
                            else ControlIntentStatus.APPLIED.value
                        ),
                        "completed": (
                            intent.status == ControlIntentStatus.APPLIED
                            if intent is not None
                            else True
                        ),
                    }
                )
                return
            console.print(
                f"[yellow]Held {rich_escape(controls.spec_id)}[/yellow]: "
                f"{rich_escape(controls.hold_reason or clean_reason)}"
            )
            return

        if not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"hold {normalized_spec_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        with (
            _resource_lock(
                ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
            ),
            RuntimeStore(ctx.runtime_db) as store,
        ):
            try:
                existing = (
                    store.find_intent_by_request_id_immediate(
                        ControlIntentKind.HOLD, normalized_spec_id, request_id
                    )
                    if request_id is not None
                    else None
                )
                if existing is not None:
                    intent = existing
                else:
                    spec = spec_store.get_spec(normalized_spec_id)
                    latest = store.get_latest_run_for_spec(spec.id)
                    from forgecruise.engine._controls import research_delivery_control_error

                    if res_err := research_delivery_control_error(
                        spec,
                        latest,
                        action="hold",
                        store=store,
                        project_id=ctx.project_id or ctx.config.project_name,
                    ):
                        raise ValueError(res_err)
                    if (
                        spec.archived
                        or spec.status == SpecStatus.MERGED
                        or (latest is not None and latest.phase == RunPhase.MERGED)
                    ):
                        raise ValueError(
                            f"already_merged: Cannot hold {spec.id}: Spec is already merged."
                        )
                    if spec.status == SpecStatus.CLOSED:
                        raise ValueError(f"Cannot hold {spec.id}: Spec is closed.")
                    intent = store.enqueue_intent(
                        kind=ControlIntentKind.HOLD,
                        spec_id=spec.id,
                        project_id=ctx.project_id or ctx.config.project_name,
                        payload={"reason": clean_reason},
                        request_id=request_id,
                        actor=authorized_actor,
                    )
            except (
                sqlite3.Error,
                OSError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return

        if wait > 0 and intent.status == ControlIntentStatus.PENDING:
            with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                intent, _ = _poll_intent_until_settled(reader, intent, wait)

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error or f"Daemon failed to apply hold intent {intent.id} for {intent.spec_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    if json_mode:
        _emit_json(
            {
                "ok": True,
                "accepted": True,
                "intent_id": intent.id,
                "kind": intent.kind.value,
                "spec_id": intent.spec_id,
                "actor": intent.actor,
                "request_id": intent.request_id,
                "status": intent.status.value,
                "completed": intent.status == ControlIntentStatus.APPLIED,
            }
        )
        return
    if intent.status == ControlIntentStatus.APPLIED:
        console.print(
            f"[yellow]Applied hold intent #{intent.id}[/yellow] for {rich_escape(intent.spec_id)}."
        )
    else:
        console.print(
            f"[cyan]Accepted hold intent #{intent.id}[/cyan] for {rich_escape(intent.spec_id)} "
            "(status: pending daemon execution)."
        )


def cmd_run_unhold(
    spec_id: str,
    actor: Annotated[
        str | None,
        typer.Option(
            "--actor",
            help="Operator identity validated against control_policy.hold_operators.",
        ),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option(
            "--request-id",
            help="Optional idempotency key for safe gateway retries.",
        ),
    ] = None,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Clear an orthogonal hold on `spec_id` without invalidating verification evidence."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        authorized_actor = authorize_control_actor(ctx.config, ControlIntentKind.UNHOLD, actor)
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if not lock.skipped:
            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                try:
                    controls, intent = run_unhold_spec(
                        engine.runtime,
                        normalized_spec_id,
                        actor=authorized_actor,
                        request_id=request_id,
                    )
                except (
                    sqlite3.Error,
                    SpecNotFoundError,
                    SpecValidationError,
                    ValueError,
                ) as exc:
                    _fail(str(exc), json_mode=json_mode, exit_code=1)
                    return

            if intent is not None and intent.status == ControlIntentStatus.FAILED:
                _fail(
                    intent.error or f"Unhold intent {intent.id} failed for {intent.spec_id}.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return

            if json_mode:
                _emit_json(
                    {
                        "ok": True,
                        "spec_id": controls.spec_id,
                        "held": controls.held,
                        "hold_reason": controls.hold_reason,
                        "held_by": controls.held_by,
                        "updated_at": controls.updated_at,
                        "intent_id": intent.id if intent is not None else None,
                        "actor": intent.actor if intent is not None else authorized_actor,
                        "request_id": intent.request_id if intent is not None else request_id,
                        "status": (
                            intent.status.value
                            if intent is not None
                            else ControlIntentStatus.APPLIED.value
                        ),
                        "completed": (
                            intent.status == ControlIntentStatus.APPLIED
                            if intent is not None
                            else True
                        ),
                    }
                )
                return
            console.print(f"[green]Cleared hold on {rich_escape(controls.spec_id)}.[/green]")
            return

        if not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"unhold {normalized_spec_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        with (
            _resource_lock(
                ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
            ),
            RuntimeStore(ctx.runtime_db) as store,
        ):
            try:
                existing = (
                    store.find_intent_by_request_id_immediate(
                        ControlIntentKind.UNHOLD, normalized_spec_id, request_id
                    )
                    if request_id is not None
                    else None
                )
                if existing is not None:
                    intent = existing
                else:
                    spec = spec_store.get_spec(normalized_spec_id)
                    latest = store.get_latest_run_for_spec(spec.id)
                    from forgecruise.engine._controls import research_delivery_control_error

                    if res_err := research_delivery_control_error(
                        spec,
                        latest,
                        action="unhold",
                        store=store,
                        project_id=ctx.project_id or ctx.config.project_name,
                    ):
                        raise ValueError(res_err)
                    intent = store.enqueue_intent(
                        kind=ControlIntentKind.UNHOLD,
                        spec_id=spec.id,
                        project_id=ctx.project_id or ctx.config.project_name,
                        payload={},
                        request_id=request_id,
                        actor=authorized_actor,
                    )
            except (
                sqlite3.Error,
                OSError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return

        if wait > 0 and intent.status == ControlIntentStatus.PENDING:
            with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                intent, _ = _poll_intent_until_settled(reader, intent, wait)

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error
            or f"Daemon failed to apply unhold intent {intent.id} for {intent.spec_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    if json_mode:
        _emit_json(
            {
                "ok": True,
                "accepted": True,
                "intent_id": intent.id,
                "kind": intent.kind.value,
                "spec_id": intent.spec_id,
                "actor": intent.actor,
                "request_id": intent.request_id,
                "status": intent.status.value,
                "completed": intent.status == ControlIntentStatus.APPLIED,
            }
        )
        return
    if intent.status == ControlIntentStatus.APPLIED:
        console.print(
            f"[green]Applied unhold intent #{intent.id}[/green] for {rich_escape(intent.spec_id)}."
        )
    else:
        console.print(
            f"[cyan]Accepted unhold intent #{intent.id}[/cyan] for {rich_escape(intent.spec_id)} "
            "(status: pending daemon execution)."
        )


def cmd_run_set_verify_profile(
    spec_id: str,
    profile: Annotated[
        str,
        typer.Option(
            "--profile",
            help="Target verify profile name in config.verify_profiles (strict rank escalation).",
        ),
    ],
    actor: Annotated[
        str | None,
        typer.Option(
            "--actor",
            help="Operator identity validated against control_policy.profile_escalators.",
        ),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option(
            "--request-id",
            help="Optional idempotency key for safe gateway retries.",
        ),
    ] = None,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Monotonically escalate `spec_id`'s effective verify profile without mutating `spec.md`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        authorized_actor = authorize_control_actor(
            ctx.config, ControlIntentKind.SET_VERIFY_PROFILE, actor
        )
        if not profile.strip():
            raise VerifyProfileError("Verify --profile cannot be empty or whitespace-only.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in profile):
            raise VerifyProfileError("Verify --profile cannot contain control characters.")
        clean_profile = profile.strip()
        normalized_spec_id = spec_id.strip().upper()
        if not normalized_spec_id:
            raise ValueError("spec_id cannot be empty")
    except (VerifyProfileError, ValueError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if not lock.skipped:
            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                try:
                    controls, intent, changed = run_set_verify_profile(
                        engine.runtime,
                        normalized_spec_id,
                        profile=clean_profile,
                        actor=authorized_actor,
                        request_id=request_id,
                    )
                except (
                    sqlite3.Error,
                    SpecNotFoundError,
                    SpecValidationError,
                    VerifyProfileError,
                    ValueError,
                ) as exc:
                    _fail(str(exc), json_mode=json_mode, exit_code=1)
                    return

            if intent is not None and intent.status == ControlIntentStatus.FAILED:
                _fail(
                    intent.error
                    or f"Set-verify-profile intent {intent.id} failed for {intent.spec_id}.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return

            reported_profile = (
                str(intent.payload["profile"]).strip()
                if (
                    intent is not None
                    and isinstance(intent.payload.get("profile"), str)
                    and str(intent.payload["profile"]).strip()
                )
                else (controls.forced_verify_profile or clean_profile)
            )
            if json_mode:
                _emit_json(
                    {
                        "ok": True,
                        "spec_id": controls.spec_id,
                        "profile": reported_profile,
                        "forced_verify_profile": controls.forced_verify_profile,
                        "changed": changed,
                        "updated_at": controls.updated_at,
                        "intent_id": intent.id if intent is not None else None,
                        "actor": intent.actor if intent is not None else authorized_actor,
                        "request_id": intent.request_id if intent is not None else request_id,
                        "status": (
                            intent.status.value
                            if intent is not None
                            else ControlIntentStatus.APPLIED.value
                        ),
                        "completed": (
                            intent.status == ControlIntentStatus.APPLIED
                            if intent is not None
                            else True
                        ),
                    }
                )
                return
            if changed:
                console.print(
                    f"[green]Escalated verify profile for {rich_escape(controls.spec_id)}[/green] "
                    f"to [bold]{rich_escape(reported_profile)}[/bold]."
                )
            else:
                console.print(
                    f"[cyan]Verify profile for {rich_escape(controls.spec_id)} already at "
                    f"[bold]{rich_escape(reported_profile)}[/bold] (idempotent no-op).[/cyan]"
                )
            return

        if not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"set-verify-profile {normalized_spec_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        with (
            _resource_lock(
                ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
            ),
            RuntimeStore(ctx.runtime_db) as store,
        ):
            try:
                existing = (
                    store.find_intent_by_request_id_immediate(
                        ControlIntentKind.SET_VERIFY_PROFILE, normalized_spec_id, request_id
                    )
                    if request_id is not None
                    else None
                )
                if existing is not None:
                    intent = existing
                else:
                    spec = spec_store.get_spec(normalized_spec_id)
                    latest = store.get_latest_run_for_spec(spec.id)
                    from forgecruise.engine._controls import research_delivery_control_error

                    if res_err := research_delivery_control_error(
                        spec,
                        latest,
                        action="escalate verify profile for",
                        store=store,
                        project_id=ctx.project_id or ctx.config.project_name,
                    ):
                        raise ValueError(res_err)
                    if (
                        spec.archived
                        or spec.status == SpecStatus.MERGED
                        or (latest is not None and latest.phase == RunPhase.MERGED)
                    ):
                        raise ValueError(
                            f"already_merged: Cannot escalate verify profile for {spec.id}: "
                            "Spec is already merged."
                        )
                    if spec.status == SpecStatus.CLOSED:
                        raise ValueError(
                            f"Cannot escalate verify profile for {spec.id}: Spec is closed."
                        )
                    current_forced = store.get_spec_controls(spec.id).forced_verify_profile
                    validate_verify_profile_escalation(
                        ctx.config,
                        spec,
                        clean_profile,
                        current_forced_profile=current_forced,
                    )
                    intent = store.enqueue_intent(
                        kind=ControlIntentKind.SET_VERIFY_PROFILE,
                        spec_id=spec.id,
                        project_id=ctx.project_id or ctx.config.project_name,
                        payload={"profile": clean_profile},
                        request_id=request_id,
                        actor=authorized_actor,
                    )
            except (
                sqlite3.Error,
                OSError,
                SpecNotFoundError,
                SpecValidationError,
                VerifyProfileError,
                ValueError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return

        if wait > 0 and intent.status == ControlIntentStatus.PENDING:
            with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                intent, _ = _poll_intent_until_settled(reader, intent, wait)

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error
            or f"Daemon failed to apply set-verify-profile intent {intent.id} "
            f"for {intent.spec_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return

    queued_profile = (
        str(intent.payload["profile"]).strip()
        if isinstance(intent.payload.get("profile"), str) and str(intent.payload["profile"]).strip()
        else clean_profile
    )
    if json_mode:
        _emit_json(
            {
                "ok": True,
                "accepted": True,
                "intent_id": intent.id,
                "kind": intent.kind.value,
                "spec_id": intent.spec_id,
                "profile": queued_profile,
                "actor": intent.actor,
                "request_id": intent.request_id,
                "status": intent.status.value,
                "completed": intent.status == ControlIntentStatus.APPLIED,
            }
        )
        return
    if intent.status == ControlIntentStatus.APPLIED:
        console.print(
            f"[green]Applied set-verify-profile intent #{intent.id}[/green] for "
            f"{rich_escape(intent.spec_id)} ({rich_escape(queued_profile)})."
        )
    else:
        console.print(
            f"[cyan]Accepted set-verify-profile intent #{intent.id}[/cyan] for "
            f"{rich_escape(intent.spec_id)} ({rich_escape(queued_profile)}; "
            "status: pending daemon execution)."
        )


def cmd_run_abort(
    spec_id: str,
    wait: Annotated[
        float,
        typer.Option(
            "--wait",
            min=0.0,
            max=120.0,
            help="Optional seconds to poll when enqueued to a live daemon.",
        ),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Abort an active/paused run and close `spec_id` (or enqueue intent to a live daemon)."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )

    def _direct(engine: Any, _store: RuntimeStore) -> tuple[dict[str, Any], str]:
        closed = engine.abort_spec(spec_id)
        return (
            closed.model_dump(mode="json"),
            f"[yellow]Aborted and closed {rich_escape(closed.id)}.[/yellow]",
        )

    _dispatch_control_intent_command(
        ctx=ctx,
        spec_store=spec_store,
        lesson_store=lesson_store,
        spec_id=spec_id,
        kind=ControlIntentKind.ABORT,
        action_verb="abort",
        intent_label="abort",
        applied_style="yellow",
        wait=wait,
        json_mode=json_mode,
        direct_fn=_direct,
    )


def register_run_commands(run_app: typer.Typer) -> None:
    """Register `run` subcommands in deterministic help order."""
    run_app.command("precheck")(cmd_run_precheck)
    run_app.command("once")(cmd_run_once)
    run_app.command("daemon")(cmd_run_daemon)
    run_app.command("daemon-status")(cmd_run_daemon_status)
    run_app.command("drain")(cmd_run_drain)
    run_app.command("status")(cmd_run_status)
    run_app.command("retry")(cmd_run_retry)
    run_app.command("approve-boundary")(cmd_run_approve_boundary)
    run_app.command("hold")(cmd_run_hold)
    run_app.command("unhold")(cmd_run_unhold)
    run_app.command("set-verify-profile")(cmd_run_set_verify_profile)
    run_app.command("abort")(cmd_run_abort)


__all__ = [
    "_DaemonScopeTarget",
    "_DaemonSignalState",
    "_daemon_signal_scope",
    "_dispatch_control_intent_command",
    "cmd_run_abort",
    "cmd_run_approve_boundary",
    "cmd_run_daemon",
    "cmd_run_daemon_status",
    "cmd_run_drain",
    "cmd_run_hold",
    "cmd_run_once",
    "cmd_run_precheck",
    "cmd_run_retry",
    "cmd_run_set_verify_profile",
    "cmd_run_status",
    "cmd_run_unhold",
    "register_run_commands",
]
