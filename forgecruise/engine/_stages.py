"""Stage 1 (Dispatch) and Single-Host Full execution runners."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise.config import WorkerRole
from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._conflict_resolve import has_committed_conflict_resolution
from forgecruise.engine._converge_stage import run_converge_stage
from forgecruise.engine._convergence_ops import build_post_convergence_pr_context
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import _excerpt, _normalize_worker_role, elapsed_ms_since
from forgecruise.engine._lifecycle import open_pr_and_build_handoff, prepare_coding_execution
from forgecruise.engine._pr_guard import validate_pr_branch_identity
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
    SpecStatus,
    StepKind,
    StepOutcomeCode,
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
    expected_remote_sha: str | None = None,
) -> RunRecord:
    """Recheck path boundaries with grant, open PR, verify mergeability, and publish handoff."""
    run = out.run
    head_sha = out.head_sha
    spec_sha = compute_spec_sha(spec)
    recheck_t0 = time.monotonic()
    recheck = runtime.sandbox.check_path_boundaries(
        wt,
        out.base_sha,
        spec,
        grant=run.boundary_approval,
        expected_head_sha=head_sha,
        spec_sha=spec_sha,
    )
    if not recheck.passed:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            recheck.reason,
            duration_ms=elapsed_ms_since(recheck_t0),
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_measured=True,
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
    sync_t0 = time.monotonic()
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
            force_push=run.boundary_approval is None,
            expected_remote_sha=expected_remote_sha,
            pr_report_ctx=dispatch_pr_ctx,
        )
    except Exception as exc:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            f"Failed to open PR or prepare handoff: {exc}",
            duration_ms=elapsed_ms_since(sync_t0),
            output_excerpt=_excerpt(str(exc)),
            outcome_code=StepOutcomeCode.PR_SYNC_ERROR.value,
            duration_measured=True,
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
            duration_ms=elapsed_ms_since(sync_t0),
            diff_excerpt=_excerpt(out.diff_text),
            outcome_code=(
                StepOutcomeCode.PASSED.value
                if pr_info.mergeable
                else StepOutcomeCode.PR_MERGE_CONFLICT.value
            ),
            duration_measured=True,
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
    expected_remote_sha = runtime.git_ops.publication_baseline(f"fc/{spec.id}-{spec.slug}")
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
        expected_remote_sha=expected_remote_sha,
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
    expected_remote_sha = runtime.git_ops.publication_baseline(f"fc/{spec.id}-{spec.slug}")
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
            expected_remote_sha=expected_remote_sha,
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
            expected_remote_sha=expected_remote_sha,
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
    h_stage = HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
    try:
        live_spec = runtime.spec_store.get_spec(spec.id)
    except Exception as exc:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume boundary approval: failed to load Spec {spec.id}: {exc}",
            handoff_stage=h_stage,
        )
    if (
        live_spec.archived
        or live_spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT}
        or (live_spec.spec_review and not live_spec.spec_approved)
        or compute_spec_sha(live_spec) != compute_spec_sha(spec)
    ):
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume boundary approval for {spec.id}: Spec approval was revoked or "
            "contract changed after claim.",
            handoff_stage=h_stage,
        )
    try:
        runtime.validate_retained_worktree(run)
    except (ValueError, OSError, RuntimeError) as exc:
        return runtime.pause_cb(
            spec, run, f"Cannot resume boundary approval: {exc}", handoff_stage=h_stage
        )
    prev_head_sha = _lookup_paused_prev_head_sha(runtime, run)
    if live_spec.is_promotion:
        return promotion.resume_promotion_after_boundary_approval(
            live_spec,
            run,
            initial_prev_head_sha=prev_head_sha,
            stop_event=stop_event,
        )

    if not run.worktree_path or not run.base_sha:
        return runtime.pause_cb(
            live_spec,
            run,
            f"Cannot resume {live_spec.id} ({run.id}): missing retained worktree or base_sha.",
            handoff_stage=h_stage,
        )

    wt = Path(run.worktree_path)
    base_sha = run.base_sha
    guard = SpecImmutabilityGuard(runtime.spec_store, live_spec)
    lessons = list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    # A fetched tracking ref is not evidence that the owner approved that revision.
    # Check live PR metadata and the actual remote separately, then push fast-forward only.
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    baseline = next(
        (
            ev.payload
            for ev in reversed(events)
            if ev.payload.get("pause_revision") == run.pause_revision
            and "publication_remote_sha" in ev.payload
        ),
        {},
    )
    # A Dispatch ledger cannot establish Converge coverage. Its previous commit
    # still exposes test deletions absent from the cumulative diff.
    stage = "dispatch" if run.stage == RunStage.DISPATCH else "converge"
    fresh_review = run.stage == RunStage.FULL and baseline.get("review_stage") != stage
    prior_round = run.autofix_round - 1
    frozen_ledger = (
        build_issue_ledger(
            [
                item
                for item in runtime.store.list_findings(run.id, round_num=prior_round)
                if item.id.startswith(f"{run.id}-{stage}-r{prior_round}-")
            ]
        )
        if not fresh_review and prior_round >= 0 and prev_head_sha
        else []
    )
    existing_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name, pr_number=run.pr_number, spec_id=spec.id, run_id=run.id
    )
    remote_sha = None
    if runtime.should_check_remote_publication() and runtime.has_target_origin():
        ls_ok, ls_sha = runtime.ls_remote_branch_sha(run.branch_name)
        remote_sha = ls_sha if ls_ok else "unavailable"
    if (
        not baseline
        or remote_sha == "unavailable"
        or baseline.get("publication_remote_sha") == "unavailable"
        or baseline.get("publication_remote_sha") != remote_sha
        or baseline.get("publication_pr_number") != (existing_pr.number if existing_pr else None)
        or (
            existing_pr is not None
            and (
                existing_pr.state != PullRequestState.OPEN
                or validate_pr_branch_identity(spec, run.branch_name, existing_pr)
                or not existing_pr.head_sha
                or existing_pr.head_sha != baseline.get("publication_pr_sha")
                or (run.pr_number is not None and existing_pr.number != run.pr_number)
            )
        )
        or any(
            runtime.run_target_git(["merge-base", "--is-ancestor", sha, "HEAD"], cwd=wt).returncode
            for sha in (remote_sha, existing_pr.head_sha if existing_pr else None)
            if sha
        )
    ):
        return runtime.pause_cb(
            spec,
            run,
            "PR or remote branch drifted since the boundary pause. Retry before publishing.",
            handoff_stage=HandoffStage.DISPATCH
            if run.stage == RunStage.DISPATCH
            else HandoffStage.CONVERGE,
        )

    if run.stage == RunStage.DISPATCH:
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
        return _finalize_dispatch_handoff(
            runtime,
            coding_executor,
            spec=spec,
            wt=wt,
            out=out,
            d_cmd=d_cmd,
        )

    # RunStage.FULL or RunStage.CONVERGE
    post_conflict = has_committed_conflict_resolution(
        runtime, spec_id=spec.id, branch_name=run.branch_name
    )
    c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    coding_runner = runtime.converge_runner
    review_runner = runtime.converge_review_runner
    commit_scope = "converge" if run.stage == RunStage.CONVERGE else "full"
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        verify_cmd=c_cmd,
        coding_runner=coding_runner,
        review_runner=review_runner,
        sync_pr=True,
        force_push=False,
        sync_pr_after_local_checks=post_conflict,
        full_review_round=run.autofix_round if fresh_review else None,
        check_remote_ci=True,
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
        initial_round=run.autofix_round,
        initial_prev_head_sha=prev_head_sha,
        conflict_reentry_full_and_delta=post_conflict,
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
        no_force_push=True,
        immutability_guard=guard,
        stop_event=stop_event,
    )
