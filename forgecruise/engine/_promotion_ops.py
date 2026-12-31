"""Promotion envelope digest, merge-base hook, convergence landing, and boundary-resume helpers."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._conflict_resolve import (
    has_committed_conflict_resolution,
    is_conflict_auto_resolve_eligible,
    is_promotion_conflict_auto_resolve_enabled,
    probe_pinned_conflict,
    resolve_merge_conflict,
)
from forgecruise.engine._helpers import elapsed_ms_since
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import guard_final_audit_before_land
from forgecruise.engine._runtime import EngineRuntime, MergeConflictInfo
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.handoff import ClaimConflictError
from forgecruise.harness.lessons import select_lessons_within_budget
from forgecruise.models import (
    BaseSyncStrategy,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.review import build_issue_ledger
from forgecruise.workspace import WorkspaceError

if TYPE_CHECKING:
    from forgecruise.engine.promotion import PromotionCoordinator, PromotionEnvelope


def claim_promotion_handoff(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    source_branch: str,
    host_id: str,
    handoff_stage: HandoffStage,
    claimed_run: RunRecord | None,
) -> None:
    """Acquire `fc/state` claim for a Promotion Spec, aborting `claimed_run` on conflict."""
    if not runtime.handoff_enabled():
        return
    assert runtime.handoff_channel is not None
    claim = HandoffEnvelope(
        project_id=runtime.project_id,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        owner=spec.owner,
        executor_host=host_id,
        stage=handoff_stage,
        state=HandoffState.CONVERGING,
        branch_name=source_branch,
    )
    try:
        exec_id = claimed_run.id if claimed_run is not None else None
        runtime.handoff_channel.claim_spec(
            claim, allow_same_host_reclaim=True, execution_id=exec_id
        )
    except ClaimConflictError:
        if claimed_run is not None:
            upd = {
                "phase": RunPhase.ABORTED,
                "status_reason": "Skipped promotion due to concurrent fc/state claim.",
                "finished_at": utc_now_iso(),
            }
            runtime.store.update_run(claimed_run.model_copy(update=upd))
        raise


def validate_promotion_preconditions(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    *,
    source_branch: str,
    target_branch: str,
    handoff_stage: HandoffStage,
) -> RunRecord | None:
    """Enforce branch policy and branch mergeability before preparing a Promotion worktree."""
    if policy_err := runtime.branch_policy_error(spec):
        return runtime.pause_cb(spec, run, policy_err, handoff_stage=handoff_stage)
    merge_check_t0 = time.monotonic()
    try:
        mergeable, conflicts, ahead = runtime.sandbox.check_branch_mergeability(
            source_branch, target_branch
        )
    except WorkspaceError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=handoff_stage)
    if ahead == 0:
        zero_msg = (
            f"Promotion branch {source_branch!r} has 0 commits ahead of "
            f"{target_branch!r}; nothing to promote."
        )
        return runtime.pause_cb(spec, run, zero_msg, handoff_stage=handoff_stage)
    if not mergeable:
        if is_promotion_conflict_auto_resolve_enabled(runtime.config):
            return None
        files = ", ".join(conflicts) if conflicts else "(unresolved conflicts)"
        msg = (
            f"Promotion branch {source_branch!r} has merge conflicts with "
            f"{target_branch!r} in: {files}"
        )
        record_promotion_conflict_step(runtime, run.id, msg, merge_check_t0)
        return runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage)
    return None


def record_promotion_conflict_step(
    runtime: EngineRuntime,
    run_id: str,
    msg: str,
    started_mono: float,
    round_num: int = 0,
) -> None:
    """Record a measured `PR_SYNC` merge-conflict step for a Promotion Spec."""
    runtime.record_step(
        run_id,
        round_num,
        StepKind.PR_SYNC,
        StepStatus.FAILED,
        msg,
        duration_ms=elapsed_ms_since(started_mono),
        outcome_code=StepOutcomeCode.PR_MERGE_CONFLICT.value,
        duration_measured=True,
    )


def _invalidate_promotion_approvals(run: RunRecord) -> RunRecord:
    return run.model_copy(
        update={
            "boundary_approval": None,
            "pr_approved": False,
            "pause_revision": run.pause_revision + 1,
        }
    )


def resolve_promotion_audit_envelope(
    coordinator: PromotionEnvelope,
    spec: SpecContract,
    *,
    source_branch: str,
    target_branch: str,
    merge_base_sha: str,
    head_sha: str,
    target_sha: str,
) -> tuple[str, list[SpecContract], SpecContract, str]:
    """Resolve `audit_base_sha`, unpromoted members, envelope Spec, and ref-bound digest."""
    all_specs = coordinator.runtime.spec_store.list_specs(include_archived=True)
    audit_base_sha = merge_base_sha
    for p_head in coordinator._prior_promoted_source_heads(
        source_branch, target_branch, all_specs, target_sha=target_sha
    ):
        if (
            p_head != head_sha
            and coordinator._is_commit_ancestor(audit_base_sha, p_head)
            and coordinator._is_commit_ancestor(p_head, head_sha)
        ):
            audit_base_sha = p_head
    unpromoted, envelope_spec, promo_digest = coordinator.compute_promotion_envelope_and_digest(
        spec, source_sha=head_sha, target_sha=target_sha, audit_base_sha=audit_base_sha
    )
    return audit_base_sha, unpromoted, envelope_spec, promo_digest


def preflight_promotion_or_pause(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    wt_path: Path,
    *,
    target_sha: str,
    digest: str,
    envelope: SpecContract,
    handoff_stage: HandoffStage,
    round_num: int = 0,
    head_sha: str | None = None,
) -> RunRecord | None:
    """Fail fast on review-sensitive `trial_merge` target drift, recording `PR_SYNC` conflict."""
    preflight_t0 = time.monotonic()
    probe_run = run.model_copy(update={"head_sha": head_sha}) if head_sha is not None else run
    drift_res = runtime.preflight_promotion_target_drift(
        spec,
        probe_run,
        wt_path,
        target_sha=target_sha,
        digest=digest,
        envelope=envelope,
    )
    if isinstance(drift_res, MergeConflictInfo):
        if is_conflict_auto_resolve_eligible(runtime.config, spec, eval_spec=envelope):
            return None
        record_promotion_conflict_step(
            runtime, run.id, drift_res.reason, preflight_t0, round_num=round_num
        )
        return runtime.pause_cb(spec, run, drift_res.reason, handoff_stage=handoff_stage)
    if drift_res:
        record_promotion_conflict_step(
            runtime, run.id, drift_res, preflight_t0, round_num=round_num
        )
        return runtime.pause_cb(spec, run, drift_res, handoff_stage=handoff_stage)
    return None


def resolve_remote_branch_sha(runtime: EngineRuntime, branch: str) -> str | None:
    """Return lowercase SHA of `refs/remotes/origin/<branch>` if present, else `None`."""
    proc = runtime.run_target_git(
        ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"],
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().lower()
    return None


def lookup_paused_promote_from_remote_sha(runtime: EngineRuntime, run: RunRecord) -> str | None:
    """Return pinned `origin/<promote_from>` SHA from the matching Gate #2 pause event."""
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    for ev in reversed(events):
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if payload.get("pause_revision") != run.pause_revision:
            continue
        if payload.get("gate") != NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value:
            continue
        raw_remote = payload.get("promote_from_remote_sha")
        if isinstance(raw_remote, str) and raw_remote.strip():
            return raw_remote.strip().lower()
        break
    return None


