"""Bounded, lock-safe Git merge conflict auto-resolution with durable attempt accounting."""

from __future__ import annotations

import os
import threading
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
from forgecruise.engine._helpers import _excerpt, call_with_optional_stop_event
from forgecruise.engine._review_ops import (
    CoverageWarningTracker,
    _format_tier1_warning_note,
    execute_review_step_for_cfg,
    persist_annotated_findings,
    run_convergent_review,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FinalAuditStatus,
    HandoffStage,
    Lesson,
    PullRequestInfo,
    ReviewCompletionStatus,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.review import build_issue_ledger, normalize_finding_fingerprint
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
    error_excerpt: str = "",
) -> RunRecord:
    """Pause `run` safely, or return the already-reclaimed DB row if lease was reclaimed."""
    db_run = runtime.store.get_run(run.id)
    if db_run is not None and not db_run.phase.is_transient:
        return db_run
    try:
        if path_violation:
            return runtime.pause_path(spec, run, reason, handoff_stage=handoff_stage)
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
        lease_lost: bool = False,
        error_excerpt: str = "",
    ) -> ConflictResolutionOutcome:
        safe_reason = redact_text(reason)
        paused = _pause_or_return_reclaimed(
            runtime,
            spec=spec,
            run=run,
            reason=safe_reason,
            handoff_stage=handoff_stage,
            path_violation=path_violation,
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
        protected_paths=list(runtime.config.protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
    )
    if not pre_boundary.passed:
        runtime.record_step(
            run.id, round_num, StepKind.PATH_CHECK, StepStatus.FAILED, pre_boundary.reason
        )
        return _fail_outcome(pre_boundary.reason, path_violation=True)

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
        protected_paths=list(runtime.config.protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
    )
    if not active_boundary.passed:
        runtime.sandbox.abort_conflict_merge(active_merge)
        runtime.record_step(
            run.id, round_num, StepKind.PATH_CHECK, StepStatus.FAILED, active_boundary.reason
        )
        return _fail_outcome(active_boundary.reason, path_violation=True)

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
    )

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
            runtime.finish_step(step, StepStatus.FAILED, msg)
            _emit_result("aborted", reason=msg)
            return _fail_outcome(msg)
        sem_acquired = runtime.agent_call_semaphore is not None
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
        runtime.finish_step(step, StepStatus.FAILED, guard_violation)
        runtime.record_step(
            run.id, round_num, StepKind.PATH_CHECK, StepStatus.FAILED, guard_violation
        )
        _emit_result("path_violation", reason=guard_violation)
        return _fail_outcome(guard_violation, path_violation=True)

    if caught_exc is not None:
        runtime.sandbox.abort_conflict_merge(active_merge)
        safe_err = redact_text(str(caught_exc)) or type(caught_exc).__name__
        msg = f"Conflict resolution runner failed: {safe_err}"
        runtime.finish_step(step, StepStatus.FAILED, msg, output_excerpt=_excerpt(safe_err))
        _emit_result("failed", reason=msg)
        return _fail_outcome(msg, error_excerpt=safe_err)

    assert coding_res is not None

    # 9. Re-check stop_event & lease BEFORE staging or committing.
    if _is_stop_requested(stop_event):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before staging/commit due to shutdown ({spec.id})."
        runtime.finish_step(step, StepStatus.FAILED, msg, duration_ms=coding_res.duration_ms)
        _emit_result("aborted", reason=msg)
        return _fail_outcome(msg)
    if lease_err := check_run_lease_valid(runtime, run):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before staging/commit: {lease_err}"
        runtime.finish_step(step, StepStatus.FAILED, msg, duration_ms=coding_res.duration_ms)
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
            duration_ms=coding_res.duration_ms,
            output_excerpt=_excerpt(stage_res.reason),
        )
        if stage_res.path_boundary_violation:
            runtime.record_step(
                run.id, round_num, StepKind.PATH_CHECK, StepStatus.FAILED, stage_res.reason
            )
            _emit_result(
                "path_violation",
                reason=stage_res.reason,
                result_tree_sha=stage_res.tree_oid,
            )
            return _fail_outcome(stage_res.reason, path_violation=True)
        _emit_result("failed", reason=stage_res.reason, result_tree_sha=stage_res.tree_oid)
        return _fail_outcome(stage_res.reason)

    candidate_tree_oid = stage_res.tree_oid

    # 11. Final lease/stop check immediately before commit.
    if _is_stop_requested(stop_event):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before commit due to shutdown ({spec.id})."
        runtime.finish_step(step, StepStatus.FAILED, msg, duration_ms=coding_res.duration_ms)
        _emit_result("aborted", reason=msg, result_tree_sha=candidate_tree_oid)
        return _fail_outcome(msg)
    if lease_err := check_run_lease_valid(runtime, run):
        runtime.sandbox.abort_conflict_merge(active_merge)
        msg = f"Conflict resolution aborted before commit: {lease_err}"
        runtime.finish_step(step, StepStatus.FAILED, msg, duration_ms=coding_res.duration_ms)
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
            duration_ms=coding_res.duration_ms,
            output_excerpt=_excerpt(commit_res.reason),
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
        duration_ms=coding_res.duration_ms,
        output_excerpt=_excerpt(coding_res.output_log or success_summary),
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


