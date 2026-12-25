"""Control-plane lifecycle operations (poll, claim, retry, abort, review/handoff primitives)."""

from __future__ import annotations

import contextlib
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import ValidationError

from forgecruise.config import SandboxKind, WorkerRole
from forgecruise.engine._convergence_ops import build_pr_report_context
from forgecruise.engine._helpers import (
    PathBoundaryViolationError,
    _matches_owner,
    _normalize_worker_role,
    build_handoff_envelope,
)
from forgecruise.engine._lifecycle import open_pr_and_build_handoff
from forgecruise.engine._planner_rules import plan_matches_latest_run
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._promotion_ops import (
    check_promotion_source_drift,
    lookup_paused_promote_from_remote_sha,
    resolve_remote_branch_sha,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceLoop
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import (
    RESUME_AFTER_BOUNDARY_APPROVAL,
    WorkPlan,
    WorkPlanner,
)
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BoundaryApprovalGrant,
    CheckStatus,
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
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
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner
from forgecruise.workspace import resolve_subprocess_stop_event

if TYPE_CHECKING:
    from forgecruise.engine.promotion import PromotionCoordinator

_TERMINAL_OR_DRAFT = frozenset({SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT})
_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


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
    grant: BoundaryApprovalGrant | None = None,
    spec_sha: str | None = None,
) -> HandoffEnvelope:
    base = base_sha or runtime.sandbox.resolve_base_sha(worktree_path, spec.target_branch)
    effective_spec_sha = spec_sha or compute_spec_sha(spec)
    boundary = runtime.check_path_boundaries(
        worktree_path,
        base,
        spec,
        grant=grant,
        spec_sha=effective_spec_sha,
    )
    if not boundary.passed:
        raise PathBoundaryViolationError(boundary)
    msg = commit_message or f"{spec.kind.value}: {spec.title} ({spec.id})"
    head = runtime.sandbox.commit_all(worktree_path, msg)
    post_boundary = runtime.check_path_boundaries(
        worktree_path,
        base,
        spec,
        grant=grant,
        spec_sha=effective_spec_sha,
    )
    if not post_boundary.passed:
        raise PathBoundaryViolationError(post_boundary)
    boundary = post_boundary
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


def lookup_boundary_pause_event_payload(
    runtime: EngineRuntime, run: RunRecord
) -> dict[str, object] | None:
    """Return the exact `run.needs_human` payload for `run.pause_revision` at Gate #2, or None."""
    pause_events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    for ev in reversed(pause_events):
        ev_payload = ev.payload if isinstance(ev.payload, dict) else {}
        if ev_payload.get("pause_revision") != run.pause_revision:
            continue
        if ev_payload.get("gate") != NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value:
            continue
        return ev_payload
    return None


@dataclass(frozen=True)
class BoundaryResumeRemoteCheck:
    """Result of validating live remote PR / `origin/<branch>` head on Gate #2 resume."""

    pr: PullRequestInfo | None
    error: str | None
    supersedes_prior_run_head: bool = False
    superseded_origin_sha: str | None = None


