"""Thin, lock-safe Typer + Rich CLI for ForgeCruise delegating DI to `factory.py`."""

from __future__ import annotations

import json
import os
import re
import secrets
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer
import uvicorn
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise._safe_files import read_json_nofollow
from forgecruise.api.app import create_app, create_workspace_app
from forgecruise.bot_setup import (
    BotSetupError,
    render_bot_verification,
    run_bot_setup,
    run_bot_verify,
)
from forgecruise.cli.solo import PANEL_CORE_SOLO, register_solo_commands
from forgecruise.config import (
    ENV_OWNER,
    ENV_PROJECT,
    ENV_WORKER_ROLE,
    ENV_WORKSPACE,
    ConfigError,
    HandoffMode,
    HostKind,
    LessonPolicyConfig,
    LocalOverridesConfig,
    ReviewPolicyConfig,
    RunnerKind,
    SpecIdStrategy,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    _read_yaml_mapping,
    authorize_control_actor,
    detect_git_origin_url,
    find_single_repo_root,
    find_workspace_root,
    list_workspace_projects,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    match_branch_policy,
    normalize_git_url,
    project_config_path,
    project_dir_path,
    read_default_workspace_hint,
    resolve_research_docs_paths,
    resolve_workspace,
    state_dir_path,
    validate_branch_policy_for_spec,
    validate_project_id,
    workspace_config_path,
)
from forgecruise.demo import create_demo_workspace
from forgecruise.doctor import render_doctor_table, run_doctor
from forgecruise.engine import PathBoundaryViolationError
from forgecruise.engine._controls import (
    run_convert_spec,
    run_hold_spec,
    run_set_verify_profile,
    run_unhold_spec,
)
from forgecruise.engine._helpers import (
    VerifyProfileError,
    pr_approval_policy_error,
    resolve_stage_runner_config,
    run_worktree_verify,
    validate_verify_profile_escalation,
)
from forgecruise.engine._planner_rules import pending_promotion_members
from forgecruise.engine._spec_drift import (
    SpecDriftReport,
    _GitProbeRunner,
    _is_promisor_repo,
    probe_spec_drift,
)
from forgecruise.factory import (
    build_engine,
    build_event_notifier,
    build_github_token_provider,
    build_research_paths,
    build_runner,
    build_sandbox,
    build_webhook_wakeup_server,
)
from forgecruise.handoff import ClaimConflictError, GitStateChannel, HandoffError
from forgecruise.harness.lesson_health import (
    collect_lesson_git_audit,
    compute_lesson_health,
    resolve_lesson_audit_ref,
)
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
    render_lessons_prompt_section,
)
from forgecruise.harness.review_eval import (
    ReviewEvalBaselineDiff,
    ReviewEvalBlindingError,
    ReviewEvalError,
    ReviewEvalMatrixReport,
    compare_eval_reports,
    load_eval_report,
    load_eval_suite,
    resolve_case_outcome,
    run_review_eval_suite,
    save_eval_report,
)
from forgecruise.harness.telemetry import compute_latency_sample_counts, compute_telemetry
from forgecruise.hosts.github import GitHostError
from forgecruise.models import (
    BaseSyncStrategy,
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    DispatchMode,
    FindingDisposition,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    MergeStrategy,
    NeedsHumanGate,
    ReasoningEffort,
    ReviewCompletionStatus,
    RunDetail,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import (
    compute_pending_backports,
    load_project_harness_data,
    open_readonly_runtime_store,
    query_project_harness_snapshot,
    query_project_spec_views,
    redact_handoff_envelope,
    redact_ledger_resolution,
    redact_lesson,
    redact_lesson_health_summary,
    redact_optional_text,
    redact_path_boundary_check,
    redact_payload,
    redact_repo_url,
    redact_research_text,
    redact_review_finding,
    redact_run_record,
    redact_text,
    resolve_lesson_evidence_scope,
)
from forgecruise.repos import RepoManager
from forgecruise.review import ReadOnlyReviewViolationError, ReviewOrchestrator
from forgecruise.runners.codex import RunnerExecutionError
from forgecruise.scaffold import ScaffoldError, init_single_repo, init_workspace
from forgecruise.scheduler import (
    DAEMON_CONTROL_SPEC_ID,
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    SchedulerSummary,
    daemon_artifact_paths,
    inspect_daemon_status,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError, SpecValidationError
from forgecruise.store import RuntimeStore, backup_runtime_db
from forgecruise.workspace import WorkspaceError, paths_may_overlap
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

PANEL_SPEC_QUALITY = "Spec & Quality Workflow (L1–L2)"
PANEL_MULTI_TEAM = "Multi-Project & Team (L3–L4)"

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

console = Console()
err_console = Console(stderr=True)

_DAEMON_LOCK_MODES: frozenset[str] = frozenset({"daemon", "workspace_daemon"})
_WILDCARD_BIND_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", "[::]"})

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
    clean = redact_text(message)
    if json_mode:
        _emit_json({"ok": False, "error": clean, "exit_code": exit_code})
    else:
        err_console.print(f"[bold red]Error:[/bold red] {rich_escape(clean)}")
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

    def research_managed_ids() -> set[str]:
        with RuntimeStore.for_inspection(ctx.runtime_db) as store:
            return store.list_research_managed_spec_ids(
                project_id=ctx.project_id or ctx.config.project_name
            )

    spec_store.research_managed_ids = research_managed_ids
    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
    return ctx, spec_store, lesson_store


@contextmanager
def _resource_lock(
    lock_path: Path,
    *,
    mode: str,
    scope: str,
    json_mode: bool,
) -> Iterator[ProcessFileLock]:
    """Acquire a resource-scoped single-writer OS flock, translating contention cleanly."""
    try:
        with ProcessFileLock(lock_path, mode=mode, scope=scope) as lock:
            yield lock
    except OrchestratorLockError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc
    except OSError as exc:
        _fail(f"Failed acquiring lock {lock_path}: {exc}", json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc


def _read_lock_holder_mode(lock_path: Path) -> str | None:
    """Inspect the JSON `mode` field written by the current lock holder, or None."""
    parsed, _exists, _err = read_json_nofollow(lock_path)
    if isinstance(parsed, dict) and isinstance(parsed.get("mode"), str):
        return parsed["mode"].strip().lower() or None
    return None


def _poll_intent_until_settled(
    store: RuntimeStore, intent: ControlIntent, wait_sec: float
) -> tuple[ControlIntent, bool]:
    if wait_sec <= 0:
        return intent, True
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        current = store.get_intent(intent.id)
        if current is not None and current.status != ControlIntentStatus.PENDING:
            return current, False
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    final = store.get_intent(intent.id) or intent
    return final, final.status == ControlIntentStatus.PENDING


def _enqueue_and_maybe_wait_intent(
    ctx: WorkspaceContext,
    *,
    kind: ControlIntentKind,
    spec_id: str,
    payload: dict[str, Any] | None = None,
    wait_sec: float = 0.0,
    json_mode: bool,
) -> tuple[ControlIntent, bool]:
    """Persist a `ControlIntent` for a live daemon and optionally poll up to `wait_sec`."""
    with (
        _resource_lock(
            ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
        ),
        RuntimeStore(ctx.runtime_db) as store,
    ):
        intent = store.enqueue_intent(
            kind=kind,
            spec_id=spec_id,
            project_id=ctx.project_id or ctx.config.project_name,
            payload=payload,
        )
    if wait_sec <= 0:
        return intent, intent.status == ControlIntentStatus.PENDING
    with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
        return _poll_intent_until_settled(reader, intent, wait_sec)


def _require_daemon_lock_holder(
    lock_path: Path, lock: ProcessFileLock, *, action_label: str, scope: str, json_mode: bool
) -> bool:
    if _read_lock_holder_mode(lock_path) in _DAEMON_LOCK_MODES:
        return True
    detail = f" ({lock.holder_details})" if lock.holder_details else ""
    _fail(
        f"Cannot {action_label}: {scope} is currently busy with a "
        f"non-daemon command{detail}. Wait for it to finish and retry.",
        json_mode=json_mode,
        exit_code=1,
    )
    return False


class VerifyStage(StrEnum):
    """Execution stage selector for `forgecruise verify`."""

    DISPATCH = "dispatch"
    CONVERGE = "converge"


# ----------------------------------------------------------------------
# Root commands: `init`, `doctor`, `serve`
# ----------------------------------------------------------------------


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
    include_body: Annotated[
        bool,
        typer.Option("--include-body/--no-include-body", help="Include markdown body in JSON."),
    ] = True,
    include_archived: Annotated[
        bool,
        typer.Option(
            "--include-archived/--no-include-archived",
            help="Include archived contracts.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List Specs using the identical strictly read-only projection as `GET /api/specs`."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)

    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None

    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        views = query_project_spec_views(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            include_body=include_body,
            include_archived=include_archived,
            owner=resolved_owner,
            target_branch=target_branch,
            redact=True,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json([view.model_dump(mode="json") for view in views])
        return

    table = Table(title=f"ForgeCruise Spec Contracts ({rich_escape(ctx.config.project_name)})")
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
            rich_escape(view.id),
            rich_escape(view.kind.value),
            rich_escape(view.status.value),
            rich_escape(view.owner or "-"),
            rich_escape(view.dispatch_mode.value),
            rich_escape(target_display),
            rich_escape(view.active_gate.value if view.active_gate else "-"),
            rich_escape(view.title),
        )
    console.print(table)


def _format_spec_display_path(ctx: WorkspaceContext, file_path: str) -> str:
    """Format a Spec path so it is directly openable from the current working directory."""
    if not file_path:
        return file_path
    raw = Path(file_path)
    if raw.is_absolute():
        return file_path
    abs_path = ctx.control_root / raw
    cwd = Path.cwd()
    if cwd.is_relative_to(ctx.workspace_root):
        try:
            return Path(os.path.relpath(abs_path, cwd)).as_posix()
        except ValueError:
            return str(abs_path)
    return str(abs_path)


@spec_app.command("show")
def cmd_spec_show(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Inspect one Spec contract via the same read-only projection as `GET /api/specs/{id}`."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    target = spec_id.strip().upper()
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        views = query_project_spec_views(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            include_body=True,
            include_archived=True,
            redact=True,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    view = next((item for item in views if item.id == target), None)
    if view is None:
        _fail(f"Spec {target!r} not found", json_mode=json_mode, exit_code=1)
        return

    if json_mode:
        _emit_json(view.model_dump(mode="json"))
        return

    display_path = _format_spec_display_path(ctx, view.file_path)
    console.print(f"[bold]{rich_escape(view.id)}[/bold] — {rich_escape(view.title)}")
    console.print(
        f"Kind: [cyan]{rich_escape(view.kind.value)}[/cyan] | "
        f"Status: [bold]{rich_escape(view.status.value)}[/bold] | "
        f"Owner: {rich_escape(view.owner or '-')} | "
        f"Dispatch: {rich_escape(view.dispatch_mode.value)} | "
        f"Target: `{rich_escape(view.target_branch)}` | "
        f"File: `{rich_escape(display_path)}`",
        soft_wrap=True,
    )
    if view.promote_from:
        promo_parts = [
            f"Promote: `{rich_escape(view.promote_from)}` -> `{rich_escape(view.target_branch)}`",
            f"Progress: {view.branch_merged_count}/{view.branch_total_count} merged",
            *([f"Merge Strategy: {view.merge_strategy.value}"] if view.merge_strategy else []),
        ]
        console.print(" | ".join(promo_parts))
        for label, items in (
            ("Members", view.branch_member_ids),
            ("Pending Branch Specs", view.pending_branch_specs),
        ):
            if items:
                console.print(f"{label}: {rich_escape(', '.join(items))}")
    else:
        meta_parts = [
            *([f"Base Branch: `{rich_escape(view.base_branch)}`"] if view.base_branch else []),
            *([f"Merge Strategy: {view.merge_strategy.value}"] if view.merge_strategy else []),
            *(
                [f"Promotion Spec: {rich_escape(view.promotion_spec_id)}"]
                if view.promotion_spec_id
                else []
            ),
            *(
                ["Pending promotion"]
                if view.status == SpecStatus.MERGED and not view.landed_on_default_branch
                else []
            ),
        ]
        if meta_parts:
            console.print(" | ".join(meta_parts))
    if view.reviewers:
        console.print(f"Reviewers: {rich_escape(', '.join(view.reviewers))}")
    if view.active_gate:
        console.print(
            f"[yellow]Needs You ({rich_escape(view.active_gate.value)}):[/yellow] "
            f"{rich_escape(view.gate_reason)}"
        )
    if view.suggested_cli:
        console.print(f"Action: [bold]{rich_escape(view.suggested_cli)}[/bold]")
    console.print("\n" + rich_escape(view.body_markdown.strip()))


def _sync_specs_and_event(
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    event_type: str,
    message: str,
    *,
    spec_id: str | None = None,
) -> None:
    with RuntimeStore(ctx.runtime_db) as store:
        store.sync_specs(spec_store.list_specs(include_archived=True))
        store.append_event(event_type, message, spec_id=spec_id)


def _spec_lock(ctx: WorkspaceContext, *, mode: str, json_mode: bool) -> Any:
    return _resource_lock(
        ctx.state_dir / "specs.lock",
        mode=mode,
        scope=f"specs:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    )


def _resolve_owner_default_me(ctx: WorkspaceContext, owner: str | None) -> str | None:
    if owner is None or owner.strip().lower() == "me":
        return _resolve_current_owner(ctx)
    return owner.strip() or None


def _resolve_cli_spec_scope(
    ctx: WorkspaceContext,
    *,
    owner: str | None,
    resolved_owner: str | None,
    scope: str | None,
    spec_id: str | None,
) -> str | None:
    """Resolve `spec_scope` for CLI authoring without stamping local scope onto another owner."""
    if scope is not None:
        return scope
    if spec_id is not None:
        return None
    if ctx.config.spec_id_strategy != SpecIdStrategy.SCOPED:
        return None
    if owner is not None and owner.strip().lower() != "me":
        current_owner = _resolve_current_owner(ctx)
        if (
            current_owner is None
            or resolved_owner is None
            or resolved_owner.casefold() != current_owner.casefold()
        ):
            return None
    return ctx.config.spec_id_scope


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
    merge_after: Annotated[
        list[str] | None,
        typer.Option(
            "--merge-after",
            help="Prerequisite Spec IDs that must merge before this Spec lands (repeatable).",
        ),
    ] = None,
    backport_target: Annotated[
        list[str] | None,
        typer.Option(
            "--backport-target",
            help="Target release/maintenance branch requiring a backport (repeatable).",
        ),
    ] = None,
    no_default_backports: Annotated[
        bool,
        typer.Option(
            "--no-default-backports",
            help="Do not auto-populate backport_targets from matching branch_policies.",
        ),
    ] = False,
    backport_of: Annotated[
        str | None,
        typer.Option(
            "--backport-of",
            help="Source Spec ID that this Spec backports (e.g. FIX-001).",
        ),
    ] = None,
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
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="Explicit member Spec ID scope token (2-8 ASCII letters/digits, e.g. DS).",
        ),
    ] = None,
    coding_model: Annotated[
        str | None,
        typer.Option("--coding-model", help="Optional per-Spec coding model override."),
    ] = None,
    coding_effort: Annotated[
        ReasoningEffort | None,
        typer.Option("--coding-effort", help="Optional per-Spec coding reasoning effort."),
    ] = None,
    review_model: Annotated[
        str | None,
        typer.Option("--review-model", help="Optional per-Spec independent review model override."),
    ] = None,
    review_effort: Annotated[
        ReasoningEffort | None,
        typer.Option("--review-effort", help="Optional per-Spec review reasoning effort."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Create a new unified Spec contract under `specs/active/<ID>-<slug>/spec.md`."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_default_me(ctx, owner)
    resolved_spec_scope = _resolve_cli_spec_scope(
        ctx,
        owner=owner,
        resolved_owner=resolved_owner,
        scope=scope,
        spec_id=spec_id,
    )
    resolved_dispatch = (
        dispatch_mode if dispatch_mode is not None else ctx.config.default_dispatch_mode
    )
    resolved_target_branch = target_branch or ctx.config.default_branch
    if backport_target:
        resolved_backport_targets = list(backport_target)
    elif no_default_backports or backport_of:
        resolved_backport_targets = []
    else:
        matched_policy = match_branch_policy(ctx.config, resolved_target_branch)
        if matched_policy is not None and matched_policy.default_backport_targets:
            resolved_backport_targets = [
                branch
                for branch in matched_policy.default_backport_targets
                if branch != resolved_target_branch
            ]
        else:
            resolved_backport_targets = []
    with _spec_lock(ctx, mode="spec_new", json_mode=json_mode):
        try:
            created = spec_store.create_spec(
                kind=kind,
                slug=slug,
                title=title,
                target_branch=resolved_target_branch,
                base_branch=base_branch,
                spec_id=spec_id,
                spec_id_strategy=ctx.config.spec_id_strategy,
                spec_scope=resolved_spec_scope,
                owner=resolved_owner,
                reviewers=reviewer,
                dispatch_mode=resolved_dispatch,
                depends_on=depends_on,
                merge_after=merge_after,
                backport_targets=resolved_backport_targets,
                backport_of=backport_of,
                allowed_paths=allowed_path,
                spec_review=spec_review,
                coding_model=coding_model,
                coding_effort=coding_effort,
                review_model=review_model,
                review_effort=review_effort,
            )
        except SpecValidationError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        _sync_specs_and_event(
            ctx,
            spec_store,
            "spec.created",
            f"Created {created.id} ({created.title}).",
            spec_id=created.id,
        )

    if json_mode:
        _emit_json(created.model_dump(mode="json"))
    else:
        display_path = _format_spec_display_path(ctx, created.file_path)
        console.print(
            f"[green]Created[/green] [bold]{rich_escape(created.id)}[/bold] "
            f"at `{rich_escape(display_path)}`",
            soft_wrap=True,
        )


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

    with (
        _resource_lock(
            ctx.state_dir / "orchestrator.lock",
            mode="spec_retarget",
            scope=f"project:{ctx.project_id or ctx.config.project_name}",
            json_mode=json_mode,
        ),
        _spec_lock(ctx, mode="spec_retarget", json_mode=json_mode),
        RuntimeStore(ctx.runtime_db) as store,
    ):
        for sid in normalized_ids:
            if store.has_research_attempts(
                sid, project_id=ctx.project_id or ctx.config.project_name
            ):
                _fail(
                    f"Cannot retarget {sid}: Spec has durable research attempts; "
                    "use the research workflow instead.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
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
                config=ctx.config,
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
                payload={"target_branch": spec.target_branch, "base_branch": spec.base_branch},
            )

    if json_mode:
        _emit_json([spec.model_dump(mode="json") for spec in updated])
    else:
        for spec in updated:
            base_note = f" (base: `{rich_escape(spec.base_branch)}`)" if spec.base_branch else ""
            console.print(
                f"[green]Retargeted[/green] [bold]{rich_escape(spec.id)}[/bold] -> "
                f"`{rich_escape(spec.target_branch)}`{base_note}"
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
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="Explicit member Spec ID scope token (2-8 ASCII letters/digits, e.g. DS).",
        ),
    ] = None,
    merge_strategy: Annotated[
        MergeStrategy | None,
        typer.Option(
            "--merge-strategy",
            help="PR merge strategy (squash, squash_ff_only, merge, rebase).",
        ),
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
    resolved_owner = _resolve_owner_default_me(ctx, owner)
    resolved_spec_scope = _resolve_cli_spec_scope(
        ctx,
        owner=owner,
        resolved_owner=resolved_owner,
        scope=scope,
        spec_id=spec_id,
    )
    with _spec_lock(ctx, mode="spec_promote", json_mode=json_mode):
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
                spec_id_strategy=ctx.config.spec_id_strategy,
                spec_scope=resolved_spec_scope,
            )
            if ready:
                created = spec_store.mark_ready(created.id, config=ctx.config)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        _sync_specs_and_event(
            ctx,
            spec_store,
            "spec.created",
            f"Created Promotion Spec {created.id} ({created.promote_from} -> "
            f"{created.target_branch}).",
            spec_id=created.id,
        )

    if json_mode:
        _emit_json(created.model_dump(mode="json"))
    else:
        display_path = _format_spec_display_path(ctx, created.file_path)
        console.print(
            f"[green]Created Promotion Spec[/green] [bold]{rich_escape(created.id)}[/bold] "
            f"(`{rich_escape(str(created.promote_from))}` -> "
            f"`{rich_escape(created.target_branch)}`, "
            f"status={rich_escape(created.status.value)}, members={len(created.depends_on)}) "
            f"at `{rich_escape(display_path)}`",
            soft_wrap=True,
        )


def _render_spec_drift_cli(report: SpecDriftReport) -> None:
    """Render a strictly redacted, Rich-escaped read-only drift summary to stdout."""
    safe_branch = rich_escape(redact_text(report.target_branch))
    if report.status != "ok":
        console.print(f"[yellow]Drift probe unavailable[/yellow] for target `{safe_branch}`.")
        for note in report.notes:
            console.print(f"  - Note: {rich_escape(redact_text(note))}")
        return

    base_short = rich_escape(report.base_sha[:12]) if report.base_sha else "unknown"
    if report.baseline_sha:
        window = f"{rich_escape(report.baseline_sha[:12])}..{base_short}"
    else:
        window = "lookback unavailable"
    drift_badge = (
        "[bold yellow]drift detected[/bold yellow]"
        if report.has_drift
        else "[green]no path drift[/green]"
    )
    incomplete_note = " (history incomplete)" if report.history_incomplete else ""
    console.print(
        f"Drift status: {drift_badge} | target=`{safe_branch}` @ `{base_short}` "
        f"({window}{incomplete_note})"
    )

    if report.path_statuses:
        console.print("[bold]Allowed Paths:[/bold]")
        for item in report.path_statuses:
            safe_rule = rich_escape(redact_text(item.rule))
            detail_parts: list[str] = []
            if item.renamed_to:
                dests = ", ".join(rich_escape(redact_text(p)) for p in item.renamed_to[:5])
                detail_parts.append(f"renamed_to: {dests}")
            if item.touched_files:
                touched = ", ".join(rich_escape(redact_text(p)) for p in item.touched_files[:5])
                detail_parts.append(f"touched: {touched}")
            suffix = f" ({'; '.join(detail_parts)})" if detail_parts else ""
            status_tag = rich_escape(f"[{item.status}]")
            console.print(f"  - {status_tag} `{safe_rule}`{suffix}")

    if report.upstream_merges:
        console.print("[bold]Verified Upstream Merges:[/bold]")
        for merge in report.upstream_merges:
            safe_dep = rich_escape(redact_text(merge.spec_id))
            safe_title = rich_escape(redact_text(merge.title))
            sha_part = f" @ `{rich_escape(merge.merge_sha[:12])}`" if merge.merge_sha else ""
            title_part = f" — {safe_title}" if safe_title else ""
            files_part = ""
            if merge.changed_files:
                preview = ", ".join(rich_escape(redact_text(p)) for p in merge.changed_files[:5])
                extra = max(0, merge.changed_files_total - min(5, len(merge.changed_files)))
                more = f" (+{extra} more)" if extra > 0 else ""
                files_part = f" ({merge.changed_files_total} file(s): {preview}{more})"
            console.print(f"  - {safe_dep}{sha_part}{title_part}{files_part}")

    for warning in report.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {rich_escape(redact_text(warning))}")
    for note in report.notes:
        console.print(f"  [dim]Note: {rich_escape(redact_text(note))}[/dim]")


@spec_app.command("check")
def cmd_spec_check(
    spec_id: str,
    drift: Annotated[
        bool,
        typer.Option(
            "--drift",
            help=(
                "Run strictly read-only Git drift probe against target_branch and merged "
                "depends_on summaries (advisory only; exit code remains contract validity)."
            ),
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Validate Spec frontmatter, markdown body, branch policy, and dependency graph."""
    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        issues = spec_store.check_spec(spec_id, config=ctx.config)
        all_specs = spec_store.list_specs(include_archived=True)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    normalized_id = spec_id.strip().upper()
    ok = len(issues) == 0

    store_res = open_readonly_runtime_store(ctx.runtime_db)
    pending_merge_after: list[str] = []
    drift_report: SpecDriftReport | None = None
    try:
        views = query_project_spec_views(
            ctx,
            specs=all_specs,
            store=store_res.store,
            include_body=False,
            include_archived=True,
            redact=True,
        )
        matched_view = next((item for item in views if item.id == normalized_id), None)
        if matched_view is not None:
            pending_merge_after = list(matched_view.pending_merge_after)

        if drift:
            specs_by_id = {item.id: item for item in all_specs}
            spec = specs_by_id[normalized_id]
            drift_report = probe_spec_drift(
                ctx.target_repo,
                spec,
                base_sha=None,
                store=store_res.store,
                specs_by_id=specs_by_id,
            )
            if store_res.status in {"migration_required", "error"} and store_res.error:
                drift_report.notes.append(
                    f"Runtime store unavailable ({store_res.status}): "
                    f"{redact_text(store_res.error)}"
                )
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        payload: dict[str, Any] = {
            "ok": ok,
            "spec_id": normalized_id,
            "issues": issues,
            "pending_merge_after": pending_merge_after,
        }
        if drift_report is not None:
            payload["drift"] = drift_report.to_dict(redact=True)
        _emit_json(payload)
    else:
        if ok:
            console.print(f"[green]Spec {rich_escape(normalized_id)} is valid.[/green]")
            if pending_merge_after:
                console.print(f"Pending merge_after: {rich_escape(', '.join(pending_merge_after))}")
        else:
            for issue in issues:
                err_console.print(f"- {rich_escape(issue)}")
        if drift_report is not None:
            _render_spec_drift_cli(drift_report)
    if not ok:
        raise typer.Exit(code=1)


def _run_spec_state_command(
    spec_id: str,
    *,
    mode: str,
    event_type: str,
    action_fn: Callable[[FilesystemSpecStore, WorkspaceContext, str], SpecContract],
    event_msg: Callable[[SpecContract], str],
    text_msg: Callable[[SpecContract], str],
    path: Path | None,
    project: str | None,
    json_mode: bool,
) -> None:
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    norm_id = spec_id.strip().upper()
    with _spec_lock(ctx, mode=mode, json_mode=json_mode):
        store_res = open_readonly_runtime_store(ctx.runtime_db)
        try:
            if store_res.store is None and ctx.runtime_db.exists():
                _fail(
                    f"Cannot update status for {norm_id}: runtime database is unavailable "
                    f"({store_res.error or store_res.status}); refusing to bypass research guards.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            if store_res.store is not None:
                proj_id = ctx.project_id or ctx.config.project_name
                if store_res.store.has_research_attempts(norm_id, project_id=proj_id):
                    _fail(
                        f"Cannot update status for {norm_id}: research attempt is already "
                        "reserved, active, paused, or closed.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
                latest_run = store_res.store.get_latest_run_for_spec(norm_id)
                if latest_run is not None and (
                    latest_run.phase in {RunPhase.RESEARCHING, RunPhase.RESEARCH_CLOSED}
                    or (
                        latest_run.phase == RunPhase.NEEDS_HUMAN
                        and latest_run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED
                    )
                ):
                    _fail(
                        f"Cannot update status for {norm_id}: research run {latest_run.id} "
                        f"is in phase {latest_run.phase.value!r}.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
        finally:
            if store_res.store is not None:
                store_res.store.close()
        try:
            updated = action_fn(spec_store, ctx, spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        _sync_specs_and_event(ctx, spec_store, event_type, event_msg(updated), spec_id=updated.id)
    if json_mode:
        _emit_json(updated.model_dump(mode="json"))
    else:
        console.print(text_msg(updated))


@spec_app.command("ready")
def cmd_spec_ready(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Mark a draft Spec ready (pauses at `review_required` when `spec_review: true`)."""
    _run_spec_state_command(
        spec_id,
        mode="spec_ready",
        event_type="spec.updated",
        action_fn=lambda store, ctx, sid: store.mark_ready(sid, config=ctx.config),
        event_msg=lambda s: f"Spec {s.id} transitioned to {s.status.value}.",
        text_msg=lambda s: (
            f"[green]Spec {rich_escape(s.id)}[/green] status -> "
            f"[bold]{rich_escape(s.status.value)}[/bold]"
        ),
        path=path,
        project=project,
        json_mode=json_mode,
    )


@spec_app.command("approve")
def cmd_spec_approve(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Approve a `review_required` Spec contract so autonomous execution can proceed."""
    _run_spec_state_command(
        spec_id,
        mode="spec_approve",
        event_type="spec.approved",
        action_fn=lambda store, ctx, sid: store.approve_spec(sid, config=ctx.config),
        event_msg=lambda s: f"Spec {s.id} approved and marked ready.",
        text_msg=lambda s: (
            f"[green]Approved {rich_escape(s.id)}[/green]; status -> "
            f"[bold]{rich_escape(s.status.value)}[/bold]"
        ),
        path=path,
        project=project,
        json_mode=json_mode,
    )


@spec_app.command("convert")
def cmd_spec_convert(
    spec_id: str,
    to: Annotated[
        SpecKind,
        typer.Option(
            "--to",
            help="Target mergeable Spec kind (feat, fix, perf, refactor).",
        ),
    ],
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Convert a non-mergeable `spike` Spec into a mergeable kind, invalidating prior evidence."""
    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    scope = f"project:{ctx.project_id or ctx.config.project_name}"
    orch_lock_path = ctx.state_dir / "orchestrator.lock"
    ws_lock_path = (
        daemon_artifact_paths(state_dir_path(ctx.workspace_root), workspace_scope=True)[0]
        if ctx.mode == WorkspaceMode.MULTI_PROJECT
        else None
    )

    with ExitStack() as lock_stack:
        if ws_lock_path is not None:
            ws_lock = lock_stack.enter_context(
                ProcessFileLock(
                    ws_lock_path,
                    mode="spec_convert",
                    skip_if_locked=True,
                    scope=f"workspace:{ctx.workspace_root.name}",
                )
            )
            if ws_lock.skipped:
                detail = f" ({ws_lock.holder_details})" if ws_lock.holder_details else ""
                _fail(
                    f"Cannot convert {spec_id.strip().upper()}: workspace daemon holds "
                    f"active lock{detail}. Drain the workspace daemon first.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return

        orch_lock = lock_stack.enter_context(
            ProcessFileLock(orch_lock_path, mode="spec_convert", skip_if_locked=True, scope=scope)
        )
        if orch_lock.skipped:
            detail = f" ({orch_lock.holder_details})" if orch_lock.holder_details else ""
            _fail(
                f"Cannot convert {spec_id.strip().upper()}: active orchestrator/daemon holds "
                f"{scope}{detail}. Wait for active work to finish or drain the daemon first.",
                json_mode=json_mode,
                exit_code=1,
            )
            return

        lock_stack.enter_context(_spec_lock(ctx, mode="spec_convert", json_mode=json_mode))

        handoff_channel: GitStateChannel | None = None
        channel_project_id: str | None = None
        if ctx.config.handoff_mode == HandoffMode.GIT_STATE:
            handoff_channel = GitStateChannel(
                ctx.workspace_root,
                handoff_branch=ctx.config.handoff_branch,
                single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
            )
            channel_project_id = None if ctx.mode == WorkspaceMode.SINGLE_REPO else ctx.project_id
        sandbox = build_sandbox(ctx) if ctx.target_repo.is_dir() else None
        with RuntimeStore(ctx.runtime_db) as store:
            try:
                converted, conversion_info = run_convert_spec(
                    spec_store=spec_store,
                    store=store,
                    config=ctx.config,
                    spec_id=spec_id,
                    to_kind=to,
                    handoff_channel=handoff_channel,
                    channel_project_id=channel_project_id,
                    sandbox=sandbox,
                )
            except (
                SpecNotFoundError,
                SpecValidationError,
                ClaimConflictError,
                HandoffError,
                ValueError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return

    if json_mode:
        payload = converted.model_dump(mode="json")
        payload["conversion"] = conversion_info
        _emit_json(payload)
    else:
        console.print(
            f"[green]Converted {rich_escape(converted.id)}[/green] from [bold]spike[/bold] -> "
            f"[bold]{rich_escape(converted.kind.value)}[/bold] "
            f"(status={rich_escape(converted.status.value)}); prior verification/approval "
            "evidence invalidated."
        )


@spec_app.command("backports")
def cmd_spec_backports(
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List pending backports computed strictly from merged Git Spec contracts."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    try:
        all_specs = spec_store.list_specs(include_archived=True)
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    pending = compute_pending_backports(all_specs)
    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in pending])
        return

    if not pending:
        console.print("[green]No pending backports.[/green]")
        return

    table = Table(title=f"Pending Backports ({rich_escape(ctx.config.project_name)})")
    table.add_column("Source Spec", style="bold cyan", no_wrap=True)
    table.add_column("Kind")
    table.add_column("Source Branch")
    table.add_column("Target Branch")
    table.add_column("In Progress")
    table.add_column("Title")
    for item in pending:
        table.add_row(
            rich_escape(item.source_spec_id),
            rich_escape(item.source_kind.value),
            rich_escape(item.source_branch),
            rich_escape(item.target_branch),
            rich_escape(", ".join(item.in_progress_spec_ids) or "-"),
            rich_escape(item.source_title),
        )
    console.print(table)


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
    """Validate readiness, dependencies & promotion drain under lock, and claim in `fc/state`."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    with _resource_lock(
        ctx.state_dir / "specs.lock",
        mode="spec_claim",
        scope=f"specs:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            spec = spec_store.get_spec(spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

        if policy_error := validate_branch_policy_for_spec(ctx.config, spec):
            _fail(policy_error, json_mode=json_mode, exit_code=1)
            return

        if spec.research is not None:
            _fail(
                f"Spec {spec.id} is research-enabled and cannot be claimed for ordinary "
                "coding/PR execution.",
                json_mode=json_mode,
                exit_code=1,
            )
            return

        claim_proj_id = ctx.project_id or ctx.config.project_name
        research_managed_ids: set[str] = set()
        claim_store_res = open_readonly_runtime_store(ctx.runtime_db)
        try:
            if claim_store_res.store is None and ctx.runtime_db.exists():
                _fail(
                    f"Cannot claim {spec.id}: runtime database is unavailable "
                    f"({claim_store_res.error or claim_store_res.status}); refusing to bypass "
                    "research guards.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            if claim_store_res.store is not None:
                if claim_store_res.store.has_research_attempts(spec.id, project_id=claim_proj_id):
                    _fail(
                        f"Spec {spec.id} has durable research attempts and cannot be claimed for "
                        "ordinary coding/PR execution.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
                research_managed_ids = claim_store_res.store.list_research_managed_spec_ids(
                    project_id=claim_proj_id
                )
        finally:
            if claim_store_res.store is not None:
                claim_store_res.store.close()

        if spec.seed_binding is not None:
            from forgecruise.research.seed import is_seeded_spec_admissible

            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                admissible = is_seeded_spec_admissible(
                    spec,
                    inspect_store,
                    project_id=ctx.project_id or ctx.config.project_name,
                )
            if not admissible:
                _fail(
                    f"Spec {spec.id} has an unadmitted seed_binding and cannot be claimed "
                    "for ordinary coding/PR execution.",
                    json_mode=json_mode,
                    exit_code=1,
                )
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
                f"Spec {spec.id} requires upfront spec approval (`spec_approved: true`) "
                "before claim.",
                json_mode=json_mode,
                exit_code=1,
            )
            return

        try:
            all_specs = spec_store.list_specs(include_archived=True)
        except (SpecValidationError, OSError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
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

        # Verify Promotion Spec branch drain under lock.
        if spec.is_promotion and spec.promote_from:
            pending_members = sorted(
                pending_promotion_members(
                    spec, all_specs, research_managed_ids=research_managed_ids
                )
            )
            if pending_members:
                _fail(
                    f"Promotion Spec {spec.id} cannot be claimed until all branch Specs on "
                    f"{spec.promote_from!r} merge: {', '.join(pending_members)}.",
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
        lessons = LessonInjector(lesson_store, policy=ctx.config.lesson_policy).select_for_coding(
            spec
        )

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
        "lessons": [redact_lesson(lesson).model_dump(mode="json") for lesson in lessons],
        "claimed_in_handoff": claimed_envelope is not None,
        "envelope": (
            redact_handoff_envelope(claimed_envelope).model_dump(mode="json")
            if claimed_envelope
            else None
        ),
    }
    if json_mode:
        _emit_json(payload)
    else:
        claim_note = " (claimed in fc/state)" if claimed_envelope is not None else ""
        console.print(
            f"[green]Claimed {rich_escape(spec.id)}[/green]{claim_note} — "
            f"branch `{rich_escape(branch_name)}`, lessons={len(lessons)}, "
            f"spec_sha=`{spec_sha[:12]}`"
        )


# ----------------------------------------------------------------------
# Lean ADE-Agnostic Atomic Primitives: `check paths`, `verify`, `review`
# ----------------------------------------------------------------------


def _load_spec_and_worktree(
    spec_id: str,
    worktree: Path,
    *,
    path: Path | None,
    project: str | None,
    repo: Path | None,
    json_mode: bool,
) -> tuple[WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore, SpecContract, Path]:
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        spec = spec_store.get_spec(spec_id)
    except (SpecNotFoundError, SpecValidationError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        raise typer.Exit(code=1) from exc
    wt_path = worktree.expanduser().resolve()
    if not wt_path.is_dir():
        _fail(f"Worktree directory not found: {wt_path}", json_mode=json_mode, exit_code=1)
        raise typer.Exit(code=1)
    return ctx, spec_store, lesson_store, spec, wt_path


def _resolve_worktree_base_sha(
    sandbox: Any, wt_path: Path, base_sha: str | None, *, target_branch: str | None = None
) -> str | None:
    if base_sha:
        resolve_oid = getattr(sandbox, "resolve_commit_oid", None)
        return str(resolve_oid(wt_path, base_sha)) if callable(resolve_oid) else base_sha
    if target_branch is not None:
        return str(sandbox.resolve_base_sha(wt_path, target_branch))
    return None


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
    """Stateless path-boundary guard using ONLY `WorkspaceSandbox` (zero DB/engine overhead)."""
    ctx, _spec_store, _lesson_store, spec, wt_path = _load_spec_and_worktree(
        spec_id, worktree, path=path, project=project, repo=repo, json_mode=json_mode
    )
    try:
        sandbox = build_sandbox(ctx)
        resolved_base = _resolve_worktree_base_sha(
            sandbox, wt_path, base_sha, target_branch=spec.target_branch
        )
        assert resolved_base is not None
        boundary = sandbox.check_path_boundaries(wt_path, resolved_base, spec)
    except (WorkspaceError, GitHostError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = redact_payload(
        {
            "ok": boundary.passed,
            "spec_id": spec.id,
            "worktree": str(wt_path),
            "allowed_paths_mode": ctx.config.boundary_policy.allowed_paths_mode.value,
            "test_integrity_mode": ctx.config.boundary_policy.test_integrity_mode.value,
            **boundary.model_dump(mode="json"),
        }
    )
    if json_mode:
        _emit_json(payload)
    else:
        policy_line = (
            f"Policy: allowed_paths_mode={ctx.config.boundary_policy.allowed_paths_mode.value}, "
            f"test_integrity_mode={ctx.config.boundary_policy.test_integrity_mode.value}"
        )
        stats = boundary.diff_stats
        budget_note = (
            f" [EXCEEDS BUDGET: >{stats.max_files_warning} files or "
            f">{stats.max_lines_warning} lines]"
            if stats.exceeds_budget
            else ""
        )
        stats_line = (
            f"Diff stats: {stats.files_changed} file(s), "
            f"+{stats.insertions}/-{stats.deletions} lines, "
            f"{stats.binary_files} binary{budget_note}"
        )
        out_console = console if boundary.passed else err_console
        if boundary.passed:
            out_console.print(
                f"[green]Path boundaries clean[/green] for [bold]{rich_escape(spec.id)}[/bold] "
                f"({len(boundary.changed_files)} changed file(s))."
            )
        else:
            out_console.print(
                f"[bold red]Path boundary violation[/bold red] for "
                f"[bold]{rich_escape(spec.id)}[/bold]: {rich_escape(redact_text(boundary.reason))}"
            )
        out_console.print(f"  {rich_escape(policy_line)}")
        out_console.print(f"  {rich_escape(stats_line)}")
        if not boundary.passed:
            if boundary.unauthorized_protected:
                out_console.print(
                    "  Unauthorized protected paths: "
                    + rich_escape(redact_text(", ".join(boundary.unauthorized_protected)))
                )
            if boundary.outside_allowed:
                out_console.print(
                    "  Outside allowed_paths (hard): "
                    + rich_escape(redact_text(", ".join(boundary.outside_allowed)))
                )
            if boundary.nonwaivable_reasons:
                out_console.print(
                    "  Non-waivable reasons: "
                    + rich_escape(", ".join(r.value for r in boundary.nonwaivable_reasons))
                )
            else:
                out_console.print(f"  Waivable: {'yes' if boundary.waivable else 'no'}")

        for label, items in (
            ("[yellow]Verification control files:[/yellow]", boundary.verification_control_files),
            (
                "[yellow]Modified/deleted test files:[/yellow]",
                boundary.modified_or_deleted_test_files,
            ),
            ("Added test files:", boundary.added_test_files),
            ("[yellow]Advisory outside allowed_paths:[/yellow]", boundary.advisory_outside_allowed),
        ):
            if items:
                out_console.print(f"  {label} {rich_escape(redact_text(', '.join(items)))}")

    if not boundary.passed:
        raise typer.Exit(code=1)


@app.command("verify", rich_help_panel=PANEL_SPEC_QUALITY)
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
    """Stateless verification using ONLY `WorkspaceSandbox` (zero DB/engine overhead)."""
    ctx, _spec_store, _lesson_store, spec, wt_path = _load_spec_and_worktree(
        spec_id, worktree, path=path, project=project, repo=repo, json_mode=json_mode
    )

    try:
        sandbox = build_sandbox(ctx)
        result = run_worktree_verify(
            sandbox,
            ctx.config,
            spec,
            wt_path,
            stage=stage.value,
            verify_cmd=cmd,
            verify_stage="cli",
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return
    except (WorkspaceError, GitHostError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    redacted_result = result.model_copy(
        update={
            "stdout": redact_text(result.stdout),
            "stderr": redact_text(result.stderr),
        }
    )
    payload = {
        "ok": redacted_result.succeeded,
        "spec_id": spec.id,
        "stage": stage.value,
        "worktree": str(wt_path),
        "verify_executor_mode": ctx.config.verify_executor.mode.value,
        **redacted_result.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    elif redacted_result.succeeded:
        console.print(
            f"[green]Verification passed[/green] for [bold]{rich_escape(spec.id)}[/bold] "
            f"(`{rich_escape(redacted_result.command)}`, {redacted_result.duration_ms}ms)."
        )
    else:
        err_console.print(
            f"[bold red]Verification failed[/bold red] for [bold]{rich_escape(spec.id)}[/bold] "
            f"(exit={redacted_result.exit_code}, `{rich_escape(redacted_result.command)}`)."
        )
        if redacted_result.combined_output:
            err_console.print(rich_escape(redacted_result.combined_output))

    if not redacted_result.succeeded:
        raise typer.Exit(code=1)


def _build_optional_skeptic_runner(
    cfg: Any,
    *,
    eff_kind: RunnerKind,
    eff_model: str | None,
    eff_effort: ReasoningEffort | None,
    spec: SpecContract | None = None,
    runner_override: RunnerKind | None = None,
    sandbox: Any | None = None,
    check_explicit_override_only: bool = False,
) -> AgentRunner | None:
    rp = cfg.review_policy
    ver_kind, ver_model, ver_effort, _ = resolve_stage_runner_config(
        cfg,
        "skeptic_verifier",
        spec=spec,
        execution_stage="dispatch",
        runner_override=runner_override,
    )
    if ver_kind == RunnerKind.ORCA:
        raise ConfigError(
            "`orca` cannot be used as `skeptic_verifier_runner`; configure a headless "
            "runner (antigravity, codex, mock)."
        )
    if check_explicit_override_only:
        needs_distinct = (
            rp.skeptic_verifier_runner is not None
            or ver_kind != eff_kind
            or (rp.skeptic_verifier_model is not None and ver_model != eff_model)
            or (rp.skeptic_verifier_effort is not None and ver_effort != eff_effort)
        )
    else:
        needs_distinct = (
            rp.skeptic_verifier_runner is not None
            or ver_kind != eff_kind
            or ver_model != eff_model
            or ver_effort != eff_effort
        )
    if not needs_distinct:
        return None
    extra_kwargs: dict[str, Any] = {
        "review_timeout_sec": cfg.review_timeout_sec,
        "agent_idle_timeout_sec": cfg.agent_idle_timeout_sec,
    }
    if sandbox is not None:
        extra_kwargs.update(
            coding_timeout_sec=cfg.coding_timeout_sec, orca_config=cfg.orca, sandbox=sandbox
        )
    return build_runner(ver_kind, model=ver_model, effort=ver_effort, **extra_kwargs)


@app.command("review", rich_help_panel=PANEL_SPEC_QUALITY)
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
        typer.Option("--runner", help="Optional headless reviewer backend override."),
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
    """Execute epistemically isolated headless review (0 Lessons, zero DB/host overhead)."""
    if runner == RunnerKind.ORCA:
        _fail(
            "`orca` cannot be used as an Independent Reviewer (`--runner`); "
            "select a headless reviewer backend (antigravity, codex, mock).",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    ctx, _spec_store, _lesson_store, spec, wt_path = _load_spec_and_worktree(
        spec_id, worktree, path=path, project=project, repo=repo, json_mode=json_mode
    )
    cfg = ctx.config
    try:
        sandbox = build_sandbox(ctx)
        resolved_base = _resolve_worktree_base_sha(
            sandbox, wt_path, base_sha, target_branch=spec.target_branch
        )
        assert resolved_base is not None
        head_sha = sandbox.get_head_sha(wt_path)
        boundary = sandbox.check_path_boundaries(wt_path, resolved_base, spec)
        if not boundary.passed:
            _fail(
                redact_text(
                    boundary.reason
                    or "Path boundary or unsafe symlink check failed; refusing to dispatch review."
                ),
                json_mode=json_mode,
                exit_code=1,
            )
            return
        diff_text = sandbox.get_diff(wt_path, resolved_base)
        inspect_wt = getattr(sandbox, "inspect_working_tree_changes", None)
        is_dirty_tree, _untracked_files = (
            inspect_wt(wt_path) if callable(inspect_wt) else (False, [])
        )

        eff_review_kind, eff_model, eff_effort, _ = resolve_stage_runner_config(
            cfg,
            "review",
            spec=spec,
            execution_stage="dispatch",
            runner_override=runner,
        )
        review_runner: AgentRunner = build_runner(
            eff_review_kind,
            model=eff_model,
            effort=eff_effort,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
        rp = cfg.review_policy
        skeptic_runner = _build_optional_skeptic_runner(
            cfg,
            eff_kind=eff_review_kind,
            eff_model=eff_model,
            eff_effort=eff_effort,
            spec=spec,
            runner_override=runner,
            sandbox=sandbox,
        )
        orchestrator = ReviewOrchestrator(
            sandbox=sandbox,
            runner=review_runner,
            skeptic_verifier_runner=skeptic_runner,
            policy=rp,
            review_timeout_sec=cfg.review_timeout_sec,
        )
        review_spec = spec.model_copy(
            update={"review_model": eff_model, "review_effort": eff_effort}
        )
        review_res = orchestrator.execute_review(
            run_id=f"review-{uuid4().hex[:8]}",
            spec=review_spec,
            worktree_path=wt_path,
            base_sha=resolved_base,
            head_sha=head_sha,
            round_num=round_num,
            diff_text=diff_text,
            changed_files=boundary.changed_files,
            boundary_check=boundary,
            test_integrity_mode=cfg.boundary_policy.test_integrity_mode,
            include_working_tree=is_dirty_tree,
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return
    except (
        WorkspaceError,
        GitHostError,
        ReadOnlyReviewViolationError,
        RunnerExecutionError,
    ) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    redacted_findings = [redact_review_finding(finding) for finding in review_res.findings]
    redacted_verdicts = [
        verdict.model_copy(update={"rationale": redact_text(verdict.rationale)})
        for verdict in review_res.verdicts
    ]
    redacted_resolutions = [redact_ledger_resolution(res) for res in review_res.ledger_resolutions]
    redacted_res = review_res.model_copy(
        update={
            "summary": redact_text(review_res.summary),
            "incomplete_reason": redact_optional_text(review_res.incomplete_reason),
            "output_log": redact_text(review_res.output_log),
            "findings": redacted_findings,
            "verdicts": redacted_verdicts,
            "ledger_resolutions": redacted_resolutions,
        }
    )
    payload = {
        "ok": redacted_res.passed,
        "passed": redacted_res.passed,
        "spec_id": spec.id,
        "round": round_num,
        "worktree": str(wt_path),
        "review_scope": "working_tree" if is_dirty_tree else "committed",
        "include_working_tree": is_dirty_tree,
        **redacted_res.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    else:
        if is_dirty_tree:
            console.print(
                "[yellow]Scope:[/yellow] dirty working-tree review "
                "(includes uncommitted/untracked edits; not a committed approval candidate)."
            )
        if redacted_res.passed:
            console.print(
                f"[green]Independent review passed[/green] for [bold]{rich_escape(spec.id)}[/bold] "
                f"(round {round_num}, {len(redacted_res.findings)} finding(s)): "
                f"{rich_escape(redacted_res.summary)}"
            )
        else:
            blocking = [
                f
                for f in redacted_res.findings
                if f.disposition == FindingDisposition.ACTIVE and f.severity.blocks_merge
            ]
            if redacted_res.completion_status != ReviewCompletionStatus.COMPLETE:
                status_label = redacted_res.completion_status.value
                detail_msg = redacted_res.incomplete_reason or redacted_res.summary
                err_console.print(
                    f"[bold red]Independent review {rich_escape(status_label)}[/bold red] for "
                    f"[bold]{rich_escape(spec.id)}[/bold] "
                    f"({len(blocking)} active blocking finding(s)): "
                    f"{rich_escape(detail_msg)}"
                )
            else:
                err_console.print(
                    f"[bold red]Independent review blocked[/bold red] for "
                    f"[bold]{rich_escape(spec.id)}[/bold] ({len(blocking)} blocking finding(s)): "
                    f"{rich_escape(redacted_res.summary)}"
                )
            for item in blocking:
                loc = f" ({item.file_path}:{item.line})" if item.file_path else ""
                err_console.print(
                    f"- [{item.severity.value.upper()}] {rich_escape(item.title)}"
                    f"{rich_escape(loc)}: {rich_escape(redact_text(item.detail))}"
                )

    if not redacted_res.passed:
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
            try:
                ws_cfg = load_workspace_config(ws_root)
                local_cfg = load_local_overrides(ws_root)
            except ConfigError as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=2)
                raise AssertionError("unreachable") from exc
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


@run_app.command("daemon-status")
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


@run_app.command("drain")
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


@run_app.command("status")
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


@run_app.command("retry")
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


@run_app.command("approve-boundary")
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


@run_app.command("hold")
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


@run_app.command("unhold")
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


@run_app.command("set-verify-profile")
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


@run_app.command("abort")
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


# ----------------------------------------------------------------------
# `pr` subcommands
# ----------------------------------------------------------------------


def _approval_target(store: RuntimeStore, spec_id: str) -> tuple[str, str]:
    latest = store.get_latest_run_for_spec(spec_id.strip().upper())
    if (
        latest is None
        or latest.phase != RunPhase.NEEDS_HUMAN
        or latest.needs_human_gate != NeedsHumanGate.AWAITING_PR_APPROVAL
        or latest.pr_number is None
        or not latest.head_sha
        or not latest.head_sha.strip()
    ):
        raise ValueError(
            f"{spec_id} has no run awaiting PR approval with a PR number and head SHA."
        )
    return latest.id, latest.head_sha


@pr_app.command("approve")
def cmd_pr_approve(
    spec_id: str,
    approver: Annotated[str, typer.Option("--approver")] = "engineer",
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
    """Approve a pending Pull Request (or enqueue intent to a live daemon)."""
    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )

    def _direct(engine: Any, store: RuntimeStore) -> tuple[dict[str, Any], str]:
        run_id, head_sha = _approval_target(store, spec_id)
        redacted = redact_run_record(
            engine.approve_pr(
                spec_id,
                approver=approver,
                expected_run_id=run_id,
                expected_head_sha=head_sha,
            )
        )
        return (
            redacted.model_dump(mode="json"),
            f"[green]Approved PR for {rich_escape(redacted.spec_id)}[/green]; "
            f"run {rich_escape(redacted.id)} -> [bold]{rich_escape(redacted.phase.value)}[/bold]",
        )

    def _payload(resolved_spec_id: str) -> dict[str, Any]:
        spec_obj = spec_store.get_spec(resolved_spec_id)
        if reason := pr_approval_policy_error(ctx.config, spec_obj, ctx.cli_project_flag):
            raise ValueError(reason)
        with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
            run_id, head_sha = _approval_target(reader, resolved_spec_id)
        return {"approver": approver, "expected_run_id": run_id, "head_sha": head_sha}

    _dispatch_control_intent_command(
        ctx=ctx,
        spec_store=spec_store,
        lesson_store=lesson_store,
        spec_id=spec_id,
        kind=ControlIntentKind.APPROVE_PR,
        action_verb="approve PR for",
        intent_label="PR approval",
        applied_style="green",
        wait=wait,
        json_mode=json_mode,
        direct_fn=_direct,
        payload_fn=_payload,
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
    ctx, spec_store, lesson_store, spec, wt_path = _load_spec_and_worktree(
        spec_id, worktree, path=path, project=project, repo=repo, json_mode=json_mode
    )
    resolved_branch = (
        spec.promote_from
        if spec.is_promotion and spec.promote_from
        else f"fc/{spec.id}-{spec.slug}"
    )

    with _resource_lock(
        ctx.state_dir / "pr-handoff.lock",
        mode="pr_handoff",
        scope=f"pr-handoff:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            with RuntimeStore(ctx.runtime_db) as store:
                engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                # Never re-select lessons at handoff to fabricate usage; preserve recorded
                # claim provenance from fc/state when available, otherwise leave empty.
                lesson_ids: list[str] = []
                if (
                    ctx.config.handoff_mode == HandoffMode.GIT_STATE
                    and engine.handoff_channel is not None
                ):
                    try:
                        prior_env = engine.handoff_channel.get_envelope(
                            engine.runtime.channel_project_id(),
                            spec.id,
                            pull_first=False,
                        )
                    except HandoffError:
                        prior_env = None
                    if (
                        prior_env is not None
                        and prior_env.state
                        in {
                            HandoffState.CLAIMING,
                            HandoffState.RUNNING,
                            HandoffState.READY_FOR_CONVERGE,
                            HandoffState.NEEDS_HUMAN,
                        }
                        and (not prior_env.branch_name or prior_env.branch_name == resolved_branch)
                        and prior_env.lessons_used
                    ):
                        lesson_ids = list(dict.fromkeys(prior_env.lessons_used))
                resolved_base_sha = (
                    _resolve_worktree_base_sha(engine.sandbox, wt_path, base_sha)
                    if base_sha
                    else None
                )
                try:
                    envelope = engine.handoff_worktree(
                        spec,
                        wt_path,
                        base_sha=resolved_base_sha,
                        branch_name=resolved_branch,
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
                    published_envelope: HandoffEnvelope | None = None
                    handoff_publish_error: str | None = None
                    if (
                        ctx.config.handoff_mode == HandoffMode.GIT_STATE
                        and engine.handoff_channel is not None
                    ):
                        candidate = HandoffEnvelope(
                            project_id=ctx.project_id or ctx.config.project_name,
                            spec_id=spec.id,
                            spec_sha=compute_spec_sha(spec),
                            owner=spec.owner,
                            executor_host=ctx.config.resolved_host_id(),
                            stage=HandoffStage.HANDOFF,
                            state=HandoffState.NEEDS_HUMAN,
                            gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                            reason=redact_text(exc.boundary.reason),
                            error_excerpt=redact_text(exc.boundary.reason),
                            branch_name=resolved_branch,
                            dispatch_rounds=rounds,
                            coding_ms=coding_ms,
                            local_review_ms=review_ms,
                            lessons_used=lesson_ids,
                            ade_provider=ade_provider,
                            ade_workspace_ref=workspace_ref,
                            ade_session_ref=session_ref,
                        )
                        try:
                            published_envelope = engine.handoff_channel.publish_envelope(candidate)
                        except HandoffError as pub_exc:
                            handoff_publish_error = redact_text(str(pub_exc))

                    redacted_published = (
                        redact_handoff_envelope(published_envelope)
                        if published_envelope is not None
                        else None
                    )
                    if json_mode:
                        _emit_json(
                            {
                                "ok": False,
                                "spec_id": spec.id,
                                "error": redact_text(str(exc)),
                                "gate": NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value,
                                "boundary": redact_path_boundary_check(exc.boundary).model_dump(
                                    mode="json"
                                ),
                                "handoff_published": published_envelope is not None,
                                "handoff_publish_error": handoff_publish_error,
                                "envelope": (
                                    redacted_published.model_dump(mode="json")
                                    if redacted_published is not None
                                    else None
                                ),
                            }
                        )
                    else:
                        err_console.print(
                            f"[bold red]Handoff blocked by path boundary guard[/bold red] for "
                            f"[bold]{rich_escape(spec.id)}[/bold]: "
                            f"{rich_escape(redact_text(exc.boundary.reason))}"
                        )
                        if handoff_publish_error:
                            err_console.print(
                                f"[yellow]Failed to publish failure envelope to fc/state:[/yellow] "
                                f"{rich_escape(handoff_publish_error)}"
                            )
                    raise typer.Exit(code=1) from exc
        except typer.Exit:
            raise
        except (WorkspaceError, GitHostError, HandoffError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    redacted_envelope = redact_handoff_envelope(envelope)
    payload = {
        "ok": True,
        "spec_id": spec.id,
        "envelope": redacted_envelope.model_dump(mode="json"),
    }
    if json_mode:
        _emit_json(payload)
    else:
        pr_note = (
            f", PR #{redacted_envelope.pr_number} ({rich_escape(str(redacted_envelope.pr_url))})"
            if redacted_envelope.pr_number
            else ""
        )
        console.print(
            f"[green]Handed off {rich_escape(spec.id)}[/green] -> "
            f"`{rich_escape(redacted_envelope.state.value)}` "
            f"(branch `{rich_escape(str(redacted_envelope.branch_name))}`, "
            f"head `{str(redacted_envelope.head_sha)[:8]}`{pr_note})"
        )


# ----------------------------------------------------------------------
# `harness` subcommands (100% Read-Only Parity with `GET /api/harness`)
# ----------------------------------------------------------------------


@harness_app.command("report")
def cmd_harness_report(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Report execution KPIs and stage latency percentiles (read-only API parity)."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=False,
            include_lessons=False,
        )
        t = compute_telemetry(data.runs, data.findings, events=data.events)
        sample_counts = compute_latency_sample_counts(data.runs)
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(t.model_dump(mode="json"))
        return

    def _fmt_latency(name: str, p50_ms: int, p95_ms: int, count: int) -> str:
        if count <= 0:
            return f"{name} n/a (n=0)"
        return f"{name} {p50_ms}ms/{p95_ms}ms (n={count})"

    proj = rich_escape(ctx.config.project_name)
    console.print(
        f"[bold]Harness Telemetry ({proj})[/bold] — Total Runs: {t.total_runs} | "
        f"Merged: {t.merged_runs} | First-Pass Review: {t.first_pass_review_rate:.0%} "
        f"({t.reviewed_runs_count} reviewed) | Avg Auto-Fix Rounds: {t.avg_autofix_rounds}"
    )
    latency_parts = [
        _fmt_latency(
            "coding", t.coding_latency.p50_ms, t.coding_latency.p95_ms, sample_counts["coding"]
        ),
        _fmt_latency(
            "review", t.review_latency.p50_ms, t.review_latency.p95_ms, sample_counts["review"]
        ),
        _fmt_latency(
            "autofix",
            t.autofix_latency.p50_ms,
            t.autofix_latency.p95_ms,
            sample_counts["autofix"],
        ),
        _fmt_latency(
            "verify", t.verify_latency.p50_ms, t.verify_latency.p95_ms, sample_counts["verify"]
        ),
    ]
    console.print(f"  Stage Latencies (P50/P95): {' | '.join(latency_parts)}")


@harness_app.command("diagnose")
def cmd_harness_diagnose(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Cluster recurring failures and emit read-only improvement suggestions (API parity)."""
    ctx, _spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        snapshot = query_project_harness_snapshot(
            ctx,
            specs=_spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            redact=True,
            runtime_status=store_res.status,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(snapshot.model_dump(mode="json"))
        return

    if not snapshot.clusters and not snapshot.suggestions:
        console.print("[green]No recurring failure clusters or improvement advisories.[/green]")
        return

    if snapshot.clusters:
        console.print("[bold]Failure Clusters[/bold]")
        for cluster in snapshot.clusters:
            occ = cluster.occurrence_count or cluster.count
            merged_note = (
                f", {cluster.merged_deliveries} merged" if cluster.merged_deliveries > 0 else ""
            )
            dur_note = (
                f" | {cluster.measured_ms}ms ({cluster.measured_count} measured)"
                if cluster.measured_count > 0
                else ""
            )
            latest_ev = cluster.latest_evidence[0] if cluster.latest_evidence else None
            ev_note = (
                f"\n  Latest: {rich_escape(latest_ev.run_id)} ({rich_escape(latest_ev.spec_id)}) — "
                f"{rich_escape(latest_ev.summary)}"
                if latest_ev is not None
                else ""
            )
            console.print(
                f"  [bold]{rich_escape(cluster.cluster_key)}[/bold] — "
                f"{occ} occurrence(s), {cluster.affected_attempts} attempt(s), "
                f"{cluster.affected_deliveries} delivery(ies){merged_note}{dur_note}{ev_note}"
            )

    for sug in snapshot.suggestions:
        console.print(
            f"[bold]{rich_escape(sug.id)}[/bold] [{sug.severity.value.upper()}] "
            f"{rich_escape(sug.title)}\n"
            f"  Evidence: {rich_escape(sug.evidence)}\n"
            f"  Command:  `{rich_escape(sug.cli_command)}`"
        )


def _format_eval_ratio(value: float | None, num: int, den: int) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1%} ({num}/{den})"


def _format_eval_outcome_label(outcome: str) -> str:
    labels = {
        "complete_zero_finding_pass": "[green]COMPLETE (0-pass)[/green]",
        "complete_with_findings": "[cyan]COMPLETE (findings)[/cyan]",
        "incomplete": "[yellow]INCOMPLETE[/yellow]",
        "failed": "[bold red]FAILED[/bold red]",
        "skipped": "[dim]SKIPPED[/dim]",
    }
    return labels.get(outcome, rich_escape(outcome))


def _render_harness_eval_report(
    report: ReviewEvalMatrixReport,
    baseline_diff: ReviewEvalBaselineDiff | None,
    *,
    output_path: Path | None = None,
) -> None:
    o = report.overall
    console.print(
        f"[bold]Offline Review Evaluation ({rich_escape(report.suite_name)})[/bold] — "
        f"Cases: {o.total_cases} | "
        f"Complete (0-finding pass): [green]{o.complete_zero_finding_passes}[/green] | "
        f"Complete (findings): [cyan]{o.complete_with_findings_cases}[/cyan] | "
        f"Incomplete: [yellow]{o.incomplete_cases}[/yellow] | "
        f"Failed: [red]{o.failed_cases}[/red] | "
        f"Skipped: [dim]{o.skipped_cases}[/dim]"
    )
    recall_str = _format_eval_ratio(
        o.blocker_recall,
        o.blocker_recall_numerator,
        o.blocker_recall_denominator,
    )
    precision_str = _format_eval_ratio(
        o.precision,
        o.precision_numerator,
        o.precision_denominator,
    )
    console.print(
        f"  Blocker Recall: {recall_str} | "
        f"Precision: {precision_str} | "
        f"Clean Control: {o.clean_control_complete_passes}/{o.clean_control_cases} "
        f"complete pass(es), {o.clean_control_false_positives} FP(s) | "
        f"Calls: {o.total_calls} | Provider: {o.provider_duration_ms}ms | "
        f"Wall: {o.wall_duration_ms}ms"
    )

    table = Table(title="Evaluation Cases")
    table.add_column("Case", style="bold")
    table.add_column("Risk")
    table.add_column("Bucket")
    table.add_column("Outcome", no_wrap=True)
    table.add_column("Matched")
    table.add_column("FPs")
    table.add_column("Calls")
    table.add_column("Detail")
    for item in report.case_results:
        outcome = resolve_case_outcome(item)
        matched_str = (
            f"{len(item.matched_defect_ids)}/{len(item.expected_defect_ids)}"
            if item.expected_defect_ids
            else "-"
        )
        details: list[str] = []
        if item.incomplete_reason:
            details.append(item.incomplete_reason)
        if item.missed_defect_ids:
            details.append(f"missed={','.join(item.missed_defect_ids)}")
        if item.forbidden_false_positive_hits:
            details.append(f"forbidden_fp={','.join(item.forbidden_false_positive_hits)}")
        detail_text = "; ".join(details)
        if len(detail_text) > 100:
            detail_text = detail_text[:97] + "..."
        table.add_row(
            rich_escape(item.case_id),
            rich_escape(item.risk_class),
            rich_escape(item.diff_size_bucket),
            _format_eval_outcome_label(outcome),
            matched_str,
            str(item.false_positive_count),
            str(item.total_calls),
            rich_escape(detail_text),
        )
    console.print(table)

    if output_path is not None:
        console.print(f"Saved report: {rich_escape(str(output_path))}")

    if baseline_diff is not None:
        style = "bold red" if baseline_diff.has_regressions else "green"
        console.print(f"[{style}]Baseline Diff:[/{style}] {rich_escape(baseline_diff.summary)}")
        for reg in baseline_diff.regressions:
            slice_tag = rich_escape(f"[{reg.slice_dimension}:{reg.slice_value}]")
            console.print(
                f"  [red]REGRESSED[/red] {slice_tag} {rich_escape(reg.detail or reg.metric)}"
            )
        for imp in baseline_diff.improvements:
            slice_tag = rich_escape(f"[{imp.slice_dimension}:{imp.slice_value}]")
            console.print(
                f"  [green]IMPROVED[/green]  {slice_tag} {rich_escape(imp.detail or imp.metric)}"
            )


def _discover_eval_workspace() -> WorkspaceContext | None:
    """Use an implicit workspace hint only for a uniquely matching Git origin."""
    hint = read_default_workspace_hint()
    if hint is None or not workspace_config_path(hint).is_file():
        return None
    if not (origin := detect_git_origin_url(Path("."))):
        return None
    key = normalize_git_url(origin)
    cfg = load_workspace_config(hint)
    matches = []
    for project in list_workspace_projects(hint):
        config_path = project_config_path(project_dir_path(hint, cfg, project))
        url = _read_yaml_mapping(config_path).get("repo_url")
        if key and isinstance(url, str) and normalize_git_url(url) == key:
            matches.append(project)
    if len(matches) > 1:
        raise ConfigError(
            f"Multiple projects match the Git origin in {hint}. "
            f"Pass --project to select one of: {', '.join(matches)}."
        )
    return load_workspace_project_context(hint, matches[0]) if matches else None


@harness_app.command("eval")
def cmd_harness_eval(
    suite: Annotated[
        Path,
        typer.Option(
            "--suite",
            help="Path to a JSON/YAML offline review evaluation suite file or fixture directory.",
        ),
    ],
    runner: Annotated[
        RunnerKind | None,
        typer.Option(
            "--runner",
            help="Headless independent reviewer backend (mock, codex, antigravity; never orca).",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Optional unified model override for evaluated reviews."),
    ] = None,
    effort: Annotated[
        ReasoningEffort | None,
        typer.Option("--effort", help="Optional unified reasoning effort override."),
    ] = None,
    policy_profile: Annotated[
        str,
        typer.Option("--policy-profile", help="Policy profile label recorded in matrix slices."),
    ] = "default",
    suite_name: Annotated[
        str | None,
        typer.Option("--suite-name", help="Optional suite name recorded in the eval report."),
    ] = None,
    case_ids: Annotated[
        list[str] | None,
        typer.Option(
            "--case",
            help="Optional case_id filter (repeatable); executes only matching cases.",
        ),
    ] = None,
    baseline: Annotated[
        Path | None,
        typer.Option(
            "--baseline",
            help="Path to a saved evaluation report JSON for deterministic A/B regression diff.",
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Optional path to persist the canonical evaluation matrix report JSON.",
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Run blinded 0-Lessons offline review evaluation suites and optional `--baseline` diffs."""
    if runner == RunnerKind.ORCA:
        _fail(
            "`orca` cannot be used as an Independent Reviewer (`--runner`); "
            "select a headless reviewer backend (antigravity, codex, mock).",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    clean_profile = policy_profile.strip()
    if not clean_profile:
        _fail("--policy-profile cannot be empty.", json_mode=json_mode, exit_code=2)
        return

    ctx: WorkspaceContext | None = None
    if (
        path is not None
        or project is not None
        or find_single_repo_root(Path(".")) is not None
        or find_workspace_root(Path(".")) is not None
        or os.environ.get(ENV_WORKSPACE, "").strip()
        or os.environ.get(ENV_PROJECT, "").strip()
    ):
        ctx, _spec_store, _lesson_store = _load_workspace(
            path, project=project, json_mode=json_mode
        )
    else:
        try:
            ctx = _discover_eval_workspace()
        except ConfigError as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=2)
            return

    explicit_model = model.strip() if model and model.strip() else None
    if ctx is not None:
        cfg = ctx.config
        eff_kind, cfg_model, cfg_effort, _ = resolve_stage_runner_config(
            cfg,
            "review",
            execution_stage="dispatch",
            runner_override=runner,
        )
        eff_model = explicit_model or cfg_model
        eff_effort = effort or cfg_effort
        review_policy = cfg.review_policy
        review_timeout_sec: int | None = cfg.review_timeout_sec
        agent_idle_timeout_sec: int | None = cfg.agent_idle_timeout_sec
    else:
        eff_kind = runner or RunnerKind.MOCK
        eff_model = explicit_model
        eff_effort = effort
        review_policy = ReviewPolicyConfig()
        review_timeout_sec = None
        agent_idle_timeout_sec = None

    if eff_kind == RunnerKind.ORCA:
        _fail(
            "`orca` cannot be used as an Independent Reviewer; pass `--runner` with a "
            "headless reviewer backend (antigravity, codex, mock).",
            json_mode=json_mode,
            exit_code=2,
        )
        return

    suite_path = suite.expanduser().resolve()
    try:
        loaded_cases = load_eval_suite(suite_path)
    except (ReviewEvalError, ReviewEvalBlindingError, ValidationError, ConfigError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    if case_ids:
        requested = [item.strip() for item in case_ids]
        if "" in requested:
            _fail("--case cannot be empty.", json_mode=json_mode, exit_code=1)
            return
        available_ids = {item.case_id for item in loaded_cases}
        unknown = [cid for cid in requested if cid not in available_ids]
        if unknown:
            _fail(
                f"Unknown --case id(s) not found in suite {suite_path}: {', '.join(unknown)}",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        requested_set = set(requested)
        loaded_cases = [item for item in loaded_cases if item.case_id in requested_set]

    baseline_report: ReviewEvalMatrixReport | None = None
    if baseline is not None:
        try:
            baseline_report = load_eval_report(baseline.expanduser().resolve())
        except (ReviewEvalError, ValidationError, OSError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    try:
        eval_runner: AgentRunner = build_runner(
            eff_kind,
            model=eff_model,
            effort=eff_effort,
            review_timeout_sec=review_timeout_sec,
            agent_idle_timeout_sec=agent_idle_timeout_sec,
        )
        skeptic_runner: AgentRunner | None = None
        if ctx is not None and review_policy.skeptic_verifier_mode != "off":
            effective_config = ctx.config.model_copy(
                update={
                    "review_runner": eff_kind,
                    "review_model": eff_model,
                    "review_effort": eff_effort,
                }
            )
            skeptic_runner = _build_optional_skeptic_runner(
                effective_config,
                eff_kind=eff_kind,
                eff_model=eff_model,
                eff_effort=eff_effort,
                check_explicit_override_only=True,
            )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        return

    resolved_suite_name = (
        (suite_name.strip() if suite_name and suite_name.strip() else None)
        or (suite_path.stem if suite_path.is_file() else suite_path.name)
        or "review_eval"
    )

    try:
        report = run_review_eval_suite(
            loaded_cases,
            runner=eval_runner,
            policy=review_policy,
            policy_profile=clean_profile,
            model=eff_model,
            effort=eff_effort,
            skeptic_verifier_runner=skeptic_runner,
            review_timeout_sec=review_timeout_sec,
            suite_name=resolved_suite_name,
        )
    except (ReviewEvalError, ReviewEvalBlindingError, ConfigError, OSError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    saved_path: Path | None = None
    if out is not None:
        try:
            saved_path = save_eval_report(report, out.expanduser().resolve())
        except OSError as exc:
            _fail(f"Failed saving eval report to {out}: {exc}", json_mode=json_mode, exit_code=1)
            return

    baseline_diff: ReviewEvalBaselineDiff | None = (
        compare_eval_reports(report, baseline_report) if baseline_report is not None else None
    )
    ok = not baseline_diff.has_regressions if baseline_diff is not None else True

    if json_mode:
        _emit_json(
            {
                "ok": ok,
                "report": report.model_dump(mode="json"),
                "baseline_diff": (
                    baseline_diff.model_dump(mode="json") if baseline_diff is not None else None
                ),
                "output_path": str(saved_path) if saved_path is not None else None,
            }
        )
    else:
        _render_harness_eval_report(report, baseline_diff, output_path=saved_path)

    if not ok:
        raise typer.Exit(code=1)


# ----------------------------------------------------------------------
# `lesson` subcommands
# ----------------------------------------------------------------------


_LESSON_STATUS_STYLES: dict[LessonStatus, str] = {
    LessonStatus.ACTIVE: "green",
    LessonStatus.CANDIDATE: "yellow",
    LessonStatus.DEPRECATED: "magenta",
    LessonStatus.ARCHIVED: "dim",
}


def _find_overlapping_lesson_globs(lessons: list[Lesson]) -> list[dict[str, Any]]:
    """Return active/candidate lesson pairs with shared SpecKind and overlapping `path_globs`."""
    scoped = sorted(
        (item for item in lessons if item.status in {LessonStatus.ACTIVE, LessonStatus.CANDIDATE}),
        key=lambda item: item.id,
    )
    overlaps: list[dict[str, Any]] = []
    for idx_a, les_a in enumerate(scoped):
        globs_a = [g.strip() for g in les_a.path_globs if g.strip()]
        if not globs_a:
            continue
        kinds_a = set(les_a.applies_to_kinds)
        for les_b in scoped[idx_a + 1 :]:
            globs_b = [g.strip() for g in les_b.path_globs if g.strip()]
            if not globs_b:
                continue
            shared_kinds = sorted(k.value for k in (kinds_a & set(les_b.applies_to_kinds)))
            if not shared_kinds:
                continue
            if paths_may_overlap(globs_a, globs_b):
                overlaps.append(
                    {
                        "lesson_a": les_a.id,
                        "lesson_b": les_b.id,
                        "shared_kinds": shared_kinds,
                        "globs_a": [redact_text(g) for g in globs_a],
                        "globs_b": [redact_text(g) for g in globs_b],
                    }
                )
    return overlaps


def _simulate_lesson_budget(
    lesson_store: FilesystemLessonStore,
    lessons: list[Lesson],
    policy: LessonPolicyConfig,
) -> dict[str, Any]:
    """Simulate active lesson injection budget per `SpecKind` against `policy`."""
    active_lessons = [item for item in lessons if item.status == LessonStatus.ACTIVE]
    injector = LessonInjector(lesson_store, policy=policy)
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in SpecKind:
        eligible = [item for item in active_lessons if kind in item.applies_to_kinds]
        if not eligible:
            continue
        probe_spec = SpecContract(
            id="FIX-001",
            slug="budget-audit",
            title="Lesson budget audit",
            kind=kind,
            allowed_paths=[],
        )
        selected = injector.select_for_coding(probe_spec)
        selected_ids = [item.id for item in selected]
        selected_set = set(selected_ids)
        dropped_ids = [item.id for item in eligible if item.id not in selected_set]
        by_kind[kind.value] = {
            "eligible_count": len(eligible),
            "selected_ids": selected_ids,
            "dropped_ids": dropped_ids,
            "rendered_bytes": len(render_lessons_prompt_section(selected).encode("utf-8")),
            "total_eligible_bytes": len(render_lessons_prompt_section(eligible).encode("utf-8")),
            "within_budget": len(dropped_ids) == 0,
        }
    return {
        "max_injected_lessons": policy.max_injected_lessons,
        "max_injected_bytes": policy.max_injected_bytes,
        "active_lessons_count": len(active_lessons),
        "total_active_prompt_bytes": len(
            render_lessons_prompt_section(active_lessons).encode("utf-8")
        ),
        "by_kind": by_kind,
    }


@lesson_app.command("list")
def cmd_lesson_list(
    status: Annotated[LessonStatus | None, typer.Option("--status")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """List Git-persisted engineering lessons under `specs/lessons/`."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    lessons, _errors = lesson_store.list_lessons_with_errors(status=status)
    lessons = [redact_lesson(item) for item in lessons]

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in lessons])
        return

    table = Table(title=f"ForgeCruise Engineering Lessons ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Priority")
    table.add_column("Kinds")
    table.add_column("Globs")
    table.add_column("Title")
    for item in lessons:
        st_style = _LESSON_STATUS_STYLES.get(item.status, "")
        status_cell = (
            f"[{st_style}]{rich_escape(item.status.value)}[/{st_style}]"
            if st_style
            else rich_escape(item.status.value)
        )
        table.add_row(
            rich_escape(item.id),
            status_cell,
            rich_escape(item.priority.value),
            rich_escape(",".join(k.value for k in item.applies_to_kinds)),
            rich_escape(",".join(item.path_globs)),
            rich_escape(item.title),
        )
    console.print(table)


@lesson_app.command("stats")
def cmd_lesson_stats(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Display read-only per-lesson injection, recurrence, byte size, and health flags."""
    ctx, spec_store, _lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=True,
            include_lessons=True,
            runtime_status=store_res.status,
        )
        evidence_scope = resolve_lesson_evidence_scope(
            runtime_status=data.runtime_status,
            owner=resolved_owner,
        )
        summaries = [
            redact_lesson_health_summary(item)
            for item in compute_lesson_health(
                lessons=data.lessons,
                runs=data.runs,
                steps=data.steps,
                findings=data.findings,
                specs_by_id=data.specs_by_id,
                policy=ctx.config.lesson_policy,
                project_id=ctx.project_id,
                evidence_scope=evidence_scope,
            )
        ]
    except (SpecValidationError, OSError) as exc:
        _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json([item.model_dump(mode="json") for item in summaries])
        return

    if evidence_scope != "project":
        console.print(
            f"[yellow]Evidence scope: {rich_escape(evidence_scope)} — "
            "global dormancy, graduation, and archive flags are suppressed.[/yellow]"
        )

    table = Table(title=f"Lesson Health Stats ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Injected", justify="right")
    table.add_column("Clean", justify="right")
    table.add_column("Recurred", justify="right")
    table.add_column("Rate", justify="right")
    table.add_column("Bytes", justify="right")
    table.add_column("Flags")
    for item in summaries:
        table.add_row(
            rich_escape(item.lesson_id),
            rich_escape(item.status.value),
            str(item.inject_runs_count),
            "-"
            if item.reviewed_without_recurrence_count is None
            else str(item.reviewed_without_recurrence_count),
            "-" if item.recurrence_runs_count is None else str(item.recurrence_runs_count),
            "-" if item.recurrence_rate is None else f"{item.recurrence_rate:.0%}",
            f"{item.prompt_bytes} B",
            rich_escape(", ".join(flag.value for flag in item.flags)) or "-",
        )
    console.print(table)


@lesson_app.command("audit")
def cmd_lesson_audit(
    owner: Annotated[
        str | None,
        typer.Option("--owner", help="Filter runs by Spec owner handle (or 'me')."),
    ] = None,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help=(
                "Optional Git branch or ref to audit against "
                "(defaults to target remote default branch, falling back to HEAD)."
            ),
        ),
    ] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Audit lesson health with Git glob/churn checks, overlapping globs, and budget simulation."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    resolved_owner = _resolve_owner_option(ctx, owner, json_mode=json_mode) if owner else None
    pinned_audit_ref: str | None = None
    if ref is not None and ref.strip():
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            watch_branch=ref,
            default_branch=None,
            allow_direct_ref=True,
        )
        if pinned_audit_ref is None:
            _fail(
                f"Cannot resolve Git ref {ref!r} in target repository {ctx.target_repo}.",
                json_mode=json_mode,
                exit_code=2,
            )
            return
    else:
        pinned_audit_ref = resolve_lesson_audit_ref(
            ctx.target_repo,
            default_branch=ctx.config.default_branch,
        )
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        data = load_project_harness_data(
            ctx,
            specs=spec_store.list_specs(include_archived=True),
            store=store_res.store,
            owner=resolved_owner,
            include_steps=True,
            include_lessons=True,
            runtime_status=store_res.status,
        )
        evidence_scope = resolve_lesson_evidence_scope(
            runtime_status=data.runtime_status,
            owner=resolved_owner,
        )
        git_audit = collect_lesson_git_audit(
            ctx.target_repo,
            data.lessons,
            policy=ctx.config.lesson_policy,
            pinned_ref=pinned_audit_ref,
        )
        summaries = [
            redact_lesson_health_summary(item)
            for item in compute_lesson_health(
                lessons=data.lessons,
                runs=data.runs,
                steps=data.steps,
                findings=data.findings,
                specs_by_id=data.specs_by_id,
                policy=ctx.config.lesson_policy,
                project_id=ctx.project_id,
                evidence_scope=evidence_scope,
                git_audit_by_lesson=git_audit,
            )
        ]
        overlapping_globs = _find_overlapping_lesson_globs(data.lessons)
        budget_simulation = _simulate_lesson_budget(
            lesson_store,
            data.lessons,
            ctx.config.lesson_policy,
        )
    except (SpecValidationError, OSError) as exc:
        _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
        return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    payload = {
        "project_name": ctx.config.project_name,
        "evidence_scope": evidence_scope,
        "runtime_status": data.runtime_status,
        "policy": ctx.config.lesson_policy.model_dump(mode="json"),
        "lessons": [item.model_dump(mode="json") for item in summaries],
        "overlapping_globs": overlapping_globs,
        "budget_simulation": budget_simulation,
    }
    if json_mode:
        _emit_json(payload)
        return

    if evidence_scope != "project":
        console.print(
            f"[yellow]Evidence scope: {rich_escape(evidence_scope)} — "
            "global dormancy, graduation, and archive flags are suppressed.[/yellow]"
        )

    table = Table(title=f"Lesson Audit ({rich_escape(ctx.config.project_name)})")
    table.add_column("ID", style="bold")
    table.add_column("Status")
    table.add_column("Injected", justify="right")
    table.add_column("Recurred", justify="right")
    table.add_column("Matched", justify="right")
    table.add_column("Churn", justify="right")
    table.add_column("Bytes", justify="right")
    table.add_column("Flags")
    for item in summaries:
        table.add_row(
            rich_escape(item.lesson_id),
            rich_escape(item.status.value),
            str(item.inject_runs_count),
            "-" if item.recurrence_runs_count is None else str(item.recurrence_runs_count),
            "-" if item.matched_files_count is None else str(item.matched_files_count),
            "-" if item.churn_commits is None else str(item.churn_commits),
            f"{item.prompt_bytes} B",
            rich_escape(", ".join(flag.value for flag in item.flags)) or "-",
        )
    console.print(table)

    if overlapping_globs:
        console.print(f"[bold]Overlapping Path Globs ({len(overlapping_globs)} pair(s))[/bold]")
        for pair in overlapping_globs:
            console.print(
                f"  {rich_escape(pair['lesson_a'])} <-> {rich_escape(pair['lesson_b'])} "
                f"(kinds={rich_escape(','.join(pair['shared_kinds']))})"
            )

    console.print(
        f"[bold]Prompt Budget Simulation[/bold]: "
        f"{budget_simulation['active_lessons_count']} active lesson(s), "
        f"{budget_simulation['total_active_prompt_bytes']} B total "
        f"(cap: {budget_simulation['max_injected_lessons']} lessons / "
        f"{budget_simulation['max_injected_bytes']} B)"
    )
    for kind_name, kind_sim in budget_simulation["by_kind"].items():
        status_note = (
            "[green]within budget[/green]"
            if kind_sim["within_budget"]
            else f"[yellow]dropped {len(kind_sim['dropped_ids'])}[/yellow]"
        )
        console.print(
            f"  {rich_escape(kind_name)}: selected {len(kind_sim['selected_ids'])}/"
            f"{kind_sim['eligible_count']} ({kind_sim['rendered_bytes']} B) — {status_note}"
        )


_DISTILL_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_DISTILL_GIT_STRIP_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_SUPER_PREFIX",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_EXTERNAL_DIFF",
    }
)


def _run_git_stdout_bounded(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout_sec: float,
    max_bytes: int,
) -> bytes | None:
    """Run a local read-only Git command with strict timeout and stdout byte cap.

    Returns complete raw stdout bytes when exit code is 0 and output fits within `max_bytes`;
    discards incomplete/oversized/timed-out output gracefully by returning `None`.
    """
    try:
        proc = subprocess.Popen(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        return None

    assert proc.stdout is not None
    out_buf = bytearray()
    deadline = time.monotonic() + max(0.1, timeout_sec)
    exceeded = False
    timed_out = False

    try:
        os.set_blocking(proc.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                events = selector.select(min(0.05, remaining))
                if not events:
                    if proc.poll() is not None:
                        # Drain any buffered trailing bytes before exiting.
                        with suppress(BlockingIOError, OSError):
                            while True:
                                tail = os.read(proc.stdout.fileno(), 4096)
                                if not tail:
                                    break
                                out_buf.extend(tail)
                                if len(out_buf) > max_bytes:
                                    exceeded = True
                                    break
                        break
                    continue
                try:
                    chunk = os.read(proc.stdout.fileno(), min(4096, max_bytes + 1 - len(out_buf)))
                except BlockingIOError:
                    continue
                except OSError:
                    exceeded = True
                    break
                if not chunk:
                    break
                out_buf.extend(chunk)
                if len(out_buf) > max_bytes:
                    exceeded = True
                    break
    finally:
        with suppress(OSError):
            proc.stdout.close()
        if not timed_out and not exceeded:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
        if timed_out or exceeded or proc.poll() is None:
            with suppress(OSError):
                proc.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)

    if timed_out or exceeded or proc.returncode != 0:
        return None
    return bytes(out_buf)


def _extract_local_commit_change_context(
    target_repo: Path,
    run_detail: RunDetail,
    *,
    timeout_sec: float = 5.0,
    max_bytes: int = 8192,
) -> tuple[str | None, bool]:
    """Extract a bounded, hook/ext-diff/textconv-disabled local commit `--stat` summary.

    Operates strictly on resolved full 40-char commit SHAs already present in `target_repo`
    (never reads the working tree, never fetches, never claims aggregate diffs as verified fixes).
    """
    raw_base = (run_detail.base_sha or "").strip()
    raw_head = (run_detail.head_sha or "").strip()
    if (
        not raw_base
        or not raw_head
        or not _DISTILL_FULL_SHA_RE.fullmatch(raw_base)
        or not _DISTILL_FULL_SHA_RE.fullmatch(raw_head)
        or raw_base.lower() == raw_head.lower()
        or not target_repo.is_dir()
    ):
        return None, False

    git_bin = shutil.which("git")
    if not git_bin:
        return None, False

    is_promisor, config_failed = _is_promisor_repo(
        _GitProbeRunner(target_repo, git_bin=git_bin, max_wall_sec=timeout_sec)
    )
    if is_promisor or config_failed:
        return None, False

    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in _DISTILL_GIT_STRIP_ENV_KEYS and not key.startswith("GIT_CONFIG_")
    }
    clean_env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
    )

    base_cmd = [
        git_bin,
        "--no-optional-locks",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.mnemonicPrefix=false",
        "-C",
        str(target_repo),
    ]

    resolved_shas: list[str] = []
    for raw_sha in (raw_base, raw_head):
        raw_out = _run_git_stdout_bounded(
            [*base_cmd, "rev-parse", "--verify", "--quiet", f"{raw_sha}^{{commit}}"],
            env=clean_env,
            timeout_sec=timeout_sec,
            max_bytes=128,
        )
        if raw_out is None:
            return None, False
        resolved = raw_out.decode("utf-8", errors="replace").strip()
        if not _DISTILL_FULL_SHA_RE.fullmatch(resolved):
            return None, False
        resolved_shas.append(resolved)

    if resolved_shas[0].lower() == resolved_shas[1].lower():
        return None, False

    stat_bytes = _run_git_stdout_bounded(
        [
            *base_cmd,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--numstat",
            "-z",
            "--no-renames",
            resolved_shas[0],
            resolved_shas[1],
        ],
        env=clean_env,
        timeout_sec=timeout_sec,
        max_bytes=max_bytes,
    )
    if stat_bytes is None:
        return None, False

    # Width-limited --stat can discard token prefixes. Redact the complete NUL-delimited
    # payload first. With rename detection disabled each record has exactly one full path.
    redacted = redact_text(stat_bytes.decode("utf-8", errors="replace"))
    lines = []
    for record in redacted.rstrip("\0").split("\0")[:20]:
        fields = record.split("\t", 2)
        if len(fields) != 3:
            return None, False
        added, deleted, path = fields
        display_path = json.dumps(path, ensure_ascii=False)
        counts = "binary" if added == "-" else f"+{added} -{deleted}"
        lines.append(f"{display_path} | {counts}")
    # Aggregate base_sha..head_sha commits are never labeled as a proven adjacent fix pair.
    return "\n".join(lines), False


@lesson_app.command("distill")
def cmd_lesson_distill(
    run_id: Annotated[str | None, typer.Option("--run", help="Target Run ID.")] = None,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Distill a `candidate` lesson YAML from a multi-round Auto-Fix or paused Run."""
    ctx, spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with (
        _resource_lock(
            ctx.state_dir / "lessons.lock",
            mode="lesson_distill",
            scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
            json_mode=json_mode,
        ),
        RuntimeStore(ctx.runtime_db) as store,
    ):
        target_detail = None
        if run_id is not None:
            target_detail = store.get_run_detail(run_id)
            if target_detail is None:
                _fail(f"Run {run_id!r} not found", json_mode=json_mode, exit_code=1)
                return
        else:
            distilled = {lesson.source_run_id for lesson in lesson_store.list_lessons()}
            candidates = [
                r
                for r in store.list_runs()
                if r.id not in distilled and (r.autofix_round > 0 or r.needs_human_gate)
            ]
            if not candidates:
                _fail(
                    "No Auto-Fix or paused runs available to distill",
                    json_mode=json_mode,
                    exit_code=1,
                )
                return
            target_detail = store.get_run_detail(candidates[0].id)

        assert target_detail is not None
        try:
            spec = spec_store.get_spec(target_detail.spec_id)
        except (SpecNotFoundError, SpecValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        change_ctx, change_verified = _extract_local_commit_change_context(
            ctx.target_repo,
            target_detail,
        )
        lesson = redact_lesson(
            lesson_store.distill_from_run(
                target_detail,
                spec,
                change_context=change_ctx,
                change_context_verified=change_verified,
            )
        )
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
            f"[green]Distilled candidate lesson[/green] [bold]{rich_escape(lesson.id)}[/bold]: "
            f"{rich_escape(lesson.title)}"
        )


def _set_lesson_status(
    *,
    lesson_id: str,
    status: LessonStatus,
    mode: str,
    verb: str,
    style: str,
    path: Path | None,
    project: str | None,
    json_mode: bool,
) -> None:
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode=mode,
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.set_status(lesson_id, status)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"{verb} lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[{style}]{verb} lesson {rich_escape(updated.id)}.[/{style}]")


@lesson_app.command("activate")
def cmd_lesson_activate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Promote a lesson to `active` so Coding and Auto-Fix runs inject it."""
    _set_lesson_status(
        lesson_id=lesson_id,
        status=LessonStatus.ACTIVE,
        mode="lesson_activate",
        verb="Activated",
        style="green",
        path=path,
        project=project,
        json_mode=json_mode,
    )


@lesson_app.command("archive")
def cmd_lesson_archive(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive a retired lesson so it is no longer injected into Coding runs."""
    _set_lesson_status(
        lesson_id=lesson_id,
        status=LessonStatus.ARCHIVED,
        mode="lesson_archive",
        verb="Archived",
        style="yellow",
        path=path,
        project=project,
        json_mode=json_mode,
    )


@lesson_app.command("deprecate")
def cmd_lesson_deprecate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Deprecate an active lesson to begin shadow-retirement observation."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_deprecate",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.deprecate_lesson(lesson_id)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"Deprecated lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[yellow]Deprecated lesson {rich_escape(updated.id)}.[/yellow]")


@lesson_app.command("validate")
def cmd_lesson_validate(
    lesson_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Record a fresh validation timestamp on an active or deprecated lesson."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_validate",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.validate_lesson(lesson_id)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event("lesson.updated", f"Validated lesson {updated.id}.")
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(f"[green]Validated lesson {rich_escape(updated.id)}.[/green]")


@lesson_app.command("promote")
def cmd_lesson_promote(
    lesson_id: str,
    to: Annotated[
        str,
        typer.Option(
            "--to",
            help="Durable guardrail reference (e.g. lint rule, unit test, or CI workflow).",
        ),
    ],
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Archive an active or deprecated lesson after promoting it to a deterministic guardrail."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_promote",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated = lesson_store.promote_lesson(lesson_id, to)
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        safe_target = redact_text(updated.promotion_target or to)
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event(
                "lesson.updated",
                f"Promoted lesson {updated.id} to {safe_target}.",
            )
    if json_mode:
        _emit_json(redact_lesson(updated).model_dump(mode="json"))
    else:
        console.print(
            f"[green]Promoted lesson {rich_escape(updated.id)}[/green] -> "
            f"{rich_escape(safe_target)}"
        )


@lesson_app.command("supersede")
def cmd_lesson_supersede(
    old_ids: Annotated[
        list[str],
        typer.Argument(help="One or more Lesson IDs to supersede and archive."),
    ],
    by: Annotated[
        str,
        typer.Option("--by", help="Successor Lesson ID replacing the old lesson(s)."),
    ],
    activate_new: Annotated[
        bool,
        typer.Option(
            "--activate-new/--no-activate-new",
            help="Activate the successor lesson if it is currently a candidate.",
        ),
    ] = True,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Atomically supersede one or more lessons with a replacement lesson."""
    ctx, _spec_store, lesson_store = _load_workspace(path, project=project, json_mode=json_mode)
    with _resource_lock(
        ctx.state_dir / "lessons.lock",
        mode="lesson_supersede",
        scope=f"lessons:{ctx.project_id or ctx.config.project_name}",
        json_mode=json_mode,
    ):
        try:
            updated_new, updated_olds = lesson_store.supersede_lessons(
                old_ids,
                by,
                activate_new=activate_new,
                tx_dir=ctx.state_dir,
            )
        except (LessonNotFoundError, LessonValidationError) as exc:
            _fail(redact_text(str(exc)), json_mode=json_mode, exit_code=1)
            return
        superseded_csv = ", ".join(item.id for item in updated_olds)
        with RuntimeStore(ctx.runtime_db) as store:
            store.append_event(
                "lesson.updated",
                f"Superseded {superseded_csv} by {updated_new.id}.",
            )
    redacted_new = redact_lesson(updated_new)
    redacted_olds = [redact_lesson(item) for item in updated_olds]
    if json_mode:
        _emit_json(
            {
                "new_lesson": redacted_new.model_dump(mode="json"),
                "superseded_lessons": [item.model_dump(mode="json") for item in redacted_olds],
            }
        )
    else:
        console.print(
            f"[green]Superseded {rich_escape(superseded_csv)}[/green] -> "
            f"[bold]{rich_escape(redacted_new.id)}[/bold] "
            f"({rich_escape(redacted_new.status.value)})"
        )


# ----------------------------------------------------------------------
# `bot` subcommands (delegating to `forgecruise.bot_setup`)
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# `db` subcommands (WAL-Safe Online SQLite Backup)
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# `research` subcommands (Opt-In Exploratory Research Governance)
# ----------------------------------------------------------------------


def _resolve_cli_research_docs(ctx: WorkspaceContext) -> Any:
    paths = build_research_paths(ctx)
    if paths is not None:
        return paths
    docs = resolve_research_docs_paths(ctx)
    from forgecruise.research.closeout import ResearchDocsContext

    return ResearchDocsContext(
        specs_root=ctx.specs_root,
        state_dir=ctx.state_dir,
        experiments_docs_dir=docs.experiments_dir,
        adr_docs_dir=docs.adr_dir,
        lessons_dir=ctx.lessons_dir,
    )


@research_app.command("policy-sha")
def cmd_research_policy_sha(
    backend: Annotated[
        str,
        typer.Argument(help="Research backend name from `research_policy.allowed_backends`."),
    ],
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Compute trusted `policy_sha` for `<backend>` from tracked policy + local binding."""
    from forgecruise.research.models import compute_research_policy_sha

    ctx, _spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    try:
        policy_sha = compute_research_policy_sha(
            backend=backend,
            policy=ctx.config.research_policy,
        )
    except (ValueError, TypeError, ConfigError) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    payload = {
        "project_id": ctx.project_id or ctx.config.project_name,
        "backend": backend.strip(),
        "policy_sha": policy_sha,
        "enabled": ctx.config.research_policy.enabled,
        "allowed": backend.strip() in ctx.config.research_policy.allowed_backends,
        "has_binding": backend.strip() in ctx.config.research_policy.backend_bindings,
    }
    if json_mode:
        _emit_json(payload)
    else:
        console.print(
            f"[bold]{rich_escape(str(payload['backend']))}[/bold] policy_sha: "
            f"[green]{rich_escape(policy_sha)}[/green]"
        )


@research_app.command("show")
def cmd_research_show(
    spec_id: str,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Show read-only research attempt, verdict, budget, and decision telemetry for `spec_id`."""
    from forgecruise.research.closeout import show_research_status

    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    try:
        if store_res.store is None:
            try:
                spec = spec_store.get_spec(spec_id)
            except (SpecNotFoundError, SpecValidationError) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            data: dict[str, Any] = {
                "project_id": proj_id,
                "spec_id": spec.id,
                "title": redact_text(spec.title),
                "status": spec.status.value,
                "archived": spec.archived,
                "has_research_contract": spec.research is not None,
                "run_phase": None,
                "needs_human_gate": None,
                "attempt": None,
                "attempts_count": 0,
                "trials_count": 0,
                "budget": None,
                "decisions": [],
                "outbox": [],
            }
        else:
            try:
                data = show_research_status(
                    store=store_res.store,
                    spec_store=spec_store,
                    config=ctx.config,
                    project_id=proj_id,
                    spec_id=spec_id,
                )
            except (
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
    finally:
        if store_res.store is not None:
            store_res.store.close()

    if json_mode:
        _emit_json(data)
    else:
        att = data.get("attempt")
        console.print(
            f"[bold]{rich_escape(str(data['spec_id']))}[/bold] — "
            f"{rich_escape(str(data['title']))} (status={rich_escape(str(data['status']))}, "
            f"run_phase={rich_escape(str(data.get('run_phase') or '-'))})"
        )
        if att:
            console.print(
                f"  Attempt: {rich_escape(str(att['attempt_id']))} "
                f"(epoch={att['epoch']}, substate={rich_escape(str(att['substate']))}, "
                f"rev={att['active_revision']})"
            )
            if att.get("admissible_actions"):
                console.print(
                    f"  Admissible actions: {rich_escape(', '.join(att['admissible_actions']))}"
                )


@research_app.command("preview")
def cmd_research_preview(
    spec_id: str,
    action: Annotated[
        str,
        typer.Option(
            "--action",
            help="Synthesis decision action: promote, rewrite, drop, or defer.",
        ),
    ],
    to: Annotated[
        SpecKind | None,
        typer.Option(
            "--to",
            help="Follow-up Spec kind when `--action promote` (feat, fix, perf, refactor) "
            "or `--action rewrite` (feat, fix, perf, refactor, spike).",
        ),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Operator rationale bound into `decision_sha`."),
    ] = "",
    adr: Annotated[
        bool,
        typer.Option(
            "--adr",
            help="Include an optional proposed ADR when `--action promote` or `--action rewrite`.",
        ),
    ] = False,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Strictly non-mutating preview computing rendered files, reserved IDs, and `decision_sha`."""
    from forgecruise.research.closeout import ResearchCloseoutError, preview_research_decision

    ctx, spec_store, _lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    try:
        docs = _resolve_cli_research_docs(ctx)
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    store_res = open_readonly_runtime_store(ctx.runtime_db)
    if store_res.store is None:
        _fail(
            f"Runtime database unavailable for {spec_id.strip().upper()}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    try:
        preview_sandbox = build_sandbox(ctx) if action.strip().upper() == "PROMOTE" else None
        preview = preview_research_decision(
            store=store_res.store,
            spec_store=spec_store,
            config=ctx.config,
            docs=docs,
            sandbox=preview_sandbox,
            project_id=proj_id,
            spec_id=spec_id,
            action=action,
            target_kind=to,
            reason=reason,
            include_adr=adr,
        )
    except (
        ResearchCloseoutError,
        SpecNotFoundError,
        SpecValidationError,
        ValueError,
        ConfigError,
    ) as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return
    finally:
        store_res.store.close()

    if json_mode:
        _emit_json(preview.to_dict())
    else:
        console.print(
            f"[bold]Preview {rich_escape(preview.action)}[/bold] for "
            f"[bold]{rich_escape(preview.spec_id)}[/bold] "
            f"(attempt={rich_escape(preview.attempt_id)}, rev={preview.active_revision})"
        )
        console.print(f"  decision_sha: [green]{rich_escape(preview.decision_sha)}[/green]")
        if preview.reserved_spec_id:
            console.print(f"  reserved_spec_id: {rich_escape(preview.reserved_spec_id)}")
        if preview.reserved_lesson_id:
            console.print(f"  reserved_lesson_id: {rich_escape(preview.reserved_lesson_id)}")
        for target_path, digest in preview.rendered_digests.items():
            console.print(f"  file: {rich_escape(target_path)} ({rich_escape(digest[:12])})")


def _replay_research_intent(
    ctx: WorkspaceContext,
    kind: ControlIntentKind,
    spec_id: str,
    request_id: str | None,
    wait: float,
    json_mode: bool,
) -> bool:
    """Resolve a retry before recapturing an attempt or rendering another decision."""
    if request_id is None:
        return False
    try:
        with RuntimeStore.for_inspection(ctx.runtime_db) as store:
            prior = store.get_intent_by_request_id(kind, spec_id, request_id)
            if prior is None:
                return False
            if wait and prior.status == ControlIntentStatus.PENDING:
                prior, _ = _poll_intent_until_settled(store, prior, wait)
    except (ValueError, sqlite3.Error, OSError) as exc:
        _fail(str(exc), json_mode=json_mode)
        return True
    failed = prior.status == ControlIntentStatus.FAILED
    if json_mode:
        result: dict[str, Any] = {
            "ok": not failed,
            "replayed": True,
            "spec_id": spec_id,
            "intent_id": prior.id,
            "kind": kind.value,
            "status": prior.status.value,
            "accepted": not failed,
            "completed": prior.status == ControlIntentStatus.APPLIED,
        }
        for key in ("attempt_id", "epoch", "action", "decision_sha"):
            if key in prior.payload:
                result[key] = prior.payload[key]
        if failed:
            result["error"] = redact_text(prior.error or "Research intent failed.")
        _emit_json(result)
    elif failed:
        _fail(prior.error or "Research intent failed.", json_mode=False)
    else:
        console.print(f"Replayed {kind.value} intent #{prior.id} ({prior.status.value}).")
    if failed:
        raise typer.Exit(code=1)
    return True


@contextmanager
def _direct_research_request(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    kind: ControlIntentKind,
    spec_id: str,
    payload: dict[str, Any],
    actor: str | None,
    request_id: str | None,
    json_mode: bool,
) -> Iterator[None]:
    """Persist the pinned request before effects, leaving interrupted requests pending."""
    from forgecruise.research.closeout import ResearchCloseoutError

    if request_id is None:
        yield
        return
    with _resource_lock(
        ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
    ):
        # A late daemon client could have enqueued between lookup and acquiring intents.lock.
        if _replay_research_intent(ctx, kind, spec_id, request_id, 0, json_mode):
            raise typer.Exit()
        intent = store.enqueue_intent(
            kind=kind,
            spec_id=spec_id,
            project_id=ctx.project_id or ctx.config.project_name,
            payload=payload,
            actor=actor,
            request_id=request_id,
        )
    try:
        yield
    except (
        ResearchCloseoutError,
        SpecNotFoundError,
        SpecValidationError,
        ValueError,
        ConfigError,
    ) as exc:
        store.complete_intent(
            intent.id, status=ControlIntentStatus.FAILED, error=redact_research_text(str(exc))
        )
        raise
    else:
        store.complete_intent(intent.id, status=ControlIntentStatus.APPLIED)


@research_app.command("cancel")
def cmd_research_cancel(
    spec_id: str,
    attempt: Annotated[
        str | None,
        typer.Option("--attempt", help="Optional attempt_id pin (defaults to current attempt)."),
    ] = None,
    epoch: Annotated[
        int | None,
        typer.Option("--epoch", min=1, help="Optional epoch pin (defaults to current epoch)."),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Optional operator cancellation reason."),
    ] = "",
    actor: Annotated[
        str | None,
        typer.Option("--actor", help="Operator identity checked against `research_operators`."),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option("--request-id", help="Optional caller idempotency key."),
    ] = None,
    wait: Annotated[
        float,
        typer.Option("--wait", min=0.0, max=120.0, help="Seconds to poll when daemon-queued."),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Confirm cancellation of a research attempt bound to `(attempt_id, epoch)`."""
    from forgecruise.research.closeout import ResearchCloseoutError

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    norm_id = spec_id.strip().upper()
    try:
        authorized_actor = authorize_control_actor(
            ctx.config, ControlIntentKind.RESEARCH_CANCEL, actor
        )
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{proj_id}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if lock.skipped and not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"research cancel {norm_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        if _replay_research_intent(
            ctx,
            ControlIntentKind.RESEARCH_CANCEL,
            norm_id,
            request_id,
            wait if lock.skipped else 0,
            json_mode,
        ):
            return
        if not lock.skipped:
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                    if request_id is not None:
                        current = store.get_latest_research_attempt(norm_id, project_id=proj_id)
                        if current is None:
                            raise ResearchCloseoutError(
                                f"Spec {norm_id} has no research attempt to cancel."
                            )
                        attempt = attempt.strip() if attempt is not None else current.attempt_id
                        epoch = epoch if epoch is not None else current.epoch
                        if (attempt, epoch) != (current.attempt_id, current.epoch):
                            raise ResearchCloseoutError(
                                f"Stale research cancel targeting ({attempt}, epoch={epoch}); "
                                f"current attempt is ({current.attempt_id}, epoch={current.epoch})."
                            )
                    with _direct_research_request(
                        ctx,
                        store,
                        kind=ControlIntentKind.RESEARCH_CANCEL,
                        spec_id=norm_id,
                        payload={"attempt_id": attempt, "epoch": epoch, "reason": reason},
                        actor=authorized_actor,
                        request_id=request_id,
                        json_mode=json_mode,
                    ):
                        result = engine.research_lane.cancel_research_spec(
                            norm_id,
                            attempt_id=attempt,
                            epoch=epoch,
                            actor=authorized_actor,
                            reason=reason,
                        )
            except (
                ResearchCloseoutError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            if json_mode:
                _emit_json({"ok": True, **result.to_dict()})
            else:
                console.print(
                    f"[yellow]Cancelled research {rich_escape(result.spec_id)}[/yellow] "
                    f"({rich_escape(result.attempt_id)}, epoch={result.epoch}, "
                    f"phase={rich_escape(result.run_phase)})."
                )
            return

        # Capture current `(attempt_id, epoch)` at enqueue so stale cancels never hit replacements!
        captured_attempt_id = attempt.strip() if attempt is not None else None
        captured_epoch = epoch
        try:
            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                latest_att = inspect_store.get_latest_research_attempt(norm_id, project_id=proj_id)
                if captured_attempt_id is None:
                    if latest_att is None:
                        _fail(
                            f"Spec {norm_id} has no research attempt to cancel.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    captured_attempt_id = latest_att.attempt_id
                    resolved_att = latest_att
                else:
                    looked_up = inspect_store.get_research_attempt(captured_attempt_id)
                    if (
                        looked_up is None
                        or looked_up.spec_id != norm_id
                        or looked_up.project_id != proj_id
                    ):
                        _fail(
                            f"Research attempt {captured_attempt_id!r} not found for "
                            f"{norm_id} (project={proj_id!r}).",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    resolved_att = looked_up
                if captured_epoch is None:
                    captured_epoch = resolved_att.epoch
                elif resolved_att.epoch != captured_epoch:
                    _fail(
                        f"Stale research cancel: attempt {resolved_att.attempt_id!r} has epoch "
                        f"{resolved_att.epoch}, not requested epoch {captured_epoch}.",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return
                if latest_att is not None and (
                    latest_att.attempt_id != resolved_att.attempt_id
                    or latest_att.epoch != resolved_att.epoch
                ):
                    _fail(
                        f"Stale research cancel targeting ({resolved_att.attempt_id}, "
                        f"epoch={resolved_att.epoch}); current attempt is "
                        f"({latest_att.attempt_id}, epoch={latest_att.epoch}).",
                        json_mode=json_mode,
                        exit_code=1,
                    )
                    return

            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                intent = store.enqueue_intent(
                    kind=ControlIntentKind.RESEARCH_CANCEL,
                    spec_id=norm_id,
                    project_id=proj_id,
                    payload={
                        "attempt_id": captured_attempt_id,
                        "epoch": captured_epoch,
                        "reason": reason,
                    },
                    actor=authorized_actor,
                    request_id=request_id,
                    dedupe_key=f"research-cancel:{captured_attempt_id}:{captured_epoch}",
                )
            if wait > 0:
                with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                    intent, _ = _poll_intent_until_settled(reader, intent, wait)
        except (
            ResearchCloseoutError,
            SpecNotFoundError,
            SpecValidationError,
            ValueError,
            ConfigError,
            sqlite3.Error,
            OSError,
        ) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error or f"Daemon failed to cancel research for {norm_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    resp_q: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "intent_id": intent.id,
        "kind": intent.kind.value,
        "spec_id": intent.spec_id,
        "attempt_id": intent.payload["attempt_id"],
        "epoch": intent.payload["epoch"],
        "status": intent.status.value,
        "completed": intent.status == ControlIntentStatus.APPLIED,
    }
    if json_mode:
        _emit_json(resp_q)
    else:
        console.print(
            f"[cyan]Queued research cancel intent #{intent.id}[/cyan] for "
            f"{rich_escape(norm_id)} ({rich_escape(str(captured_attempt_id))}, "
            f"epoch={captured_epoch}, status={rich_escape(intent.status.value)})."
        )


@research_app.command("decide")
def cmd_research_decide(
    spec_id: str,
    action: Annotated[
        str,
        typer.Option("--action", help="Synthesis action: promote, rewrite, drop, or defer."),
    ],
    revision: Annotated[
        int,
        typer.Option("--revision", min=0, help="Pinned `active_revision` from `research preview`."),
    ],
    decision_sha: Annotated[
        str,
        typer.Option("--decision-sha", help="Pinned `decision_sha` from `research preview`."),
    ],
    to: Annotated[
        SpecKind | None,
        typer.Option(
            "--to",
            help="Follow-up Spec kind when `--action promote` (feat, fix, perf, refactor) "
            "or `--action rewrite` (feat, fix, perf, refactor, spike).",
        ),
    ] = None,
    reason: Annotated[
        str,
        typer.Option("--reason", help="Operator decision rationale matching preview."),
    ] = "",
    adr: Annotated[
        bool,
        typer.Option(
            "--adr",
            help="Include proposed ADR when `--action promote` or `--action rewrite`.",
        ),
    ] = False,
    actor: Annotated[
        str | None,
        typer.Option("--actor", help="Operator identity checked against `research_deciders`."),
    ] = None,
    request_id: Annotated[
        str | None,
        typer.Option("--request-id", help="Optional caller idempotency key."),
    ] = None,
    wait: Annotated[
        float,
        typer.Option("--wait", min=0.0, max=120.0, help="Seconds to poll when daemon-queued."),
    ] = 0.0,
    path: RepoPathOpt = None,
    project: ProjectOpt = None,
    repo: TargetRepoOpt = None,
    json_mode: JsonOpt = False,
) -> None:
    """Commit and materialize a pinned research decision (`PROMOTE`, `REWRITE`, `DROP`, `DEFER`)."""
    from forgecruise.research.closeout import ResearchCloseoutError

    ctx, spec_store, lesson_store = _load_workspace(
        path, project=project, repo_override=repo, json_mode=json_mode
    )
    proj_id = ctx.project_id or ctx.config.project_name
    norm_id = spec_id.strip().upper()
    clean_action = action.strip().upper()
    if clean_action not in {"PROMOTE", "REWRITE", "DROP", "DEFER"}:
        _fail(
            f"Unsupported research decision action: {action!r}. "
            "Expected promote, rewrite, drop, or defer.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    if clean_action == "REWRITE" and to is None:
        _fail(
            "Action 'REWRITE' requires `--to <kind>` (e.g. feat, fix, perf, refactor, spike).",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    if clean_action == "PROMOTE":
        if to is None:
            _fail(
                "Action 'PROMOTE' requires `--to <kind>` (feat, fix, perf, or refactor).",
                json_mode=json_mode,
                exit_code=1,
            )
            return
        if to == SpecKind.SPIKE:
            _fail(
                "Invalid --to target kind for PROMOTE: 'spike'; "
                "expected feat, fix, perf, or refactor.",
                json_mode=json_mode,
                exit_code=1,
            )
            return
    if clean_action not in {"REWRITE", "PROMOTE"} and to is not None:
        _fail(
            f"--to is only valid for action 'promote' or 'rewrite', not {clean_action.lower()!r}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    try:
        authorized_actor = authorize_control_actor(
            ctx.config, ControlIntentKind.RESEARCH_DECIDE, actor
        )
    except ValueError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        return

    lock_path = ctx.state_dir / "orchestrator.lock"
    scope = f"project:{proj_id}"
    with ProcessFileLock(lock_path, mode="control", skip_if_locked=True, scope=scope) as lock:
        if lock.skipped and not _require_daemon_lock_holder(
            lock_path,
            lock,
            action_label=f"research decide {norm_id}",
            scope=scope,
            json_mode=json_mode,
        ):
            return

        if _replay_research_intent(
            ctx,
            ControlIntentKind.RESEARCH_DECIDE,
            norm_id,
            request_id,
            wait if lock.skipped else 0,
            json_mode,
        ):
            return
        if not lock.skipped:
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    engine = build_engine(ctx, spec_store, lesson_store, store, ensure_repo=False)
                    if engine.research_lane.paths is None:
                        engine.research_lane.paths = _resolve_cli_research_docs(ctx)
                    pinned_month = datetime.now(UTC).strftime("%Y-%m")
                    with _direct_research_request(
                        ctx,
                        store,
                        kind=ControlIntentKind.RESEARCH_DECIDE,
                        spec_id=norm_id,
                        payload={
                            "action": clean_action,
                            "revision": revision,
                            "decision_sha": decision_sha.strip().lower(),
                            "target_kind": to.value if to else None,
                            "reason": redact_research_text(reason.strip()),
                            "include_adr": adr,
                            "pinned_date": pinned_month,
                        },
                        actor=authorized_actor,
                        request_id=request_id,
                        json_mode=json_mode,
                    ):
                        res = engine.research_lane.decide(
                            norm_id,
                            action=clean_action,
                            expected_revision=revision,
                            expected_decision_sha=decision_sha,
                            target_kind=to,
                            reason=reason,
                            actor=authorized_actor,
                            include_adr=adr,
                            pinned_date_override=pinned_month,
                        )
            except (
                ResearchCloseoutError,
                SpecNotFoundError,
                SpecValidationError,
                ValueError,
                ConfigError,
                sqlite3.Error,
                OSError,
            ) as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=1)
                return
            if json_mode:
                _emit_json({"ok": True, **res.to_dict()})
            else:
                extra = f" -> created {res.created_spec_id}" if res.created_spec_id else ""
                console.print(
                    f"[green]Applied {rich_escape(res.action)}[/green] for "
                    f"[bold]{rich_escape(res.spec_id)}[/bold] (rev={res.revision}, "
                    f"phase={rich_escape(str(res.run_phase or '-'))}){rich_escape(extra)}."
                )
            return

        clean_sha = decision_sha.strip().lower()
        pinned_date: str | None = None
        try:
            from forgecruise.research.closeout import preview_research_decision

            docs = _resolve_cli_research_docs(ctx)
            with RuntimeStore.for_inspection(ctx.runtime_db) as inspect_store:
                already = next(
                    (
                        d
                        for d in inspect_store.list_research_decisions()
                        if str(d["decision_sha"]) == clean_sha
                    ),
                    None,
                )
                if already is None:
                    preview_sandbox = build_sandbox(ctx) if clean_action == "PROMOTE" else None
                    preview = preview_research_decision(
                        store=inspect_store,
                        spec_store=spec_store,
                        config=ctx.config,
                        docs=docs,
                        sandbox=preview_sandbox,
                        project_id=proj_id,
                        spec_id=norm_id,
                        action=clean_action,
                        target_kind=to,
                        reason=reason,
                        include_adr=adr,
                    )
                    if preview.active_revision != revision:
                        _fail(
                            f"Revision mismatch for {norm_id} ({preview.attempt_id}): "
                            f"expected --revision {revision}, live active_revision is "
                            f"{preview.active_revision}. Re-run `forgecruise research preview`.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    if preview.decision_sha != clean_sha:
                        _fail(
                            f"decision_sha mismatch for {norm_id} ({preview.attempt_id}): "
                            f"expected {clean_sha}, computed {preview.decision_sha}. "
                            "Re-run `forgecruise research preview` with identical options.",
                            json_mode=json_mode,
                            exit_code=1,
                        )
                        return
                    pinned_date = preview.pinned_date

            with (
                _resource_lock(
                    ctx.state_dir / "intents.lock",
                    mode="control",
                    scope="intents",
                    json_mode=json_mode,
                ),
                RuntimeStore(ctx.runtime_db) as store,
            ):
                payload_dict: dict[str, Any] = {
                    "action": clean_action,
                    "revision": revision,
                    "decision_sha": clean_sha,
                    "target_kind": to.value if to else None,
                    "reason": redact_research_text(reason.strip()),
                    "include_adr": adr,
                }
                if pinned_date is not None:
                    payload_dict["pinned_date"] = pinned_date
                intent = store.enqueue_intent(
                    kind=ControlIntentKind.RESEARCH_DECIDE,
                    spec_id=norm_id,
                    project_id=proj_id,
                    payload=payload_dict,
                    actor=authorized_actor,
                    request_id=request_id,
                    dedupe_key=f"research-decide:{clean_sha}",
                )
            if wait > 0:
                with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
                    intent, _ = _poll_intent_until_settled(reader, intent, wait)
        except (
            ResearchCloseoutError,
            SpecNotFoundError,
            SpecValidationError,
            ValueError,
            ConfigError,
            sqlite3.Error,
            OSError,
        ) as exc:
            _fail(str(exc), json_mode=json_mode, exit_code=1)
            return

    if intent.status == ControlIntentStatus.FAILED:
        _fail(
            intent.error or f"Daemon failed to apply research decision for {norm_id}.",
            json_mode=json_mode,
            exit_code=1,
        )
        return
    resp_dec: dict[str, Any] = {
        "ok": True,
        "accepted": True,
        "intent_id": intent.id,
        "kind": intent.kind.value,
        "spec_id": intent.spec_id,
        "action": intent.payload["action"],
        "decision_sha": intent.payload["decision_sha"],
        "status": intent.status.value,
        "completed": intent.status == ControlIntentStatus.APPLIED,
    }
    if json_mode:
        _emit_json(resp_dec)
    else:
        console.print(
            f"[cyan]Queued research decide intent #{intent.id}[/cyan] for "
            f"{rich_escape(norm_id)} ({rich_escape(clean_action)}, "
            f"status={rich_escape(intent.status.value)})."
        )


def main() -> None:
    """Entry point for `forgecruise` CLI console script."""
    app()


if __name__ == "__main__":
    main()