def dispatch_convergence_review(
    runtime: EngineRuntime,
    *,
    conflict_reentry: bool,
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
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
) -> tuple[str, RunRecord, list[ReviewFinding], bool]:
    """Dispatch either conflict-reentry review or standard review while hiding unpushed PRs."""
    review_pr = (
        None
        if cfg.sync_pr_after_local_checks
        and (current_pr is None or current_pr.head_sha != head_sha)
        else current_pr
    )
    if conflict_reentry:
        return execute_conflict_reentry_review(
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
            prev_reviewed_head_sha=prev_head_sha,
            frozen_ledger=frozen_ledger,
            current_pr=review_pr,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
        )
    return execute_review_step_for_cfg(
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
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
    )


def _execute_review_pass_without_final_audit(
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
    round_num: int,
    cfg: Any,
    prev_head_sha: str | None,
    frozen_ledger: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
) -> tuple[str, RunRecord, list[ReviewFinding], bool]:
    """Run Pass 1 of a two-pass conflict re-entry review without claiming `FINAL_BLOCKER_AUDIT`.

    Records Tier-1 truncation into durable audit state so Pass 2 (`execute_review_step_for_cfg`)
    claims and executes the one-time `FINAL_BLOCKER_AUDIT` only after BOTH passes are clean.
    """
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
            [],
            False,
        )

    run = runtime.set_run_phase(run, RunPhase.IN_REVIEW)
    runtime.safe_report_worktree_status(
        worktree_path, status="in_review", comment=f"{cfg.review_label} round {round_num}."
    )
    rev_step = runtime.record_step(
        run.id,
        round_num,
        StepKind.REVIEW,
        StepStatus.RUNNING,
        f"Dispatching Independent Reviewer (round {round_num})",
        finished=False,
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
            round_num=round_num,
            diff_text=last_diff,
            changed_files=changed_files,
            stage=cfg.stage,
            prev_head_sha=prev_head_sha,
            prior_findings=frozen_ledger,
            runner=cfg.review_runner,
            stop_event=stop_event,
            council_plan=council_plan,
            on_council_completed=council_results.append,
        )
    except Exception as exc:
        safe_err = redact_text(str(exc)) or type(exc).__name__
        if (
            isinstance(exc, CouncilIncompleteError)
            and exc.execution_result is not None
            and cfg.post_review_comments
            and current_pr is not None
        ):
            runtime.safe_post_comment(
                pr_number=current_pr.number,
                body=format_engine_council_comment(
                    exc.execution_result,
                    head_sha=head_sha,
                    round_num=round_num,
                ),
                spec_id=spec.id,
                run_id=run.id,
            )
        runtime.finish_step(rev_step, StepStatus.FAILED, f"Independent review failed: {safe_err}")
        paused = runtime.pause_cb(
            spec,
            run,
            f"Independent review failed: {safe_err}",
            handoff_stage=cfg.handoff_stage,
            error_excerpt=safe_err,
        )
        return "paused", paused, [], False

    if rev_res.tier1_truncated_bytes > 0:
        runtime.store.record_tier1_truncation(
            run.id,
            truncated_files=rev_res.truncated_files,
            omitted_intervals=rev_res.omitted_tier1_intervals,
        )
        warning_note = _format_tier1_warning_note(
            rev_res, round_num=round_num, review_label=cfg.review_label
        )
        coverage_warnings.record(
            warning_note, posted_now=bool(cfg.post_review_comments and current_pr is not None)
        )

    persisted = persist_annotated_findings(
        runtime, run.id, round_num, list(rev_res.findings), stage=cfg.stage
    )
    blocking = build_issue_ledger(persisted)
    is_complete = rev_res.completion_status == ReviewCompletionStatus.COMPLETE
    review_passed = is_complete and len(blocking) == 0

    if cfg.post_review_comments and current_pr is not None:
        if council_results:
            comment_body = format_engine_council_comment(
                council_results[-1],
                head_sha=head_sha,
                round_num=round_num,
                findings=persisted,
                verdict=compute_engine_council_verdict(complete=is_complete, findings=persisted),
            )
        else:
            comment_body = f"[Round {round_num} {cfg.review_label}] {rev_res.summary}"
        runtime.safe_post_comment(
            pr_number=current_pr.number,
            body=comment_body,
            spec_id=spec.id,
            run_id=run.id,
        )
    runtime.finish_step(
        rev_step,
        StepStatus.PASSED if review_passed else StepStatus.FAILED,
        rev_res.summary,
        duration_ms=rev_res.duration_ms,
        output_excerpt=_excerpt(rev_res.output_log),
        lessons_injected=[],
    )
    run = runtime.store.update_run(
        run.model_copy(update={"review_ms": run.review_ms + rev_res.duration_ms})
    )
    if not is_complete:
        diagnostic = (
            rev_res.incomplete_reason
            or rev_res.summary
            or f"Independent review returned {rev_res.completion_status.value}."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            diagnostic,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=_excerpt(rev_res.output_log or diagnostic),
        )
        return "paused", paused, blocking, False

    prior_ledger_ids = {f.id for f in frozen_ledger} | {
        f.origin_finding_id for f in frozen_ledger if f.origin_finding_id
    }
    prior_ledger_fps = {normalize_finding_fingerprint(f) for f in frozen_ledger}
    still_open_from_ledger = any(
        (f.origin_finding_id in prior_ledger_ids)
        or (normalize_finding_fingerprint(f) in prior_ledger_fps)
        for f in blocking
    )
    prior_ledger_closed = bool(
        round_num >= 1
        and frozen_ledger
        and rev_res.ledger_resolutions
        and not still_open_from_ledger
    )
    return ("passed" if review_passed else "failed"), run, blocking, prior_ledger_closed


