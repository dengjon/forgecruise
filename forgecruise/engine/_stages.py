"""Stage 1 (Dispatch) and Single-Host Full execution runners."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise.config import WorkerRole
from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._converge_stage import run_converge_stage
from forgecruise.engine._convergence_ops import build_post_convergence_pr_context
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import _excerpt, _normalize_worker_role
from forgecruise.engine._lifecycle import open_pr_and_build_handoff, prepare_coding_execution
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop, ConvergenceOutcome
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import RESUME_AFTER_BOUNDARY_APPROVAL, WorkPlan
from forgecruise.models import (
    HandoffStage,
    Lesson,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    StepKind,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.review import build_issue_ledger

if TYPE_CHECKING:
    from forgecruise.engine.promotion import PromotionCoordinator
    from forgecruise.engine.workflow import WorkflowEngine

__all__ = [
    "dispatch_claimed_spec",
    "run_boundary_resumed_spec",
    "run_converge_stage",
    "run_dispatch_stage",
    "run_full_stage",
]


def dispatch_claimed_spec(
    engine: WorkflowEngine,
    spec: SpecContract,
    run: RunRecord,
    *,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
    worker_role: WorkerRole | str | None = None,
    plan: WorkPlan | None = None,
) -> RunRecord:
    """Route a claimed run to boundary-resume, promotion, dispatch, converge, or full."""
    role = _normalize_worker_role(worker_role, engine.config.worker_role)
    p = plan if plan is not None else engine.planner.consume_claimed_plan(run.id)
    if p is not None and p.action == RESUME_AFTER_BOUNDARY_APPROVAL:
        return run_boundary_resumed_spec(
            engine.runtime,
            engine.coding_executor,
            engine.convergence,
            engine.merge_queue,
            engine.promotion,
            spec=spec,
            run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )
    if spec.is_promotion:
        return engine.execute_promotion(spec, claimed_run=run, stop_event=stop_event)
    if run.stage == RunStage.DISPATCH:
        return engine.dispatch_spec(
            spec, claimed_run=run, active_lessons=active_lessons, stop_event=stop_event
        )
    if run.stage == RunStage.CONVERGE:
        return engine.converge_spec(
            spec,
            handoff=p.handoff if p else None,
            pr=p.pr if p else None,
            worker_role=role,
            claimed_run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
            resume_verified_head_sha=(
                p.resume_verified_head_sha if p and p.stage == run.stage else None
            ),
        )
    return engine.execute_spec(
        spec,
        worker_role=role,
        claimed_run=run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )


def _finalize_dispatch_handoff(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    *,
    spec: SpecContract,
    wt: Path,
    out: ConvergenceOutcome,
    d_cmd: str,
) -> RunRecord:
    """Recheck path boundaries with grant, open PR, verify mergeability, and publish handoff."""
    run = out.run
    head_sha = out.head_sha
    spec_sha = compute_spec_sha(spec)
    recheck = runtime.check_path_boundaries(
        wt,
        out.base_sha,
        spec,
        grant=run.boundary_approval,
        spec_sha=spec_sha,
    )
    if not recheck.passed:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            recheck.reason,
        )
        return runtime.pause_path(
            spec,
            run,
            recheck.reason,
            handoff_stage=HandoffStage.DISPATCH,
            boundary_check=recheck,
            spec_sha=spec_sha,
        )

    dispatch_pr_ctx = build_post_convergence_pr_context(
        runtime,
        spec=spec,
        run=run,
        pr=None,
        base_sha=out.base_sha,
        head_sha=head_sha,
        diff_text=out.diff_text,
        changed_files=run.changed_files,
        round_num=out.round_num,
        stage="dispatch",
        verify_cmd=d_cmd,
        verify_mode="worktree",
        skip_review=False,
        review_label="Independent Review",
        check_remote_ci=False,
        coding_notes=coding_executor.get_coding_notes(run.id),
        dispatch_only=True,
    )
    try:
        envelope, pr_info = open_pr_and_build_handoff(
            runtime,
            spec=spec,
            worktree_path=wt,
            branch_name=run.branch_name,
            head_sha=head_sha,
            coding_ms=run.coding_ms + run.autofix_ms,
            local_review_ms=run.review_ms,
            dispatch_rounds=out.round_num,
            lessons_used=list(run.lessons_used),
            ade_provider=run.ade_provider,
            ade_workspace_ref=run.ade_workspace_ref,
            ade_session_ref=run.coding_session_ref,
            reviewed_head_sha=out.reviewed_head_sha,
            review_profile=runtime.resolve_review_profile(stage="dispatch", spec=spec),
            verify_profile=runtime.resolve_verify_profile(spec, stage="dispatch"),
            publish_state=False,
            pr_report_ctx=dispatch_pr_ctx,
            force_push=out.force_push,
            force_push_expected_sha=out.force_push_expected_sha,
        )
    except Exception as exc:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            f"Failed to open PR or prepare handoff: {exc}",
        )
        return runtime.pause_cb(
            spec,
            run,
            f"Failed to open PR or prepare handoff: {exc}",
            handoff_stage=HandoffStage.DISPATCH,
            error_excerpt=str(exc),
        )

    if pr_info is None or pr_info.head_sha == head_sha:
        runtime.record_branch_publication(run, head_sha)
    if pr_info is not None:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PR_SYNC,
            StepStatus.PASSED if pr_info.mergeable else StepStatus.FAILED,
            f"Synchronized PR #{pr_info.number} at {head_sha[:8]}",
            diff_excerpt=_excerpt(out.diff_text),
        )
        run = runtime.store.update_run(
            run.model_copy(
                update={
                    "head_sha": head_sha,
                    "pr_number": pr_info.number,
                    "pr_url": pr_info.url,
                    "pr_approved": pr_info.approved,
                }
            )
        )
        # Check mergeable BEFORE publishing READY_FOR_CONVERGE to fc/state
        if not pr_info.mergeable:
            msg = f"PR #{pr_info.number} has a Git merge conflict with {spec.target_branch}."
            return runtime.pause_cb(spec, run, msg, handoff_stage=HandoffStage.DISPATCH)

    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        try:
            envelope = runtime.handoff_channel.publish_envelope(envelope, execution_id=run.id)
        except Exception as exc:
            return runtime.pause_cb(
                spec,
                run,
                f"Failed to publish READY_FOR_CONVERGE handoff to fc/state: {exc}",
                handoff_stage=HandoffStage.DISPATCH,
                error_excerpt=str(exc),
            )

    summary = (
        f"Dispatched PR #{pr_info.number} at {head_sha[:8]} for Converge."
        if pr_info is not None
        else f"Pushed branch {run.branch_name} at {head_sha[:8]} for Converge."
    )
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "phase": RunPhase.HANDED_OFF,
                "head_sha": head_sha,
                "pr_number": pr_info.number if pr_info is not None else run.pr_number,
                "pr_url": pr_info.url if pr_info is not None else run.pr_url,
                "pr_approved": pr_info.approved if pr_info is not None else run.pr_approved,
                "status_reason": summary,
                "finished_at": utc_now_iso(),
            }
        )
    )
    runtime.store.append_event(
        "run.handed_off",
        summary,
        spec_id=spec.id,
        run_id=run.id,
        payload={
            "phase": RunPhase.HANDED_OFF.value,
            "branch": run.branch_name,
            "head_sha": head_sha,
            "pr_number": run.pr_number,
            "pr_url": run.pr_url,
            "handoff_state": envelope.state.value,
        },
    )
    runtime.safe_report_worktree_status(wt, status="in_review", comment=summary)
    return run


def run_dispatch_stage(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    *,
    spec: SpecContract,
    claimed_run: RunRecord | None = None,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Stage 1 Dispatch: Code -> Review/Verify/AutoFix -> PR -> mergeable check -> Handoff."""
    run, lessons, wt, base_sha, guard = prepare_coding_execution(
        runtime,
        coding_executor,
        spec=spec,
        run_stage=RunStage.DISPATCH,
        handoff_stage=HandoffStage.DISPATCH,
        claimed_run=claimed_run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )
    if wt is None or base_sha is None or guard is None:
        return run

    d_cmd = runtime.resolve_verify_cmd(spec, stage="dispatch")
    skip_review = bool(spec.is_promotion and not spec.integration_review)
    conv_cfg = ConvergenceConfig(
        stage="dispatch",
        handoff_stage=HandoffStage.DISPATCH,
        max_autofix_rounds=runtime.config.max_dispatch_autofix_rounds,
        verify_cmd=d_cmd,
        coding_runner=runtime.runner,
        review_runner=runtime.review_runner,
        sync_pr=False,
        check_remote_ci=False,
        commit_round0=True,
        skip_review=skip_review,
        post_review_comments=False,
        commit_scope="dispatch",
    )
    out = convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        cfg=conv_cfg,
        active_lessons=lessons,
        immutability_guard=guard,
        stop_event=stop_event,
    )
    if not out.passed:
        return out.run

    return _finalize_dispatch_handoff(
        runtime,
        coding_executor,
        spec=spec,
        wt=wt,
        out=out,
        d_cmd=d_cmd,
    )