def check_promotion_source_drift(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    wt_path: Path,
    worktree_head_sha: str,
    paused_remote_source_sha: str | None = None,
) -> str | None:
    """Detect external `promote_from` or `origin/<promote_from>` ref drift vs paused worktree."""
    if not spec.promote_from:
        return f"Promotion Spec {spec.id} is missing promote_from."
    normalized_head = worktree_head_sha.strip().lower()
    live_source_sha = runtime.resolve_target_branch_sha(spec.promote_from).strip().lower()
    if live_source_sha != normalized_head:
        # Allow local unpushed merge_base/Auto-Fix commits on promote_from when the live source
        # tip is strictly an ancestor of the paused local HEAD; reject any external drift.
        src_anc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", live_source_sha, normalized_head],
            cwd=wt_path,
            check=False,
        )
        if src_anc.returncode != 0:
            return (
                f"Promotion source branch {spec.promote_from!r} drifted "
                f"(expected {normalized_head}, live {live_source_sha})."
            )

    live_remote_sha = resolve_remote_branch_sha(runtime, spec.promote_from)
    if paused_remote_source_sha is not None:
        pinned_remote = paused_remote_source_sha.strip().lower()
        if live_remote_sha is None:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' disappeared since "
                f"Gate #2 pause (pinned {pinned_remote})."
            )
        if live_remote_sha != pinned_remote:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' drifted since "
                f"Gate #2 pause (pinned {pinned_remote}, live {live_remote_sha})."
            )
    if live_remote_sha is not None and live_remote_sha != normalized_head:
        rem_anc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", live_remote_sha, normalized_head],
            cwd=wt_path,
            check=False,
        )
        if rem_anc.returncode != 0:
            return (
                f"Promotion remote source ref 'origin/{spec.promote_from}' drifted "
                f"(expected {normalized_head}, live {live_remote_sha})."
            )
    return None


