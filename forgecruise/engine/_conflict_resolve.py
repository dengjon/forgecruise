"""Bounded, lock-safe Git merge conflict auto-resolution with durable attempt accounting."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from forgecruise.config import ProjectConfig
from forgecruise.council import (
    CouncilExecutionResult,
    CouncilIncompleteError,
    compute_engine_council_verdict,
    format_engine_council_comment,
)
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._helpers import (
    _excerpt,
    call_with_optional_stop_event,
    classify_coding_failure_outcome,
    classify_review_failure_outcome,
    elapsed_ms_since,
)
from forgecruise.engine._review_ops import (
    CoverageWarningTracker,
    _format_tier1_warning_note,
    compute_final_audit_policy_digest,
    execute_review_step_for_cfg,
    is_final_audit_eligible,
    persist_annotated_findings,
    run_convergent_review,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    BoundaryNonWaivableReason,
    CodingRequest,
    CodingResult,
    FinalAuditStatus,
    HandoffStage,
    Lesson,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.review import (
    build_issue_ledger,
    merge_and_dedupe_shard_findings,
    normalize_finding_fingerprint,
)
from forgecruise.runners._protocol import RunnerTimeoutError
from forgecruise.store import FinalAuditClaimOutcome
from forgecruise.workspace import (
    ActiveConflictMerge,
    MergeTreeProbeResult,
    WorkspaceError,
    _acquire_semaphore_cancellable,
    evaluate_path_boundaries,
    resolve_subprocess_stop_event,
)

CONFLICT_ATTEMPT_EVENT = "run.conflict_resolve_attempt"
CONFLICT_RESULT_EVENT = "run.conflict_resolve_result"


@dataclass(frozen=True)
class ConflictAttemptRecord:
    """Replayed durable conflict-resolution attempt for one `(project, spec, branch, lineage)`."""

    attempt_id: str
    target_sha: str
    head_sha: str
    tree_sha: str
    conflict_paths: tuple[str, ...]
    status: str | None = None
    new_head_sha: str | None = None
    result_tree_sha: str | None = None


@dataclass(frozen=True)
class ConflictResolutionOutcome:
    """Typed outcome of a bounded in-scope Git merge conflict resolution attempt."""

    resolved: bool
    run: RunRecord
    base_sha: str
    head_sha: str
    tree_oid: str | None = None
    previous_head_sha: str | None = None
    conflict_paths: tuple[str, ...] = ()
    reason: str = ""
    lease_lost: bool = False


def is_promotion_spec(spec: SpecContract) -> bool:
    """Return True for semantic promotions (`promote_from`) or `PROMOTE-*` Specs."""
    return spec.is_promotion or spec.id.strip().upper().startswith("PROMOTE-")


def is_conflict_auto_resolve_eligible(config: ProjectConfig, spec: SpecContract) -> bool:
    """Return True iff `spec` is eligible for bounded automatic merge conflict resolution."""
    if is_promotion_spec(spec):
        return False
    if not config.auto_resolve_conflicts or config.max_conflict_resolve_rounds <= 0:
        return False
    return bool(spec.allowed_paths)


def compute_conflict_lineage_key(runtime: EngineRuntime, spec_id: str, branch_name: str) -> str:
    """Compute retry-lineage key scoped to `(project, spec, branch, merged_epoch)`."""
    norm_spec = spec_id.strip().upper()
    merged_runs = runtime.store.list_runs(spec_id=norm_spec, phases=[RunPhase.MERGED])
    merged_epoch = sum(1 for item in merged_runs if item.branch_name == branch_name)
    return f"{runtime.project_id}:{norm_spec}:{branch_name}:{merged_epoch}"


def replay_conflict_attempts(
    runtime: EngineRuntime,
    *,
    spec_id: str,
    branch_name: str,
) -> list[ConflictAttemptRecord]:
    """Replay durable conflict-resolution attempts from `store.py` events across retries."""
    norm_spec = spec_id.strip().upper()
    lineage_key = compute_conflict_lineage_key(runtime, norm_spec, branch_name)
    events = runtime.store.list_events_by_types([CONFLICT_ATTEMPT_EVENT, CONFLICT_RESULT_EVENT])

    attempts_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for ev in events:
        payload = ev.payload
        if (
            payload.get("project_id") != runtime.project_id
            or str(payload.get("spec_id") or "").strip().upper() != norm_spec
            or payload.get("branch_name") != branch_name
            or payload.get("lineage_key") != lineage_key
        ):
            continue
        attempt_id = str(payload.get("attempt_id") or "").strip()
        if not attempt_id:
            continue
        if ev.event_type == CONFLICT_ATTEMPT_EVENT:
            if attempt_id not in attempts_by_id:
                raw_paths = payload.get("conflict_paths")
                paths = (
                    tuple(sorted(str(p) for p in raw_paths if str(p)))
                    if isinstance(raw_paths, list)
                    else ()
                )
                attempts_by_id[attempt_id] = {
                    "attempt_id": attempt_id,
                    "target_sha": str(payload.get("target_sha") or ""),
                    "head_sha": str(payload.get("head_sha") or ""),
                    "tree_sha": str(payload.get("tree_sha") or ""),
                    "conflict_paths": paths,
                    "status": None,
                    "new_head_sha": None,
                    "result_tree_sha": None,
                }
                order.append(attempt_id)
        elif ev.event_type == CONFLICT_RESULT_EVENT and attempt_id in attempts_by_id:
            entry = attempts_by_id[attempt_id]
            entry["status"] = payload.get("status")
            entry["new_head_sha"] = payload.get("new_head_sha")
            entry["result_tree_sha"] = payload.get("result_tree_sha")

    return [
        ConflictAttemptRecord(
            attempt_id=attempts_by_id[aid]["attempt_id"],
            target_sha=attempts_by_id[aid]["target_sha"],
            head_sha=attempts_by_id[aid]["head_sha"],
            tree_sha=attempts_by_id[aid]["tree_sha"],
            conflict_paths=attempts_by_id[aid]["conflict_paths"],
            status=attempts_by_id[aid]["status"],
            new_head_sha=attempts_by_id[aid]["new_head_sha"],
            result_tree_sha=attempts_by_id[aid]["result_tree_sha"],
        )
        for aid in order
    ]


def has_committed_conflict_resolution(
    runtime: EngineRuntime,
    *,
    spec_id: str,
    branch_name: str,
) -> bool:
    """Return True if a conflict-resolution merge commit exists in the active retry lineage."""
    return any(
        item.status == "committed"
        for item in replay_conflict_attempts(runtime, spec_id=spec_id, branch_name=branch_name)
    )


def check_conflict_attempt_budget(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    branch_name: str,
    target_sha: str,
    head_tree_sha: str,
    conflict_paths: tuple[str, ...],
) -> tuple[bool, str, int]:
    """Enforce `max_conflict_resolve_rounds` and zero-progress stagnation across retries."""
    prior = replay_conflict_attempts(runtime, spec_id=spec.id, branch_name=branch_name)
    max_rounds = runtime.config.max_conflict_resolve_rounds
    if len(prior) >= max_rounds:
        return (
            False,
            (
                f"Conflict auto-resolution budget exhausted for {spec.id}: "
                f"{len(prior)}/{max_rounds} attempt(s) already consumed on {branch_name!r}."
            ),
            len(prior) + 1,
        )
    sorted_paths = tuple(sorted(conflict_paths))
    for item in prior:
        if (
            item.target_sha == target_sha
            and item.conflict_paths == sorted_paths
            and (item.tree_sha == head_tree_sha or item.result_tree_sha == head_tree_sha)
        ):
            return (
                False,
                (
                    f"Conflict auto-resolution stagnation guard tripped for {spec.id}: "
                    f"repeated conflict against {target_sha[:8]} in "
                    f"{', '.join(sorted_paths)} with zero substantive tree progress "
                    f"(tree {head_tree_sha[:12]} unchanged)."
                ),
                len(prior) + 1,
            )
    return True, "", len(prior) + 1


def check_run_lease_valid(runtime: EngineRuntime, run: RunRecord) -> str | None:
    """Return `None` iff `run` still holds a live active lease; else return diagnostic reason."""
    db_run = runtime.store.get_run(run.id)
    if db_run is None:
        return f"Run {run.id} no longer exists in runtime store."
    if not db_run.phase.is_transient:
        return f"Run {run.id} lost active execution state (phase={db_run.phase.value})."
    if db_run.lease_owner_pid is not None and db_run.lease_owner_pid != os.getpid():
        return (
            f"Run {run.id} lease ownership lost "
            f"(owner pid={db_run.lease_owner_pid} != current pid={os.getpid()})."
        )
    if db_run.lease_expires_at is not None:
        expiry_dt = parse_iso_utc(db_run.lease_expires_at)
        if expiry_dt is not None and expiry_dt < datetime.now(UTC):
            return f"Run {run.id} lease expired at {db_run.lease_expires_at}."
    return None


def _is_stop_requested(stop_event: threading.Event | None) -> bool:
    if stop_event is None:
        return False
    if stop_event.is_set():
        return True
    immediate = resolve_subprocess_stop_event(stop_event)
    return bool(immediate is not None and immediate.is_set())


def probe_pinned_conflict(
    runtime: EngineRuntime,
    *,
    target_branch: str,
    head_sha: str,
    fetch: bool = False,
) -> MergeTreeProbeResult:
    """Pin authoritative `(T, H)` and run hook-disabled NUL `git merge-tree` probe."""
    try:
        if fetch and (not isinstance(runtime.host, LocalGitAdapter) or runtime.has_target_origin()):
            runtime.fetch_target_origin()
            if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
                runtime.sync_local_target_branch_from_origin(target_branch)
        target_sha = runtime.resolve_target_branch_sha(target_branch)
    except WorkspaceError as exc:
        return MergeTreeProbeResult(
            status="error",
            target_sha="",
            head_sha=head_sha,
            error=str(exc),
        )
    return runtime.sandbox.probe_merge_tree(target_sha, head_sha)


def _pause_or_return_reclaimed(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    reason: str,
    handoff_stage: HandoffStage,
    path_violation: bool = False,
    boundary_check: PathBoundaryCheck | None = None,
    error_excerpt: str = "",
) -> RunRecord:
    """Pause `run` safely, or return the already-reclaimed DB row if lease was reclaimed."""
    db_run = runtime.store.get_run(run.id)
    if db_run is not None and not db_run.phase.is_transient:
        return db_run
    try:
        if path_violation:
            return runtime.pause_path(
                spec, run, reason, handoff_stage=handoff_stage, boundary_check=boundary_check
            )
        return runtime.pause_cb(
            spec,
            run,
            reason,
            handoff_stage=handoff_stage,
            error_excerpt=error_excerpt or reason,
        )
    except ValueError:
        latest = runtime.store.get_run(run.id)
        return latest if latest is not None else run


def _build_conflict_coding_request(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    active_merge: ActiveConflictMerge,
    attempt_number: int,
    stage: str,
) -> CodingRequest:
    """Build an in-memory scoped `CodingRequest` constrained strictly to `conflict_paths`."""
    eff_model, eff_effort = runtime.resolve_coding_model_effort(spec, stage=stage)
    effective_timeout = spec.coding_timeout_sec or runtime.config.coding_timeout_sec
    conflict_list = "\n".join(f"- `{p}`" for p in active_merge.conflict_paths)
    instructions = (
        "## Git Merge Conflict Resolution (Bounded In-Scope Merge Commit)\n"
        f"- Target branch `{spec.target_branch}` advanced to `{active_merge.target_sha[:12]}` "
        f"while branch `{run.branch_name}` was at `{active_merge.head_sha[:12]}`.\n"
        "- A 2-parent merge (`git merge --no-commit --no-ff`) is already in progress in this "
        "worktree.\n"
        "- Resolve ONLY the conflict blocks in the following in-scope file(s):\n"
        f"{conflict_list}\n"
        "- Preserve both the Spec requirements and the incoming target-branch changes.\n"
        "- STRICT RULES:\n"
        "  1. Edit ONLY the conflict blocks in the listed file(s); keep non-conflict regions "
        "and file permissions unchanged.\n"
        "  2. Do NOT edit any other files and do NOT create untracked files.\n"
        "  3. Remove all conflict markers (`<<<<<<<`, `|||||||`, `=======`, `>>>>>>>`).\n"
        "  4. Do NOT run `git add`, `git commit`, `git merge --abort`, `git rebase`, or "
        "`git push` — the controller validates, stages ONLY the conflict paths, and commits "
        "the 2-parent merge commit.\n"
    )
    scoped_body = f"{spec.body_markdown.strip()}\n\n{instructions}"
    scoped_spec = spec.model_copy(
        update={
            "allowed_paths": list(active_merge.conflict_paths),
            "body_markdown": scoped_body,
        }
    )
    conflict_summary = (
        f"Resolve Git merge conflict against {spec.target_branch} ({active_merge.target_sha[:12]}) "
        f"(attempt {attempt_number}/{runtime.config.max_conflict_resolve_rounds}) in: "
        f"{', '.join(active_merge.conflict_paths)}"
    )
    return CodingRequest(
        run_id=run.id,
        spec=scoped_spec,
        worktree_path=active_merge.worktree_path,
        base_sha=active_merge.target_sha,
        round_num=attempt_number,
        is_autofix=True,
        prior_findings=[],
        verify_failure_output=conflict_summary,
        session_ref=run.coding_session_ref,
        timeout_sec=effective_timeout,
        model=eff_model,
        effort=eff_effort,
    )


def resolve_merge_conflict(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    target_sha: str,
    head_sha: str,
    round_num: int,
    active_lessons: list[Lesson],
    immutability_guard: SpecImmutabilityGuard,
    coding_runner: AgentRunner,
    stage: str,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
) -> ConflictResolutionOutcome:
    """Resolve a verified, in-scope, pure-text Git merge conflict via a 2-parent merge commit.

    Must NEVER be called while holding `repo_locks.merge_branch(...)` or `verify_semaphore`.
    """
    base_fallback = run.base_sha or target_sha

    def _fail_outcome(
        reason: str,
        *,
        path_violation: bool = False,
        boundary_check: PathBoundaryCheck | None = None,
        lease_lost: bool = False,
        error_excerpt: str = "",
    ) -> ConflictResolutionOutcome:
        # The failed merge is never the retained HEAD, even after a clean abort.
        if path_violation and boundary_check is not None:
            boundary_check = PathBoundaryCheck.model_validate(
                {
                    **boundary_check.model_dump(),
                    "nonwaivable_reasons": sorted(
                        {
                            *boundary_check.nonwaivable_reasons,
                            BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE,
                        }
                    ),
                }
            )
        safe_reason = redact_text(reason)
        paused = _pause_or_return_reclaimed(
            runtime,
            spec=spec,
            run=run,
            reason=safe_reason,
            handoff_stage=handoff_stage,
            path_violation=path_violation,
            boundary_check=boundary_check,
            error_excerpt=redact_text(error_excerpt or safe_reason),
        )
        return ConflictResolutionOutcome(
            resolved=False,
            run=paused,
            base_sha=base_fallback,
            head_sha=head_sha,
            previous_head_sha=head_sha,
            reason=safe_reason,
            lease_lost=lease_lost,
        )

    # 1. Lease & shutdown checks before touching worktree.
    if _is_stop_requested(stop_event):
        guard_err = immutability_guard.check_and_restore()
        if guard_err is not None:
            return _fail_outcome(guard_err, path_violation=True)
        return _fail_outcome(
            f"Graceful shutdown requested before conflict resolution for {spec.id}."
        )
    if lease_err := check_run_lease_valid(runtime, run):
        guard_err = immutability_guard.check_and_restore()
        if guard_err is not None:
            return _fail_outcome(guard_err, path_violation=True, lease_lost=True)
        return _fail_outcome(f"Refusing conflict resolution: {lease_err}", lease_lost=True)

    # 2. Policy & unconditional promotion exclusion.
    if is_promotion_spec(spec):
        return _fail_outcome(
            f"Automatic conflict resolution is disabled for Promotion Spec {spec.id}."
        )
    if not runtime.config.auto_resolve_conflicts or runtime.config.max_conflict_resolve_rounds <= 0:
        return _fail_outcome(f"Automatic conflict resolution is disabled for {spec.id}.")
    if not eval_spec.allowed_paths:
        return _fail_outcome(
            f"Automatic conflict resolution rejected for {spec.id}: allowed_paths is empty."
        )

    # 3. Verify conflict deterministically via hook-disabled NUL merge-tree on pinned (T, H).
    probe = runtime.sandbox.probe_merge_tree(target_sha, head_sha)
    if probe.status == "error":
        return _fail_outcome(f"Merge-tree conflict probe failed for {spec.id}: {probe.error}")
    if probe.status == "clean":
        return _fail_outcome(
            f"Refusing conflict resolution for {spec.id}: local merge-tree for "
            f"{head_sha[:8]} onto {target_sha[:8]} is clean (host mergeability gate preserved)."
        )

    # 4. Pre-check conflicting files against path boundaries before spending an LLM turn.
    pre_boundary = evaluate_path_boundaries(
        changed_files=list(probe.conflict_files),
        boundary_policy=runtime.config.boundary_policy,
        protected_paths=list(runtime.config.protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
    )
    if not pre_boundary.passed:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            pre_boundary.reason,
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_ms=0,
            duration_measured=False,
        )
        return _fail_outcome(pre_boundary.reason, path_violation=True, boundary_check=pre_boundary)

    # 5. Durable attempt budget & zero-progress stagnation check (independent of autofix_round).
    try:
        head_tree_sha = runtime.sandbox.get_tree_oid(worktree_path, head_sha)
    except WorkspaceError as exc:
        return _fail_outcome(f"Failed to read HEAD tree OID before conflict resolution: {exc}")

    budget_ok, budget_reason, attempt_num = check_conflict_attempt_budget(
        runtime,
        spec=spec,
        branch_name=run.branch_name,
        target_sha=target_sha,
        head_tree_sha=head_tree_sha,
        conflict_paths=probe.conflict_files,
    )
    if not budget_ok:
        return _fail_outcome(budget_reason)

    # 6. Start in-progress `--no-commit --no-ff` merge & strictly classify 3-stage text conflicts.
    start_res = runtime.sandbox.begin_conflict_merge(worktree_path, target_sha, head_sha)
    if start_res.status != "conflict" or start_res.active_merge is None:
        return _fail_outcome(
            f"Cannot auto-resolve merge conflict for {spec.id}: {start_res.reason}"
        )
    active_merge = start_res.active_merge

    # Re-check path boundaries against exact active unmerged paths.
    active_boundary = evaluate_path_boundaries(
        changed_files=list(active_merge.conflict_paths),
        boundary_policy=runtime.config.boundary_policy,
        protected_paths=list(runtime.config.protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
    )
    if not active_boundary.passed:
        runtime.sandbox.abort_conflict_merge(active_merge)
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            active_boundary.reason,
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_ms=0,
            duration_measured=False,
        )
        return _fail_outcome(
            active_boundary.reason, path_violation=True, boundary_check=active_boundary
        )

    # 7. Persist durable attempt event BEFORE invoking LLM runner.
    attempt_id = f"cr-{uuid4().hex[:12]}"
    lineage_key = compute_conflict_lineage_key(runtime, spec.id, run.branch_name)
    runtime.store.append_event(
        CONFLICT_ATTEMPT_EVENT,
        (
            f"Starting conflict auto-resolution attempt "
            f"{attempt_num}/{runtime.config.max_conflict_resolve_rounds} for {spec.id} "
            f"against {spec.target_branch!r} ({target_sha[:8]}) in "
            f"{', '.join(active_merge.conflict_paths)}."
        ),
        spec_id=spec.id,
        run_id=run.id,
        payload={
            "attempt_id": attempt_id,
            "project_id": runtime.project_id,
            "spec_id": spec.id,
            "branch_name": run.branch_name,
            "target_branch": spec.target_branch,
            "lineage_key": lineage_key,
            "target_sha": target_sha,
            "head_sha": head_sha,
            "tree_sha": head_tree_sha,
            "conflict_paths": list(active_merge.conflict_paths),
            "attempt_number": attempt_num,
            "max_attempts": runtime.config.max_conflict_resolve_rounds,
        },
    )

    def _emit_result(
        status: str,
        *,
        reason: str = "",
        new_head_sha: str | None = None,
        result_tree_sha: str | None = None,
    ) -> None:
        runtime.store.append_event(
            CONFLICT_RESULT_EVENT,
            redact_text(
                f"Conflict auto-resolution attempt {attempt_num} for {spec.id} "
                f"finished with status={status}" + (f": {reason}" if reason else ".")
            ),
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "attempt_id": attempt_id,
                "project_id": runtime.project_id,
                "spec_id": spec.id,
                "branch_name": run.branch_name,
                "lineage_key": lineage_key,
                "target_sha": target_sha,
                "head_sha": head_sha,
                "conflict_paths": list(active_merge.conflict_paths),
                "status": status,
                "new_head_sha": new_head_sha,
                "result_tree_sha": result_tree_sha,
                "reason": redact_text(reason),
            },
        )

    lesson_ids = [item.id for item in active_lessons]
    step = runtime.record_step(
        run.id,
        round_num,
        StepKind.RECOVERY,
        StepStatus.RUNNING,
        (
            f"Auto-resolving Git merge conflict against {spec.target_branch!r} "
            f"({target_sha[:8]}, "
            f"attempt {attempt_num}/{runtime.config.max_conflict_resolve_rounds})"
        ),
        lessons_injected=lesson_ids,
        finished=False,
        duration_measured=False,
    )
    cr_started_mono = time.monotonic()

    # 8. Invoke Coding Runner under agent_call_semaphore + SpecImmutabilityGuard in try/finally.
    request = _build_conflict_coding_request(
        runtime,
        spec=eval_spec,
        run=run,
        active_merge=active_merge,
        attempt_number=attempt_num,
        stage=stage,
    )
    coding_res: CodingResult | None = None
    caught_exc: Exception | None = None
    guard_violation: str | None = None
    sem_acquired = False
    try:
        acq_state = _acquire_semaphore_cancellable(
            runtime.agent_call_semaphore,
            stop_event=stop_event,
            deadline=None,
        )
        if acq_state != "acquired":
            runtime.sandbox.abort_conflict_merge(active_merge)
            msg = f"Conflict resolution cancelled before acquiring agent slot ({acq_state})."
            runtime.finish_step(
                step,
                StepStatus.FAILED,
                msg,
                duration_ms=elapsed_ms_since(cr_started_mono),
                outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_ABORTED.value,
                duration_measured=True,
            )
            _emit_result("aborted", reason=msg)
            return _fail_outcome(msg)
        sem_acquired = runtime.agent_call_semaphore is not None
        cr_started_mono = time.monotonic()
        coding_res = call_with_optional_stop_event(
            coding_runner.run_coding,
            request,
            active_lessons,
            stop_event=stop_event,
        )
    except Exception as exc:
        caught_exc = exc
    finally:
        if sem_acquired and runtime.agent_call_semaphore is not None:
            runtime.agent_call_semaphore.release()
        guard_violation = immutability_guard.check_and_restore()

    if guard_violation is not None:
        runtime.sandbox.abort_conflict_merge(active_merge)
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            guard_violation,
            duration_ms=elapsed_ms_since(cr_started_mono),
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_measured=True,
        )
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            guard_violation,
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_ms=0,
            duration_measured=False,
        )
        _emit_result("path_violation", reason=guard_violation)
        return _fail_outcome(guard_violation, path_violation=True)

    if caught_exc is not None:
        runtime.sandbox.abort_conflict_merge(active_merge)
        safe_err = redact_text(str(caught_exc)) or type(caught_exc).__name__
        msg = f"Conflict resolution runner failed: {safe_err}"
        cr_ms = elapsed_ms_since(cr_started_mono)
        if isinstance(caught_exc, RunnerTimeoutError):
            cr_ms = max(caught_exc.elapsed_ms, cr_ms)
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            msg,
            duration_ms=cr_ms,
            output_excerpt=_excerpt(safe_err),
            outcome_code=classify_coding_failure_outcome(caught_exc, stop_event).value,
            duration_measured=True,
        )
        _emit_result("failed", reason=msg)
        return _fail_outcome(msg, error_excerpt=safe_err)

    assert coding_res is not None
    cr_step_ms = (
        coding_res.duration_ms if coding_res.duration_ms > 0 else elapsed_ms_since(cr_started_mono)
    )

    # 9. Re-check stop_event & lease BEFORE staging or committing.
    if _is_stop_requested(stop_event):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before staging/commit due to shutdown ({spec.id})."
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            msg,
            duration_ms=cr_step_ms,
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_ABORTED.value,
            duration_measured=True,
        )
        _emit_result("aborted", reason=msg)
        return _fail_outcome(msg)
    if lease_err := check_run_lease_valid(runtime, run):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before staging/commit: {lease_err}"
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            msg,
            duration_ms=cr_step_ms,
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_ABORTED.value,
            duration_measured=True,
        )
        _emit_result("aborted", reason=msg)
        return _fail_outcome(msg, lease_lost=True)

    # 10. Controller-only validation, staging, `write-tree`, and `T -> W` boundary check.
    stage_res = runtime.sandbox.validate_and_stage_conflict_resolution(active_merge, eval_spec)
    if not stage_res.ok or not stage_res.tree_oid:
        runtime.sandbox.abort_conflict_merge(active_merge)
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            stage_res.reason,
            duration_ms=cr_step_ms,
            output_excerpt=_excerpt(stage_res.reason),
            outcome_code=(
                StepOutcomeCode.BOUNDARY_VIOLATION.value
                if stage_res.path_boundary_violation
                else StepOutcomeCode.CONFLICT_RESOLVE_FAILED.value
            ),
            duration_measured=True,
        )
        if stage_res.path_boundary_violation:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.PATH_CHECK,
                StepStatus.FAILED,
                stage_res.reason,
                outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
                duration_ms=0,
                duration_measured=False,
            )
            _emit_result(
                "path_violation",
                reason=stage_res.reason,
                result_tree_sha=stage_res.tree_oid,
            )
            return _fail_outcome(
                stage_res.reason, path_violation=True, boundary_check=stage_res.boundary_check
            )
        _emit_result("failed", reason=stage_res.reason, result_tree_sha=stage_res.tree_oid)
        return _fail_outcome(stage_res.reason)

    candidate_tree_oid = stage_res.tree_oid

    # 11. Final lease/stop check immediately before commit.
    if _is_stop_requested(stop_event):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before commit due to shutdown ({spec.id})."
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            msg,
            duration_ms=cr_step_ms,
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_ABORTED.value,
            duration_measured=True,
        )
        _emit_result("aborted", reason=msg, result_tree_sha=candidate_tree_oid)
        return _fail_outcome(msg)
    if lease_err := check_run_lease_valid(runtime, run):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before commit: {lease_err}"
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            msg,
            duration_ms=cr_step_ms,
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_ABORTED.value,
            duration_measured=True,
        )
        _emit_result("aborted", reason=msg, result_tree_sha=candidate_tree_oid)
        return _fail_outcome(msg, lease_lost=True)

    # 12. Commit 2-parent merge commit and verify `tree == W` & `parents == [H, T]`.
    commit_msg = (
        f"merge: resolve conflicts with {spec.target_branch} ({target_sha[:8]}) for {spec.id}"
    )
    commit_res = runtime.sandbox.commit_conflict_merge(
        active_merge,
        expected_tree_oid=candidate_tree_oid,
        message=commit_msg,
    )
    if not commit_res.ok or not commit_res.head_sha:
        if not commit_res.post_commit_invariant_failed:
            runtime.sandbox.abort_conflict_merge(active_merge)
        status_label = "post_commit_failed" if commit_res.post_commit_invariant_failed else "failed"
        runtime.finish_step(
            step,
            StepStatus.FAILED,
            commit_res.reason,
            duration_ms=cr_step_ms,
            output_excerpt=_excerpt(commit_res.reason),
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_FAILED.value,
            duration_measured=True,
        )
        _emit_result(
            status_label,
            reason=commit_res.reason,
            new_head_sha=commit_res.isolated_candidate_sha,
            result_tree_sha=commit_res.tree_oid or candidate_tree_oid,
        )
        return _fail_outcome(commit_res.reason)

    new_head = commit_res.head_sha
    new_changed_files = (
        list(stage_res.boundary_check.changed_files)
        if stage_res.boundary_check is not None
        else list(run.changed_files)
    )
    merged_lessons = list(dict.fromkeys([*run.lessons_used, *lesson_ids]))
    # Invalidate stale approval and stale `verified_runs` evidence immediately.
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "base_sha": target_sha,
                "head_sha": new_head,
                "pr_approved": False,
                "changed_files": new_changed_files,
                "lessons_used": merged_lessons,
                "autofix_ms": run.autofix_ms + coding_res.duration_ms,
                "coding_session_ref": coding_res.session_ref or run.coding_session_ref,
            }
        )
    )
    runtime.store.record_verification(run.id, f"invalidated:{new_head}")

    success_summary = (
        f"Resolved Git merge conflict against {spec.target_branch!r} ({target_sha[:8]}) "
        f"via 2-parent merge commit {new_head[:8]} (tree {candidate_tree_oid[:12]})"
    )
    runtime.finish_step(
        step,
        StepStatus.PASSED,
        success_summary,
        duration_ms=cr_step_ms,
        output_excerpt=_excerpt(coding_res.output_log or success_summary),
        outcome_code=StepOutcomeCode.PASSED.value,
        duration_measured=True,
    )
    _emit_result(
        "committed",
        reason=success_summary,
        new_head_sha=new_head,
        result_tree_sha=candidate_tree_oid,
    )
    return ConflictResolutionOutcome(
        resolved=True,
        run=run,
        base_sha=target_sha,
        head_sha=new_head,
        tree_oid=candidate_tree_oid,
        previous_head_sha=head_sha,
        conflict_paths=active_merge.conflict_paths,
        reason=success_summary,
    )


@dataclass(frozen=True)
class ConflictReentryReviewState:
    """Pending conflict re-entry review passes preserved across Auto-Fix rounds."""

    pending_full: bool = False
    pending_delta: bool = False
    delta_baseline_head_sha: str | None = None

    @property
    def has_pending(self) -> bool:
        return self.pending_full or self.pending_delta


@dataclass(frozen=True)
class ReviewDispatchOutcome:
    """Result of dispatching convergence or conflict-reentry review for one round."""

    status: str
    run: RunRecord
    blocking: list[ReviewFinding]
    prior_closed: bool
    reentry_state: ConflictReentryReviewState | None
    prev_head_sha: str | None


def begin_conflict_reentry_state(
    current_state: ConflictReentryReviewState | None,
    prev_head_sha: str | None,
) -> ConflictReentryReviewState:
    """Create conflict re-entry review state preserving any unfinished delta baseline."""
    delta_baseline = (
        current_state.delta_baseline_head_sha
        if (
            current_state is not None
            and current_state.pending_delta
            and current_state.delta_baseline_head_sha is not None
        )
        else prev_head_sha
    )
    return ConflictReentryReviewState(
        pending_full=True,
        pending_delta=delta_baseline is not None,
        delta_baseline_head_sha=delta_baseline,
    )


def dispatch_convergence_review(
    runtime: EngineRuntime,
    *,
    reentry_state: ConflictReentryReviewState | None,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    last_diff: str,
    changed_files: list[str],
    round_num: int,
    cfg: Any,
    prev_head_sha: str | None,
    frozen_ledger: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    boundary_check: PathBoundaryCheck | None = None,
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
) -> ReviewDispatchOutcome:
    """Dispatch conflict-reentry or standard review while hiding unpushed PRs."""
    review_pr = (
        None
        if cfg.sync_pr_after_local_checks
        and (current_pr is None or current_pr.head_sha != head_sha)
        else current_pr
    )
    if reentry_state is not None and reentry_state.has_pending:
        return execute_conflict_reentry_review(
            runtime,
            reentry_state=reentry_state,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            round_num=round_num,
            cfg=cfg,
            prev_head_sha=prev_head_sha,
            frozen_ledger=frozen_ledger,
            current_pr=review_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
        )
    rev_status, run, blocking, prior_closed = execute_review_step_for_cfg(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff=last_diff,
        changed_files=changed_files,
        round_num=round_num,
        cfg=cfg,
        prev_head_sha=prev_head_sha,
        frozen_ledger=frozen_ledger,
        current_pr=review_pr,
        boundary_check=boundary_check,
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
    )
    return ReviewDispatchOutcome(rev_status, run, blocking, prior_closed, None, head_sha)


def _merge_reentry_findings(
    results: list[ReviewResult], *, run_id: str, round_num: int
) -> list[ReviewFinding]:
    """Combine findings from one or more re-entry review passes without clobbering."""
    non_empty = [res for res in results if res.findings]
    if not non_empty:
        return []
    if len(non_empty) == 1:
        return list(non_empty[0].findings)
    return merge_and_dedupe_shard_findings(
        non_empty,
        run_id=run_id,
        round_num=round_num,
    ).findings


def _check_prior_ledger_closed(
    *,
    review_round: int,
    frozen_ledger: list[ReviewFinding],
    delta_result: ReviewResult | None,
    blocking: list[ReviewFinding],
) -> bool:
    """Return True iff `delta_result` closed all open items in `frozen_ledger`."""
    if review_round < 1 or not frozen_ledger or delta_result is None:
        return False
    if not delta_result.ledger_resolutions:
        return False
    prior_ledger_ids = {f.id for f in frozen_ledger} | {
        f.origin_finding_id for f in frozen_ledger if f.origin_finding_id
    }
    prior_ledger_fps = {normalize_finding_fingerprint(f) for f in frozen_ledger}
    still_open_from_ledger = any(
        (f.origin_finding_id in prior_ledger_ids)
        or (normalize_finding_fingerprint(f) in prior_ledger_fps)
        for f in blocking
    )
    return not still_open_from_ledger


def _run_reentry_single_pass(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    last_diff: str,
    changed_files: list[str],
    persist_round_num: int,
    review_round_num: int,
    cfg: Any,
    prev_head_sha: str | None,
    prior_findings: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    boundary_check: PathBoundaryCheck | None = None,
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
    prior_results: list[ReviewResult],
    allow_final_audit: bool,
    persist_findings: bool | None = None,
) -> tuple[str, RunRecord, ReviewResult | None, list[ReviewFinding]]:
    """Run one review pass (and optional final audit) persisting once at `persist_round_num`."""
    audit_state = runtime.store.get_review_audit_state(run.id)
    if audit_state.final_audit_status in {FinalAuditStatus.RUNNING, FinalAuditStatus.INCOMPLETE}:
        msg = (
            "Ambiguous final blocker audit state: claim is already RUNNING for this run "
            "(likely interrupted mid-dispatch); refusing to re-dispatch or auto-pass."
            if audit_state.final_audit_status == FinalAuditStatus.RUNNING
            else "Final blocker audit previously ended INCOMPLETE for this run; "
            "refusing to auto-pass."
        )
        return (
            "paused",
            runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage),
            None,
            [],
        )

    run = runtime.set_run_phase(run, RunPhase.IN_REVIEW)
    runtime.safe_report_worktree_status(
        worktree_path, status="in_review", comment=f"{cfg.review_label} round {persist_round_num}."
    )
    rev_step = runtime.record_step(
        run.id,
        persist_round_num,
        StepKind.REVIEW,
        StepStatus.RUNNING,
        f"Dispatching Independent Reviewer (round {persist_round_num})",
        finished=False,
        duration_measured=False,
    )
    rev_started_mono = time.monotonic()
    pr_head_synced = current_pr is not None and (
        not current_pr.head_sha or current_pr.head_sha == head_sha
    )
    council_results: list[CouncilExecutionResult] = []
    try:
        rev_res = run_convergent_review(
            runtime,
            run_id=run.id,
            spec=eval_spec,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=review_round_num,
            diff_text=last_diff,
            changed_files=changed_files,
            stage=cfg.stage,
            prev_head_sha=prev_head_sha,
            prior_findings=prior_findings,
            runner=cfg.review_runner,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            on_council_completed=council_results.append,
        )
    except Exception as exc:
        rev_elapsed_ms = elapsed_ms_since(rev_started_mono)
        if isinstance(exc, RunnerTimeoutError):
            rev_elapsed_ms = max(exc.elapsed_ms, rev_elapsed_ms)
        safe_err = redact_text(str(exc)) or type(exc).__name__
        if (
            isinstance(exc, CouncilIncompleteError)
            and exc.execution_result is not None
            and cfg.post_review_comments
            and pr_head_synced
            and current_pr is not None
        ):
            runtime.safe_post_comment(
                pr_number=current_pr.number,
                body=format_engine_council_comment(
                    exc.execution_result,
                    head_sha=head_sha,
                    round_num=persist_round_num,
                ),
                spec_id=spec.id,
                run_id=run.id,
            )
        if prior_results:
            prior_combined = _merge_reentry_findings(
                prior_results, run_id=run.id, round_num=persist_round_num
            )
            persist_annotated_findings(
                runtime, run.id, persist_round_num, prior_combined, stage=cfg.stage
            )
        runtime.finish_step(
            rev_step,
            StepStatus.FAILED,
            f"Independent review failed: {safe_err}",
            duration_ms=rev_elapsed_ms,
            output_excerpt=_excerpt(safe_err),
            outcome_code=classify_review_failure_outcome(exc, stop_event).value,
            duration_measured=True,
        )
        paused = runtime.pause_cb(
            spec,
            run,
            f"Independent review failed: {safe_err}",
            handoff_stage=cfg.handoff_stage,
            error_excerpt=safe_err,
        )
        return "paused", paused, None, []

    if rev_res.tier1_truncated_bytes > 0:
        runtime.store.record_tier1_truncation(
            run.id,
            truncated_files=rev_res.truncated_files,
            omitted_intervals=rev_res.omitted_tier1_intervals,
        )
        warning_note = _format_tier1_warning_note(
            rev_res, round_num=persist_round_num, review_label=cfg.review_label
        )
        coverage_warnings.record(
            warning_note, posted_now=bool(cfg.post_review_comments and pr_head_synced)
        )

    all_results: list[ReviewResult] = [*prior_results, rev_res]
    combined_duration_ms = rev_res.duration_ms
    combined_summary = rev_res.summary
    combined_output_log = rev_res.output_log
    combined_completion_status = rev_res.completion_status
    combined_incomplete_reason = rev_res.incomplete_reason

    pass_complete = rev_res.completion_status == ReviewCompletionStatus.COMPLETE
    pass_clean = pass_complete and len(build_issue_ledger(rev_res.findings)) == 0

    if allow_final_audit and pass_clean:
        audit_state = runtime.store.get_review_audit_state(run.id)
        if is_final_audit_eligible(
            runtime,
            spec=spec,
            audit_state=audit_state,
            stage=cfg.stage,
            council_plan=council_plan,
            review_runner=cfg.review_runner,
        ):
            policy_digest = compute_final_audit_policy_digest(runtime, spec=spec, stage=cfg.stage)
            claim = runtime.store.claim_final_audit(
                run.id,
                head_sha=head_sha,
                base_sha=base_sha,
                policy_digest=policy_digest,
            )
            if claim.outcome in {
                FinalAuditClaimOutcome.AMBIGUOUS_RUNNING,
                FinalAuditClaimOutcome.PRIOR_INCOMPLETE,
            }:
                diag = (
                    "Final blocker audit claim is already RUNNING (ambiguous prior interruption); "
                    "refusing to re-dispatch or auto-pass."
                    if claim.outcome == FinalAuditClaimOutcome.AMBIGUOUS_RUNNING
                    else "Prior final blocker audit ended INCOMPLETE; refusing to auto-pass."
                )
                merged_pre = _merge_reentry_findings(
                    all_results, run_id=run.id, round_num=persist_round_num
                )
                persist_annotated_findings(
                    runtime, run.id, persist_round_num, merged_pre, stage=cfg.stage
                )
                runtime.finish_step(
                    rev_step,
                    StepStatus.FAILED,
                    diag,
                    duration_ms=(
                        combined_duration_ms
                        if combined_duration_ms > 0
                        else elapsed_ms_since(rev_started_mono)
                    ),
                    output_excerpt=_excerpt(combined_output_log or diag),
                    lessons_injected=[],
                    outcome_code=StepOutcomeCode.REVIEW_INCOMPLETE.value,
                    duration_measured=True,
                )
                run = runtime.store.update_run(
                    run.model_copy(update={"review_ms": run.review_ms + combined_duration_ms})
                )
                paused = runtime.pause_cb(
                    spec, run, diag, handoff_stage=cfg.handoff_stage, error_excerpt=_excerpt(diag)
                )
                return "paused", paused, rev_res, []

            if claim.claimed:
                runtime.store.append_event(
                    "review.final_audit_started",
                    (
                        f"Starting one-time FINAL_BLOCKER_AUDIT for {spec.id} "
                        f"(round {persist_round_num})."
                    ),
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "round": persist_round_num,
                        "stage": cfg.stage,
                        "head_sha": head_sha,
                        "base_sha": base_sha,
                        "revision": claim.revision,
                    },
                )
                audit_started_mono = time.monotonic()
                try:
                    audit_res = run_convergent_review(
                        runtime,
                        run_id=run.id,
                        spec=eval_spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=persist_round_num,
                        diff_text=last_diff,
                        changed_files=changed_files,
                        stage=cfg.stage,
                        prev_head_sha=None,
                        prior_findings=[],
                        runner=cfg.review_runner,
                        review_mode=ReviewMode.FINAL_BLOCKER_AUDIT,
                        omitted_tier1_files=claim.state.omitted_tier1_files,
                        omitted_tier1_intervals=claim.state.omitted_tier1_intervals,
                        boundary_check=boundary_check,
                        stop_event=stop_event,
                    )
                except Exception as exc:
                    audit_elapsed_ms = elapsed_ms_since(audit_started_mono)
                    if isinstance(exc, RunnerTimeoutError):
                        audit_elapsed_ms = max(exc.elapsed_ms, audit_elapsed_ms)
                    runtime.store.complete_final_audit(
                        run.id,
                        status=FinalAuditStatus.INCOMPLETE,
                        expected_revision=claim.revision,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        policy_digest=policy_digest,
                    )
                    diag = f"Final blocker audit failed: {exc}"
                    merged_pre = _merge_reentry_findings(
                        all_results, run_id=run.id, round_num=persist_round_num
                    )
                    persist_annotated_findings(
                        runtime, run.id, persist_round_num, merged_pre, stage=cfg.stage
                    )
                    total_review_ms = combined_duration_ms + audit_elapsed_ms
                    runtime.finish_step(
                        rev_step,
                        StepStatus.FAILED,
                        diag,
                        duration_ms=total_review_ms,
                        output_excerpt=_excerpt(str(exc)),
                        lessons_injected=[],
                        outcome_code=classify_review_failure_outcome(exc, stop_event).value,
                        duration_measured=True,
                    )
                    run = runtime.store.update_run(
                        run.model_copy(update={"review_ms": run.review_ms + total_review_ms})
                    )
                    paused = runtime.pause_cb(
                        spec, run, diag, handoff_stage=cfg.handoff_stage, error_excerpt=str(exc)
                    )
                    return "paused", paused, rev_res, []

                audit_complete = audit_res.completion_status == ReviewCompletionStatus.COMPLETE
                target_status = (
                    FinalAuditStatus.COMPLETED if audit_complete else FinalAuditStatus.INCOMPLETE
                )
                completed_state = runtime.store.complete_final_audit(
                    run.id,
                    status=target_status,
                    expected_revision=claim.revision,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    policy_digest=policy_digest,
                )
                combined_duration_ms += audit_res.duration_ms
                if audit_res.output_log.strip():
                    audit_log = f"[FINAL_BLOCKER_AUDIT] {audit_res.output_log.strip()}"
                    combined_output_log = (
                        f"{combined_output_log.strip()}\n\n{audit_log}"
                        if combined_output_log.strip()
                        else audit_log
                    )
                if audit_res.tier1_truncated_bytes > 0:
                    audit_warn = _format_tier1_warning_note(
                        audit_res,
                        round_num=persist_round_num,
                        review_label=f"{cfg.review_label} / Final Audit",
                    )
                    coverage_warnings.record(
                        audit_warn,
                        posted_now=bool(cfg.post_review_comments and pr_head_synced),
                    )
                if completed_state is None:
                    combined_completion_status = ReviewCompletionStatus.INCOMPLETE
                    combined_incomplete_reason = (
                        "Final blocker audit completion rejected due to claim revision mismatch."
                    )
                    combined_summary = combined_incomplete_reason
                else:
                    all_results.append(audit_res)
                    if not audit_complete:
                        combined_completion_status = audit_res.completion_status
                        combined_incomplete_reason = (
                            audit_res.incomplete_reason
                            or audit_res.summary
                            or f"Final blocker audit returned {audit_res.completion_status.value}."
                        )
                        combined_summary = combined_incomplete_reason
                    else:
                        audit_blockers = build_issue_ledger(
                            _merge_reentry_findings(
                                all_results, run_id=run.id, round_num=persist_round_num
                            )
                        )
                        if audit_blockers:
                            combined_summary = (
                                f"Final blocker audit reported {len(audit_blockers)} "
                                f"blocking finding(s): {audit_res.summary}"
                            )
                        elif audit_res.tier1_truncated_bytes > 0:
                            combined_summary = (
                                f"{rev_res.summary} [Final blocker audit passed with coverage "
                                f"warning: {audit_res.summary}]"
                            )
                        else:
                            combined_summary = f"{rev_res.summary} [Final blocker audit passed.]"

                runtime.store.append_event(
                    "review.final_audit_completed",
                    combined_summary,
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "round": persist_round_num,
                        "stage": cfg.stage,
                        "status": target_status.value,
                        "head_sha": head_sha,
                        "base_sha": base_sha,
                        "blocking_findings": len(
                            build_issue_ledger(
                                _merge_reentry_findings(
                                    all_results, run_id=run.id, round_num=persist_round_num
                                )
                            )
                        ),
                    },
                )

    is_complete = combined_completion_status == ReviewCompletionStatus.COMPLETE
    combined_raw = _merge_reentry_findings(all_results, run_id=run.id, round_num=persist_round_num)
    # Persist on the final pass, OR immediately on failure/incompletion (early return).
    should_persist_now = (
        (persist_findings if persist_findings is not None else allow_final_audit)
        or not is_complete
        or bool(build_issue_ledger(combined_raw))
    )
    if should_persist_now:
        persisted = persist_annotated_findings(
            runtime, run.id, persist_round_num, combined_raw, stage=cfg.stage
        )
    else:
        persisted = combined_raw
    blocking = build_issue_ledger(persisted)
    review_passed = is_complete and len(blocking) == 0

    if cfg.post_review_comments and pr_head_synced and current_pr is not None:
        if council_results:
            comment_body = format_engine_council_comment(
                council_results[-1],
                head_sha=head_sha,
                round_num=persist_round_num,
                findings=persisted,
                verdict=compute_engine_council_verdict(complete=is_complete, findings=persisted),
            )
        else:
            comment_body = f"[Round {persist_round_num} {cfg.review_label}] {combined_summary}"
        runtime.safe_post_comment(
            pr_number=current_pr.number,
            body=comment_body,
            spec_id=spec.id,
            run_id=run.id,
        )
    if review_passed:
        rev_outcome = StepOutcomeCode.PASSED
    elif not is_complete:
        rev_outcome = (
            StepOutcomeCode.REVIEW_RUNNER_ERROR
            if combined_completion_status == ReviewCompletionStatus.FAILED
            else StepOutcomeCode.REVIEW_INCOMPLETE
        )
    else:
        rev_outcome = StepOutcomeCode.REVIEW_BLOCKED
    step_duration_ms = (
        combined_duration_ms if combined_duration_ms > 0 else elapsed_ms_since(rev_started_mono)
    )
    runtime.finish_step(
        rev_step,
        StepStatus.PASSED if review_passed else StepStatus.FAILED,
        combined_summary,
        duration_ms=step_duration_ms,
        output_excerpt=_excerpt(combined_output_log),
        lessons_injected=[],
        outcome_code=rev_outcome.value,
        duration_measured=True,
    )
    run_updates: dict[str, Any] = {"review_ms": run.review_ms + combined_duration_ms}
    if is_complete and boundary_check is not None:
        run_updates["boundary_check"] = boundary_check.model_copy(
            update={"audited_by_review": True}
        )
    run = runtime.store.update_run(run.model_copy(update=run_updates))
    if not is_complete:
        diagnostic = (
            combined_incomplete_reason
            or combined_summary
            or f"Independent review returned {combined_completion_status.value}."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            diagnostic,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=_excerpt(combined_output_log or diagnostic),
        )
        return "paused", paused, rev_res, blocking

    return ("passed" if review_passed else "failed"), run, rev_res, blocking


def execute_conflict_reentry_review(
    runtime: EngineRuntime,
    *,
    reentry_state: ConflictReentryReviewState,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    last_diff: str,
    changed_files: list[str],
    round_num: int,
    cfg: Any,
    prev_head_sha: str | None,
    frozen_ledger: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    boundary_check: PathBoundaryCheck | None = None,
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
) -> ReviewDispatchOutcome:
    """Run `FIX-004..007`-compliant conflict re-entry review without clobbering or skipping passes.

    - Persists merged findings ONCE at the loop's actual `round_num` (never `delta_round`),
      preventing round-key collisions between Pass 1, Pass 2, and subsequent Auto-Fix rounds.
    - Preserves any incomplete Pass 2 (and pre-conflict delta baseline) in `next_reentry_state`
      across Auto-Fix rounds until both full `T -> candidate` and delta `old H -> candidate`
      passes have completed.
    """
    delta_round = max(1, round_num)

    # Unified Blocking Council supersedes split full+delta conflict re-entry with one full pass.
    if cfg.stage == "converge" and council_plan is not None and council_plan.is_blocking:
        c_status, run, _c_res, c_blocking = _run_reentry_single_pass(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            persist_round_num=round_num,
            review_round_num=round_num,
            cfg=cfg,
            prev_head_sha=reentry_state.delta_baseline_head_sha or prev_head_sha,
            prior_findings=[],
            current_pr=current_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
            prior_results=[],
            allow_final_audit=False,
            persist_findings=True,
        )
        if c_status == "paused":
            return ReviewDispatchOutcome(
                "paused", run, c_blocking, False, reentry_state, prev_head_sha
            )
        return ReviewDispatchOutcome(c_status, run, c_blocking, False, None, head_sha)

    # Case 1: Only pending delta remains (full pass already completed on an earlier round).
    if not reentry_state.pending_full and reentry_state.pending_delta:
        delta_base = reentry_state.delta_baseline_head_sha or prev_head_sha
        status, run, d_res, blocking = _run_reentry_single_pass(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            persist_round_num=round_num,
            review_round_num=delta_round if delta_base is not None else round_num,
            cfg=cfg,
            prev_head_sha=delta_base,
            prior_findings=frozen_ledger if delta_base is not None else [],
            current_pr=current_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
            prior_results=[],
            allow_final_audit=True,
        )
        prior_closed = _check_prior_ledger_closed(
            review_round=delta_round,
            frozen_ledger=frozen_ledger,
            delta_result=d_res,
            blocking=blocking,
        )
        next_state = reentry_state if status == "paused" else None
        return ReviewDispatchOutcome(status, run, blocking, prior_closed, next_state, head_sha)

    # Case 2: Pending full, with open `frozen_ledger` (run delta first to audit ledger, then full).
    delta_base_for_ledger = reentry_state.delta_baseline_head_sha or prev_head_sha
    if reentry_state.pending_full and frozen_ledger and delta_base_for_ledger is not None:
        d_status, run, d_res, d_blocking = _run_reentry_single_pass(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            persist_round_num=round_num,
            review_round_num=delta_round,
            cfg=cfg,
            prev_head_sha=delta_base_for_ledger,
            prior_findings=frozen_ledger,
            current_pr=current_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
            prior_results=[],
            allow_final_audit=False,
        )
        d_prior_closed = _check_prior_ledger_closed(
            review_round=delta_round,
            frozen_ledger=frozen_ledger,
            delta_result=d_res,
            blocking=d_blocking,
        )
        if d_status == "paused":
            return ReviewDispatchOutcome(
                "paused", run, d_blocking, d_prior_closed, reentry_state, prev_head_sha
            )
        if d_status != "passed":
            # Delta pass completed (advance prev_head_sha), while full pass remains pending.
            still_need_full = ConflictReentryReviewState(
                pending_full=True,
                pending_delta=False,
                delta_baseline_head_sha=None,
            )
            return ReviewDispatchOutcome(
                d_status, run, d_blocking, d_prior_closed, still_need_full, head_sha
            )

        f_status, run, _f_res, f_blocking = _run_reentry_single_pass(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            persist_round_num=round_num,
            review_round_num=round_num,
            cfg=cfg,
            prev_head_sha=None,
            prior_findings=[],
            current_pr=current_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
            prior_results=[d_res] if d_res is not None else [],
            allow_final_audit=True,
        )
        combined_prior_closed = _check_prior_ledger_closed(
            review_round=delta_round,
            frozen_ledger=frozen_ledger,
            delta_result=d_res,
            blocking=f_blocking,
        )
        next_state = (
            ConflictReentryReviewState(pending_full=True, pending_delta=False)
            if f_status == "paused"
            else None
        )
        return ReviewDispatchOutcome(
            f_status, run, f_blocking, combined_prior_closed, next_state, head_sha
        )

    # Case 3: Pending full (no prior reviewed baseline -> single full pass only).
    if not reentry_state.pending_delta or reentry_state.delta_baseline_head_sha is None:
        f_status, run, _f_res, f_blocking = _run_reentry_single_pass(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            persist_round_num=round_num,
            review_round_num=round_num,
            cfg=cfg,
            prev_head_sha=None,
            prior_findings=[],
            current_pr=current_pr,
            boundary_check=boundary_check,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
            prior_results=[],
            allow_final_audit=True,
        )
        next_state = reentry_state if f_status == "paused" else None
        return ReviewDispatchOutcome(f_status, run, f_blocking, False, next_state, head_sha)

    # Case 4: Both full and delta pending with empty `frozen_ledger` -> full first, then delta.
    f_status, run, f_res, f_blocking = _run_reentry_single_pass(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff=last_diff,
        changed_files=changed_files,
        persist_round_num=round_num,
        review_round_num=round_num,
        cfg=cfg,
        prev_head_sha=None,
        prior_findings=[],
        current_pr=current_pr,
        boundary_check=boundary_check,
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
        prior_results=[],
        allow_final_audit=False,
    )
    if f_status == "paused":
        return ReviewDispatchOutcome("paused", run, f_blocking, False, reentry_state, prev_head_sha)
    if f_status != "passed":
        # Full pass completed, but delta `old H -> candidate` is still pending across Auto-Fix.
        still_need_delta = ConflictReentryReviewState(
            pending_full=False,
            pending_delta=True,
            delta_baseline_head_sha=reentry_state.delta_baseline_head_sha,
        )
        return ReviewDispatchOutcome(
            f_status,
            run,
            f_blocking,
            False,
            still_need_delta,
            reentry_state.delta_baseline_head_sha,
        )

    d_status, run, _d_res, d_blocking = _run_reentry_single_pass(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff=last_diff,
        changed_files=changed_files,
        persist_round_num=round_num,
        review_round_num=delta_round,
        cfg=cfg,
        prev_head_sha=reentry_state.delta_baseline_head_sha,
        prior_findings=[],
        current_pr=current_pr,
        boundary_check=boundary_check,
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
        prior_results=[f_res] if f_res is not None else [],
        allow_final_audit=True,
    )
    next_state = (
        ConflictReentryReviewState(
            pending_full=False,
            pending_delta=True,
            delta_baseline_head_sha=reentry_state.delta_baseline_head_sha,
        )
        if d_status == "paused"
        else None
    )
    return ReviewDispatchOutcome(d_status, run, d_blocking, False, next_state, head_sha)
