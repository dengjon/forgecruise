"""Stage 1 (Dispatch) and Single-Host Full execution runners."""

from __future__ import annotations

import threading

from forgecruise.engine._coding import CodingExecutor
from forgecruise.engine._converge_stage import run_converge_stage
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import (
    _excerpt,
    build_pr_report_context,
    collect_run_pr_evidence,
)
from forgecruise.engine._lifecycle import open_pr_and_build_handoff, prepare_coding_execution
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.models import (
    HandoffStage,
    Lesson,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    StepKind,
    StepStatus,
    utc_now_iso,
)

__all__ = ["run_converge_stage", "run_dispatch_stage", "run_full_stage"]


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

    run = out.run
    head_sha = out.head_sha
    (
        review_rounds,
        review_summary,
        _blocking_count,
        non_blocking_count,
        verify_duration_ms,
        verify_summary,
    ) = collect_run_pr_evidence(runtime.store, run.id)
    dispatch_pr_ctx = build_pr_report_context(
        runtime.config,
        spec,
        run=run,
        stage="dispatch",
        branch_name=run.branch_name,
        base_sha=out.base_sha,
        head_sha=head_sha,
        changed_files=run.changed_files,
        diff_text=out.diff_text,
        path_boundary_passed=True,
        path_boundary_summary=f"Path boundary check clean ({len(run.changed_files)} file(s))",
        review_status="passed",
        review_summary=review_summary,
        review_rounds=review_rounds,
        review_blocking_count=0,
        review_non_blocking_count=non_blocking_count,
        review_label="Dispatch Independent Review",
        verify_cmd=d_cmd,
        verify_status="local_passed",
        verify_exit_code=0,
        verify_duration_ms=(
            verify_duration_ms if verify_duration_ms is not None else run.verify_ms
        ),
        verify_summary=verify_summary or f"Local verification passed ({d_cmd})",
        remote_ci_status="pending",
        coding_notes=coding_executor.get_coding_notes(run.id),
        dispatch_rounds=out.round_num,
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
            pr_context=dispatch_pr_ctx,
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
    d_rev_prof = runtime.resolve_review_profile(stage="dispatch", spec=spec)
    c_rev_prof = runtime.resolve_review_profile(stage="converge", spec=spec)
    d_code_prof = runtime.resolve_coding_model_effort(spec, stage="dispatch")
    c_code_prof = runtime.resolve_coding_model_effort(spec, stage="converge")
    profiles_match = (
        d_cmd == c_cmd
        and d_rev_prof == c_rev_prof
        and d_code_prof == c_code_prof
        and runtime.converge_runner is runtime.runner
        and runtime.converge_review_runner is runtime.review_runner
    )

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