def compute_promotion_envelope_and_digest(
    coordinator: PromotionEnvelope,
    spec: SpecContract,
    *,
    source_sha: str,
    target_sha: str,
    audit_base_sha: str,
) -> tuple[list[SpecContract], SpecContract, str]:
    """Rebuild unmerged-member envelope and compute ref-bound Promotion envelope digest."""
    all_specs = coordinator.runtime.spec_store.list_specs(include_archived=True)
    from forgecruise.engine._planner_rules import promotion_members_ready_for_runtime

    if not promotion_members_ready_for_runtime(coordinator.runtime, spec, all_specs):
        raise WorkspaceError("Outstanding integration branch members prevent promotion")
    unpromoted = coordinator.select_unpromoted_members(
        spec, all_specs, source_sha=source_sha, target_sha=target_sha
    )
    envelope_spec = coordinator.build_promotion_envelope(spec, unpromoted)
    payload = {
        "spec_sha": compute_spec_sha(spec),
        "envelope_sha": compute_spec_sha(envelope_spec),
        "source_branch": spec.promote_from,
        "target_branch": spec.target_branch,
        "target_sha": target_sha,
        "audit_base_sha": audit_base_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return unpromoted, envelope_spec, digest


def build_promotion_merge_base_hook(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    wt_path: Path,
    source_branch: str,
    target_branch: str,
    envelope_spec: SpecContract,
    promo_digest: str,
    handoff_stage: HandoffStage,
    resolve_promo_digest: Callable[[str, str], str] | None = None,
    resolve_promo_envelope: Callable[[str, str], tuple[SpecContract, str]] | None = None,
) -> object:
    """Return pre-commit `merge_base` synchronization hook for `PromotionCoordinator`."""

    def _merge_base_hook(
        cur_base: str, cur_head: str, cur_run: RunRecord, cur_b: PathBoundaryCheck
    ) -> tuple[bool | Literal["conflict"], str, str, RunRecord, PathBoundaryCheck]:
        if spec.base_sync_strategy != BaseSyncStrategy.MERGE_BASE:
            return True, cur_base, cur_head, cur_run, cur_b
        ok, n_base, n_head = runtime.sandbox.merge_target_into_worktree(wt_path, target_branch)
        if not ok:
            probe = probe_pinned_conflict(
                runtime,
                target_branch=target_branch,
                head_sha=cur_head,
                fetch=False,
            )
            if probe.status == "conflict":
                live_envelope = (
                    resolve_promo_envelope(cur_base, cur_head)[0]
                    if resolve_promo_envelope is not None
                    else envelope_spec
                )
                if is_conflict_auto_resolve_eligible(runtime.config, spec, eval_spec=live_envelope):
                    runtime.store.append_event(
                        "run.merge_conflict_detected",
                        (
                            f"Promotion branch {source_branch!r} has a verified merge conflict "
                            f"with {target_branch!r} during base_sync_strategy=merge_base."
                        ),
                        spec_id=spec.id,
                        run_id=cur_run.id,
                        payload={
                            "target_branch": target_branch,
                            "target_sha": probe.target_sha,
                            "head_sha": cur_head,
                            "conflict_files": list(probe.conflict_files),
                            "base_sync_strategy": BaseSyncStrategy.MERGE_BASE.value,
                        },
                    )
                    return "conflict", cur_base, cur_head, cur_run, cur_b
            reason = (
                f"Failed to merge {target_branch!r} into {source_branch!r} "
                "during base_sync_strategy=merge_base."
            )
            return (
                False,
                cur_base,
                cur_head,
                runtime.pause_cb(spec, cur_run, reason, handoff_stage=handoff_stage),
                cur_b,
            )
        if n_head == cur_head and n_base == cur_base:
            return True, cur_base, cur_head, cur_run, cur_b
        if resolve_promo_envelope is not None:
            live_envelope, live_digest = resolve_promo_envelope(n_base, n_head)
        else:
            live_envelope = envelope_spec
            live_digest = (
                resolve_promo_digest(n_base, n_head)
                if resolve_promo_digest is not None
                else promo_digest
            )
        cur_run = runtime.store.update_run(
            cur_run.model_copy(
                update={"base_sha": n_base, "head_sha": n_head, "boundary_approval": None}
            )
        )
        re_b_t0 = time.monotonic()
        re_b = runtime.sandbox.check_path_boundaries(
            wt_path,
            n_base,
            live_envelope,
            grant=cur_run.boundary_approval,
            spec_sha=live_digest,
        )
        cur_run = runtime.store.update_run(
            cur_run.model_copy(update={"changed_files": re_b.changed_files, "boundary_check": re_b})
        )
        if not re_b.passed:
            runtime.record_step(
                cur_run.id,
                0,
                StepKind.PATH_CHECK,
                StepStatus.FAILED,
                re_b.reason,
                duration_ms=elapsed_ms_since(re_b_t0),
                outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
                duration_measured=True,
            )
            paused = runtime.pause_path(
                spec,
                cur_run,
                re_b.reason,
                handoff_stage=handoff_stage,
                boundary_check=re_b,
                spec_sha=live_digest,
            )
            return False, n_base, n_head, paused, re_b
        return True, n_base, n_head, cur_run, re_b

    return _merge_base_hook


def converge_and_land_promotion(
    coordinator: PromotionCoordinator,
    *,
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    spec: SpecContract,
    run: RunRecord,
    wt_path: Path,
    audit_base_sha: str,
    merge_base_sha: str,
    unpromoted: list[SpecContract],
    envelope_spec: SpecContract,
    promo_digest: str,
    verify_cmd: str,
    max_rounds: int,
    guard: SpecImmutabilityGuard,
    pre_commit_hook: object = None,
    initial_pr: PullRequestInfo | None = None,
    initial_round: int = 0,
    initial_prev_head_sha: str | None = None,
    initial_frozen_ledger: list[ReviewFinding] | None = None,
    sync_pr_after_local_checks: bool = False,
    conflict_reentry_full_and_delta: bool = False,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Shared Promotion convergence, Gate #4 check, final-audit guard, and `MergeQueue.land()`."""
    h_stage = HandoffStage.CONVERGE
    target_branch = spec.target_branch
    lp = runtime.config.lesson_policy
    live_unpromoted: list[SpecContract] = list(unpromoted)
    live_envelope_spec: SpecContract = envelope_spec
    live_promo_digest: str = promo_digest
    cur_audit_base_sha = audit_base_sha
    cur_merge_base_sha = merge_base_sha
    lessons = select_lessons_within_budget(
        runtime.lesson_provider(live_envelope_spec),
        max_lessons=lp.max_injected_lessons,
        max_bytes=lp.max_injected_bytes,
    )

    def _build_conv_cfg(*, sync_after_local: bool = False) -> ConvergenceConfig:
        return ConvergenceConfig(
            stage="converge",
            handoff_stage=h_stage,
            max_autofix_rounds=max_rounds,
            verify_cmd=verify_cmd,
            coding_runner=runtime.converge_runner,
            review_runner=runtime.converge_review_runner,
            sync_pr=True,
            sync_pr_after_local_checks=sync_after_local,
            check_remote_ci=True,
            force_push=False,
            commit_round0=False,
            skip_review=not spec.integration_review,
            skip_initial_local_checks=False,
            verify_with_trial_merge=(spec.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE),
            allow_autofix=runtime.config.promotion_autofix,
            post_review_comments=True,
            pr_body_renderer=lambda pr_ctx: coordinator.render_promotion_pr_body(
                spec, live_unpromoted, ctx=pr_ctx
            ),
            review_label="Holistic Promotion Review",
            commit_scope="promotion",
        )

    def _resolve_live_promo_envelope(cur_base: str, cur_head: str) -> tuple[SpecContract, str]:
        nonlocal live_unpromoted, live_envelope_spec, live_promo_digest
        cur_unpromoted, cur_envelope, cur_digest = compute_promotion_envelope_and_digest(
            coordinator,
            spec,
            source_sha=cur_head,
            target_sha=runtime.resolve_target_branch_sha(target_branch),
            audit_base_sha=cur_base,
        )
        live_unpromoted = cur_unpromoted
        live_envelope_spec = cur_envelope
        live_promo_digest = cur_digest
        return cur_envelope, cur_digest

    outcome = convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt_path,
        base_sha=cur_audit_base_sha,
        cfg=_build_conv_cfg(sync_after_local=sync_pr_after_local_checks),
        active_lessons=lessons,
        immutability_guard=guard,
        boundary_spec=live_envelope_spec,
        boundary_spec_sha=live_promo_digest,
        boundary_spec_resolver=_resolve_live_promo_envelope,
        boundary_spec_sha_resolver=lambda cur_base, cur_head: _resolve_live_promo_envelope(
            cur_base, cur_head
        )[1],
        initial_pr=initial_pr,
        initial_round=initial_round,
        initial_prev_head_sha=initial_prev_head_sha,
        initial_frozen_ledger=initial_frozen_ledger,
        conflict_reentry_full_and_delta=conflict_reentry_full_and_delta,
        pre_commit_hook=pre_commit_hook,
        stop_event=stop_event,
    )
    while True:
        if not outcome.passed:
            return outcome.run
        if outcome.external_merge_pr is not None:
            return merge_queue.record_external_merge(spec, outcome.run, outcome.external_merge_pr)

        assert outcome.pr is not None
        if identity_error := validate_pr_branch_identity(spec, outcome.run.branch_name, outcome.pr):
            return runtime.pause_cb(spec, outcome.run, identity_error, handoff_stage=h_stage)
        head = outcome.run.head_sha
        head_lag = bool(head and outcome.pr.head_sha and outcome.pr.head_sha != head)
        if head_lag or not runtime.is_pr_ready_to_merge(target_branch, outcome.pr):
            needs_approval = runtime.requires_human_approval(target_branch)
            if head_lag:
                reason = (
                    f"Waiting for host PR #{outcome.pr.number} head_sha to catch up "
                    f"and CI checks to settle on {target_branch!r}."
                )
                cli = f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
            elif needs_approval and not outcome.pr.approved:
                if runtime.config.is_protected_branch(target_branch):
                    reason = (
                        f"All promotion checks and holistic review passed; awaiting human PR "
                        f"approval on protected branch {target_branch!r} (PR #{outcome.pr.number})."
                    )
                else:
                    reason = (
                        f"All promotion checks and holistic review passed; awaiting human PR "
                        f"approval per branch policy on {target_branch!r} "
                        f"(PR #{outcome.pr.number})."
                    )
                cli = f"forgecruise pr approve {spec.id}{runtime.cli_flag}"
            else:
                reason = (
                    f"Waiting for CI checks to pass on {target_branch!r} "
                    f"(PR #{outcome.pr.number}, checks={outcome.pr.checks_status.value})."
                )
                cli = f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
            return runtime.pause_needs_human(
                spec=spec,
                run=outcome.run,
                gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                reason=reason,
                suggested_cli=cli,
                handoff_stage=h_stage,
            )
        if paused := guard_final_audit_before_land(
            runtime, spec, outcome.run, outcome.pr.number, h_stage
        ):
            return paused
        land_base = (
            cur_merge_base_sha if outcome.base_sha == cur_audit_base_sha else outcome.base_sha
        )
        land_out = merge_queue.land(
            spec,
            outcome.run,
            outcome.pr,
            worktree_path=wt_path,
            base_sha=land_base,
            verify_cmd=verify_cmd,
            eval_spec=live_envelope_spec,
            allow_drift_autofix=runtime.config.promotion_autofix,
            round_num=outcome.round_num,
            handoff_stage=h_stage,
            stop_event=stop_event,
        )
        if land_out.merged or land_out.drift_conflict is None:
            return land_out.run

        conflict = land_out.drift_conflict
        cur_head = (
            conflict.head_sha or land_out.run.head_sha or runtime.sandbox.get_head_sha(wt_path)
        )
        try:
            live_unpromoted, live_envelope_spec, live_promo_digest = (
                compute_promotion_envelope_and_digest(
                    coordinator,
                    spec,
                    source_sha=cur_head,
                    target_sha=conflict.target_sha,
                    audit_base_sha=land_out.run.base_sha or cur_audit_base_sha,
                )
            )
        except WorkspaceError as exc:
            return runtime.pause_cb(spec, land_out.run, str(exc), handoff_stage=h_stage)

        lessons = select_lessons_within_budget(
            runtime.lesson_provider(live_envelope_spec),
            max_lessons=lp.max_injected_lessons,
            max_bytes=lp.max_injected_bytes,
        )
        c_res = resolve_merge_conflict(
            runtime,
            spec=spec,
            eval_spec=live_envelope_spec,
            run=land_out.run,
            worktree_path=wt_path,
            target_sha=conflict.target_sha,
            head_sha=cur_head,
            round_num=outcome.round_num,
            active_lessons=lessons,
            immutability_guard=guard,
            coding_runner=runtime.converge_runner,
            stage="converge",
            handoff_stage=h_stage,
            stop_event=stop_event,
        )
        if not c_res.resolved:
            return c_res.run

        cur_audit_base_sha = c_res.base_sha
        cur_merge_base_sha = c_res.base_sha
        try:
            live_envelope_spec, live_promo_digest = _resolve_live_promo_envelope(
                c_res.base_sha, c_res.head_sha
            )
        except WorkspaceError as exc:
            return runtime.pause_cb(spec, c_res.run, str(exc), handoff_stage=h_stage)

        outcome = convergence.run(
            spec=spec,
            run=c_res.run,
            worktree_path=wt_path,
            base_sha=c_res.base_sha,
            cfg=_build_conv_cfg(sync_after_local=True),
            active_lessons=lessons,
            immutability_guard=guard,
            boundary_spec=live_envelope_spec,
            boundary_spec_sha=live_promo_digest,
            boundary_spec_resolver=_resolve_live_promo_envelope,
            boundary_spec_sha_resolver=lambda cur_base, cur_head: _resolve_live_promo_envelope(
                cur_base, cur_head
            )[1],
            initial_pr=None,
            initial_round=outcome.round_num,
            conflict_reentry_full_and_delta=True,
            pre_commit_hook=None,
            stop_event=stop_event,
        )


def resume_promotion_after_boundary_approval(
    coordinator: PromotionCoordinator,
    *,
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    spec: SpecContract,
    run: RunRecord,
    initial_prev_head_sha: str | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume a Promotion Spec cleanly after a Promotion-level `BoundaryApprovalGrant`."""
    if not spec.promote_from:
        raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")
    if policy_err := runtime.branch_policy_error(spec):
        return runtime.pause_cb(spec, run, policy_err, handoff_stage=HandoffStage.CONVERGE)
    if not run.worktree_path or not run.base_sha:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume Promotion {spec.id} ({run.id}): missing retained worktree or base.",
            handoff_stage=HandoffStage.CONVERGE,
        )
    wt_path = Path(run.worktree_path)
    audit_base_sha = run.base_sha
    if runtime.should_check_remote_publication():
        runtime.fetch_target_origin()
    if runtime.handoff_enabled():
        runtime.sync_local_target_branch_from_origin(spec.target_branch)
    live_head = runtime.sandbox.get_head_sha(wt_path)
    paused_remote_source_sha = lookup_paused_promote_from_remote_sha(runtime, run)
    if drift_reason := check_promotion_source_drift(
        runtime,
        spec,
        wt_path=wt_path,
        worktree_head_sha=live_head,
        paused_remote_source_sha=paused_remote_source_sha,
    ):
        invalidated = runtime.store.update_run(run.model_copy(update={"boundary_approval": None}))
        runtime.record_step(
            invalidated.id,
            invalidated.autofix_round,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            drift_reason,
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_ms=0,
            duration_measured=False,
        )
        return runtime.pause_cb(
            spec,
            invalidated,
            (
                f"Promotion boundary grant invalidated: {drift_reason} "
                "Retry to audit the updated branch."
            ),
            handoff_stage=HandoffStage.CONVERGE,
        )
    try:
        target_sha = runtime.resolve_target_branch_sha(spec.target_branch)
        # Step 1 (Target history rollback / divergence wins unconditionally over Gate #2).
        if history_err := runtime._check_promotion_target_history(spec, audit_base_sha, target_sha):
            return runtime.pause_cb(
                spec,
                _invalidate_promotion_approvals(run),
                history_err,
                handoff_stage=HandoffStage.CONVERGE,
            )
        unpromoted, envelope_spec, promo_digest = compute_promotion_envelope_and_digest(
            coordinator,
            spec,
            source_sha=live_head,
            target_sha=target_sha,
            audit_base_sha=audit_base_sha,
        )
    except WorkspaceError as exc:
        return runtime.pause_cb(
            spec,
            _invalidate_promotion_approvals(run),
            str(exc),
            handoff_stage=HandoffStage.CONVERGE,
        )
    # Step 2 (Gate #2 stale-digest precedence over clean forward drift).
    if run.boundary_approval is not None and promo_digest != run.boundary_approval.spec_sha:
        invalidated = _invalidate_promotion_approvals(run)
        source_check = runtime.sandbox.check_path_boundaries(
            wt_path,
            audit_base_sha,
            envelope_spec,
            grant=None,
            expected_head_sha=live_head,
            spec_sha=promo_digest,
        )
        if not source_check.passed:
            return runtime.pause_path(
                spec,
                invalidated.model_copy(update={"head_sha": live_head}),
                (
                    "Promotion target or member envelope changed. "
                    "Fresh Gate #2 authorization required."
                ),
                handoff_stage=HandoffStage.CONVERGE,
                boundary_check=source_check,
                spec_sha=promo_digest,
            )
        run = runtime.store.update_run(invalidated)

    # Step 3 (Clean forward review-sensitive target drift fast-fail before holistic review).
    if paused := preflight_promotion_or_pause(
        runtime,
        spec,
        run,
        wt_path,
        target_sha=target_sha,
        digest=promo_digest,
        envelope=envelope_spec,
        handoff_stage=HandoffStage.CONVERGE,
        round_num=run.autofix_round,
        head_sha=live_head,
    ):
        return paused
    existing_pr = (
        runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=run.pr_number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if run.pr_number is not None
        else None
    )
    frozen_ledger = (
        build_issue_ledger(runtime.store.list_findings(run.id, round_num=run.autofix_round - 1))
        if run.autofix_round > 0
        else []
    )

    def _resolve_promo_envelope(cur_base: str, cur_head: str) -> tuple[SpecContract, str]:
        _, live_envelope, live_digest = compute_promotion_envelope_and_digest(
            coordinator,
            spec,
            source_sha=cur_head,
            target_sha=runtime.resolve_target_branch_sha(spec.target_branch),
            audit_base_sha=cur_base,
        )
        return live_envelope, live_digest

    merge_base_hook = build_promotion_merge_base_hook(
        runtime,
        spec=spec,
        wt_path=wt_path,
        source_branch=spec.promote_from,
        target_branch=spec.target_branch,
        envelope_spec=envelope_spec,
        promo_digest=promo_digest,
        handoff_stage=HandoffStage.CONVERGE,
        resolve_promo_envelope=_resolve_promo_envelope,
    )
    post_conflict = has_committed_conflict_resolution(
        runtime, spec_id=spec.id, branch_name=run.branch_name
    )
    return converge_and_land_promotion(
        coordinator,
        runtime=runtime,
        convergence=convergence,
        merge_queue=merge_queue,
        spec=spec,
        run=run,
        wt_path=wt_path,
        audit_base_sha=audit_base_sha,
        merge_base_sha=runtime.sandbox.resolve_base_sha(wt_path, spec.target_branch),
        unpromoted=unpromoted,
        envelope_spec=envelope_spec,
        promo_digest=promo_digest,
        verify_cmd=runtime.resolve_verify_cmd(spec, stage="converge"),
        max_rounds=(runtime.config.max_autofix_rounds if runtime.config.promotion_autofix else 0),
        guard=SpecImmutabilityGuard(runtime.spec_store, spec),
        pre_commit_hook=merge_base_hook,
        initial_pr=existing_pr,
        initial_round=run.autofix_round,
        initial_prev_head_sha=initial_prev_head_sha,
        initial_frozen_ledger=frozen_ledger,
        sync_pr_after_local_checks=post_conflict,
        conflict_reentry_full_and_delta=post_conflict,
        stop_event=stop_event,
    )