def inspect_boundary_resume_remote_pr_head(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    *,
    wt_path: Path,
    local_head_sha: str,
    paused_remote_branch_sha: str | None = None,
    paused_pr_head_sha: str | None = None,
    prev_head_sha: str | None = None,
    fetch: bool = False,
) -> BoundaryResumeRemoteCheck:
    """Validate live remote PR / `origin/<branch>` head against paused branch provenance."""
    if fetch and (not isinstance(runtime.host, LocalGitAdapter) or runtime.has_target_origin()):
        runtime.fetch_target_origin()

    existing_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name,
        pr_number=run.pr_number,
        spec_id=spec.id,
        run_id=run.id,
    )
    if existing_pr is not None:
        if existing_pr.state == PullRequestState.CLOSED and run.pr_number is None:
            # Ignore historical closed PRs returned by branch-name lookup when this run
            # has no associated PR yet (`ensure_pull_request` creates a fresh PR cleanly).
            existing_pr = None
        else:
            if identity_err := validate_pr_branch_identity(spec, run.branch_name, existing_pr):
                return BoundaryResumeRemoteCheck(pr=existing_pr, error=identity_err)
            if existing_pr.state == PullRequestState.MERGED:
                return BoundaryResumeRemoteCheck(pr=existing_pr, error=None)
            if existing_pr.state != PullRequestState.OPEN:
                return BoundaryResumeRemoteCheck(
                    pr=existing_pr,
                    error=(
                        f"Cannot resume {spec.id} ({run.id}): PR #{existing_pr.number} is "
                        f"{existing_pr.state.value}."
                    ),
                )

    norm_local = local_head_sha.strip().lower()
    paused_heads: set[str] = set()
    if paused_remote_branch_sha and paused_remote_branch_sha.strip():
        paused_heads.add(paused_remote_branch_sha.strip().lower())
    if paused_pr_head_sha and paused_pr_head_sha.strip():
        paused_heads.add(paused_pr_head_sha.strip().lower())
    allowed_ancestors: set[str] = set(paused_heads)
    if prev_head_sha and prev_head_sha.strip():
        allowed_ancestors.add(prev_head_sha.strip().lower())

    prior_superseded_shas: set[str] | None = None

    def _is_unchanged_prior_run_head(sha: str) -> bool:
        nonlocal prior_superseded_shas
        if run.pr_number is not None or sha not in paused_heads:
            return False
        if prior_superseded_shas is None:
            prior_runs = [
                r
                for r in runtime.store.list_runs(spec_id=spec.id)
                if r.id != run.id and r.branch_name == run.branch_name
            ]
            # A prior run can observe a contributor's head without ever publishing it.
            prior_superseded_shas = set()
            if prior_runs:
                for event in runtime.store.list_events_by_types(
                    ["run.branch_published"], run_ids=[r.id for r in prior_runs]
                ):
                    published = event.payload.get("head_sha")
                    if event.payload.get("branch") == run.branch_name and isinstance(
                        published, str
                    ):
                        prior_superseded_shas.add(published.lower())
        return sha in prior_superseded_shas

    origin_sha = resolve_remote_branch_sha(runtime, run.branch_name)
    pr_head_sha = (
        existing_pr.head_sha.strip().lower()
        if existing_pr is not None and existing_pr.head_sha and existing_pr.head_sha.strip()
        else None
    )
    checks: list[tuple[str, str | None]] = [
        (f"origin/{run.branch_name}", origin_sha),
        (
            f"PR #{existing_pr.number}" if existing_pr is not None else "PR",
            pr_head_sha,
        ),
    ]
    origin_superseded = False
    superseded_origin_sha: str | None = None
    pr_superseded = False
    for idx, (label, remote_sha) in enumerate(checks):
        if not remote_sha or remote_sha == norm_local:
            continue
        if remote_sha in allowed_ancestors:
            anc_proc = runtime.run_target_git(
                ["merge-base", "--is-ancestor", remote_sha, norm_local],
                cwd=wt_path,
                check=False,
            )
            if anc_proc.returncode == 0:
                continue
        if _is_unchanged_prior_run_head(remote_sha):
            if idx == 0:
                origin_superseded = True
                superseded_origin_sha = remote_sha
            else:
                pr_superseded = True
            continue
        return BoundaryResumeRemoteCheck(
            pr=existing_pr,
            error=(
                f"Remote {label} head ({remote_sha[:12]}) diverged from paused branch provenance "
                f"(local HEAD {norm_local[:12]}); refusing to overwrite remote commits on "
                "boundary resume."
            ),
        )

    supersedes_prior_run_head = origin_superseded or (
        origin_sha is None and not runtime.has_target_origin() and pr_superseded
    )
    return BoundaryResumeRemoteCheck(
        pr=existing_pr,
        error=None,
        supersedes_prior_run_head=supersedes_prior_run_head,
        superseded_origin_sha=superseded_origin_sha,
    )


