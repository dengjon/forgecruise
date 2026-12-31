"""Stage 2 Converge execution runner."""

from __future__ import annotations

import contextlib
import threading

from forgecruise.config import WorkerRole
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._conflict_resolve import (
    has_committed_conflict_resolution,
    is_conflict_auto_resolve_eligible,
    probe_pinned_conflict,
    resolve_merge_conflict,
)
from forgecruise.engine._convergence_ops import poll_pr_for_head_sha
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import VerifyProfileError, _normalize_worker_role
from forgecruise.engine._lifecycle import init_converge_run
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import can_skip_initial_local_checks
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.harness.lessons import select_lessons_within_budget
from forgecruise.models import (
    ControlIntentKind,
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
from forgecruise.research.seed import is_seeded_spec_admissible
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
    if (
        spec.research is not None
        and not spec.is_promotion
        and runtime.config.research_policy.enabled
        and runtime.research_lane is not None
    ):
        return runtime.research_lane.execute_research_spec(
            spec, claimed_run=claimed_run, stop_event=stop_event
        )
    if runtime.is_research_managed(spec.id, spec):
        raise ValueError(
            f"Spec {spec.id} is research-managed and cannot enter ordinary converge execution."
        )
    if spec.seed_binding is not None and not is_seeded_spec_admissible(
        spec, runtime.store, project_id=runtime.project_id
    ):
        raise ValueError(
            f"Seeded Spec {spec.id} is not admissible for ordinary converge execution."
        )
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
    raw_lessons = (
        list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    )
    lp = runtime.config.lesson_policy
    lessons = select_lessons_within_budget(
        raw_lessons,
        max_lessons=lp.max_injected_lessons,
        max_bytes=lp.max_injected_bytes,
    )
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
    if policy_err := runtime.branch_policy_error(spec):
        return runtime.pause_cb(spec, run, policy_err, handoff_stage=HandoffStage.CONVERGE)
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

    if (
        existing_pr is not None
        and existing_pr.state == PullRequestState.OPEN
        and existing_pr.head_sha
        and existing_pr.head_sha != head_sha
    ):
        polled, _failed = poll_pr_for_head_sha(
            runtime,
            spec=spec,
            run=run,
            current_pr=existing_pr,
            expected_head_sha=head_sha,
            attempts=3,
            sleep_sec=0.25,
        )
        if polled is not None:
            existing_pr = polled
            if existing_pr.state == PullRequestState.MERGED:
                return merge_queue.record_external_merge(spec, run, existing_pr)

    pr_head_synced = existing_pr is not None and (
        not existing_pr.head_sha or existing_pr.head_sha == head_sha
    )
    verified = (
        resume_verified_head_sha is not None
        and head_sha == resume_verified_head_sha
        and existing_pr is not None
        and existing_pr.state == PullRequestState.OPEN
        and existing_pr.mergeable
        and pr_head_synced
        and runtime.resolve_live_pr_head_sha(branch, existing_pr) == resume_verified_head_sha
    )
    skip_review = bool(spec.is_promotion and not spec.integration_review)
    council_plan = runtime.resolve_council_plan(
        spec,
        stage="converge",
        review_runner=runtime.converge_review_runner,
        skip_review=skip_review,
    )
    # Pin the same image for proof comparison and recording on this run. A later
    # tag change must invalidate approval, never relabel a skipped execution.
    executor = runtime.verify_executor()
    reused_identity = None
    if verified and executor is not None and executor.mode.value == "docker_run":
        reused_identity = executor.runtime_identity()
        if not reused_identity:
            verified = False
    if verified and runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
    ):
        verified = False
    try:
        expected_verify_profile = runtime.resolve_verify_profile(
            spec, stage="converge", verified_identity=reused_identity
        )
        expected_fp = runtime.verification_fingerprint(
            spec,
            head_sha,
            stage="converge",
            council_plan=council_plan,
            verified_identity=reused_identity,
        )
        c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE)
    if verified and not runtime.verify_executor_allows_same_host_reuse():
        verified = False
    if verified and resolved_handoff is not None:
        expected_review_profile = runtime.resolve_review_profile(stage="converge", spec=spec)
        if (
            not runtime.verify_executor_allows_reuse(source_host=resolved_handoff.executor_host)
            or (resolved_handoff.spec_sha and resolved_handoff.spec_sha != spec_sha)
            or resolved_handoff.verify_profile != expected_verify_profile
            or (
                resolved_handoff.review_profile is not None
                and resolved_handoff.review_profile != expected_review_profile
            )
        ):
            verified = False
    if verified:
        conv_events = [
            ev
            for ev in runtime.store.list_events_by_types(["spec.converted"])
            if ev.spec_id == spec.id
        ]
        if any(
            isinstance(ev.payload, dict) and ev.payload.get("invalidated_head_sha") == head_sha
            for ev in conv_events
        ):
            verified = False
    if verified:
        prior_runs = [
            candidate
            for candidate in runtime.store.list_runs(spec_id=spec.id)
            if candidate.id != run.id and candidate.branch_name == branch
        ]
        source_run = prior_runs[0] if prior_runs else None
        if council_plan.is_blocking:
            run_self_verified = (
                claimed_run is not None
                and runtime.store.verification_matches(run.id, expected_fp)
                and can_skip_initial_local_checks(
                    runtime,
                    spec=spec,
                    run_id=run.id,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    stage="converge",
                    skip_review=skip_review,
                    council_plan=council_plan,
                    has_verified_unified_evidence=True,
                )
            )
            source_verified = (
                source_run is not None
                and source_run.head_sha == head_sha
                and runtime.verify_executor_allows_reuse(source_host=source_run.executor_host)
                and runtime.store.verification_matches(source_run.id, expected_fp)
                and can_skip_initial_local_checks(
                    runtime,
                    spec=spec,
                    run_id=source_run.id,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    stage="converge",
                    skip_review=skip_review,
                    council_plan=council_plan,
                    has_verified_unified_evidence=True,
                )
                and can_skip_initial_local_checks(
                    runtime,
                    spec=spec,
                    run_id=run.id,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    stage="converge",
                    skip_review=skip_review,
                    council_plan=council_plan,
                    has_verified_unified_evidence=False,
                )
            )
            if not (run_self_verified or source_verified):
                verified = False
        else:
            source_ok = source_run is None or can_skip_initial_local_checks(
                runtime,
                spec=spec,
                run_id=source_run.id,
                head_sha=head_sha,
                base_sha=base_sha,
                stage="converge",
                skip_review=skip_review,
                council_plan=council_plan,
            )
            run_ok = can_skip_initial_local_checks(
                runtime,
                spec=spec,
                run_id=run.id,
                head_sha=head_sha,
                base_sha=base_sha,
                stage="converge",
                skip_review=skip_review,
                council_plan=council_plan,
            )
            if not (source_ok and run_ok):
                verified = False
            elif source_run is not None or claimed_run is not None:
                run_self_verified = claimed_run is not None and runtime.store.verification_matches(
                    run.id, expected_fp
                )
                source_verified = (
                    source_run is not None
                    and source_run.head_sha == head_sha
                    and runtime.verify_executor_allows_reuse(source_host=source_run.executor_host)
                    and runtime.store.verification_matches(source_run.id, expected_fp)
                )
                if not (run_self_verified or source_verified):
                    verified = False
            else:
                try:
                    dispatch_vprof = runtime.resolve_verify_profile(spec, stage="dispatch")
                    converge_vprof = runtime.resolve_verify_profile(spec, stage="converge")
                except VerifyProfileError as exc:
                    return runtime.pause_cb(
                        spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE
                    )
                if dispatch_vprof != converge_vprof or (
                    resolved_handoff is None
                    and not runtime.verify_executor_allows_reuse(source_host=None)
                ):
                    verified = False

    force_push = not has_committed_conflict_resolution(runtime, spec_id=spec.id, branch_name=branch)
    sync_after_local = False
    conflict_reentry = False
    initial_prev_head: str | None = None
    initial_pr = existing_pr

    if (
        existing_pr is not None
        and existing_pr.state == PullRequestState.OPEN
        and pr_head_synced
        and not existing_pr.mergeable
    ):
        if not is_conflict_auto_resolve_eligible(runtime.config, spec, eval_spec=spec):
            msg = f"PR #{existing_pr.number} has a Git merge conflict with {spec.target_branch}."
            return runtime.pause_cb(spec, run, msg, handoff_stage=HandoffStage.CONVERGE)
        probe = probe_pinned_conflict(
            runtime,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            fetch=False,
        )
        if probe.status != "conflict":
            detail = (
                "local merge-tree probe returned clean (preserving host mergeability gate)"
                if probe.status == "clean"
                else f"local merge-tree probe error: {probe.error}"
            )
            msg = (
                f"PR #{existing_pr.number} reported unmergeable with {spec.target_branch}, "
                f"but {detail}; pausing without invoking conflict resolver."
            )
            return runtime.pause_cb(spec, run, msg, handoff_stage=HandoffStage.CONVERGE)

        was_reviewed = bool(
            (resume_verified_head_sha is not None and resume_verified_head_sha == head_sha)
            or (resolved_handoff is not None and resolved_handoff.reviewed_head_sha == head_sha)
        )
        c_res = resolve_merge_conflict(
            runtime,
            spec=spec,
            eval_spec=spec,
            run=run,
            worktree_path=wt,
            target_sha=probe.target_sha,
            head_sha=head_sha,
            round_num=0,
            active_lessons=lessons,
            immutability_guard=guard,
            coding_runner=runtime.converge_runner,
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=stop_event,
        )
        if not c_res.resolved:
            return c_res.run
        run = c_res.run
        base_sha = c_res.base_sha
        head_sha = c_res.head_sha
        verified = False
        force_push = False
        sync_after_local = True
        conflict_reentry = True
        initial_prev_head = c_res.previous_head_sha if was_reviewed else None
        initial_pr = None

    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        verify_cmd=c_cmd,
        coding_runner=runtime.converge_runner,
        review_runner=runtime.converge_review_runner,
        sync_pr=True,
        sync_pr_after_local_checks=sync_after_local,
        check_remote_ci=True,
        force_push=force_push,
        expected_remote_sha=head_sha,
        commit_round0=False,
        skip_review=skip_review,
        skip_initial_local_checks=verified,
        reused_identity=reused_identity if verified else None,
        reused_verify_profile=expected_verify_profile if verified else None,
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
        initial_pr=initial_pr,
        initial_prev_head_sha=initial_prev_head,
        conflict_reentry_full_and_delta=conflict_reentry,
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
        no_force_push=not out.force_push,
        stop_event=stop_event,
    )