def execute_conflict_reentry_review(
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
    round_num: int,
    cfg: Any,
    prev_reviewed_head_sha: str | None,
    frozen_ledger: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    stop_event: threading.Event | None,
    council_plan: Any,
    coverage_warnings: CoverageWarningTracker,
) -> tuple[str, RunRecord, list[ReviewFinding], bool]:
    """Run `FIX-004..007`-compliant review on conflict re-entry without wiping open ledger.

    - Never treats an unreviewed `old H` as a reviewed baseline (`prev_reviewed_head_sha=None`).
    - When `prev_reviewed_head_sha` is set: covers BOTH full `T -> candidate` AND delta
      `old H -> candidate` while preserving open `frozen_ledger` items and deferring one-time
      `FINAL_BLOCKER_AUDIT` to Pass 2 so Pass 1 never prematurely consumes it before Pass 2 runs.
    """
    if prev_reviewed_head_sha is None:
        return execute_review_step_for_cfg(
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
            prev_head_sha=None,
            frozen_ledger=[],
            current_pr=current_pr,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
        )

    delta_round = max(1, round_num)
    if frozen_ledger:
        d_status, run, d_blocking, d_prior_closed = _execute_review_pass_without_final_audit(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            last_diff=last_diff,
            changed_files=changed_files,
            round_num=delta_round,
            cfg=cfg,
            prev_head_sha=prev_reviewed_head_sha,
            frozen_ledger=frozen_ledger,
            current_pr=current_pr,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
        )
        if d_status != "passed":
            return d_status, run, d_blocking, d_prior_closed
        f_status, run, f_blocking, _ = execute_review_step_for_cfg(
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
            prev_head_sha=None,
            frozen_ledger=[],
            current_pr=current_pr,
            stop_event=stop_event,
            council_plan=council_plan,
            coverage_warnings=coverage_warnings,
        )
        return f_status, run, f_blocking, d_prior_closed

    f_status, run, f_blocking, _ = _execute_review_pass_without_final_audit(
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
        prev_head_sha=None,
        frozen_ledger=[],
        current_pr=current_pr,
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
    )
    if f_status != "passed":
        return f_status, run, f_blocking, False
    return execute_review_step_for_cfg(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        last_diff=last_diff,
        changed_files=changed_files,
        round_num=delta_round,
        cfg=cfg,
        prev_head_sha=prev_reviewed_head_sha,
        frozen_ledger=[],
        current_pr=current_pr,
        stop_event=stop_event,
        council_plan=council_plan,
        coverage_warnings=coverage_warnings,
    )
