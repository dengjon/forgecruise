"""Stage 2 Converge execution runner."""

from __future__ import annotations

import contextlib
import threading

from forgecruise.config import WorkerRole
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import _normalize_worker_role
from forgecruise.engine._lifecycle import init_converge_run
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import can_skip_initial_local_checks
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.models import (
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.workspace import WorkspaceError


def run_converge_stage(
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    *,
    spec: SpecContract,
    handoff: HandoffEnvelope | None = None,
    pr: PullRequestInfo | None = None,
    worker_role: WorkerRole | str | None = None,
    claimed_run: RunRecord | None = None,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
    resume_verified_head_sha: str | None = None,
) -> RunRecord:
    """Stage 2 Converge: checkout existing PR branch -> ConvergenceLoop -> `MergeQueue.land()`."""
    _normalize_worker_role(worker_role, runtime.config.worker_role)
    host_id = runtime.config.resolved_host_id()
    resolved_handoff = handoff
    if resolved_handoff is None and runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        with contextlib.suppress(HandoffError):
            resolved_handoff = runtime.handoff_channel.get_envelope(
                runtime.channel_project_id(), spec.id, pull_first=False
            )

    branch = (
        resolved_handoff.branch_name
        if resolved_handoff and resolved_handoff.branch_name
        else (claimed_run.branch_name if claimed_run else f"fc/{spec.id}-{spec.slug}")
    )
    guard = SpecImmutabilityGuard(runtime.spec_store, spec)
    spec_sha = compute_spec_sha(spec)
    lessons = list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    run = init_converge_run(
        runtime,
        spec=spec,
        branch_name=branch,
        executor_host=host_id,
        claimed_run=claimed_run,
        handoff=resolved_handoff,
        pr=pr,
        resolved_lessons=lessons,
    )

    if pr is not None and (error := validate_pr_branch_identity(spec, run.branch_name, pr)):
        return runtime.pause_cb(spec, run, error, handoff_stage=HandoffStage.CONVERGE)
    if resolved_handoff and resolved_handoff.spec_sha and resolved_handoff.spec_sha != spec_sha:
        reason = (
            f"Spec contract drift detected before converge for {spec.id}: "
            f"handoff spec_sha ({resolved_handoff.spec_sha[:12]}) != synced ({spec_sha[:12]})."
        )
        return runtime.pause_cb(spec, run, reason, handoff_stage=HandoffStage.CONVERGE)

    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        claim = HandoffEnvelope(
            project_id=runtime.project_id,
            spec_id=spec.id,
            spec_sha=spec_sha,
            owner=spec.owner,
            executor_host=host_id,
            stage=HandoffStage.CONVERGE,
            state=HandoffState.CONVERGING,
            branch_name=branch,
            pr_number=run.pr_number,
            pr_url=run.pr_url,
            head_sha=run.head_sha,
            reviewed_head_sha=resolved_handoff.reviewed_head_sha if resolved_handoff else None,
            review_profile=resolved_handoff.review_profile if resolved_handoff else None,
            verify_profile=resolved_handoff.verify_profile if resolved_handoff else None,
            dispatch_rounds=resolved_handoff.dispatch_rounds if resolved_handoff else 0,
            coding_ms=run.coding_ms,
            local_review_ms=resolved_handoff.local_review_ms if resolved_handoff else 0,
            lessons_used=list(run.lessons_used),
            ade_provider=run.ade_provider,
            ade_workspace_ref=run.ade_workspace_ref,
            ade_session_ref=run.coding_session_ref,
        )
        try:
            runtime.handoff_channel.claim_spec(
                claim,
                allow_same_host_reclaim=True,
                execution_id=run.id,
            )
        except ClaimConflictError:
            runtime.store.update_run(
                run.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Skipped converge due to concurrent claim.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
            raise

    runtime.fetch_target_origin()
    runtime.sync_local_target_branch_from_origin(spec.target_branch)
    try:
        wt, base_sha = runtime.sandbox.checkout_existing_branch(spec.id, branch, spec.target_branch)
    except WorkspaceError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE)

    head_sha = runtime.sandbox.get_head_sha(wt)
    meta = runtime.safe_get_worktree_metadata(wt)
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "worktree_path": str(wt),
                "base_sha": base_sha,
                "head_sha": head_sha,
                "ade_provider": run.ade_provider or meta.get("ade_provider"),
                "ade_workspace_ref": run.ade_workspace_ref or meta.get("ade_workspace_ref"),
                "coding_session_ref": run.coding_session_ref or meta.get("ade_session_ref"),
            }
        )
    )
    existing_pr = runtime.safe_get_pull_request(
        branch_name=branch,
        pr_number=pr.number if pr else run.pr_number,
        spec_id=spec.id,
        run_id=run.id,
    )
    if existing_pr is not None and (
        identity_error := validate_pr_branch_identity(spec, run.branch_name, existing_pr)
    ):
        return runtime.pause_cb(spec, run, identity_error, handoff_stage=HandoffStage.CONVERGE)
    if existing_pr is not None and existing_pr.state == PullRequestState.MERGED:
        return merge_queue.record_external_merge(spec, run, existing_pr)

    verified = (
        resume_verified_head_sha is not None
        and head_sha == resume_verified_head_sha
        and existing_pr is not None
        and existing_pr.state == PullRequestState.OPEN
        and runtime.resolve_live_pr_head_sha(branch, existing_pr) == resume_verified_head_sha
    )
    skip_review = bool(spec.is_promotion and not spec.integration_review)
    if verified and not can_skip_initial_local_checks(
        runtime,
        spec=spec,
        run_id=run.id,
        head_sha=head_sha,
        base_sha=base_sha,
        stage="converge",
        skip_review=skip_review,
    ):
        verified = False

    c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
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
        skip_initial_local_checks=verified,
        post_review_comments=True,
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
