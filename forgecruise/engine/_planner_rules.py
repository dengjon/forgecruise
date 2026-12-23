"""Exclusivity, review-gate projection, and Phase 2 / verified-PR rules for `WorkPlanner`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from forgecruise.config import HandoffMode, PathOverlapPolicy, WorkerRole
from forgecruise.engine._helpers import DEFAULT_CLAIM_STALE_AFTER_SEC, _matches_owner
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.handoff import _is_envelope_expired
from forgecruise.models import (
    DispatchMode,
    HandoffEnvelope,
    HandoffState,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
)
from forgecruise.workspace import paths_may_overlap

ACTIVE_CLAIM_STATES = frozenset(
    {HandoffState.CLAIMING, HandoffState.RUNNING, HandoffState.CONVERGING}
)


def has_branch_promotion_conflict(
    candidate: SpecContract, running_specs: Sequence[SpecContract]
) -> bool:
    for active in running_specs:
        if active.id == candidate.id:
            continue
        if (
            candidate.is_promotion
            and candidate.promote_from
            and (
                active.target_branch == candidate.promote_from
                or active.promote_from == candidate.promote_from
            )
        ):
            return True
        if (
            active.is_promotion
            and active.promote_from
            and (
                candidate.target_branch == active.promote_from
                or candidate.promote_from == active.promote_from
            )
        ):
            return True
    return False


def find_path_overlap_conflict(
    runtime: EngineRuntime, candidate: SpecContract, running_specs: Sequence[SpecContract]
) -> str | None:
    if runtime.config.path_overlap_policy != PathOverlapPolicy.DEFER or candidate.is_promotion:
        return None
    for active in running_specs:
        if active.id == candidate.id or active.is_promotion:
            continue
        if active.target_branch == candidate.target_branch and paths_may_overlap(
            candidate.allowed_paths, active.allowed_paths
        ):
            return active.id
    return None


def matches_dispatch_mode(
    runtime: EngineRuntime, spec: SpecContract, effective_role: WorkerRole
) -> bool:
    if effective_role == WorkerRole.CONVERGE:
        return False
    if effective_role == WorkerRole.DISPATCH:
        return spec.dispatch_mode in {DispatchMode.LOCAL, DispatchMode.ANY}
    if runtime.config.handoff_mode == HandoffMode.GIT_STATE:
        return spec.dispatch_mode in {DispatchMode.SHARED, DispatchMode.ANY}
    return True


def project_spec_review_gates(
    runtime: EngineRuntime,
    *,
    specs: list[SpecContract],
    prev_indexed_by_id: dict[str, SpecContract],
    effective_role: WorkerRole,
    effective_owner: str | None,
    normalized_spec_id: str | None,
) -> None:
    """Project `SPEC_REVIEW_REQUIRED` strictly via SQLite/events without dirtying `spec.md`."""
    for spec in specs:
        if normalized_spec_id and spec.id != normalized_spec_id:
            continue
        if (
            not _matches_owner(spec, effective_owner)
            or spec.archived
            or spec.status != SpecStatus.READY
        ):
            continue
        if spec.is_promotion and effective_role == WorkerRole.DISPATCH:
            continue
        if not spec.is_promotion and not matches_dispatch_mode(runtime, spec, effective_role):
            continue
        latest = runtime.store.get_latest_run_for_spec(spec.id)
        if latest is not None and (
            latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN
        ):
            continue
        if spec.spec_review and not spec.spec_approved:
            prev = prev_indexed_by_id.get(spec.id)
            if prev is None or prev.status != SpecStatus.REVIEW_REQUIRED:
                runtime.store.append_event(
                    "spec.review_required",
                    f"Spec {spec.id} requires human spec approval before execution.",
                    spec_id=spec.id,
                )


def cached_get_pr(
    runtime: EngineRuntime,
    pr_cache: dict[tuple[str, int | None], PullRequestInfo | None],
    branch_name: str,
    pr_number: int | None,
    spec_id: str,
    run_id: str | None = None,
) -> PullRequestInfo | None:
    key = (branch_name, pr_number)
    if key not in pr_cache:
        pr_cache[key] = runtime.safe_get_pull_request(
            branch_name=branch_name, pr_number=pr_number, spec_id=spec_id, run_id=run_id
        )
    return pr_cache[key]


def has_verified_open_pr_for_resume(
    runtime: EngineRuntime,
    spec: SpecContract,
    latest: RunRecord | None,
    pr_cache: dict[tuple[str, int | None], PullRequestInfo | None],
) -> tuple[PullRequestInfo, str] | None:
    """Return `(pr, live_sha)` when a retried Spec already has a verified open PR at head."""
    if (
        spec.is_promotion
        or latest is None
        or latest.phase != RunPhase.ABORTED
        or latest.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        or latest.pr_number is None
        or not latest.head_sha
        or not runtime.sandbox.branch_exists(latest.branch_name)
    ):
        return None
    pr = cached_get_pr(runtime, pr_cache, latest.branch_name, latest.pr_number, spec.id, latest.id)
    if pr is None or pr.state != PullRequestState.OPEN or not pr.mergeable:
        return None
    live_sha = runtime.resolve_live_pr_head_sha(latest.branch_name, pr)
    if not live_sha or live_sha != latest.head_sha:
        return None
    round_steps = [
        s for s in runtime.store.list_steps(latest.id) if s.round_num == latest.autofix_round
    ]
    if not (
        any(s.kind == StepKind.REVIEW and s.status == StepStatus.PASSED for s in round_steps)
        and any(s.kind == StepKind.VERIFY and s.status == StepStatus.PASSED for s in round_steps)
    ):
        return None
    last_v = max(
        i
        for i, s in enumerate(round_steps)
        if s.kind == StepKind.VERIFY and s.status == StepStatus.PASSED
    )
    if any(
        s.kind in {StepKind.PATH_CHECK, StepKind.REVIEW, StepKind.VERIFY}
        and s.status == StepStatus.FAILED
        for s in round_steps[last_v + 1 :]
    ):
        return None
    return pr, live_sha


def plan_ready_phase2(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    specs: list[SpecContract],
    by_id: dict[str, SpecContract],
    envelope: HandoffEnvelope | None,
    latest: RunRecord | None,
    effective_role: WorkerRole,
    pr_cache: dict[tuple[str, int | None], PullRequestInfo | None],
    is_promotion_drained: Callable[[SpecContract, list[SpecContract]], bool],
    make_plan: Callable[..., Any],
) -> Any | None:
    """Evaluate a `READY` Spec in Phase 2 (Promotion, verified resume, Dispatch, or Execute)."""
    if latest and (latest.phase.is_transient or latest.phase == RunPhase.NEEDS_HUMAN):
        return None
    if (
        latest
        and latest.phase == RunPhase.HANDED_OFF
        and not (runtime.handoff_enabled() and envelope is None)
    ):
        return None
    if (spec.spec_review and not spec.spec_approved) or not runtime.are_dependencies_merged(
        spec, by_id
    ):
        return None

    if spec.is_promotion:
        if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE} and is_promotion_drained(
            spec, specs
        ):
            reason = (
                f"Promotion branch {spec.promote_from!r} drained and ready for "
                f"promotion into {spec.target_branch!r}."
            )
            return make_plan(
                spec, "promotion", RunStage.CONVERGE, reason, latest_run=latest, handoff=envelope
            )
        return None

    if not matches_dispatch_mode(runtime, spec, effective_role):
        return None
    if envelope is not None and (
        envelope.state
        in {HandoffState.NEEDS_HUMAN, HandoffState.READY_FOR_CONVERGE, HandoffState.MERGED}
        or (
            envelope.state in ACTIVE_CLAIM_STATES
            and not _is_envelope_expired(envelope, stale_after_sec=DEFAULT_CLAIM_STALE_AFTER_SEC)
        )
    ):
        return None

    if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
        verified = has_verified_open_pr_for_resume(runtime, spec, latest, pr_cache)
        if verified is not None:
            resumed_pr, live_sha = verified
            reason = (
                f"Resuming verified open PR #{resumed_pr.number} "
                f"at {live_sha[:8]} directly into Converge."
            )
            return make_plan(
                spec,
                "converge",
                RunStage.CONVERGE,
                reason,
                pr=resumed_pr,
                latest_run=latest,
                handoff=envelope,
                head_sha=live_sha,
                resume_verified_converge=True,
            )

    action = "dispatch" if effective_role == WorkerRole.DISPATCH else "execute"
    stage = RunStage.DISPATCH if action == "dispatch" else RunStage.FULL
    reason = (
        f"Ready for local dispatch ({spec.dispatch_mode.value})."
        if action == "dispatch"
        else f"Ready for full autonomous execution ({spec.dispatch_mode.value})."
    )
    return make_plan(spec, action, stage, reason, latest_run=latest, handoff=envelope)


def collect_active_running_specs(
    runtime: EngineRuntime,
    *,
    specs_by_id: dict[str, SpecContract],
    envelopes: dict[str, HandoffEnvelope],
    in_flight_specs: Sequence[SpecContract] | None,
) -> dict[str, SpecContract]:
    running_by_id: dict[str, SpecContract] = {a.id: a for a in (in_flight_specs or ())}
    for active_run in runtime.list_active_runs():
        if active_run.spec_id not in running_by_id and active_run.spec_id in specs_by_id:
            running_by_id[active_run.spec_id] = specs_by_id[active_run.spec_id]
    for env in envelopes.values():
        if (
            env.state in ACTIVE_CLAIM_STATES
            and not _is_envelope_expired(env, stale_after_sec=DEFAULT_CLAIM_STALE_AFTER_SEC)
            and env.spec_id not in running_by_id
            and env.spec_id in specs_by_id
        ):
            running_by_id[env.spec_id] = specs_by_id[env.spec_id]
    return running_by_id


def format_pending_work_item(plan: Any) -> dict[str, Any]:
    return {
        "spec_id": plan.spec.id,
        "title": plan.spec.title,
        "kind": plan.spec.kind.value,
        "action": plan.action,
        "stage": "converge" if plan.stage == RunStage.CONVERGE else "dispatch",
        "target_branch": plan.spec.target_branch,
        "owner": plan.spec.owner,
        "dispatch_mode": plan.spec.dispatch_mode.value,
        "pr_number": (
            plan.pr.number
            if plan.pr
            else (
                plan.handoff.pr_number
                if plan.handoff
                else (plan.latest_run.pr_number if plan.latest_run else None)
            )
        ),
        "head_sha": plan.head_sha,
        "reason": plan.reason,
    }
