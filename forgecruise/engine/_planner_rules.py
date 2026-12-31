"""Exclusivity, review-gate projection, and Phase 2 / verified-PR rules for `WorkPlanner`."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Sequence
from typing import Any

from forgecruise.config import (
    HandoffMode,
    PathOverlapPolicy,
    WorkerRole,
)
from forgecruise.engine._conflict_resolve import (
    is_conflict_auto_resolve_eligible,
    is_promotion_conflict_auto_resolve_enabled,
    probe_pinned_conflict,
    replay_conflict_attempts,
)
from forgecruise.engine._git_ops import PROMOTION_FETCH_TIMEOUT_SEC
from forgecruise.engine._helpers import (
    DEFAULT_CLAIM_STALE_AFTER_SEC,
    VerifyProfileError,
    _matches_owner,
    check_merge_after_prerequisites,
)
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.handoff import _is_envelope_expired
from forgecruise.models import (
    ControlIntent,
    ControlIntentKind,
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
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
)
from forgecruise.research.seed import is_seeded_spec_admissible
from forgecruise.workspace import MergeTreeProbeResult, WorkspaceError, paths_may_overlap

ACTIVE_CLAIM_STATES = frozenset(
    {HandoffState.CLAIMING, HandoffState.RUNNING, HandoffState.CONVERGING}
)


def _is_research_or_inadmissible_seed(runtime: EngineRuntime, spec: SpecContract) -> bool:
    """Fail closed for research-managed SPIKEs and unadmitted seeded delivery Specs."""
    if runtime.is_research_managed(spec.id, spec):
        return True
    if spec.seed_binding is not None:
        return not is_seeded_spec_admissible(spec, runtime.store, project_id=runtime.project_id)
    return False


PromotionCheck = Callable[[SpecContract, list[SpecContract]], bool]


def pending_promotion_members(
    spec: SpecContract,
    specs: list[SpecContract],
    *,
    research_managed_ids: Collection[str] | None = None,
) -> list[str]:
    """Return delivery members still blocking branch drain for the planner and CLI."""
    if not spec.wait_for_branch_specs:
        return []
    managed_ids = {sid.strip().upper() for sid in (research_managed_ids or ())}
    return [
        member.id
        for member in specs
        if member.id != spec.id
        and member.target_branch == spec.promote_from
        and member.research is None
        and member.id.strip().upper() not in managed_ids
        and member.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
    ]


def promotion_members_ready(
    spec: SpecContract,
    specs: list[SpecContract],
    *,
    research_managed_ids: Collection[str] | None = None,
) -> bool:
    return bool(spec.promote_from) and not pending_promotion_members(
        spec, specs, research_managed_ids=research_managed_ids
    )


def promotion_members_ready_for_runtime(
    runtime: EngineRuntime,
    spec: SpecContract,
    specs: list[SpecContract],
) -> bool:
    """Check promotion branch drain excluding both YAML research specs and durable attempts."""
    getter = getattr(runtime.store, "list_research_managed_spec_ids", None)
    raw = getter(project_id=runtime.project_id) if callable(getter) else None
    managed_ids = raw if isinstance(raw, set) else None
    return promotion_members_ready(spec, specs, research_managed_ids=managed_ids)


ConflictProbe = Callable[[str, str], MergeTreeProbeResult | None]


def dispatch_conflict_probe(
    runtime: EngineRuntime, stop_event: threading.Event | None
) -> ConflictProbe:
    """Bound target refreshes across this dispatch pass, including failed fetches."""
    refreshed: dict[str, bool] = {}
    deadline: float | None = None

    def probe(target: str, head: str) -> MergeTreeProbeResult | None:
        nonlocal deadline
        if refreshed.get(target) is False or (stop_event and stop_event.is_set()):
            return None
        if deadline is None:
            deadline = time.monotonic() + PROMOTION_FETCH_TIMEOUT_SEC
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        result = probe_pinned_conflict(
            runtime,
            target_branch=target,
            head_sha=head,
            fetch=target not in refreshed,
            stop_event=stop_event,
            timeout_sec=remaining,
        )
        refreshed[target] = bool(result.target_sha)
        return result

    return probe


def dispatch_promotion_check(
    runtime: EngineRuntime, check: PromotionCheck, stop_event: threading.Event | None
) -> PromotionCheck:
    """Bound the total remote refresh time across eligible promotions in this pass."""
    deadline: float | None = None

    def drained(spec: SpecContract, specs: list[SpecContract]) -> bool:
        nonlocal deadline
        if spec.promote_from and runtime.should_check_remote_publication():
            if deadline is None:
                deadline = time.monotonic() + PROMOTION_FETCH_TIMEOUT_SEC
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                runtime.git_ops.fetch_promotion_refs(
                    spec.promote_from,
                    spec.target_branch,
                    stop_event=stop_event,
                    timeout_sec=remaining,
                )
            except (WorkspaceError, OSError):
                return False
        return check(spec, specs)

    return drained


def has_branch_promotion_conflict(
    candidate: SpecContract, running_specs: Sequence[SpecContract]
) -> bool:
    for active in running_specs:
        if (
            active.id == candidate.id
            or active.research is not None
            or candidate.research is not None
        ):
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
    """Best-effort coarse-scope overlap check under `path_overlap_policy: defer`.

    Includes `authorized_protected_paths` alongside `allowed_paths`. Under
    `allowed_paths_mode: advisory`, this acts as best-effort coarse-scope partitioning while
    `MergeQueue.land()` branch-locked `trial_merge_verify` catches and serializes any rare
    cross-module overlap safely.
    """
    if runtime.config.path_overlap_policy != PathOverlapPolicy.DEFER or candidate.is_promotion:
        return None
    for active in running_specs:
        if (
            active.id == candidate.id
            or active.is_promotion
            or active.research is not None
            or candidate.research is not None
        ):
            continue
        if active.target_branch == candidate.target_branch and paths_may_overlap(
            candidate.allowed_paths,
            active.allowed_paths,
            authorized_protected_a=candidate.authorized_protected_paths,
            authorized_protected_b=active.authorized_protected_paths,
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
            branch_name=branch_name,
            pr_number=pr_number,
            spec_id=spec_id,
            run_id=run_id,
            observe_only=True,
        )
    return pr_cache[key]


def plan_matches_latest_run(plan: Any, latest: RunRecord | None) -> bool:
    """Return True only when a cached `WorkPlan` still matches current SQLite latest run state."""
    p_run: RunRecord | None = plan.latest_run
    if (p_run.id if p_run else None) != (latest.id if latest else None):
        return False
    if p_run is not None and latest is not None:
        return p_run.phase == latest.phase and p_run.head_sha == latest.head_sha
    return True


def has_verified_open_pr_for_resume(
    runtime: EngineRuntime,
    spec: SpecContract,
    latest: RunRecord | None,
    pr_cache: dict[tuple[str, int | None], PullRequestInfo | None],
    *,
    handoff: HandoffEnvelope | None = None,
) -> tuple[PullRequestInfo, str, bool] | None:
    """Return `(pr, live_sha, can_skip_local_checks)` for a retried Spec with a verified open PR."""
    if (
        spec.is_promotion
        or latest is None
        or latest.phase != RunPhase.ABORTED
        or latest.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        or latest.boundary_approval is not None
        or latest.pr_number is None
        or not latest.head_sha
        or not runtime.sandbox.branch_exists(latest.branch_name)
    ):
        return None
    pr = cached_get_pr(runtime, pr_cache, latest.branch_name, latest.pr_number, spec.id, latest.id)
    if (
        pr is None
        or pr.state != PullRequestState.OPEN
        or validate_pr_branch_identity(spec, latest.branch_name, pr)
    ):
        return None
    live_sha = runtime.resolve_live_pr_head_sha(latest.branch_name, pr)
    if not live_sha or live_sha != latest.head_sha:
        return None
    pr_head_synced = not pr.head_sha or pr.head_sha == live_sha
    if not pr.mergeable:
        if not pr_head_synced or not is_conflict_auto_resolve_eligible(runtime.config, spec):
            return None
        return pr, live_sha, False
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
        and s.status != StepStatus.PASSED
        for s in round_steps[last_v + 1 :]
    ):
        return None
    try:
        dispatch_vprof = runtime.resolve_verify_profile(spec, stage="dispatch")
        converge_vprof = runtime.resolve_verify_profile(spec, stage="converge")
        expected_fp = runtime.verification_fingerprint(spec, live_sha)
    except VerifyProfileError:
        return pr, live_sha, False
    profiles_match = (
        runtime.resolve_review_profile(stage="dispatch", spec=spec)
        == runtime.resolve_review_profile(stage="converge", spec=spec)
        and dispatch_vprof == converge_vprof
        and runtime.converge_review_runner is runtime.review_runner
    )
    if latest.stage == RunStage.DISPATCH:
        can_skip_local = profiles_match
    elif latest.stage == RunStage.FULL and not profiles_match:
        last_pr_sync = max(
            (i for i, s in enumerate(round_steps) if s.kind == StepKind.PR_SYNC),
            default=-1,
        )
        can_skip_local = last_v > last_pr_sync
    else:
        can_skip_local = True
    if not runtime.verify_executor_allows_reuse(source_host=latest.executor_host):
        can_skip_local = False
    if runtime.store.has_pending_control_intent(spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)):
        can_skip_local = False
    if handoff is not None and (
        not runtime.verify_executor_allows_reuse(source_host=handoff.executor_host)
        or handoff.verify_profile != converge_vprof
        or (
            handoff.review_profile is not None
            and handoff.review_profile
            != runtime.resolve_review_profile(stage="converge", spec=spec)
        )
    ):
        can_skip_local = False
    return (
        pr,
        live_sha,
        can_skip_local
        and not any(step.status == StepStatus.RUNNING for step in round_steps)
        and runtime.store.verification_matches(latest.id, expected_fp),
    )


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
    is_promotion_drained: PromotionCheck,
    make_plan: Callable[..., Any],
) -> Any | None:
    """Evaluate a `READY` Spec in Phase 2 (Research, Promotion, verified resume, Dispatch, Full)."""
    if spec.kind == SpecKind.SPIKE and spec.research is not None and not spec.is_promotion:
        if runtime.branch_policy_error(spec) is not None:
            return None
        if not runtime.are_dependencies_merged(spec, by_id):
            return None
        lane = runtime.research_lane
        if lane is not None and lane.can_plan_research(spec, latest=latest, specs_by_id=by_id):
            return make_plan(
                spec,
                "research",
                RunStage.FULL,
                f"Ready for isolated research execution ({spec.research.backend}).",
                latest_run=latest,
            )
        return None
    if _is_research_or_inadmissible_seed(runtime, spec):
        return None
    if runtime.branch_policy_error(spec) is not None:
        return None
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

    if envelope is not None and (
        envelope.state in {HandoffState.NEEDS_HUMAN, HandoffState.MERGED}
        or (
            envelope.state in ACTIVE_CLAIM_STATES
            and not _is_envelope_expired(envelope, stale_after_sec=DEFAULT_CLAIM_STALE_AFTER_SEC)
        )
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

    if envelope is not None and envelope.state == HandoffState.READY_FOR_CONVERGE:
        return None

    if effective_role in {WorkerRole.ALL, WorkerRole.CONVERGE}:
        verified = has_verified_open_pr_for_resume(
            runtime, spec, latest, pr_cache, handoff=envelope
        )
        if verified is not None:
            resumed_pr, live_sha, can_skip_local = verified
            reason = (
                f"Resuming verified open PR #{resumed_pr.number} "
                f"at {live_sha[:8]} directly into Converge."
                if can_skip_local
                else (
                    f"Resuming open PR #{resumed_pr.number} at {live_sha[:8]} into Converge "
                    "for Converge review/verification."
                )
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
                resume_verified_head_sha=live_sha if can_skip_local else None,
            )

    if not matches_dispatch_mode(runtime, spec, effective_role):
        return None

    action = "dispatch" if effective_role == WorkerRole.DISPATCH else "execute"
    stage = RunStage.DISPATCH if action == "dispatch" else RunStage.FULL
    reason = (
        f"Ready for local dispatch ({spec.dispatch_mode.value})."
        if action == "dispatch"
        else f"Ready for full autonomous execution ({spec.dispatch_mode.value})."
    )
    return make_plan(spec, action, stage, reason, latest_run=latest, handoff=envelope)


def filter_interrupted_boundary_envelopes(
    runtime: EngineRuntime,
    *,
    executable_plans: Sequence[Any],
    envelopes: dict[str, HandoffEnvelope],
    in_flight_specs: Sequence[SpecContract] | None,
    resume_action_name: str,
) -> dict[str, HandoffEnvelope]:
    """Exclude self-interrupted remote boundary-resume markers from active-claim blocking."""
    in_flight_ids = {item.id for item in (in_flight_specs or ())}
    local_host = runtime.config.resolved_host_id()
    active_envelopes = dict(envelopes)
    for plan in executable_plans:
        if (
            plan.action != resume_action_name
            or plan.boundary_intent is None
            or plan.latest_run is None
            or plan.spec.id in in_flight_ids
        ):
            continue
        payload = plan.boundary_intent.payload
        raw_run_id = payload.get("run_id")
        transition_id = payload.get("transition_id")
        env_key = plan.spec.id.upper()
        env = active_envelopes.get(env_key)
        if (
            env is not None
            and isinstance(raw_run_id, str)
            and isinstance(transition_id, str)
            and transition_id
            and env.executor_host == local_host
            and env.reason
            == (f"Resuming {plan.spec.id} ({raw_run_id}) after boundary approval {transition_id}.")
        ):
            active_envelopes.pop(env_key, None)
    return active_envelopes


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


def _is_strict_ancestor(runtime: EngineRuntime, ancestor_sha: str, descendant_sha: str) -> bool:
    """Return True iff `ancestor_sha` is a strict Git ancestor of `descendant_sha`."""
    anc = ancestor_sha.strip()
    desc = descendant_sha.strip()
    if not anc or not desc or anc == desc or anc.startswith("-") or desc.startswith("-"):
        return False
    try:
        proc = runtime.run_target_git(["merge-base", "--is-ancestor", anc, desc], check=False)
    except (WorkspaceError, OSError):
        return False
    return proc.returncode == 0


def _resolve_live_promotion_conflict_eval_spec(
    runtime: EngineRuntime,
    spec: SpecContract,
    latest: RunRecord,
    *,
    target_sha: str,
) -> SpecContract | None:
    """Compute the live Promotion member envelope for conflict eligibility during planning."""
    if not latest.head_sha or not latest.base_sha or not target_sha:
        return None
    from forgecruise.engine.promotion import PromotionEnvelope

    try:
        if runtime._check_promotion_target_history(spec, latest.base_sha, target_sha):
            return None
        _, live_envelope, _ = PromotionEnvelope(runtime).compute_promotion_envelope_and_digest(
            spec,
            source_sha=latest.head_sha,
            target_sha=target_sha,
            audit_base_sha=latest.base_sha,
        )
    except WorkspaceError:
        return None
    return live_envelope


def plan_awaiting_or_paused_phase1(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    latest: RunRecord | None,
    envelope: HandoffEnvelope | None,
    deps_merged: bool,
    pr_cache: dict[tuple[str, int | None], PullRequestInfo | None],
    make_plan: Callable[..., Any],
    by_id: dict[str, SpecContract] | None = None,
    conflict_probe: ConflictProbe | None = None,
) -> tuple[bool, Any | None]:
    """Handle Phase 1a (awaiting approval) & 1b (paused with PR); returns `(handled, plan)`."""
    if _is_research_or_inadmissible_seed(runtime, spec):
        return True, None
    if spec.is_promotion and (latest is None or latest.pr_number is None):
        return True, None
    if (
        latest is not None
        and latest.phase == RunPhase.NEEDS_HUMAN
        and latest.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    ):
        pr = cached_get_pr(
            runtime, pr_cache, latest.branch_name, latest.pr_number, spec.id, latest.id
        )
        if pr is None or validate_pr_branch_identity(spec, latest.branch_name, pr):
            return True, None
        if pr.state == PullRequestState.MERGED:
            msg = f"PR #{pr.number} was merged externally."
            return True, make_plan(
                spec,
                "record_external_merge",
                RunStage.CONVERGE,
                msg,
                pr,
                latest,
                envelope,
                pr.head_sha,
            )
        if runtime.branch_policy_error(spec) is not None:
            return True, None
        if not deps_merged:
            return True, None
        live_sha = (
            runtime.resolve_live_pr_head_sha(latest.branch_name, pr)
            if pr.state == PullRequestState.OPEN and latest.head_sha
            else None
        )
        # Wait when host PR head lags behind `latest.head_sha`:
        # - non-LocalGit hosts: `live_sha == pr.head_sha` is a strict ancestor of `latest.head_sha`
        # - LocalGit hosts: `live_sha == latest.head_sha` while `pr.head_sha != latest.head_sha`
        if (
            pr.state == PullRequestState.OPEN
            and latest.head_sha
            and (
                (
                    live_sha
                    and live_sha != latest.head_sha
                    and _is_strict_ancestor(runtime, live_sha, latest.head_sha)
                )
                or (
                    pr.head_sha
                    and pr.head_sha != latest.head_sha
                    and (not live_sha or live_sha == latest.head_sha)
                )
            )
        ):
            return True, None
        if live_sha and latest.head_sha and live_sha != latest.head_sha:
            if spec.is_promotion:
                return True, None
            msg = f"PR #{pr.number} head_sha advanced ({latest.head_sha[:8]} -> {live_sha[:8]})."
            return True, make_plan(
                spec,
                "converge",
                RunStage.CONVERGE,
                msg,
                pr,
                latest,
                envelope,
                live_sha,
                allow_resumable_needs_human=True,
            )
        merge_after_blocked = False
        if by_id is not None and spec.merge_after:
            closed_ma, pending_ma = check_merge_after_prerequisites(spec, by_id)
            merge_after_blocked = bool(closed_ma or pending_ma)
        controls = runtime.store.get_spec_controls(spec.id)
        spec_held = controls.held or runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.HOLD,)
        )
        pending_profile_escalation = runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        )
        if pending_profile_escalation:
            return True, None
        if (
            pr.state == PullRequestState.OPEN
            and spec.kind != SpecKind.SPIKE
            and not spec_held
            and controls.forced_verify_profile
            and latest.head_sha
        ):
            try:
                expected_fp = runtime.verification_fingerprint(
                    spec, latest.head_sha, boundary_approval=latest.boundary_approval
                )
            except VerifyProfileError:
                return True, None
            if not runtime.store.verification_matches(latest.id, expected_fp):
                if spec.is_promotion and (
                    live_sha != latest.head_sha or pr.head_sha != latest.head_sha
                ):
                    return True, None
                msg = (
                    f"Verify profile escalated to {controls.forced_verify_profile!r} for "
                    f"{spec.id}; routing PR #{pr.number} to Converge for re-verification."
                )
                return True, make_plan(
                    spec,
                    "promotion" if spec.is_promotion else "converge",
                    RunStage.CONVERGE,
                    msg,
                    pr,
                    latest,
                    envelope,
                    live_sha or latest.head_sha,
                    allow_resumable_needs_human=True,
                )
        conflict_config_eligible = (
            is_promotion_conflict_auto_resolve_enabled(runtime.config)
            if spec.is_promotion
            else is_conflict_auto_resolve_eligible(runtime.config, spec)
        )
        if (
            pr.state == PullRequestState.OPEN
            and spec.kind != SpecKind.SPIKE
            and not spec_held
            and conflict_config_eligible
            and latest.head_sha
        ):
            prior_attempts = replay_conflict_attempts(
                runtime, spec_id=spec.id, branch_name=latest.branch_name
            )
            if len(prior_attempts) < runtime.config.max_conflict_resolve_rounds:
                probe = (
                    conflict_probe(spec.target_branch, latest.head_sha)
                    if conflict_probe
                    else probe_pinned_conflict(
                        runtime, target_branch=spec.target_branch, head_sha=latest.head_sha
                    )
                )
                if probe is not None and probe.status == "conflict":
                    live_eval_spec: SpecContract | None = (
                        _resolve_live_promotion_conflict_eval_spec(
                            runtime,
                            spec,
                            latest,
                            target_sha=probe.target_sha,
                        )
                        if spec.is_promotion
                        else spec
                    )
                    if live_eval_spec is not None and is_conflict_auto_resolve_eligible(
                        runtime.config, spec, eval_spec=live_eval_spec
                    ):
                        action = "promotion" if spec.is_promotion else "converge"
                        label = "Promotion" if spec.is_promotion else "Converge"
                        msg = (
                            f"PR #{pr.number} has a verified merge conflict with "
                            f"{spec.target_branch!r}; routing to workspace-backed {label}."
                        )
                        return True, make_plan(
                            spec,
                            action,
                            RunStage.CONVERGE,
                            msg,
                            pr,
                            latest,
                            envelope,
                            latest.head_sha,
                            allow_resumable_needs_human=True,
                        )
        if (
            pr.state == PullRequestState.OPEN
            and spec.kind != SpecKind.SPIKE
            and not spec_held
            and not merge_after_blocked
            and not runtime.has_stale_spike_approval(spec, latest, pr)
            and runtime.is_pr_ready_to_merge(spec.target_branch, pr)
        ):
            msg = f"PR #{pr.number} is approved and checks are green."
            return True, make_plan(
                spec, "complete_merge", RunStage.CONVERGE, msg, pr, latest, envelope, pr.head_sha
            )
        return True, None

    if latest and latest.phase == RunPhase.NEEDS_HUMAN and latest.pr_number is not None:
        pr = cached_get_pr(
            runtime, pr_cache, latest.branch_name, latest.pr_number, spec.id, latest.id
        )
        if pr is not None:
            if validate_pr_branch_identity(spec, latest.branch_name, pr):
                return True, None
            if pr.state == PullRequestState.MERGED:
                msg = f"PR #{pr.number} was merged externally."
                return True, make_plan(
                    spec,
                    "record_external_merge",
                    RunStage.CONVERGE,
                    msg,
                    pr,
                    latest,
                    envelope,
                    pr.head_sha,
                )
            if (
                not spec.is_promotion
                and deps_merged
                and runtime.branch_policy_error(spec) is None
                and pr.state == PullRequestState.OPEN
                and latest.head_sha
            ):
                live_sha = runtime.resolve_live_pr_head_sha(latest.branch_name, pr)
                if (
                    live_sha
                    and live_sha != latest.head_sha
                    and not _is_strict_ancestor(runtime, live_sha, latest.head_sha)
                ):
                    msg = (
                        f"Detected manual push on PR #{pr.number} "
                        f"({latest.head_sha[:8]} -> {live_sha[:8]})."
                    )
                    return True, make_plan(
                        spec,
                        "converge",
                        RunStage.CONVERGE,
                        msg,
                        pr,
                        latest,
                        envelope,
                        live_sha,
                        allow_resumable_needs_human=True,
                    )
    return spec.is_promotion, None


def plan_boundary_resume(
    runtime: EngineRuntime,
    spec: SpecContract,
    *,
    intent: ControlIntent,
    latest: RunRecord | None,
    envelope: HandoffEnvelope | None,
    deps_merged: bool,
    effective_role: WorkerRole,
    action_name: str,
    make_plan: Callable[..., Any],
    promotion_drained: bool = True,
) -> Any | None:
    """Validate scheduling invariants and plan a pending `APPROVE_BOUNDARY` resume."""
    if _is_research_or_inadmissible_seed(runtime, spec):
        return None
    if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT}:
        return None
    if runtime.branch_policy_error(spec) is not None:
        return None
    if (spec.spec_review and not spec.spec_approved) or not deps_merged:
        return None
    if spec.is_promotion and not promotion_drained:
        return None
    if (
        latest is None
        or latest.phase != RunPhase.NEEDS_HUMAN
        or latest.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        or latest.boundary_check is None
        or not latest.boundary_check.waivable
        or bool(latest.boundary_check.nonwaivable_reasons)
        or not latest.head_sha
    ):
        return None

    payload = intent.payload
    raw_rev = payload.get("pause_revision")
    if (
        payload.get("run_id") != latest.id
        or payload.get("head_sha") != latest.head_sha
        or isinstance(raw_rev, bool)
        or not isinstance(raw_rev, int)
        or raw_rev != latest.pause_revision
    ):
        return None

    if runtime.handoff_enabled() and latest.executor_host != runtime.config.resolved_host_id():
        return None
    if effective_role == WorkerRole.DISPATCH and (
        spec.is_promotion or latest.stage != RunStage.DISPATCH
    ):
        return None
    if (
        effective_role == WorkerRole.CONVERGE
        and not spec.is_promotion
        and latest.stage != RunStage.CONVERGE
    ):
        return None

    return make_plan(
        spec=spec,
        action=action_name,
        stage=latest.stage,
        reason=(
            f"Boundary approval queued (intent #{intent.id}) for "
            f"{latest.id} at {latest.head_sha[:8]}."
        ),
        latest_run=latest,
        handoff=envelope,
        head_sha=latest.head_sha,
        allow_resumable_needs_human=True,
        intent_id=intent.id,
        boundary_intent=intent,
    )


def rotate_promotion_candidates(
    ordered_candidates: list[SpecContract],
    executable: dict[str, Any],
    cursor: int,
) -> tuple[list[SpecContract], int]:
    """Rotate ordinary promotion candidates across passes for bounded refresh fairness."""
    promo_indices = [
        idx
        for idx, item in enumerate(ordered_candidates)
        if executable[item.id].action == "promotion"
    ]
    if len(promo_indices) <= 1:
        return ordered_candidates, cursor
    offset = cursor % len(promo_indices)
    rotated = [ordered_candidates[i] for i in promo_indices[offset:] + promo_indices[:offset]]
    result = list(ordered_candidates)
    for pos, spec_item in zip(promo_indices, rotated, strict=True):
        result[pos] = spec_item
    return result, (offset + 1) % len(promo_indices)


def collect_boundary_resume_plans(
    runtime: EngineRuntime,
    *,
    specs: list[SpecContract],
    by_id: dict[str, SpecContract],
    envelopes_by_id: dict[str, HandoffEnvelope],
    effective_role: WorkerRole,
    effective_owner: str | None,
    normalized_spec_id: str | None,
    promotion_drained: PromotionCheck,
    action_name: str,
    make_plan: Callable[..., Any],
) -> tuple[list[Any], set[str]]:
    """Collect executable `APPROVE_BOUNDARY` resume plans without starving newer intents."""
    pending_by_spec: dict[str, list[ControlIntent]] = {}
    for intent in runtime.store.list_pending_intents(limit=None):
        if intent.kind == ControlIntentKind.APPROVE_BOUNDARY:
            pending_by_spec.setdefault(intent.spec_id, []).append(intent)
    plans: list[Any] = []
    queued: set[str] = set()
    if not pending_by_spec:
        return plans, queued
    for spec in specs:
        if (normalized_spec_id and spec.id != normalized_spec_id) or not _matches_owner(
            spec, effective_owner
        ):
            continue
        b_intents = pending_by_spec.get(spec.id.upper())
        if not b_intents:
            continue
        latest_run = runtime.store.get_latest_run_for_spec(spec.id)
        spec_env = envelopes_by_id.get(spec.id.upper())
        deps_ok = runtime.are_dependencies_merged(spec, by_id)
        promo_ok = not spec.is_promotion or promotion_drained(spec, specs)
        for b_intent in b_intents:
            b_plan = plan_boundary_resume(
                runtime,
                spec,
                intent=b_intent,
                latest=latest_run,
                envelope=spec_env,
                deps_merged=deps_ok,
                effective_role=effective_role,
                action_name=action_name,
                make_plan=make_plan,
                promotion_drained=promo_ok,
            )
            if b_plan is not None:
                plans.append(b_plan)
                queued.add(spec.id)
                break
    return plans, queued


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
