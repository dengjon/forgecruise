"""Fail-closed boundary approval queuing, atomic CAS pickup, and lossless resume helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Any

from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._convergence_ops import build_post_convergence_pr_context
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import _excerpt, build_handoff_envelope
from forgecruise.engine._lifecycle import open_pr_and_build_handoff
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import WorkPlan, WorkPlanner
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.models import (
    BoundaryApprovalGrant,
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.review import build_issue_ledger

_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_TERMINAL_OR_DRAFT = frozenset({SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT})


def normalize_full_sha(raw: str) -> str:
    """Validate and normalize a mandatory full 40-character hexadecimal Git SHA."""
    cleaned = raw.strip().lower()
    if not _FULL_HEX_SHA_RE.match(cleaned):
        raise ValueError(
            f"Expected a full 40-character hexadecimal Git SHA for `--sha`, got {raw!r}."
        )
    return cleaned


def compute_promotion_envelope_sha(
    spec: SpecContract,
    envelope_spec: SpecContract,
    *,
    source_branch: str,
    target_branch: str,
    source_sha: str,
    target_sha: str,
) -> str:
    """Deterministic SHA-256 digest binding a Promotion Spec, member envelope, and branch refs."""
    payload = {
        "spec_sha": compute_spec_sha(spec),
        "envelope_sha": compute_spec_sha(envelope_spec),
        "source_branch": source_branch,
        "target_branch": target_branch,
        "source_sha": source_sha,
        "target_sha": target_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def find_pause_event_meta(
    runtime: EngineRuntime,
    run_id: str,
    pause_revision: int,
) -> dict[str, Any]:
    """Return latest `run.needs_human` payload for `(run_id, pause_revision)`, if recorded."""
    events = runtime.store.list_events_by_types(
        ("run.needs_human",),
        run_ids=[run_id],
    )
    matched: dict[str, Any] = {}
    fallback: dict[str, Any] = {}
    for ev in events:
        if not isinstance(ev.payload, dict):
            continue
        if ev.payload.get("gate") != NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value:
            continue
        fallback = dict(ev.payload)
        if ev.payload.get("pause_revision") == pause_revision:
            matched = dict(ev.payload)
    return matched or fallback


def verify_retained_worktree_clean(
    runtime: EngineRuntime,
    *,
    worktree_path: Path,
    expected_branch: str,
    expected_head_sha: str,
) -> str | None:
    """Verify retained worktree exists, matches branch/HEAD, and has a clean working tree."""
    if not worktree_path.is_dir():
        return f"Retained worktree does not exist at {worktree_path}."
    branch_proc = runtime.run_target_git(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=worktree_path,
        check=False,
    )
    if branch_proc.returncode != 0:
        detail = branch_proc.stderr.strip() or branch_proc.stdout.strip() or "git rev-parse failed"
        return f"Cannot inspect retained worktree branch at {worktree_path}: {detail}"
    actual_branch = branch_proc.stdout.strip()
    if actual_branch != expected_branch:
        return (
            f"Retained worktree branch mismatch: expected {expected_branch!r}, "
            f"found {actual_branch!r}."
        )
    actual_head = runtime.sandbox.get_head_sha(worktree_path).strip().lower()
    if actual_head != expected_head_sha.strip().lower():
        return (
            f"Retained worktree HEAD mismatch: expected {expected_head_sha[:12]}, "
            f"found {actual_head[:12]}."
        )
    status_proc = runtime.run_target_git(
        ["status", "--porcelain", "--untracked-files=all"],
        cwd=worktree_path,
        check=False,
    )
    if status_proc.returncode != 0:
        detail = status_proc.stderr.strip() or status_proc.stdout.strip() or "git status failed"
        return f"Cannot inspect retained worktree cleanliness: {detail}"
    if status_proc.stdout.strip():
        return (
            "Retained worktree has uncommitted or untracked files; "
            "refusing boundary waiver on a dirty worktree."
        )
    return None


def _resolve_eval_spec_and_sha(
    runtime: EngineRuntime,
    promotion: Any,
    spec: SpecContract,
    *,
    head_sha: str,
    pause_meta: dict[str, Any],
) -> tuple[SpecContract, str, str | None]:
    """Return `(eval_spec, effective_spec_sha, target_sha)` for normal or Promotion Specs."""
    if not spec.is_promotion:
        return spec, compute_spec_sha(spec), None

    if not spec.promote_from:
        raise ValueError(f"Spec {spec.id} is missing promote_from for Promotion boundary check.")
    source_sha = runtime.resolve_target_branch_sha(spec.promote_from).strip().lower()
    if source_sha != head_sha.strip().lower():
        raise ValueError(
            f"Promotion source branch {spec.promote_from!r} drifted "
            f"({head_sha[:12]} -> {source_sha[:12]}); retry for fresh holistic review."
        )
    target_sha = runtime.resolve_target_branch_sha(spec.target_branch).strip().lower()
    recorded_target_sha = pause_meta.get("target_sha")
    if (
        isinstance(recorded_target_sha, str)
        and recorded_target_sha.strip()
        and recorded_target_sha.strip().lower() != target_sha
    ):
        raise ValueError(
            f"Promotion target branch {spec.target_branch!r} drifted "
            f"({recorded_target_sha[:12]} -> {target_sha[:12]}); "
            "fresh holistic review and boundary authorization are required."
        )
    all_specs = runtime.spec_store.list_specs(include_archived=True)
    unpromoted = promotion.select_unpromoted_members(spec, all_specs)
    envelope_spec = promotion.build_promotion_envelope(spec, unpromoted)
    promo_sha = compute_promotion_envelope_sha(
        spec,
        envelope_spec,
        source_branch=spec.promote_from,
        target_branch=spec.target_branch,
        source_sha=source_sha,
        target_sha=target_sha,
    )
    return envelope_spec, promo_sha, target_sha


def _validate_boundary_target(
    runtime: EngineRuntime,
    promotion: Any,
    spec_id: str,
    *,
    expected_sha: str,
    run_id: str | None = None,
    expected_pause_revision: int | None = None,
    grant: BoundaryApprovalGrant | None = None,
) -> tuple[
    SpecContract,
    SpecContract,
    RunRecord,
    Path,
    str,
    str,
    PathBoundaryCheck,
    dict[str, Any],
]:
    """Fail-closed validation shared by `request_boundary_approval` and atomic worker pickup."""
    norm_sha = normalize_full_sha(expected_sha)
    spec = runtime.spec_store.get_spec(spec_id)
    if spec.archived or spec.status in _TERMINAL_OR_DRAFT:
        raise ValueError(
            f"Cannot approve boundary for Spec {spec.id} in terminal/draft state "
            f"(status={spec.status.value}, archived={spec.archived})."
        )
    if spec.spec_review and not spec.spec_approved:
        raise ValueError(
            f"Cannot approve boundary for Spec {spec.id}: upfront spec_approved is revoked/unset."
        )

    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if latest is None:
        raise ValueError(f"Spec {spec.id} has no recorded run.")
    if run_id is not None and run_id.strip() and latest.id != run_id.strip():
        raise ValueError(f"Stale run_id {run_id!r} for {spec.id}; latest run is {latest.id!r}.")
    if (
        latest.phase != RunPhase.NEEDS_HUMAN
        or latest.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    ):
        raise ValueError(
            f"Run {latest.id} ({spec.id}) is not paused at path_boundary_violation "
            f"(phase={latest.phase.value}, gate="
            f"{latest.needs_human_gate.value if latest.needs_human_gate else None})."
        )
    if expected_pause_revision is not None and latest.pause_revision != expected_pause_revision:
        raise ValueError(
            f"Stale pause_revision {expected_pause_revision} for {latest.id}; "
            f"current pause_revision is {latest.pause_revision}."
        )
    if not latest.head_sha or latest.head_sha.strip().lower() != norm_sha:
        raise ValueError(
            f"HEAD SHA mismatch for {latest.id}: expected {norm_sha[:12]}, "
            f"paused run head_sha is {(latest.head_sha or 'none')[:12]}."
        )
    if not latest.base_sha or not latest.base_sha.strip():
        raise ValueError(f"Run {latest.id} is missing base_sha; retry is required.")

    if runtime.handoff_enabled():
        local_host = runtime.config.resolved_host_id()
        if latest.executor_host != local_host:
            raise ValueError(
                f"Boundary approval is owner-host-only: run {latest.id} belongs to host "
                f"{latest.executor_host!r}, not local host {local_host!r}."
            )
        assert runtime.handoff_channel is not None
        env = runtime.handoff_channel.get_envelope(
            runtime.channel_project_id(), spec.id, pull_first=False
        )
        if env is not None:
            if env.executor_host != local_host:
                raise ValueError(
                    f"fc/state envelope for {spec.id} is owned by remote host "
                    f"{env.executor_host!r}, not local host {local_host!r}."
                )
            if env.state != HandoffState.NEEDS_HUMAN:
                raise ValueError(
                    f"fc/state envelope for {spec.id} is in state {env.state.value!r}, "
                    "expected 'needs_human'."
                )
            if env.head_sha and env.head_sha.strip().lower() != norm_sha:
                raise ValueError(
                    f"fc/state head_sha mismatch for {spec.id}: envelope has "
                    f"{env.head_sha[:12]}, expected {norm_sha[:12]}."
                )

    bc = latest.boundary_check
    if bc is None or bc.passed or not bc.waivable or bc.nonwaivable_reasons:
        reasons = ", ".join(r.value for r in bc.nonwaivable_reasons) if bc else "missing_evidence"
        raise ValueError(
            f"Run {latest.id} boundary violation is non-waivable ({reasons}); "
            "use `forgecruise run retry` after resolving the underlying violation."
        )

    if not latest.worktree_path:
        raise ValueError(f"Run {latest.id} has no retained worktree path; retry is required.")
    wt_path = Path(latest.worktree_path)
    wt_err = verify_retained_worktree_clean(
        runtime,
        worktree_path=wt_path,
        expected_branch=latest.branch_name,
        expected_head_sha=norm_sha,
    )
    if wt_err is not None:
        raise ValueError(wt_err)

    pause_meta = find_pause_event_meta(runtime, latest.id, latest.pause_revision)
    eval_spec, effective_spec_sha, _target_sha = _resolve_eval_spec_and_sha(
        runtime, promotion, spec, head_sha=norm_sha, pause_meta=pause_meta
    )
    policy_digest = runtime.boundary_policy_digest()

    recorded_spec_sha = pause_meta.get("spec_sha")
    if (
        isinstance(recorded_spec_sha, str)
        and recorded_spec_sha.strip()
        and recorded_spec_sha.strip() != effective_spec_sha
    ):
        raise ValueError(
            f"Spec contract or promotion envelope changed since run {latest.id} paused; "
            "retry is required."
        )
    recorded_policy = pause_meta.get("policy_digest")
    if (
        isinstance(recorded_policy, str)
        and recorded_policy.strip()
        and recorded_policy.strip() != policy_digest
    ):
        raise ValueError(
            f"Boundary policy changed since run {latest.id} paused; retry is required."
        )
    recorded_base = pause_meta.get("base_sha")
    if (
        isinstance(recorded_base, str)
        and recorded_base.strip()
        and recorded_base.strip() != latest.base_sha
    ):
        raise ValueError(f"Base SHA drifted since run {latest.id} paused; retry is required.")

    if grant is None:
        live_check = runtime.sandbox.check_path_boundaries(
            wt_path,
            latest.base_sha,
            eval_spec,
            grant=latest.boundary_approval,
            spec_sha=effective_spec_sha,
        )
        if live_check.nonwaivable_reasons or not live_check.waivable or live_check.passed:
            nw = ", ".join(r.value for r in live_check.nonwaivable_reasons)
            raise ValueError(
                f"Live boundary recheck on retained worktree is not waivable "
                f"(passed={live_check.passed}, nonwaivable=[{nw}])."
            )
        if sorted(live_check.unauthorized_protected) != sorted(bc.unauthorized_protected) or sorted(
            live_check.outside_allowed
        ) != sorted(bc.outside_allowed):
            raise ValueError(
                "Live boundary violations on retained worktree differ from paused boundary check; "
                "retry is required."
            )
        return (
            spec,
            eval_spec,
            latest,
            wt_path,
            effective_spec_sha,
            policy_digest,
            live_check,
            pause_meta,
        )

    # Pickup validation against the snapshotted BoundaryApprovalGrant
    if (
        grant.run_id != latest.id
        or grant.base_sha != latest.base_sha
        or grant.head_sha.strip().lower() != norm_sha
        or grant.spec_sha != effective_spec_sha
        or grant.policy_digest != policy_digest
    ):
        raise ValueError(
            f"BoundaryApprovalGrant metadata mismatch for {latest.id}; refusing resume."
        )
    verified_paths = runtime.sandbox.verify_boundary_grant(
        wt_path,
        latest.base_sha,
        norm_sha,
        effective_spec_sha,
        policy_digest,
        grant,
    )
    expected_paths = {entry.path for entry in grant.approved_entries}
    if not expected_paths or verified_paths != expected_paths:
        raise ValueError(
            f"BoundaryApprovalGrant blob/mode verification failed for {latest.id}; refusing resume."
        )
    live_check = runtime.sandbox.check_path_boundaries(
        wt_path,
        latest.base_sha,
        eval_spec,
        grant=grant,
        spec_sha=effective_spec_sha,
    )
    if not live_check.passed:
        raise ValueError(
            f"Path boundary check still fails under grant for {latest.id}: {live_check.reason}"
        )
    return (
        spec,
        eval_spec,
        latest,
        wt_path,
        effective_spec_sha,
        policy_digest,
        live_check,
        pause_meta,
    )


def request_boundary_approval(
    runtime: EngineRuntime,
    promotion: Any,
    spec_id: str,
    *,
    run_id: str | None = None,
    expected_sha: str,
) -> ControlIntent:
    """Validate a waivable Gate #2 pause fail-closed and enqueue `APPROVE_BOUNDARY` intent.

    Never mutates `run.phase` directly; the single-writer scheduler / `run once` worker pickup
    consumes the intent atomically inside `BEGIN IMMEDIATE`.
    """
    norm_sha = normalize_full_sha(expected_sha)
    spec, _eval_spec, latest, wt_path, spec_sha, policy_digest, live_check, _meta = (
        _validate_boundary_target(
            runtime,
            promotion,
            spec_id,
            expected_sha=norm_sha,
            run_id=run_id,
            grant=None,
        )
    )
    assert latest.base_sha is not None

    # Include any still-verified paths from a prior grant on this same run plus current offenses.
    prior_verified: set[str] = set()
    if latest.boundary_approval is not None:
        prior_verified = runtime.sandbox.verify_boundary_grant(
            wt_path,
            latest.base_sha,
            norm_sha,
            spec_sha,
            policy_digest,
            latest.boundary_approval,
        )
    paths_to_approve = sorted(
        {*live_check.unauthorized_protected, *live_check.outside_allowed, *prior_verified}
    )
    if not paths_to_approve:
        raise ValueError(f"No waivable boundary paths found to approve for {latest.id}.")

    entries = runtime.sandbox.snapshot_path_blobs(
        wt_path, latest.base_sha, norm_sha, paths_to_approve
    )
    grant = BoundaryApprovalGrant(
        run_id=latest.id,
        base_sha=latest.base_sha,
        head_sha=norm_sha,
        spec_sha=spec_sha,
        policy_digest=policy_digest,
        approved_entries=entries,
    )
    payload = {
        "run_id": latest.id,
        "pause_revision": latest.pause_revision,
        "base_sha": latest.base_sha,
        "head_sha": norm_sha,
        "spec_sha": spec_sha,
        "policy_digest": policy_digest,
        "grant": grant.model_dump(mode="json"),
    }
    return runtime.store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec.id,
        payload=payload,
        project_id=runtime.project_id,
        expected_run_id=latest.id,
        head_sha=norm_sha,
        dedupe_key=f"approve_boundary:{latest.id}:{latest.pause_revision}:{norm_sha}",
    )


def claim_boundary_resume_run(
    runtime: EngineRuntime,
    promotion: Any,
    planner: WorkPlanner,
    claim_lock: threading.Lock,
    spec: SpecContract,
    *,
    plan: WorkPlan,
) -> tuple[RunRecord, list[Lesson]] | None:
    """Atomically validate, CAS `fc/state` (if enabled), and claim a boundary-approved run."""
    intent_id = plan.intent_id
    payload = plan.boundary_resume_payload or {}
    if intent_id is None:
        return None

    def _fail(msg: str) -> None:
        with contextlib.suppress(Exception):
            runtime.store.complete_intent(intent_id, status=ControlIntentStatus.FAILED, error=msg)

    raw_grant = payload.get("grant")
    raw_run_id = payload.get("run_id") or payload.get("expected_run_id")
    raw_sha = payload.get("head_sha")
    raw_rev = payload.get("pause_revision")
    if (
        not isinstance(raw_grant, dict)
        or not isinstance(raw_run_id, str)
        or not isinstance(raw_sha, str)
        or isinstance(raw_rev, bool)
        or not isinstance(raw_rev, int)
    ):
        _fail("Malformed approve_boundary control intent payload.")
        return None

    try:
        grant = BoundaryApprovalGrant.model_validate(raw_grant)
    except Exception as exc:
        _fail(f"Invalid BoundaryApprovalGrant in control intent: {exc}")
        return None

    try:
        validated_spec, _eval_spec, latest, _wt, _spec_sha, _pol, _live_check, _meta = (
            _validate_boundary_target(
                runtime,
                promotion,
                spec.id,
                expected_sha=raw_sha,
                run_id=raw_run_id,
                expected_pause_revision=raw_rev,
                grant=grant,
            )
        )
    except Exception as exc:
        _fail(str(exc))
        return None

    # In dual-host git_state mode, execute owner-host-only fc/state CAS BEFORE SQLite claim.
    published_handoff_stage: HandoffStage | None = None
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        local_host = runtime.config.resolved_host_id()
        h_stage = (
            HandoffStage.DISPATCH if latest.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
        )
        target_state = (
            HandoffState.RUNNING if latest.stage == RunStage.DISPATCH else HandoffState.CONVERGING
        )
        resume_env = build_handoff_envelope(
            project_id=runtime.project_id,
            spec=validated_spec,
            run=latest,
            executor_host=local_host,
            stage=h_stage,
            state=target_state,
            gate=None,
            reason=f"Resumed run {latest.id} after human boundary approval.",
        )
        try:
            runtime.handoff_channel.publish_envelope(
                resume_env,
                expected_owner=validated_spec.owner,
                expected_stage=h_stage,
                expected_state=HandoffState.NEEDS_HUMAN,
                expected_spec_sha=compute_spec_sha(validated_spec),
                expected_head_sha=latest.head_sha,
                execution_id=latest.id,
            )
            published_handoff_stage = h_stage
        except (ClaimConflictError, HandoffError) as exc:
            _fail(f"fc/state ownership CAS rejected boundary resume: {exc}")
            return None

    planner.invalidate_plan(spec.id)
    with claim_lock:
        resumed = runtime.store.claim_boundary_resume(
            intent_id=intent_id,
            spec_id=validated_spec.id,
            run_id=latest.id,
            expected_pause_revision=raw_rev,
            expected_head_sha=grant.head_sha,
            grant=grant,
        )

    if resumed is None:
        if published_handoff_stage is not None and runtime.handoff_enabled():
            assert runtime.handoff_channel is not None
            with contextlib.suppress(HandoffError, ClaimConflictError):
                rollback_env = build_handoff_envelope(
                    project_id=runtime.project_id,
                    spec=validated_spec,
                    run=latest,
                    executor_host=runtime.config.resolved_host_id(),
                    stage=published_handoff_stage,
                    state=HandoffState.NEEDS_HUMAN,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=latest.status_reason,
                )
                runtime.handoff_channel.publish_envelope(rollback_env, execution_id=latest.id)
        _fail(f"Atomic CAS claim failed for {latest.id} (run state changed before worker pickup).")
        return None

    planner.bind_claimed_plan(resumed.id, plan)
    lessons = [] if validated_spec.is_promotion else runtime.lesson_provider(validated_spec)
    runtime.sync_specs()
    return resumed, lessons


def finalize_promotion_convergence(
    runtime: EngineRuntime,
    merge_queue: MergeQueue,
    *,
    spec: SpecContract,
    outcome: Any,
    worktree_path: Path,
    land_base: str,
    verify_cmd: str,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Shared Gate #4 check, final-audit guard, and `MergeQueue.land()` for Promotions."""
    from forgecruise.engine._pr_guard import validate_pr_branch_identity
    from forgecruise.engine._review_ops import guard_final_audit_before_land

    if not outcome.passed:
        res_run: RunRecord = outcome.run
        return res_run
    if outcome.external_merge_pr is not None:
        return merge_queue.record_external_merge(spec, outcome.run, outcome.external_merge_pr)

    assert outcome.pr is not None
    if identity_error := validate_pr_branch_identity(spec, outcome.run.branch_name, outcome.pr):
        return runtime.pause_cb(
            spec, outcome.run, identity_error, handoff_stage=HandoffStage.CONVERGE
        )
    target_branch = spec.target_branch
    head = outcome.run.head_sha
    head_lag = bool(head and outcome.pr.head_sha and outcome.pr.head_sha != head)
    if head_lag or not runtime.is_pr_ready_to_merge(target_branch, outcome.pr):
        is_prot = runtime.config.is_protected_branch(target_branch)
        reason = (
            f"All promotion checks and holistic review passed; awaiting human PR "
            f"approval on protected branch {target_branch!r} (PR #{outcome.pr.number})."
            if is_prot
            else f"Waiting for CI checks to pass on {target_branch!r} "
            f"(PR #{outcome.pr.number}, checks={outcome.pr.checks_status.value})."
        )
        cli = (
            f"forgecruise pr approve {spec.id}{runtime.cli_flag}"
            if is_prot
            else f"forgecruise run once --spec {spec.id}{runtime.cli_flag}"
        )
        return runtime.pause_needs_human(
            spec=spec,
            run=outcome.run,
            gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            reason=reason,
            suggested_cli=cli,
            handoff_stage=handoff_stage,
        )
    if paused := guard_final_audit_before_land(
        runtime, spec, outcome.run, outcome.pr.number, handoff_stage
    ):
        return paused
    return merge_queue.land(
        spec,
        outcome.run,
        outcome.pr,
        worktree_path=worktree_path,
        base_sha=land_base,
        verify_cmd=verify_cmd,
        allow_drift_autofix=False,
        round_num=outcome.round_num,
        handoff_stage=handoff_stage,
        stop_event=stop_event,
    ).run


