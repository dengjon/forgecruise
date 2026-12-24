"""Control-plane lifecycle operations (poll, claim, retry, abort, review/handoff primitives)."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Collection
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import WorkerRole
from forgecruise.engine._convergence_ops import build_pr_report_context
from forgecruise.engine._helpers import (
    PathBoundaryViolationError,
    _matches_owner,
    _normalize_worker_role,
)
from forgecruise.engine._lifecycle import open_pr_and_build_handoff
from forgecruise.engine._planner_rules import plan_matches_latest_run
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import (
    RESUME_AFTER_BOUNDARY_APPROVAL,
    WorkPlan,
    WorkPlanner,
)
from forgecruise.handoff import HandoffError
from forgecruise.models import (
    CheckStatus,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestState,
    ReviewFinding,
    ReviewMode,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepStatus,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner
from forgecruise.workspace import resolve_subprocess_stop_event

_TERMINAL_OR_DRAFT = frozenset({SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT})


def run_review_worktree(
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    spec: SpecContract,
    worktree_path: Path,
    *,
    base_sha: str | None = None,
    round_num: int = 0,
    run_id: str | None = None,
    runner: AgentRunner | None = None,
    prev_head_sha: str | None = None,
    prior_findings: list[ReviewFinding] | None = None,
    review_mode: ReviewMode | None = None,
) -> ReviewResult:
    base = base_sha or runtime.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
    head = runtime.sandbox.get_head_sha(worktree_path)
    diff = runtime.sandbox.get_diff(worktree_path, base)
    boundary = runtime.sandbox.check_path_boundaries(worktree_path, base, spec)
    pol = runtime.config.review_policy
    eff_round = round_num
    if review_mode == ReviewMode.FULL:
        pol = pol.model_copy(
            update={"scope_policy": ReviewScopePolicy.FULL, "shard_large_diffs": False}
        )
    elif review_mode == ReviewMode.DELTA_VERIFY:
        pol = pol.model_copy(update={"scope_policy": ReviewScopePolicy.FROZEN_DELTA})
        if prev_head_sha is not None and eff_round < 1:
            eff_round = 1
    elif review_mode == ReviewMode.SHARD:
        pol = pol.model_copy(update={"shard_large_diffs": True})
    return convergence.run_convergent_review(
        run_id=run_id or f"review-{uuid4().hex[:8]}",
        spec=spec,
        worktree_path=worktree_path,
        base_sha=base,
        head_sha=head,
        round_num=eff_round,
        diff_text=diff,
        changed_files=boundary.changed_files,
        stage="dispatch",
        prev_head_sha=prev_head_sha,
        prior_findings=prior_findings,
        runner=runner,
        policy=pol,
        review_mode=review_mode,
        boundary_check=boundary,
    )


def run_handoff_worktree(
    runtime: EngineRuntime,
    spec: SpecContract,
    worktree_path: Path,
    *,
    base_sha: str | None = None,
    branch_name: str | None = None,
    commit_message: str | None = None,
    coding_ms: int = 0,
    local_review_ms: int = 0,
    dispatch_rounds: int = 0,
    lessons_used: list[str] | None = None,
    ade_provider: str | None = None,
    ade_workspace_ref: str | None = None,
    ade_session_ref: str | None = None,
    reviewed_head_sha: str | None = None,
    review_profile: str | None = None,
    verify_profile: str | None = None,
) -> HandoffEnvelope:
    base = base_sha or runtime.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
    boundary = runtime.sandbox.check_path_boundaries(worktree_path, base, spec)
    if not boundary.passed:
        raise PathBoundaryViolationError(boundary)
    msg = commit_message or f"{spec.kind.value}: {spec.title} ({spec.id})"
    head = runtime.sandbox.commit_all(worktree_path, msg)
    resolved_branch = branch_name or f"fc/{spec.id}-{spec.slug}"
    diff_text = runtime.sandbox.get_diff(worktree_path, base)
    local_review_passed = bool(reviewed_head_sha and reviewed_head_sha.strip() == head)
    handoff_pr_ctx = build_pr_report_context(
        runtime,
        spec=spec,
        branch_name=resolved_branch,
        base_sha=base,
        head_sha=head,
        diff_text=diff_text,
        changed_files=boundary.changed_files,
        path_boundary_passed=True,
        stage="handoff",
        verify_cmd=runtime.resolve_verify_cmd(spec, stage="dispatch"),
        verify_mode="worktree",
        verify_status="pending",
        remote_ci_status="pending",
        review_status="dispatch_passed" if local_review_passed else "pending",
        review_rounds=(dispatch_rounds + 1) if local_review_passed else 0,
        autofix_rounds=dispatch_rounds,
        lessons_used_in_coding=lessons_used or [],
    )
    env, _pr = open_pr_and_build_handoff(
        runtime,
        spec=spec,
        worktree_path=worktree_path,
        branch_name=resolved_branch,
        head_sha=head,
        coding_ms=coding_ms,
        local_review_ms=local_review_ms,
        dispatch_rounds=dispatch_rounds,
        lessons_used=lessons_used or [],
        ade_provider=ade_provider,
        ade_workspace_ref=ade_workspace_ref,
        ade_session_ref=ade_session_ref,
        reviewed_head_sha=reviewed_head_sha,
        review_profile=review_profile,
        verify_profile=verify_profile,
        publish_state=True,
        pr_report_ctx=handoff_pr_ctx,
    )
    return env


def run_poll_approved_prs(
    runtime: EngineRuntime,
    merge_queue: MergeQueue,
    *,
    spec_id: str | None = None,
    exclude_spec_ids: Collection[str] | None = None,
    worker_role: WorkerRole | str | None = None,
    owner_filter: str | None = None,
) -> list[RunRecord]:
    role = _normalize_worker_role(worker_role, runtime.config.worker_role)
    if role not in {WorkerRole.ALL, WorkerRole.CONVERGE}:
        return []
    owner = (
        owner_filter.strip() or None if owner_filter is not None else runtime.config.owner_filter
    )
    norm_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None
    excluded = {item.strip().upper() for item in (exclude_spec_ids or ()) if item.strip()}
    specs = runtime.sync_specs()
    by_id = {s.id: s for s in specs}
    processed: list[RunRecord] = []

    for spec in specs:
        if (
            (norm_id and spec.id != norm_id)
            or spec.id in excluded
            or not _matches_owner(spec, owner)
            or spec.archived
            or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
        ):
            continue
        latest = runtime.store.get_latest_run_for_spec(spec.id)
        if latest is None or latest.phase != RunPhase.NEEDS_HUMAN:
            continue
        awaiting = latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        if latest.pr_number is None and (spec.is_promotion or not awaiting):
            continue
        pr = runtime.safe_get_pull_request(
            branch_name=latest.branch_name,
            pr_number=latest.pr_number,
            spec_id=spec.id,
            run_id=latest.id,
        )
        if pr is None:
            continue
        reason = validate_pr_branch_identity(spec, latest.branch_name, pr)
        if reason:
            if latest.status_reason != reason:
                processed.append(runtime.pause_cb(spec, latest, reason))
        elif pr.state == PullRequestState.MERGED:
            processed.append(merge_queue.record_external_merge(spec, latest, pr))
        elif (
            awaiting
            and runtime.are_dependencies_merged(spec, by_id)
            and runtime.is_pr_ready_to_merge(spec.target_branch, pr)
        ):
            out = merge_queue.land(spec, latest, pr, allow_drift_autofix=False)
            if (
                out.merged
                or out.run.phase != latest.phase
                or out.run.needs_human_gate != latest.needs_human_gate
            ):
                processed.append(out.run)
    return processed


def _allow_resumable_needs_human(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    stage: RunStage,
    plan: WorkPlan | None,
    latest: RunRecord | None,
) -> bool:
    if (
        plan is not None
        and plan.spec.id == spec.id
        and plan.stage == stage
        and plan_matches_latest_run(plan, latest)
    ):
        return plan.allow_resumable_needs_human
    if stage != RunStage.CONVERGE or spec.is_promotion:
        return False
    if latest is None or latest.phase != RunPhase.NEEDS_HUMAN:
        return False
    if latest.pr_number is not None and latest.head_sha:
        pr = runtime.safe_get_pull_request(
            branch_name=latest.branch_name,
            pr_number=latest.pr_number,
            spec_id=spec.id,
            run_id=latest.id,
        )
        if pr is not None and validate_pr_branch_identity(spec, latest.branch_name, pr):
            return False
        if pr is not None and pr.state == PullRequestState.OPEN:
            live = runtime.resolve_live_pr_head_sha(latest.branch_name, pr)
            if live and live != latest.head_sha:
                return True
    env = runtime.read_handoff_envelopes(pull_first=False).get(spec.id.upper())
    return bool(
        env is not None
        and env.state == HandoffState.READY_FOR_CONVERGE
        and not (latest.head_sha and env.head_sha and latest.head_sha == env.head_sha)
    )


def run_claim_spec(
    runtime: EngineRuntime,
    planner: WorkPlanner,
    claim_lock: threading.Lock,
    spec: SpecContract,
    *,
    stage: RunStage = RunStage.FULL,
    plan: WorkPlan | None = None,
    promotion: Any | None = None,
) -> tuple[RunRecord, list[Lesson]] | None:
    host_id = runtime.config.resolved_host_id()
    candidate_plan = plan if plan is not None else planner.get_cached_plan(spec.id)
    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if (
        candidate_plan is not None
        and candidate_plan.action == RESUME_AFTER_BOUNDARY_APPROVAL
        and candidate_plan.spec.id == spec.id
        and plan_matches_latest_run(candidate_plan, latest)
    ):
        from forgecruise.engine._boundary_resume import claim_boundary_resume_run

        return claim_boundary_resume_run(
            runtime,
            promotion,
            planner,
            claim_lock,
            spec,
            plan=candidate_plan,
        )

    if spec.is_promotion:
        if not spec.promote_from:
            raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")
        eff_stage, phase, branch = RunStage.CONVERGE, RunPhase.VERIFYING, spec.promote_from
        max_rounds = runtime.config.max_autofix_rounds if runtime.config.promotion_autofix else 0
        lessons: list[Lesson] = []
        lesson_ids: list[str] = []
    else:
        eff_stage, branch = stage, f"fc/{spec.id}-{spec.slug}"
        lessons = runtime.lesson_provider(spec)
        lesson_ids = [item.id for item in lessons]
        phase = RunPhase.IN_REVIEW if eff_stage == RunStage.CONVERGE else RunPhase.CODING
        max_rounds = (
            runtime.config.max_dispatch_autofix_rounds
            if eff_stage == RunStage.DISPATCH
            else runtime.config.max_autofix_rounds
        )

    valid_plan = (
        candidate_plan
        if (
            candidate_plan is not None
            and candidate_plan.spec.id == spec.id
            and candidate_plan.stage == eff_stage
            and plan_matches_latest_run(candidate_plan, latest)
        )
        else None
    )
    allow_resume = _allow_resumable_needs_human(
        runtime, spec, stage=eff_stage, plan=valid_plan, latest=latest
    )
    planner.invalidate_plan(spec.id)
    with claim_lock:
        run = runtime.store.claim_and_create_run(
            spec_id=spec.id,
            phase=phase,
            branch_name=branch,
            target_branch=spec.target_branch,
            max_autofix_rounds=max_rounds,
            lessons_used=lesson_ids,
            stage=eff_stage,
            executor_host=host_id,
            allow_resumable_needs_human=allow_resume,
        )
        if run is None:
            return None
    if valid_plan is not None:
        planner.bind_claimed_plan(run.id, valid_plan)

    runtime.sync_specs()
    runtime.store.append_event(
        "run.started",
        (
            f"Started promotion run {run.id} for {spec.id} ({branch} -> {spec.target_branch})."
            if spec.is_promotion
            else f"Started autonomous run {run.id} for {spec.id}."
        ),
        spec_id=spec.id,
        run_id=run.id,
        payload=(
            {"branch": branch, "target_branch": spec.target_branch, "promotion": True}
            if spec.is_promotion
            else {
                "stage": eff_stage.value,
                "branch": branch,
                "lessons": lesson_ids,
                "executor_host": host_id,
            }
        ),
    )
    return run, lessons


def dispatch_claimed_spec(
    engine: Any,
    spec: SpecContract,
    run: RunRecord,
    active_lessons: list[Lesson] | None = None,
    *,
    stop_event: threading.Event | None = None,
    worker_role: WorkerRole | str | None = None,
    plan: WorkPlan | None = None,
) -> RunRecord:
    """Route a claimed run to boundary resume, promotion, dispatch, converge, or full execution."""
    role = _normalize_worker_role(worker_role, engine.config.worker_role)
    p = plan if plan is not None else engine.planner.consume_claimed_plan(run.id)
    if p is not None and p.action == RESUME_AFTER_BOUNDARY_APPROVAL:
        from forgecruise.engine._boundary_resume import resume_after_boundary_approval

        return resume_after_boundary_approval(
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
        promo_run: RunRecord = engine.execute_promotion(
            spec, claimed_run=run, stop_event=stop_event
        )
        return promo_run
    if run.stage == RunStage.DISPATCH:
        disp_run: RunRecord = engine.dispatch_spec(
            spec, claimed_run=run, active_lessons=active_lessons, stop_event=stop_event
        )
        return disp_run
    if run.stage == RunStage.CONVERGE:
        resume_sha = p.resume_verified_head_sha if p and p.stage == run.stage else None
        conv_run: RunRecord = engine.converge_spec(
            spec,
            handoff=p.handoff if p else None,
            pr=p.pr if p else None,
            worker_role=role,
            claimed_run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
            resume_verified_head_sha=resume_sha,
        )
        return conv_run
    full_run: RunRecord = engine.execute_spec(
        spec,
        worker_role=role,
        claimed_run=run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )
    return full_run


def run_approve_pr(
    runtime: EngineRuntime,
    merge_queue: MergeQueue,
    spec_id: str,
    *,
    approver: str = "engineer",
    expected_run_id: str | None = None,
    expected_head_sha: str | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    spec = runtime.spec_store.get_spec(spec_id)
    run = runtime.store.get_latest_run_for_spec(spec.id)
    if run is None or run.pr_number is None:
        raise ValueError(f"Spec {spec.id} does not have an open Pull Request to approve")
    if expected_run_id is not None and run.id != expected_run_id:
        raise ValueError(f"Expected run {expected_run_id}, found {run.id}")
    if (
        run.phase != RunPhase.NEEDS_HUMAN
        or run.needs_human_gate != NeedsHumanGate.AWAITING_PR_APPROVAL
    ):
        raise ValueError(f"Run {run.id} is not awaiting PR approval")
    pinned_sha = (expected_head_sha or "").strip() or (run.head_sha or "").strip()
    if run.head_sha and pinned_sha != run.head_sha.strip():
        raise ValueError("Expected head_sha differs from reviewed head_sha")
    live_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name, pr_number=run.pr_number, spec_id=spec.id, run_id=run.id
    )
    if live_pr is None or live_pr.number != run.pr_number or live_pr.state != PullRequestState.OPEN:
        raise ValueError(f"Cannot confirm open PR #{run.pr_number}")
    reason = validate_pr_branch_identity(spec, run.branch_name, live_pr)
    if reason:
        runtime.pause_cb(spec, run, reason)
        raise ValueError(reason)
    if pinned_sha and runtime.resolve_live_pr_head_sha(run.branch_name, live_pr) != pinned_sha:
        reason = f"PR #{run.pr_number} live head_sha differs from reviewed head_sha {pinned_sha}"
        runtime.pause_cb(spec, run, reason)
        raise ValueError(reason)

    immediate = resolve_subprocess_stop_event(stop_event)
    if immediate is not None and immediate.is_set():
        raise ValueError("Approval cancelled")
    if reason := runtime.approval_error(spec, run):
        runtime.pause_cb(spec, run, reason)
        raise ValueError(reason)
    if immediate is not None and immediate.is_set():
        raise ValueError("Approval cancelled")
    pr = runtime.host.approve_pull_request(pr_number=run.pr_number, approver=approver)
    if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
        return runtime.pause_cb(spec, run, reason)
    run = runtime.store.update_run(run.model_copy(update={"pr_approved": pr.approved}))
    runtime.store.append_event(
        "pr.approved",
        f"PR #{pr.number} for {spec.id} approved by {approver}.",
        spec_id=spec.id,
        run_id=run.id,
    )
    if (
        run.phase == RunPhase.NEEDS_HUMAN
        and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        and pr.approved
        and pr.checks_status == CheckStatus.PASSED
        and pr.mergeable
    ):
        return merge_queue.land(
            spec,
            run,
            pr,
            allow_drift_autofix=False,
            pause_on_drift=True,
            stop_event=stop_event,
        ).run
    return run


def run_retry_spec(runtime: EngineRuntime, spec_id: str) -> SpecContract:
    spec = runtime.spec_store.get_spec(spec_id)
    if spec.archived or spec.status in _TERMINAL_OR_DRAFT:
        raise ValueError(
            f"Cannot retry Spec {spec.id} in terminal/draft state "
            f"(status={spec.status.value}, archived={spec.archived})."
        )
    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if latest is not None and latest.phase == RunPhase.MERGED:
        raise ValueError(f"Cannot retry Spec {spec.id}: latest run {latest.id} is already merged.")
    if latest is not None and latest.phase in {RunPhase.NEEDS_HUMAN, RunPhase.HANDED_OFF}:
        if latest.worktree_path:
            runtime.sandbox.cleanup_worktree(Path(latest.worktree_path))
        runtime.store.update_run(
            latest.model_copy(
                update={
                    "phase": RunPhase.ABORTED,
                    "status_reason": "Superseded by human retry.",
                    "finished_at": utc_now_iso(),
                }
            )
        )
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        with contextlib.suppress(HandoffError):
            runtime.handoff_channel.clear_envelope(runtime.channel_project_id(), spec.id)
    updated = (
        runtime.spec_store.set_status(spec.id, SpecStatus.READY)
        if spec.status != SpecStatus.READY
        else spec
    )
    runtime.sync_specs()
    runtime.store.append_event(
        "spec.retried", f"Reset {spec.id} to ready for retry.", spec_id=spec.id
    )
    return updated


def run_abort_spec(runtime: EngineRuntime, spec_id: str) -> SpecContract:
    spec = runtime.spec_store.get_spec(spec_id)
    if spec.archived or spec.status in _TERMINAL_OR_DRAFT:
        raise ValueError(
            f"Cannot abort Spec {spec.id} in terminal/draft state "
            f"(status={spec.status.value}, archived={spec.archived})."
        )
    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if latest is not None and latest.phase == RunPhase.MERGED:
        raise ValueError(f"Cannot abort Spec {spec.id}: latest run {latest.id} is already merged.")
    if latest is not None and latest.phase not in {RunPhase.MERGED, RunPhase.ABORTED}:
        if latest.worktree_path:
            runtime.sandbox.cleanup_worktree(Path(latest.worktree_path))
        runtime.store.update_run(
            latest.model_copy(
                update={
                    "phase": RunPhase.ABORTED,
                    "status_reason": "Aborted by engineer.",
                    "finished_at": utc_now_iso(),
                }
            )
        )
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        with contextlib.suppress(HandoffError):
            runtime.handoff_channel.clear_envelope(runtime.channel_project_id(), spec.id)
    updated = runtime.spec_store.set_status(spec.id, SpecStatus.CLOSED)
    runtime.sync_specs()
    runtime.store.append_event(
        "run.aborted",
        f"Aborted execution and closed {spec.id}.",
        spec_id=spec.id,
        run_id=latest.id if latest else None,
    )
    return updated


def reconcile_worker_exception(
    runtime: EngineRuntime, spec: SpecContract, run: RunRecord, exc: Exception
) -> RunRecord:
    err_msg = f"Worker failed unexpectedly on {spec.id} ({run.id}): {exc}"
    now = utc_now_iso()
    with contextlib.suppress(Exception):
        for step in runtime.store.list_steps(run.id):
            if step.status == StepStatus.RUNNING:
                runtime.finish_step(step, StepStatus.FAILED, f"{step.summary} (aborted: {exc})")
    latest = runtime.store.get_run(run.id) or run
    if not latest.phase.is_transient:
        return latest
    h_stage = HandoffStage.DISPATCH if latest.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
    return runtime.pause_cb(
        spec, latest.model_copy(update={"finished_at": now}), err_msg, handoff_stage=h_stage
    )