def check_boundary_resume_remote_pr_head(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    *,
    wt_path: Path,
    local_head_sha: str,
    paused_remote_branch_sha: str | None = None,
    paused_pr_head_sha: str | None = None,
    prev_head_sha: str | None = None,
    fetch: bool = False,
) -> tuple[PullRequestInfo | None, str | None]:
    """Validate live remote PR / `origin/<branch>` head against paused branch provenance."""
    result = inspect_boundary_resume_remote_pr_head(
        runtime,
        spec,
        run,
        wt_path=wt_path,
        local_head_sha=local_head_sha,
        paused_remote_branch_sha=paused_remote_branch_sha,
        paused_pr_head_sha=paused_pr_head_sha,
        prev_head_sha=prev_head_sha,
        fetch=fetch,
    )
    return result.pr, result.error


def _validate_boundary_resume_context(
    runtime: EngineRuntime,
    promotion: PromotionCoordinator,
    spec_id: str,
    *,
    run_id: str | None,
    expected_sha: str,
    pull_handoff: bool = False,
) -> tuple[SpecContract, RunRecord, Path, SpecContract, str, str, list[str]]:
    """Fail-closed validation of a waivable Gate #2 pause prior to queuing or resuming."""
    normalized_sha = expected_sha.strip().lower()
    if not _FULL_HEX_SHA_RE.fullmatch(normalized_sha):
        raise ValueError(
            f"--sha must be a full 40-character hexadecimal Git commit SHA, got {expected_sha!r}."
        )

    spec = runtime.spec_store.get_spec(spec_id)
    if spec.archived or spec.status in _TERMINAL_OR_DRAFT:
        raise ValueError(
            f"Cannot approve boundary for Spec {spec.id} in terminal/draft state "
            f"(status={spec.status.value}, archived={spec.archived})."
        )
    if spec.spec_review and not spec.spec_approved:
        raise ValueError(
            f"Cannot approve boundary for Spec {spec.id}: upfront spec approval "
            "(Gate #1) is missing or revoked."
        )

    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if latest is None:
        raise ValueError(f"Spec {spec.id} has no run to approve.")
    if run_id is not None and latest.id != run_id.strip():
        raise ValueError(
            f"Run ID mismatch for {spec.id}: expected {run_id.strip()!r}, "
            f"latest run is {latest.id!r}."
        )
    if (
        latest.phase != RunPhase.NEEDS_HUMAN
        or latest.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    ):
        raise ValueError(
            f"Run {latest.id} ({spec.id}) is not paused at path_boundary_violation "
            f"(phase={latest.phase.value}, gate={latest.needs_human_gate})."
        )
    if not latest.head_sha or latest.head_sha.strip().lower() != normalized_sha:
        raise ValueError(
            f"HEAD SHA mismatch for {spec.id} ({latest.id}): expected {normalized_sha}, "
            f"paused run head_sha is {latest.head_sha!r}."
        )
    if not latest.base_sha or not latest.base_sha.strip():
        raise ValueError(f"Paused run {latest.id} ({spec.id}) is missing base_sha evidence.")
    if (
        latest.boundary_check is None
        or not latest.boundary_check.waivable
        or bool(latest.boundary_check.nonwaivable_reasons)
    ):
        reasons = (
            ", ".join(r.value for r in latest.boundary_check.nonwaivable_reasons)
            if latest.boundary_check is not None and latest.boundary_check.nonwaivable_reasons
            else "missing_boundary_evidence"
        )
        raise ValueError(
            f"Boundary pause on {spec.id} ({latest.id}) is non-waivable ({reasons}); "
            "use `forgecruise run retry` instead."
        )

    # Require complete, exact pause_revision Gate #2 evidence before permitting any approval.
    ev_payload = lookup_boundary_pause_event_payload(runtime, latest)
    if ev_payload is None:
        raise ValueError(
            f"Missing Gate #2 pause evidence for {spec.id} ({latest.id}, "
            f"pause_revision={latest.pause_revision}); retry instead."
        )
    paused_spec_sha = ev_payload.get("spec_sha")
    paused_policy = ev_payload.get("policy_digest")
    paused_base = ev_payload.get("base_sha")
    paused_head = ev_payload.get("head_sha")
    paused_handoff_mode = ev_payload.get("handoff_mode")
    paused_handoff_enabled = ev_payload.get("handoff_enabled")
    paused_executor_host = ev_payload.get("executor_host")
    if (
        not isinstance(paused_spec_sha, str)
        or not paused_spec_sha.strip()
        or not isinstance(paused_policy, str)
        or not paused_policy.strip()
        or not isinstance(paused_base, str)
        or not paused_base.strip()
        or not isinstance(paused_head, str)
        or not paused_head.strip()
        or not isinstance(paused_handoff_mode, str)
        or not paused_handoff_mode.strip()
        or not isinstance(paused_executor_host, str)
        or not paused_executor_host.strip()
    ):
        raise ValueError(
            f"Incomplete Gate #2 pause evidence for {spec.id} ({latest.id}, "
            f"pause_revision={latest.pause_revision}); retry instead."
        )
    if paused_head.strip().lower() != normalized_sha:
        raise ValueError(
            f"Pause event head_sha mismatch for {spec.id} ({latest.id}): "
            f"expected {normalized_sha}, recorded {paused_head!r}."
        )
    if paused_base != latest.base_sha:
        raise ValueError(
            f"Base SHA mismatch since Gate #2 pause on {spec.id} ({latest.id}); retry instead."
        )

    # Enforce persisted ownership & handoff requirements even if handoff was later disabled.
    local_host = runtime.config.resolved_host_id()
    if paused_executor_host.strip() != local_host:
        raise ValueError(
            f"Boundary approval & resume are owner-host-only: run {latest.id} belongs to "
            f"{paused_executor_host!r}, not local host {local_host!r}."
        )
    if latest.executor_host and latest.executor_host.strip() != local_host:
        raise ValueError(
            f"Boundary approval & resume are owner-host-only: run {latest.id} belongs to "
            f"{latest.executor_host!r}, not local host {local_host!r}."
        )
    required_git_state = (
        paused_handoff_mode.strip().lower() == "git_state" or paused_handoff_enabled is True
    )
    if required_git_state and not runtime.handoff_enabled():
        raise ValueError(
            f"Cannot approve boundary for {spec.id} ({latest.id}): pause was created under "
            "git_state handoff, which is currently disabled."
        )
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        env = runtime.handoff_channel.get_envelope(
            runtime.channel_project_id(), spec.id, pull_first=pull_handoff
        )
        if env is None and required_git_state:
            raise ValueError(
                f"Missing fc/state handoff envelope for {spec.id} ({latest.id}); "
                "cannot verify owner-host state."
            )
        if env is not None:
            if env.executor_host != local_host:
                raise ValueError(
                    f"fc/state ownership mismatch for {spec.id}: owned by {env.executor_host!r}, "
                    f"not local host {local_host!r}."
                )
            if (
                env.state != HandoffState.NEEDS_HUMAN
                or env.gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
                or (env.head_sha or "").strip().lower() != normalized_sha
            ):
                raise ValueError(
                    f"fc/state envelope for {spec.id} does not match paused Gate #2 state "
                    f"(state={env.state.value}, gate={env.gate}, head_sha={env.head_sha!r})."
                )

    if not latest.worktree_path:
        raise ValueError(f"Paused run {latest.id} ({spec.id}) has no retained worktree_path.")
    wt_path = Path(latest.worktree_path)
    if not wt_path.is_dir():
        raise ValueError(
            f"Retained worktree for {spec.id} ({latest.id}) does not exist at {wt_path}."
        )
    if wt_path.resolve() == runtime.repo_root.resolve():
        raise ValueError(
            f"Refusing boundary approval against primary repository checkout ({wt_path})."
        )

    # The branch and SHA alone also match a clone substituted at the retained path.
    marker = wt_path / ".git"
    expected_root = (
        ev_payload.get("worktree_path")
        if runtime.config.sandbox == SandboxKind.ORCA
        else str(runtime.sandbox.worktree_path_for(spec.id))
    )
    if (
        wt_path.absolute() != wt_path.resolve()
        or marker.is_symlink()
        or not marker.is_file()
        or str(wt_path) != expected_root
    ):
        raise ValueError(f"Invalid retained worktree root for {spec.id}: {wt_path}")
    common = runtime.run_target_git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], check=True
    )
    linked = runtime.run_target_git(["rev-parse", "--absolute-git-dir"], cwd=wt_path, check=False)
    linked_common = runtime.run_target_git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=wt_path, check=False
    )
    git_dir = Path(linked.stdout.strip()).resolve()
    backlink = git_dir / "gitdir"
    if (
        linked.returncode != 0
        or linked_common.returncode != 0
        or linked_common.stdout != common.stdout
        or git_dir.parent != Path(common.stdout.strip()).resolve() / "worktrees"
        or backlink.is_symlink()
        or not backlink.is_file()
        or Path(backlink.read_text().rstrip("\n")) != marker.resolve()
    ):
        raise ValueError(
            f"Retained worktree is not registered with the target repository: {wt_path}"
        )

    branch_proc = runtime.run_target_git(
        ["symbolic-ref", "--short", "-q", "HEAD"], cwd=wt_path, check=False
    )
    current_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if current_branch != latest.branch_name:
        raise ValueError(
            f"Worktree branch mismatch for {spec.id} ({latest.id}): "
            f"expected {latest.branch_name!r}, found {current_branch!r}."
        )
    live_head = runtime.sandbox.get_head_sha(wt_path).strip().lower()
    if live_head != normalized_sha:
        raise ValueError(
            f"Worktree HEAD drifted for {spec.id} ({latest.id}): "
            f"expected {normalized_sha}, worktree HEAD is {live_head}."
        )
    dirty_proc = runtime.run_target_git(["status", "--porcelain"], cwd=wt_path, check=False)
    if dirty_proc.returncode != 0 or dirty_proc.stdout.strip():
        raise ValueError(
            f"Retained worktree for {spec.id} ({latest.id}) is not clean; "
            "refusing boundary approval over uncommitted edits."
        )

    policy_digest = runtime.boundary_policy_digest()
    if spec.is_promotion:
        if not spec.promote_from:
            raise ValueError(f"Promotion Spec {spec.id} is missing promote_from.")
        paused_remote_source_sha = lookup_paused_promote_from_remote_sha(runtime, latest)
        if drift_reason := check_promotion_source_drift(
            runtime,
            spec,
            wt_path=wt_path,
            worktree_head_sha=normalized_sha,
            paused_remote_source_sha=paused_remote_source_sha,
        ):
            raise ValueError(drift_reason)
        target_sha = runtime.resolve_target_branch_sha(spec.target_branch).strip().lower()
        _unpromoted, eval_spec, effective_spec_sha = (
            promotion.compute_promotion_envelope_and_digest(
                spec,
                source_sha=normalized_sha,
                target_sha=target_sha,
                audit_base_sha=latest.base_sha,
            )
        )
    else:
        eval_spec = spec
        effective_spec_sha = compute_spec_sha(spec)
        anc_proc = runtime.run_target_git(
            ["merge-base", "--is-ancestor", latest.base_sha, normalized_sha],
            cwd=wt_path,
            check=False,
        )
        if anc_proc.returncode != 0:
            raise ValueError(
                f"Paused base_sha ({latest.base_sha[:8]}) is not an ancestor of "
                f"HEAD ({normalized_sha[:8]})."
            )
        raw_paused_remote = ev_payload.get("paused_remote_branch_sha")
        raw_paused_pr_head = ev_payload.get("paused_pr_head_sha")
        raw_prev_head = ev_payload.get("prev_head_sha")
        existing_pr, remote_err = check_boundary_resume_remote_pr_head(
            runtime,
            spec,
            latest,
            wt_path=wt_path,
            local_head_sha=normalized_sha,
            paused_remote_branch_sha=(
                raw_paused_remote if isinstance(raw_paused_remote, str) else None
            ),
            paused_pr_head_sha=(
                raw_paused_pr_head if isinstance(raw_paused_pr_head, str) else None
            ),
            prev_head_sha=(raw_prev_head if isinstance(raw_prev_head, str) else None),
            fetch=False,
        )
        if remote_err is not None:
            raise ValueError(remote_err)
        if existing_pr is not None and existing_pr.state == PullRequestState.MERGED:
            raise ValueError(
                f"Cannot approve boundary for {spec.id} ({latest.id}): "
                f"PR #{existing_pr.number} is already merged."
            )

    if paused_spec_sha != effective_spec_sha:
        raise ValueError(
            f"Spec contract or Promotion envelope drifted since Gate #2 pause on {spec.id} "
            f"({latest.id}); retry instead."
        )
    if paused_policy != policy_digest:
        raise ValueError(
            f"Boundary policy changed since Gate #2 pause on {spec.id} ({latest.id}); "
            "retry to re-evaluate under the updated policy."
        )

    live_check = runtime.check_path_boundaries(
        wt_path,
        latest.base_sha,
        eval_spec,
        grant=latest.boundary_approval,
        spec_sha=effective_spec_sha,
        active_spec=spec,
    )
    if live_check.nonwaivable_reasons:
        reasons = ", ".join(r.value for r in live_check.nonwaivable_reasons)
        raise ValueError(
            f"Live worktree check for {spec.id} ({latest.id}) detected non-waivable violation(s): "
            f"{reasons}."
        )
    if live_check.passed or not live_check.waivable:
        raise ValueError(
            f"Live worktree check for {spec.id} ({latest.id}) no longer matches a waivable "
            "Gate #2 violation; retry instead."
        )
    paused_offending = sorted(
        {*latest.boundary_check.unauthorized_protected, *latest.boundary_check.outside_allowed}
    )
    live_offending = sorted({*live_check.unauthorized_protected, *live_check.outside_allowed})
    if not live_offending or live_offending != paused_offending:
        raise ValueError(
            f"Offending paths drifted for {spec.id} ({latest.id}): "
            f"paused={paused_offending}, live={live_offending}."
        )

    prior_verified: set[str] = set()
    if latest.boundary_approval is not None:
        prior_verified = runtime.sandbox.verify_boundary_grant(
            wt_path,
            latest.base_sha,
            normalized_sha,
            effective_spec_sha,
            policy_digest,
            latest.boundary_approval,
        )
    required_grant_paths = sorted({*live_offending, *prior_verified})

    return (
        spec,
        latest,
        wt_path,
        eval_spec,
        effective_spec_sha,
        policy_digest,
        required_grant_paths,
    )


