"""Spec lifecycle commands and atomic governance primitives (`check`, `verify`, `review`, `pr`)."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import ExitStack
from enum import StrEnum
from pathlib import Path
from typing import (
    Annotated,
    Any,
)
from uuid import uuid4

import typer
from rich.markup import escape as rich_escape
from rich.table import Table

from forgecruise.cli._common import (
    PANEL_SPEC_QUALITY,
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _build_optional_skeptic_runner,
    _emit_json,
    _fail,
    _load_workspace,
    _resolve_current_owner,
    _resolve_owner_option,
    _resource_lock,
    console,
    err_console,
)
from forgecruise.cli.run import _dispatch_control_intent_command
from forgecruise.config import (
    ConfigError,
    HandoffMode,
    RunnerKind,
    SpecIdStrategy,
    WorkspaceContext,
    WorkspaceMode,
    match_branch_policy,
    state_dir_path,
    validate_branch_policy_for_spec,
)
from forgecruise.engine import PathBoundaryViolationError
from forgecruise.engine._controls import run_convert_spec
from forgecruise.engine._helpers import (
    pr_approval_policy_error,
    resolve_stage_runner_config,
    run_worktree_verify,
)
from forgecruise.engine._planner_rules import pending_promotion_members
from forgecruise.engine._spec_drift import (
    SpecDriftReport,
    probe_spec_drift,
)
from forgecruise.factory import (
    build_engine,
    build_runner,
    build_sandbox,
)
from forgecruise.handoff import (
    ClaimConflictError,
    GitStateChannel,
    HandoffError,
)
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
)
from forgecruise.hosts.github import GitHostError
from forgecruise.models import (
    BaseSyncStrategy,
    ControlIntentKind,
    DispatchMode,
    FindingDisposition,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    ReasoningEffort,
    ReviewCompletionStatus,
    RunPhase,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import (
    compute_pending_backports,
    open_readonly_runtime_store,
    query_project_spec_views,
    redact_handoff_envelope,
    redact_ledger_resolution,
    redact_lesson,
    redact_optional_text,
    redact_path_boundary_check,
    redact_payload,
    redact_review_finding,
    redact_run_record,
    redact_text,
)
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
)
from forgecruise.runners.codex import RunnerExecutionError
from forgecruise.scheduler import (
    ProcessFileLock,
    daemon_artifact_paths,
)
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecNotFoundError,
    SpecValidationError,
)
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError


class VerifyStage(StrEnum):
    """Execution stage selector for `forgecruise verify`."""

    DISPATCH = "dispatch"
    CONVERGE = "converge"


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
            runner_builder=build_runner,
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


def register_spec_commands(
    app: typer.Typer,
    *,
    spec_app: typer.Typer,
    check_app: typer.Typer,
    pr_app: typer.Typer,
    help_panel: str = PANEL_SPEC_QUALITY,
) -> None:
    """Register `spec`, `check`, `pr`, and atomic `verify`/`review` commands."""
    spec_app.command("list")(cmd_spec_list)
    spec_app.command("show")(cmd_spec_show)
    spec_app.command("new")(cmd_spec_new)
    spec_app.command("retarget")(cmd_spec_retarget)
    spec_app.command("promote")(cmd_spec_promote)
    spec_app.command("check")(cmd_spec_check)
    spec_app.command("ready")(cmd_spec_ready)
    spec_app.command("approve")(cmd_spec_approve)
    spec_app.command("convert")(cmd_spec_convert)
    spec_app.command("backports")(cmd_spec_backports)
    spec_app.command("claim")(cmd_spec_claim)

    check_app.command("paths")(cmd_check_paths)

    app.command("verify", rich_help_panel=help_panel)(cmd_verify)
    app.command("review", rich_help_panel=help_panel)(cmd_review)

    pr_app.command("approve")(cmd_pr_approve)
    pr_app.command("handoff")(cmd_pr_handoff)


__all__ = [
    "VerifyStage",
    "_format_spec_display_path",
    "cmd_check_paths",
    "cmd_pr_approve",
    "cmd_pr_handoff",
    "cmd_review",
    "cmd_spec_approve",
    "cmd_spec_backports",
    "cmd_spec_check",
    "cmd_spec_claim",
    "cmd_spec_convert",
    "cmd_spec_list",
    "cmd_spec_new",
    "cmd_spec_promote",
    "cmd_spec_ready",
    "cmd_spec_retarget",
    "cmd_spec_show",
    "cmd_verify",
    "register_spec_commands",
]