def resume_promotion_after_boundary_approval(
    runtime: EngineRuntime,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    promotion: Any,
    *,
    spec: SpecContract,
    run: RunRecord,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume a boundary-approved Promotion Spec after re-verifying refs and envelope."""
    from forgecruise.models import BaseSyncStrategy

    if not spec.promote_from:
        raise ValueError(f"Spec {spec.id} is not a Promotion Spec (promote_from is unset)")

    source_branch, target_branch = spec.promote_from, spec.target_branch
    h_stage = HandoffStage.CONVERGE
    if not run.worktree_path or not run.base_sha or not run.head_sha:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume promotion run {run.id}: missing retained worktree or commit SHAs.",
            handoff_stage=h_stage,
        )
    wt_path = Path(run.worktree_path)
    if not wt_path.is_dir():
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume promotion run {run.id}: retained worktree {wt_path} is missing.",
            handoff_stage=h_stage,
        )

    guard = SpecImmutabilityGuard(runtime.spec_store, spec)
    pause_meta = find_pause_event_meta(runtime, run.id, run.pause_revision)
    source_sha = runtime.resolve_target_branch_sha(source_branch).strip().lower()
    target_sha = runtime.resolve_target_branch_sha(target_branch).strip().lower()
    recorded_target = pause_meta.get("target_sha")
    if source_sha != run.head_sha.strip().lower() or (
        isinstance(recorded_target, str)
        and recorded_target.strip()
        and recorded_target.strip().lower() != target_sha
    ):
        return runtime.pause_cb(
            spec,
            run,
            f"Promotion refs drifted since boundary approval for {spec.id} "
            f"(source={source_sha[:12]}, target={target_sha[:12]}); "
            "fresh holistic review and boundary authorization are required.",
            handoff_stage=h_stage,
        )

    all_specs = runtime.spec_store.list_specs(include_archived=True)
    unpromoted = promotion.select_unpromoted_members(spec, all_specs)
    envelope_spec = promotion.build_promotion_envelope(spec, unpromoted)
    promo_env_sha = compute_promotion_envelope_sha(
        spec,
        envelope_spec,
        source_branch=source_branch,
        target_branch=target_branch,
        source_sha=source_sha,
        target_sha=target_sha,
    )
    lessons = runtime.lesson_provider(envelope_spec)
    max_rounds = runtime.config.max_autofix_rounds if runtime.config.promotion_autofix else 0
    verify_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=h_stage,
        max_autofix_rounds=max_rounds,
        verify_cmd=verify_cmd,
        coding_runner=runtime.converge_runner,
        review_runner=runtime.converge_review_runner,
        sync_pr=True,
        check_remote_ci=True,
        force_push=False,
        commit_round0=False,
        skip_review=not spec.integration_review,
        verify_with_trial_merge=(spec.base_sync_strategy == BaseSyncStrategy.TRIAL_MERGE),
        allow_autofix=runtime.config.promotion_autofix,
        post_review_comments=True,
        pr_body_renderer=lambda pr_ctx: promotion.render_promotion_pr_body(
            spec, unpromoted, ctx=pr_ctx
        ),
        review_label="Holistic Promotion Review",
        commit_scope="promotion",
    )
    outcome = convergence.run(
        spec=spec,
        run=run,
        worktree_path=wt_path,
        base_sha=run.base_sha,
        cfg=conv_cfg,
        active_lessons=lessons,
        immutability_guard=guard,
        boundary_spec=envelope_spec,
        boundary_spec_sha=promo_env_sha,
        target_sha=target_sha,
        initial_round=run.autofix_round,
        stop_event=stop_event,
    )
    return finalize_promotion_convergence(
        runtime,
        merge_queue,
        spec=spec,
        outcome=outcome,
        worktree_path=wt_path,
        land_base=outcome.base_sha,
        verify_cmd=verify_cmd,
        handoff_stage=h_stage,
        stop_event=stop_event,
    )


def _restore_prior_ledger(runtime: EngineRuntime, run: RunRecord) -> list[ReviewFinding]:
    """Reconstruct frozen Round-(N-1) blocking ledger from SQLite when resuming Auto-Fix round."""
    if run.autofix_round <= 0:
        return []
    all_findings = runtime.store.list_findings(run.id)
    earlier_rounds = sorted({f.round_num for f in all_findings if f.round_num < run.autofix_round})
    if not earlier_rounds:
        return []
    prev_round = earlier_rounds[-1]
    return build_issue_ledger([f for f in all_findings if f.round_num == prev_round])


def resume_after_boundary_approval(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    promotion: Any,
    *,
    spec: SpecContract,
    run: RunRecord,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume directly into `ConvergenceLoop` without `prepare_worktree` or re-running Coding."""
    if spec.is_promotion:
        return resume_promotion_after_boundary_approval(
            runtime, convergence, merge_queue, promotion, spec=spec, run=run, stop_event=stop_event
        )

    h_stage = HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
    if not run.worktree_path or not run.base_sha:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume run {run.id}: missing retained worktree_path or base_sha.",
            handoff_stage=h_stage,
        )
    wt = Path(run.worktree_path)
    base_sha = run.base_sha
    if not wt.is_dir():
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume run {run.id}: retained worktree {wt} no longer exists.",
            handoff_stage=h_stage,
        )

    guard = SpecImmutabilityGuard(runtime.spec_store, spec)
    lessons = list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    pause_meta = find_pause_event_meta(runtime, run.id, run.pause_revision)
    raw_prev_head = pause_meta.get("prev_head_sha")
    prev_head_sha = raw_prev_head if isinstance(raw_prev_head, str) and raw_prev_head else None
    initial_ledger = _restore_prior_ledger(runtime, run)

    existing_pr: PullRequestInfo | None = None
    if run.pr_number is not None:
        existing_pr = runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=run.pr_number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if existing_pr is not None and existing_pr.state == PullRequestState.MERGED:
            return merge_queue.record_external_merge(spec, run, existing_pr)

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
            initial_frozen_ledger=initial_ledger,
            stop_event=stop_event,
        )
        if not out.passed:
            return out.run

        run = out.run
        head_sha = out.head_sha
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

    # RunStage.FULL or RunStage.CONVERGE
    c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    coding_runner = runtime.runner if run.stage == RunStage.FULL else runtime.converge_runner
    review_runner = (
        runtime.review_runner if run.stage == RunStage.FULL else runtime.converge_review_runner
    )
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        verify_cmd=c_cmd,
        coding_runner=coding_runner,
        review_runner=review_runner,
        sync_pr=True,
        check_remote_ci=True,
        commit_round0=False,
        skip_review=False,
        post_review_comments=True,
        commit_scope="full" if run.stage == RunStage.FULL else "converge",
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
        initial_frozen_ledger=initial_ledger,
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