def run_request_boundary_approval(
    runtime: EngineRuntime,
    promotion: PromotionCoordinator,
    spec_id: str,
    *,
    run_id: str | None = None,
    expected_sha: str,
    requester: str | None = None,
) -> ControlIntent:
    """Validate Gate #2 pause, snapshot literal blobs, and enqueue `APPROVE_BOUNDARY` intent."""
    spec, latest, wt_path, _eval_spec, effective_spec_sha, policy_digest, offending_paths = (
        _validate_boundary_resume_context(
            runtime,
            promotion,
            spec_id,
            run_id=run_id,
            expected_sha=expected_sha,
            pull_handoff=False,
        )
    )
    assert latest.base_sha is not None
    normalized_sha = expected_sha.strip().lower()
    entries = runtime.sandbox.snapshot_path_blobs(
        wt_path,
        latest.base_sha,
        normalized_sha,
        offending_paths,
    )
    grant = BoundaryApprovalGrant(
        run_id=latest.id,
        base_sha=latest.base_sha,
        head_sha=normalized_sha,
        spec_sha=effective_spec_sha,
        policy_digest=policy_digest,
        approved_entries=entries,
    )
    dedupe_key = (
        f"approve-boundary:{latest.id}:{latest.pause_revision}:{normalized_sha}:{policy_digest}"
    )
    return runtime.store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec.id,
        payload={
            "run_id": latest.id,
            "pause_revision": latest.pause_revision,
            "base_sha": latest.base_sha,
            "spec_sha": effective_spec_sha,
            "policy_digest": policy_digest,
            "grant": grant.model_dump(mode="json"),
        },
        project_id=runtime.project_id,
        expected_run_id=latest.id,
        head_sha=normalized_sha,
        requester=requester,
        dedupe_key=dedupe_key,
    )