def _full_profiles_match(runtime: EngineRuntime, spec: SpecContract) -> bool:
    d_rev_prof = runtime.resolve_review_profile(stage="dispatch", spec=spec)
    c_rev_prof = runtime.resolve_review_profile(stage="converge", spec=spec)
    d_code_prof = runtime.resolve_coding_model_effort(spec, stage="dispatch")
    c_code_prof = runtime.resolve_coding_model_effort(spec, stage="converge")
    return (
        runtime.resolve_verify_cmd(spec, stage="dispatch")
        == runtime.resolve_verify_cmd(spec, stage="converge")
        and d_rev_prof == c_rev_prof
        and d_code_prof == c_code_prof
        and runtime.converge_runner is runtime.runner
        and runtime.converge_review_runner is runtime.review_runner
    )


def run_full_stage(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    *,
    spec: SpecContract,
    claimed_run: RunRecord | None = None,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Single-host FULL execution: single claim, single ConvergenceLoop, single MergeQueue."""
    run, lessons, wt, base_sha, guard = prepare_coding_execution(
        runtime,
        coding_executor,
        spec=spec,
        run_stage=RunStage.FULL,
        handoff_stage=HandoffStage.CONVERGE,
        claimed_run=claimed_run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )
    if wt is None or base_sha is None or guard is None:
        return run

    d_cmd = runtime.resolve_verify_cmd(spec, stage="dispatch")
    c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    profiles_match = _full_profiles_match(runtime, spec)

    skip_review = bool(spec.is_promotion and not spec.integration_review)
    if profiles_match:
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_autofix_rounds,
            verify_cmd=c_cmd,
            coding_runner=runtime.runner,
            review_runner=runtime.review_runner,
            sync_pr=True,
            check_remote_ci=True,
            commit_round0=True,
            skip_review=skip_review,
            post_review_comments=True,
            commit_scope="full",
        )
        out = convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            stop_event=stop_event,
        )
    else:
        dispatch_cfg = ConvergenceConfig(
            stage="dispatch",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_dispatch_autofix_rounds,
            verify_cmd=d_cmd,
            coding_runner=runtime.runner,
            review_runner=runtime.review_runner,
            sync_pr=False,
            check_remote_ci=False,
            commit_round0=True,
            skip_review=skip_review,
            post_review_comments=False,
            commit_scope="dispatch",
        )
        d_out = convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=dispatch_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            stop_event=stop_event,
        )
        if not d_out.passed:
            return d_out.run
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_autofix_rounds,
            verify_cmd=c_cmd,
            coding_runner=runtime.converge_runner,
            review_runner=runtime.converge_review_runner,
            sync_pr=True,
            check_remote_ci=True,
            commit_round0=False,
            skip_review=skip_review,
            post_review_comments=True,
            commit_scope="converge",
        )
        out = convergence.run(
            spec=spec,
            run=d_out.run,
            worktree_path=wt,
            base_sha=d_out.base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            initial_round=d_out.round_num,
            stop_event=stop_event,
        )
    if not out.passed:
        return out.run
    if out.external_merge_pr is not None:
        return merge_queue.record_external_merge(spec, out.run, out.external_merge_pr)

    assert out.pr is not None
    return land_or_gate_with_drift_autofix(
        runtime,
        convergence,
        merge_queue,
        spec=spec,
        run=out.run,
        pr=out.pr,
        worktree_path=wt,
        base_sha=out.base_sha,
        round_num=out.round_num,
        verify_cmd=c_cmd,
        active_lessons=lessons,
        immutability_guard=guard,
        stop_event=stop_event,
    )


def _lookup_paused_prev_head_sha(runtime: EngineRuntime, run: RunRecord) -> str | None:
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    for ev in reversed(events):
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if payload.get("pause_revision") == run.pause_revision:
            raw_prev = payload.get("prev_head_sha")
            if isinstance(raw_prev, str) and raw_prev.strip():
                return raw_prev.strip()
            break
    if run.autofix_round > 0 and run.worktree_path:
        proc = runtime.run_target_git(
            ["rev-parse", "--verify", "HEAD~1"], cwd=Path(run.worktree_path), check=False
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


def run_boundary_resumed_spec(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    promotion: PromotionCoordinator,
    *,
    spec: SpecContract,
    run: RunRecord,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume a Gate #2 boundary-approved run directly into `ConvergenceLoop` (no re-coding)."""
    prev_head_sha = _lookup_paused_prev_head_sha(runtime, run)
    if spec.is_promotion:
        return promotion.resume_promotion_after_boundary_approval(
            spec,
            run,
            initial_prev_head_sha=prev_head_sha,
            stop_event=stop_event,
        )

    if not run.worktree_path or not run.base_sha:
        h_stage = HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume {spec.id} ({run.id}): missing retained worktree or base_sha.",
            handoff_stage=h_stage,
        )

    wt = Path(run.worktree_path)
    base_sha = run.base_sha
    guard = SpecImmutabilityGuard(runtime.spec_store, spec, target_repo_root=runtime.repo_root)
    lessons = list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    frozen_ledger = (
        build_issue_ledger(runtime.store.list_findings(run.id, round_num=run.autofix_round - 1))
        if run.autofix_round > 0
        else []
    )
    h_stage = HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
    from forgecruise.engine._controls import (
        inspect_boundary_resume_remote_pr_head,
        lookup_boundary_pause_event_payload,
    )

    pause_payload = lookup_boundary_pause_event_payload(runtime, run) or {}
    raw_paused_remote = pause_payload.get("paused_remote_branch_sha")
    paused_remote_sha = raw_paused_remote if isinstance(raw_paused_remote, str) else None
    raw_paused_pr_head = pause_payload.get("paused_pr_head_sha")
    paused_pr_head_sha = raw_paused_pr_head if isinstance(raw_paused_pr_head, str) else None
    live_head = runtime.sandbox.get_head_sha(wt).strip().lower()
    remote_check = inspect_boundary_resume_remote_pr_head(
        runtime,
        spec,
        run,
        wt_path=wt,
        local_head_sha=live_head,
        paused_remote_branch_sha=paused_remote_sha,
        paused_pr_head_sha=paused_pr_head_sha,
        prev_head_sha=prev_head_sha,
        fetch=True,
    )
    existing_pr, remote_err = remote_check.pr, remote_check.error
    if remote_err is not None:
        invalidated = runtime.store.update_run(run.model_copy(update={"boundary_approval": None}))
        runtime.record_step(
            invalidated.id,
            invalidated.autofix_round,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            remote_err,
        )
        return runtime.pause_cb(spec, invalidated, remote_err, handoff_stage=h_stage)
    if existing_pr is not None and existing_pr.state == PullRequestState.MERGED:
        return merge_queue.record_external_merge(spec, run, existing_pr)

    superseded_origin_sha = remote_check.superseded_origin_sha

    # Older pauses lack substage evidence. Repeat Dispatch when profiles differ
    # rather than allowing an unverified FULL run to skip straight to Converge.
    interrupted_stage = pause_payload.get("interrupted_stage")
    resume_full_dispatch = run.stage == RunStage.FULL and (
        interrupted_stage == "dispatch"
        or (interrupted_stage is None and not _full_profiles_match(runtime, spec))
    )
    initial_round = run.autofix_round
    if run.stage == RunStage.DISPATCH or resume_full_dispatch:
        d_cmd = runtime.resolve_verify_cmd(spec, stage="dispatch")
        conv_cfg = ConvergenceConfig(
            stage="dispatch",
            handoff_stage=h_stage,
            max_autofix_rounds=runtime.config.max_dispatch_autofix_rounds,
            verify_cmd=d_cmd,
            coding_runner=runtime.runner,
            review_runner=runtime.review_runner,
            sync_pr=False,
            check_remote_ci=False,
            force_push=False,
            force_push_expected_sha=superseded_origin_sha,
            commit_round0=False,
            skip_review=False,
            post_review_comments=False,
            commit_scope="dispatch",
        )
        out = convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            initial_pr=existing_pr,
            initial_round=run.autofix_round,
            initial_prev_head_sha=prev_head_sha,
            initial_frozen_ledger=frozen_ledger,
            stop_event=stop_event,
        )
        if not out.passed:
            return out.run
        if not resume_full_dispatch:
            return _finalize_dispatch_handoff(
                runtime,
                coding_executor,
                spec=spec,
                wt=wt,
                out=out,
                d_cmd=d_cmd,
            )
        # Start the second pass with a fresh review ledger, as in run_full_stage.
        run, base_sha, initial_round = out.run, out.base_sha, out.round_num
        prev_head_sha, frozen_ledger = None, []

    # RunStage.FULL or RunStage.CONVERGE
    c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    coding_runner = runtime.converge_runner
    review_runner = runtime.converge_review_runner
    commit_scope = "converge" if run.stage == RunStage.CONVERGE or resume_full_dispatch else "full"
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        verify_cmd=c_cmd,
        coding_runner=coding_runner,
        review_runner=review_runner,
        sync_pr=True,
        check_remote_ci=True,
        force_push=False,
        force_push_expected_sha=superseded_origin_sha,
        commit_round0=False,
        skip_review=False,
        post_review_comments=True,
        commit_scope=commit_scope,
    )
    out = convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt,
        base_sha=base_sha,
        cfg=conv_cfg,
        active_lessons=lessons,
        immutability_guard=guard,
        initial_pr=existing_pr,
        initial_round=initial_round,
        initial_prev_head_sha=prev_head_sha,
        initial_frozen_ledger=frozen_ledger,
        stop_event=stop_event,
    )
    if not out.passed:
        return out.run
    if out.external_merge_pr is not None:
        return merge_queue.record_external_merge(spec, out.run, out.external_merge_pr)

    assert out.pr is not None
    return land_or_gate_with_drift_autofix(
        runtime,
        convergence,
        merge_queue,
        spec=spec,
        run=out.run,
        pr=out.pr,
        worktree_path=wt,
        base_sha=out.base_sha,
        round_num=out.round_num,
        verify_cmd=c_cmd,
        active_lessons=lessons,
        immutability_guard=guard,
        no_force_push=True,
        stop_event=stop_event,
    )
