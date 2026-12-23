"""ADE-agnostic atomic governance primitives (`check paths`, `verify`, `review`, `pr *`)."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Annotated

import typer

from forgecruise.cli.runtime import (
    JsonOpt,
    ProjectOpt,
    RepoPathOpt,
    TargetRepoOpt,
    VerifyStage,
    _build_runner,
    _emit_json,
    _fail,
    _load_workspace,
    console,
    err_console,
    resolve_build_engine,
)
from forgecruise.config import HandoffMode, RunnerKind
from forgecruise.engine import PathBoundaryViolationError
from forgecruise.handoff import HandoffError
from forgecruise.harness.lessons import LessonInjector
from forgecruise.hosts.github import GitHostError
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.review import ReadOnlyReviewViolationError
from forgecruise.runners.codex import RunnerExecutionError
from forgecruise.specs import SpecNotFoundError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import WorkspaceError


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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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
        engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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
            engine = resolve_build_engine()(ctx, spec_store, lesson_store, store, ensure_repo=False)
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


def register_primitives_commands(
    app: typer.Typer,
    check_app: typer.Typer,
    pr_app: typer.Typer,
) -> None:
    """Register `check paths`, `verify`, `review`, and `pr *` commands."""
    check_app.command("paths")(cmd_check_paths)
    app.command("verify")(cmd_verify)
    app.command("review")(cmd_review)
    pr_app.command("approve")(cmd_pr_approve)
    pr_app.command("handoff")(cmd_pr_handoff)