def _claim_boundary_resume_plan(
    runtime: EngineRuntime,
    planner: WorkPlanner,
    promotion: PromotionCoordinator,
    claim_lock: threading.Lock,
    spec: SpecContract,
    plan: WorkPlan,
) -> tuple[RunRecord, list[Lesson]] | None:
    """Atomically validate, acquire `fc/state` ownership CAS, and consume `APPROVE_BOUNDARY`."""
    intent = plan.boundary_intent
    if intent is None:
        return None
    payload = intent.payload
    raw_run_id = payload.get("run_id")
    raw_sha = payload.get("head_sha")
    raw_rev = payload.get("pause_revision")
    raw_spec_sha = payload.get("spec_sha")
    raw_policy_digest = payload.get("policy_digest")
    raw_grant = payload.get("grant")

    def _fail_intent(reason: str) -> None:
        runtime.store.complete_intent(
            intent.id,
            status=ControlIntentStatus.FAILED,
            error=reason,
        )

    if (
        not isinstance(raw_run_id, str)
        or not isinstance(raw_sha, str)
        or isinstance(raw_rev, bool)
        or not isinstance(raw_rev, int)
        or not isinstance(raw_spec_sha, str)
        or not isinstance(raw_policy_digest, str)
        or not isinstance(raw_grant, dict)
    ):
        _fail_intent("Malformed approve_boundary intent payload.")
        return None

    try:
        grant = BoundaryApprovalGrant.model_validate(raw_grant)
    except ValidationError as exc:
        _fail_intent(f"Invalid boundary approval grant payload: {exc}")
        return None

    try:
        if spec.is_promotion:
            runtime.fetch_target_origin()
            if runtime.handoff_enabled():
                runtime.sync_local_target_branch_from_origin(spec.target_branch)
        (
            live_spec,
            latest,
            wt_path,
            _eval_spec,
            effective_spec_sha,
            policy_digest,
            offending_paths,
        ) = _validate_boundary_resume_context(
            runtime,
            promotion,
            spec.id,
            run_id=raw_run_id,
            expected_sha=raw_sha,
            pull_handoff=runtime.handoff_enabled(),
        )
    except Exception as exc:
        _fail_intent(str(exc))
        return None

    normalized_sha = raw_sha.strip().lower()
    if (
        latest.pause_revision != raw_rev
        or effective_spec_sha != raw_spec_sha
        or policy_digest != raw_policy_digest
        or grant.run_id != latest.id
        or grant.head_sha.strip().lower() != normalized_sha
        or grant.base_sha != latest.base_sha
        or grant.spec_sha != effective_spec_sha
        or grant.policy_digest != policy_digest
    ):
        _fail_intent(
            f"Stale boundary approval intent #{intent.id} for {spec.id} ({latest.id}): "
            "run revision, spec digest, or policy digest no longer matches."
        )
        return None

    assert latest.base_sha is not None
    verified_paths = runtime.sandbox.verify_boundary_grant(
        wt_path,
        latest.base_sha,
        normalized_sha,
        effective_spec_sha,
        policy_digest,
        grant,
    )
    missing_paths = sorted(set(offending_paths) - verified_paths)
    if missing_paths:
        _fail_intent(
            f"Boundary grant verification failed for {spec.id} ({latest.id}): "
            f"unverified literal path(s) {', '.join(missing_paths)}."
        )
        return None

    # Acquire fc/state ownership CAS BEFORE mutating local SQLite state.
    published_handoff_stage: HandoffStage | None = None
    published_target_state: HandoffState | None = None
    local_host = runtime.config.resolved_host_id()
    raw_contract_spec_sha = compute_spec_sha(live_spec)
    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        published_handoff_stage = (
            HandoffStage.DISPATCH if latest.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
        )
        published_target_state = (
            HandoffState.RUNNING if latest.stage == RunStage.DISPATCH else HandoffState.CONVERGING
        )
        resume_env = build_handoff_envelope(
            project_id=runtime.project_id,
            spec=live_spec,
            run=latest,
            executor_host=local_host,
            stage=published_handoff_stage,
            state=published_target_state,
            reason=f"Resuming {live_spec.id} ({latest.id}) after boundary approval.",
        )
        try:
            runtime.handoff_channel.publish_envelope(
                resume_env,
                expected_executor_host=local_host,
                expected_owner=live_spec.owner,
                expected_stage=published_handoff_stage,
                expected_state=HandoffState.NEEDS_HUMAN,
                expected_spec_sha=raw_contract_spec_sha,
                expected_head_sha=normalized_sha,
                execution_id=latest.id,
            )
        except (ClaimConflictError, HandoffError) as exc:
            _fail_intent(f"fc/state ownership CAS failed before boundary resume: {exc}")
            return None

    with claim_lock:
        claimed = runtime.store.claim_boundary_resume(
            intent_id=intent.id,
            spec_id=live_spec.id,
            run_id=latest.id,
            expected_pause_revision=raw_rev,
            expected_head_sha=normalized_sha,
            grant=grant,
        )
    if claimed is None:
        if (
            runtime.handoff_enabled()
            and published_handoff_stage is not None
            and published_target_state is not None
        ):
            assert runtime.handoff_channel is not None
            rollback_env = build_handoff_envelope(
                project_id=runtime.project_id,
                spec=live_spec,
                run=latest,
                executor_host=local_host,
                stage=published_handoff_stage,
                state=HandoffState.NEEDS_HUMAN,
                gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                reason=latest.status_reason,
                error_excerpt=latest.status_reason,
            )
            with contextlib.suppress(HandoffError):
                runtime.handoff_channel.publish_envelope(
                    rollback_env,
                    expected_executor_host=local_host,
                    expected_owner=live_spec.owner,
                    expected_stage=published_handoff_stage,
                    expected_state=published_target_state,
                    expected_spec_sha=raw_contract_spec_sha,
                    expected_head_sha=normalized_sha,
                    execution_id=latest.id,
                )
        _fail_intent(
            f"Atomic CAS failed claiming boundary resume for {live_spec.id} ({latest.id})."
        )
        return None

    resumed_run, _event = claimed
    planner.bind_claimed_plan(resumed_run.id, plan)
    runtime.sync_specs()
    lessons = [] if live_spec.is_promotion else runtime.lesson_provider(live_spec)
    return resumed_run, lessons


def run_claim_spec(
    runtime: EngineRuntime,
    planner: WorkPlanner,
    claim_lock: threading.Lock,
    spec: SpecContract,
    *,
    stage: RunStage = RunStage.FULL,
    plan: WorkPlan | None = None,
    promotion: PromotionCoordinator | None = None,
) -> tuple[RunRecord, list[Lesson]] | None:
    host_id = runtime.config.resolved_host_id()
    candidate_plan = plan if plan is not None else planner.get_cached_plan(spec.id)
    latest = runtime.store.get_latest_run_for_spec(spec.id)
    if (
        candidate_plan is not None
        and candidate_plan.action == RESUME_AFTER_BOUNDARY_APPROVAL
        and candidate_plan.spec.id == spec.id
        and plan_matches_latest_run(candidate_plan, latest)
        and promotion is not None
    ):
        planner.invalidate_plan(spec.id)
        return _claim_boundary_resume_plan(
            runtime, planner, promotion, claim_lock, spec, candidate_plan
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
