"""Spec authoring, listing, retargeting, promotion, approval, and claiming CLI commands."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.table import Table

from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    _emit_json,
    _fail,
    _load_workspace,
    _resolve_current_owner,
    console,
    err_console,
)
from forgecruise.config import ENV_OWNER, HandoffMode, WorkspaceMode
from forgecruise.handoff import ClaimConflictError, GitStateChannel, HandoffError
from forgecruise.harness.lessons import LessonInjector
from forgecruise.models import (
    BaseSyncStrategy,
    DispatchMode,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.specs import SpecNotFoundError, SpecValidationError
from forgecruise.store import RuntimeStore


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


def register_spec_commands(spec_app: typer.Typer) -> None:
    """Register `spec *` subcommands."""
    spec_app.command("list")(cmd_spec_list)
    spec_app.command("show")(cmd_spec_show)
    spec_app.command("new")(cmd_spec_new)
    spec_app.command("retarget")(cmd_spec_retarget)
    spec_app.command("promote")(cmd_spec_promote)
    spec_app.command("check")(cmd_spec_check)
    spec_app.command("ready")(cmd_spec_ready)
    spec_app.command("approve")(cmd_spec_approve)
    spec_app.command("claim")(cmd_spec_claim)
