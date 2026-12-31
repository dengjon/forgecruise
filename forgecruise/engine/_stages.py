"""Stage 1 (Dispatch) and Single-Host Full execution runners."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from forgecruise.config import WorkerRole
from forgecruise.council import CouncilExecutionPlan
from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._conflict_resolve import has_committed_conflict_resolution
from forgecruise.engine._converge_stage import run_converge_stage
from forgecruise.engine._convergence_ops import build_post_convergence_pr_context
from forgecruise.engine._drift import land_or_gate_with_drift_autofix
from forgecruise.engine._helpers import (
    VerifyProfileError,
    _excerpt,
    _normalize_worker_role,
    elapsed_ms_since,
)
from forgecruise.engine._lifecycle import open_pr_and_build_handoff, prepare_coding_execution
from forgecruise.engine._pr_guard import validate_pr_branch_identity
from forgecruise.engine._review_ops import can_skip_initial_local_checks
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.convergence import ConvergenceConfig, ConvergenceLoop, ConvergenceOutcome
from forgecruise.engine.merge_queue import MergeQueue
from forgecruise.engine.planner import RESUME_AFTER_BOUNDARY_APPROVAL, WorkPlan
from forgecruise.harness.lessons import select_lessons_within_budget
from forgecruise.models import (
    ControlIntentKind,
    FinalAuditStatus,
    HandoffStage,
    Lesson,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_text
from forgecruise.research.seed import consume_verified_research_seed, is_seeded_spec_admissible
from forgecruise.review import build_issue_ledger
from forgecruise.workspace import WorkspaceError

if TYPE_CHECKING:
    from forgecruise.engine.promotion import PromotionCoordinator
    from forgecruise.engine.workflow import WorkflowEngine

__all__ = [
    "SameRunDispatchProof",
    "VerifyExecutionSnapshot",
    "build_same_run_dispatch_proof",
    "capture_verify_execution_snapshot",
    "dispatch_claimed_spec",
    "run_boundary_resumed_spec",
    "run_converge_stage",
    "run_dispatch_stage",
    "run_full_stage",
]


_MUTATING_STEP_KINDS: frozenset[StepKind] = frozenset(
    {StepKind.CODING, StepKind.AUTOFIX, StepKind.RECOVERY, StepKind.MERGE}
)


@dataclass(frozen=True)
class VerifyExecutionSnapshot:
    """Deterministic pre/post-dispatch local verification execution equivalence contract."""

    verify_cmd: str
    fast_verify_cmd: str | None
    verify_with_trial_merge: bool
    boundary_policy_digest: str
    verify_policy_digest: str
    sandbox_env_digest: str
    verify_commands: tuple[str, ...] = ()
    forced_verify_profile: str | None = None


def _compute_verify_policy_digest(runtime: EngineRuntime) -> str:
    """Return a deterministic SHA-256 digest of runtime verification policy settings."""
    exec_mode, exec_config_fp, exec_runtime_id = runtime.verify_executor_identity_fields()
    payload = {
        "prepend_worktree_pythonpath": bool(runtime.config.prepend_worktree_pythonpath),
        "verify_env_allowlist": list(runtime.config.verify_env_allowlist),
        "verify_env_passthrough": list(runtime.config.verify_env_passthrough),
        "verify_proxy_url": runtime.config.verify_proxy_url,
        "verify_cache_dir": runtime.config.verify_cache_dir,
        "verify_timeout_sec": runtime.config.verify_timeout_sec,
        "verify_idle_timeout_sec": runtime.config.verify_idle_timeout_sec,
        "verify_transient_retries": runtime.config.verify_transient_retries,
        "verify_total_budget_sec": runtime.config.verify_total_budget_sec,
        "verify_executor_mode": exec_mode,
        "verify_executor_config_fingerprint": exec_config_fp,
        "verify_executor_runtime_identity": exec_runtime_id,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def capture_verify_execution_snapshot(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    cfg: ConvergenceConfig,
    worktree_path: Path,
) -> VerifyExecutionSnapshot | None:
    """Capture deterministic local verification equivalence inputs; fail closed as `None`."""
    try:
        plan = runtime.resolve_verify_plan(spec, stage=cfg.stage)
        fast_cmd = _effective_fast_verify_cmd(runtime, spec, cfg)
    except VerifyProfileError:
        return None
    if cfg.verify_cmd != plan.display_command:
        return None
    snapshot_fn = getattr(runtime.sandbox, "verify_env_equivalence_snapshot", None)
    if not callable(snapshot_fn):
        return None
    try:
        sandbox_env_digest = snapshot_fn(worktree_path)
    except (WorkspaceError, ValueError, OSError, TypeError):
        return None
    if not isinstance(sandbox_env_digest, str) or not sandbox_env_digest:
        return None
    return VerifyExecutionSnapshot(
        verify_cmd=cfg.verify_cmd,
        fast_verify_cmd=fast_cmd,
        verify_with_trial_merge=bool(cfg.verify_with_trial_merge),
        boundary_policy_digest=runtime.boundary_policy_digest(),
        verify_policy_digest=_compute_verify_policy_digest(runtime),
        sandbox_env_digest=sandbox_env_digest,
        verify_commands=plan.commands,
        forced_verify_profile=plan.forced_verify_profile_name,
    )


def _effective_fast_verify_cmd(
    runtime: EngineRuntime,
    spec: SpecContract,
    cfg: ConvergenceConfig,
) -> str | None:
    """Resolve the normalized effective pre-review `fast_verify_cmd` for a loop pass."""
    raw = cfg.fast_verify_cmd
    resolved = raw if raw is not None else runtime.resolve_fast_verify_cmd(spec)
    if resolved is None:
        return None
    cleaned = resolved.strip()
    return cleaned or None


def _boundary_inputs_match(
    fresh: PathBoundaryCheck,
    reviewed: PathBoundaryCheck | None,
) -> bool:
    """Return True iff `fresh` reproduces the exact boundary signals audited by Dispatch."""
    if (
        reviewed is None
        or not reviewed.passed
        or not reviewed.audited_by_review
        or not fresh.passed
    ):
        return False
    return fresh.model_dump(exclude={"audited_by_review"}) == reviewed.model_dump(
        exclude={"audited_by_review"}
    )


def _find_clean_round0_dispatch_review_step(
    runtime: EngineRuntime,
    *,
    run_id: str,
    verify_cmd: str,
    fast_verify_cmd: str | None,
    expected_review_step_id: str | None = None,
) -> TimelineStep | None:
    """Return the sole passed round-0 dispatch review step iff all run evidence is clean."""
    audit_state = runtime.store.get_review_audit_state(run_id)
    if (
        audit_state.final_audit_status
        in {FinalAuditStatus.PENDING, FinalAuditStatus.RUNNING, FinalAuditStatus.INCOMPLETE}
        or audit_state.had_tier1_truncation
        or audit_state.omitted_tier1_files
        or audit_state.omitted_tier1_intervals
    ):
        return None
    if runtime.store.list_events_by_types(["review.coverage_truncated"], run_ids=[run_id]):
        return None
    if runtime.store.list_findings(run_id):
        return None

    steps = runtime.store.list_steps(run_id)
    if any(step.kind == StepKind.AUTOFIX for step in steps):
        return None

    review_steps = [step for step in steps if step.kind == StepKind.REVIEW]
    if len(review_steps) != 1:
        return None
    rev_step = review_steps[0]
    if (
        rev_step.round_num != 0
        or rev_step.status != StepStatus.PASSED
        or rev_step.outcome_code != StepOutcomeCode.PASSED.value
        or rev_step.finished_at is None
    ):
        return None
    if expected_review_step_id is not None and rev_step.id != expected_review_step_id:
        return None

    verify_steps = [step for step in steps if step.kind == StepKind.VERIFY]
    if not verify_steps or any(
        step.round_num != 0
        or step.status != StepStatus.PASSED
        or step.outcome_code != StepOutcomeCode.PASSED.value
        or step.finished_at is None
        for step in verify_steps
    ):
        return None
    if not any(
        step.summary == f"Local verification passed ({verify_cmd})" for step in verify_steps
    ):
        return None
    if fast_verify_cmd is not None and not any(
        step.summary == f"Fast pre-review verification passed ({redact_text(fast_verify_cmd)})"
        for step in verify_steps
    ):
        return None
    return rev_step


def _is_passed_terminal_step(step: TimelineStep, *, require_local_exit_zero: bool = False) -> bool:
    if (
        step.status != StepStatus.PASSED
        or step.outcome_code != StepOutcomeCode.PASSED.value
        or step.finished_at is None
    ):
        return False
    return not (require_local_exit_zero and step.local_exit_code != 0)


def _find_pinned_verify_only_dispatch_steps(
    runtime: EngineRuntime,
    *,
    run_id: str,
    round_num: int,
    verify_cmd: str,
    fast_verify_cmd: str | None,
    allowed_post_kinds: frozenset[StepKind],
    require_post_review: bool = False,
    expected_fast_step_id: str | None = None,
    expected_fast_step_seq: int | None = None,
    expected_review_step_id: str | None = None,
    expected_review_step_seq: int | None = None,
    expected_verify_step_id: str | None = None,
    expected_verify_step_seq: int | None = None,
) -> tuple[TimelineStep | None, TimelineStep, TimelineStep] | None:
    """Locate and verify strictly ordered final-round Dispatch steps for `verify_only` reuse."""
    if round_num < 1:
        return None
    steps = runtime.store.list_steps(run_id)
    if not steps or any(step.round_num > round_num for step in steps):
        return None
    round_steps = [step for step in steps if step.round_num == round_num]
    if not round_steps:
        return None

    expected_verify_summary = f"Local verification passed ({verify_cmd})"
    if expected_verify_step_id is not None:
        verify_matches = [
            step
            for step in round_steps
            if step.id == expected_verify_step_id and step.seq == expected_verify_step_seq
        ]
    else:
        verify_matches = [
            step
            for step in round_steps
            if step.kind == StepKind.VERIFY and step.summary == expected_verify_summary
        ]
    if len(verify_matches) != 1:
        return None
    verify_step = verify_matches[0]
    if (
        verify_step.kind != StepKind.VERIFY
        or verify_step.summary != expected_verify_summary
        or not _is_passed_terminal_step(verify_step, require_local_exit_zero=True)
    ):
        return None

    pre_steps = [step for step in round_steps if step.seq < verify_step.seq]
    post_steps = [step for step in steps if step.seq > verify_step.seq]

    if expected_review_step_id is not None:
        review_matches = [
            step
            for step in pre_steps
            if step.id == expected_review_step_id and step.seq == expected_review_step_seq
        ]
    else:
        review_matches = [step for step in pre_steps if step.kind == StepKind.REVIEW]
    if len(review_matches) != 1:
        return None
    review_step = review_matches[0]
    if review_step.kind != StepKind.REVIEW or not _is_passed_terminal_step(review_step):
        return None
    if not (review_step.seq < verify_step.seq):
        return None
    for step in pre_steps:
        if review_step.seq < step.seq < verify_step.seq and (
            step.kind in _MUTATING_STEP_KINDS
            or step.kind in {StepKind.VERIFY, StepKind.REVIEW}
            or not _is_passed_terminal_step(step)
        ):
            return None

    fast_step: TimelineStep | None = None
    if fast_verify_cmd is not None:
        expected_fast_summary = (
            f"Fast pre-review verification passed ({redact_text(fast_verify_cmd)})"
        )
        if expected_fast_step_id is not None:
            fast_matches = [
                step
                for step in pre_steps
                if step.seq < review_step.seq
                and step.id == expected_fast_step_id
                and step.seq == expected_fast_step_seq
            ]
        else:
            fast_matches = [
                step
                for step in pre_steps
                if step.seq < review_step.seq
                and step.kind == StepKind.VERIFY
                and step.summary == expected_fast_summary
            ]
        if len(fast_matches) != 1:
            return None
        fast_step = fast_matches[0]
        if (
            fast_step.kind != StepKind.VERIFY
            or fast_step.summary != expected_fast_summary
            or not _is_passed_terminal_step(fast_step, require_local_exit_zero=True)
            or not (fast_step.seq < review_step.seq < verify_step.seq)
        ):
            return None
        for step in pre_steps:
            if fast_step.seq < step.seq < review_step.seq and (
                step.kind in _MUTATING_STEP_KINDS
                or step.kind in {StepKind.VERIFY, StepKind.REVIEW}
                or not _is_passed_terminal_step(step)
            ):
                return None

    for step in post_steps:
        if (
            step.round_num != round_num
            or step.kind not in allowed_post_kinds
            or not _is_passed_terminal_step(step)
        ):
            return None
    if require_post_review and not any(step.kind == StepKind.REVIEW for step in post_steps):
        return None
    return fast_step, review_step, verify_step


@dataclass(frozen=True)
class SameRunDispatchProof:
    """In-memory same-run proof permitting two-pass FULL convergence reuse.

    - `reuse_mode="full"`: FIX-023 round-0 full reuse (skips fast verify, review, local verify).
    - `reuse_mode="verify_only"`: FIX-032 round >= 1 local verify-only reuse (skips redundant
      fast verify and local full verify while executing full-scope Converge Review, Council,
      pinned pre-Step-5 revalidation, PR sync, Remote CI, and finalization).
    """

    run_id: str
    worktree_path: Path
    base_sha: str
    head_sha: str
    reviewed_head_sha: str
    review_runner: AgentRunner
    review_profile: str
    verify_profile: str
    verify_cmd: str
    fast_verify_cmd: str | None
    boundary_check: PathBoundaryCheck
    review_step_id: str
    review_summary: str
    verified_identity: str | None = None
    reuse_mode: Literal["full", "verify_only"] = "full"
    round_num: int = 0
    verify_snapshot: VerifyExecutionSnapshot | None = None
    review_step_seq: int | None = None
    verify_step_id: str | None = None
    verify_step_seq: int | None = None
    fast_verify_step_id: str | None = None
    fast_verify_step_seq: int | None = None

    def _matches_verification(
        self, runtime: EngineRuntime, spec: SpecContract, cfg: ConvergenceConfig
    ) -> bool:
        """A missing or invalid active profile disqualifies both forms of reuse."""
        try:
            return (
                cfg.verify_cmd == self.verify_cmd
                and runtime.resolve_verify_cmd(spec, stage=cfg.stage) == self.verify_cmd
                and runtime.resolve_verify_profile(spec, stage=cfg.stage) == self.verify_profile
                and _effective_fast_verify_cmd(runtime, spec, cfg) == self.fast_verify_cmd
                and not runtime.store.has_pending_control_intent(
                    spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
                )
                and runtime.verify_executor_allows_same_host_reuse()
            )
        except VerifyProfileError:
            return False

    def consume(
        self,
        runtime: EngineRuntime,
        *,
        spec_ctx: tuple[SpecContract, SpecContract, str],
        candidate: tuple[Path, str, str, int, int],
        run: RunRecord,
        boundary: PathBoundaryCheck,
        cfg: ConvergenceConfig,
        council_plan: CouncilExecutionPlan,
    ) -> tuple[str, RunRecord, PathBoundaryCheck, SameRunDispatchProof | None]:
        """Gate reuse on the first converge iteration before fast_verify_cmd and PR sync."""
        if self.reuse_mode == "verify_only":
            return self._consume_verify_only(
                runtime,
                spec_ctx=spec_ctx,
                candidate=candidate,
                run=run,
                boundary=boundary,
                cfg=cfg,
            )
        spec, eval_spec, effective_spec_sha = spec_ctx
        worktree_path, base_sha, head_sha, round_num, initial_round = candidate
        recheck_t0 = time.monotonic()
        recheck = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            eval_spec,
            grant=run.boundary_approval,
            expected_head_sha=head_sha,
            spec_sha=effective_spec_sha,
        )
        if not recheck.passed:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.PATH_CHECK,
                StepStatus.FAILED,
                recheck.reason,
                duration_ms=elapsed_ms_since(recheck_t0),
                outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
                duration_measured=True,
            )
            paused = runtime.pause_path(
                spec,
                run,
                recheck.reason,
                handoff_stage=cfg.handoff_stage,
                boundary_check=recheck,
                spec_sha=effective_spec_sha,
            )
            return "paused", paused, boundary, None

        live_council_plan = runtime.resolve_council_plan(
            spec, stage=cfg.stage, review_runner=cfg.review_runner, skip_review=cfg.skip_review
        )
        if (
            spec.is_promotion
            or eval_spec.is_promotion
            or cfg.stage != "converge"
            or cfg.skip_review
            or cfg.verify_with_trial_merge
            or round_num != 0
            or initial_round != 0
            or run.autofix_round != 0
            or run.boundary_approval is not None
            or run.id != self.run_id
            or worktree_path.resolve() != self.worktree_path
            or (run.worktree_path and Path(run.worktree_path).resolve() != self.worktree_path)
            or base_sha != self.base_sha
            or head_sha != self.head_sha
            or head_sha != self.reviewed_head_sha
            or cfg.review_runner is not self.review_runner
            or runtime.resolve_review_profile(stage=cfg.stage, spec=spec) != self.review_profile
            or not self._matches_verification(runtime, spec, cfg)
            or council_plan.is_active
            or live_council_plan.is_active
            or not _boundary_inputs_match(recheck, self.boundary_check)
            or not _boundary_inputs_match(boundary, self.boundary_check)
        ):
            return "fallback", run, boundary, None

        if not can_skip_initial_local_checks(
            runtime,
            spec=spec,
            run_id=run.id,
            head_sha=head_sha,
            base_sha=base_sha,
            stage=cfg.stage,
            skip_review=cfg.skip_review,
            council_plan=council_plan,
        ):
            return "fallback", run, boundary, None

        rev_step = _find_clean_round0_dispatch_review_step(
            runtime,
            run_id=run.id,
            verify_cmd=self.verify_cmd,
            fast_verify_cmd=self.fast_verify_cmd,
            expected_review_step_id=self.review_step_id,
        )
        if rev_step is None or rev_step.summary != self.review_summary:
            return "fallback", run, boundary, None

        try:
            expected_fp = runtime.verification_fingerprint(
                spec,
                head_sha,
                cfg.stage,
                boundary_approval=run.boundary_approval,
                council_plan=council_plan,
            )
        except VerifyProfileError:
            return "fallback", run, boundary, None
        if not runtime.store.verification_matches(run.id, expected_fp):
            return "fallback", run, boundary, None

        audited = recheck.model_copy(update={"audited_by_review": True})
        updated_run = runtime.store.update_run(
            run.model_copy(
                update={
                    "head_sha": head_sha,
                    "changed_files": audited.changed_files,
                    "boundary_check": audited,
                }
            )
        )
        return "reuse", updated_run, audited, self

    def _consume_verify_only(
        self,
        runtime: EngineRuntime,
        *,
        spec_ctx: tuple[SpecContract, SpecContract, str],
        candidate: tuple[Path, str, str, int, int],
        run: RunRecord,
        boundary: PathBoundaryCheck,
        cfg: ConvergenceConfig,
    ) -> tuple[str, RunRecord, PathBoundaryCheck, SameRunDispatchProof | None]:
        """Gate `verify_only` reuse at Converge entry without marking boundary review-audited."""
        spec, eval_spec, effective_spec_sha = spec_ctx
        worktree_path, base_sha, head_sha, round_num, initial_round = candidate
        recheck_t0 = time.monotonic()
        recheck = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            eval_spec,
            grant=run.boundary_approval,
            expected_head_sha=head_sha,
            spec_sha=effective_spec_sha,
        )
        if not recheck.passed:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.PATH_CHECK,
                StepStatus.FAILED,
                recheck.reason,
                duration_ms=elapsed_ms_since(recheck_t0),
                outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
                duration_measured=True,
            )
            paused = runtime.pause_path(
                spec,
                run,
                recheck.reason,
                handoff_stage=cfg.handoff_stage,
                boundary_check=recheck,
                spec_sha=effective_spec_sha,
            )
            return "paused", paused, boundary, None

        current_snapshot = capture_verify_execution_snapshot(
            runtime, spec=spec, cfg=cfg, worktree_path=worktree_path
        )
        if (
            self.verify_snapshot is None
            or self.verify_snapshot.verify_with_trial_merge
            or current_snapshot is None
            or current_snapshot != self.verify_snapshot
            or self.verify_step_id is None
            or self.verify_step_seq is None
            or self.review_step_seq is None
            or (
                self.fast_verify_cmd is not None
                and (self.fast_verify_step_id is None or self.fast_verify_step_seq is None)
            )
            or spec.is_promotion
            or eval_spec.is_promotion
            or cfg.stage != "converge"
            or cfg.skip_review
            or cfg.verify_with_trial_merge
            or round_num < 1
            or round_num != self.round_num
            or initial_round != self.round_num
            or run.autofix_round != self.round_num
            or run.boundary_approval is not None
            or run.id != self.run_id
            or worktree_path.resolve() != self.worktree_path
            or (run.worktree_path and Path(run.worktree_path).resolve() != self.worktree_path)
            or base_sha != self.base_sha
            or (run.base_sha is not None and run.base_sha != self.base_sha)
            or head_sha != self.head_sha
            or head_sha != self.reviewed_head_sha
            or not self._matches_verification(runtime, spec, cfg)
            or not _boundary_inputs_match(recheck, self.boundary_check)
            or not _boundary_inputs_match(boundary, self.boundary_check)
        ):
            return "fallback", run, boundary, None

        pinned = _find_pinned_verify_only_dispatch_steps(
            runtime,
            run_id=run.id,
            round_num=self.round_num,
            verify_cmd=self.verify_cmd,
            fast_verify_cmd=self.fast_verify_cmd,
            allowed_post_kinds=frozenset({StepKind.PATH_CHECK}),
            expected_fast_step_id=self.fast_verify_step_id,
            expected_fast_step_seq=self.fast_verify_step_seq,
            expected_review_step_id=self.review_step_id,
            expected_review_step_seq=self.review_step_seq,
            expected_verify_step_id=self.verify_step_id,
            expected_verify_step_seq=self.verify_step_seq,
        )
        if pinned is None or pinned[1].summary != self.review_summary:
            return "fallback", run, boundary, None

        return "reuse_verify_only", run, boundary, self

    def revalidate_before_verify(
        self,
        runtime: EngineRuntime,
        coding_executor: CodingExecutor,
        *,
        spec_ctx: tuple[SpecContract, SpecContract, str],
        candidate: tuple[Path, str, str, int, int],
        run: RunRecord,
        boundary: PathBoundaryCheck,
        cfg: ConvergenceConfig,
        immutability_guard: SpecImmutabilityGuard,
    ) -> tuple[str, RunRecord, PathBoundaryCheck, str]:
        """Re-verify integrity and pinned equivalence immediately before Step 5.

        Returns `("reuse"|"restart"|"paused", run, boundary, head_sha)`.
        Integrity violations pause via Gate #2; benign drift invalidates and restarts the loop.
        """
        spec, eval_spec, effective_spec_sha = spec_ctx
        worktree_path, base_sha, head_sha, round_num, initial_round = candidate
        if self.reuse_mode != "verify_only":
            return "restart", run, boundary, head_sha

        guard_detail = immutability_guard.check_and_restore_detail()
        if guard_detail is not None:
            violation, nw_reason = guard_detail
            paused = coding_executor.trip_path_violation(
                spec,
                run,
                round_num,
                violation,
                cfg.handoff_stage,
                nonwaivable_reason=nw_reason,
                spec_sha=effective_spec_sha,
            )
            return "paused", paused, boundary, head_sha

        live_head_sha = runtime.sandbox.get_head_sha(worktree_path)
        recheck_t0 = time.monotonic()
        recheck = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            eval_spec,
            grant=run.boundary_approval,
            expected_head_sha=live_head_sha,
            spec_sha=effective_spec_sha,
        )
        if not recheck.passed:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.PATH_CHECK,
                StepStatus.FAILED,
                recheck.reason,
                duration_ms=elapsed_ms_since(recheck_t0),
                outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
                duration_measured=True,
            )
            paused = runtime.pause_path(
                spec,
                run,
                recheck.reason,
                handoff_stage=cfg.handoff_stage,
                boundary_check=recheck,
                spec_sha=effective_spec_sha,
            )
            return "paused", paused, recheck, live_head_sha

        live_run = runtime.store.get_run(run.id)
        current_snapshot = capture_verify_execution_snapshot(
            runtime, spec=spec, cfg=cfg, worktree_path=worktree_path
        )
        if (
            self.verify_snapshot is None
            or self.verify_snapshot.verify_with_trial_merge
            or current_snapshot is None
            or current_snapshot != self.verify_snapshot
            or live_run is None
            or spec.is_promotion
            or eval_spec.is_promotion
            or cfg.stage != "converge"
            or cfg.skip_review
            or cfg.verify_with_trial_merge
            or round_num < 1
            or round_num != self.round_num
            or initial_round != self.round_num
            or run.autofix_round != self.round_num
            or live_run.autofix_round != self.round_num
            or run.boundary_approval is not None
            or live_run.boundary_approval is not None
            or run.id != self.run_id
            or worktree_path.resolve() != self.worktree_path
            or (run.worktree_path and Path(run.worktree_path).resolve() != self.worktree_path)
            or base_sha != self.base_sha
            or (run.base_sha is not None and run.base_sha != self.base_sha)
            or (live_run.base_sha is not None and live_run.base_sha != self.base_sha)
            or head_sha != self.head_sha
            or live_head_sha != self.head_sha
            or live_head_sha != self.reviewed_head_sha
            or not self._matches_verification(runtime, spec, cfg)
            or not _boundary_inputs_match(recheck, self.boundary_check)
            or not _boundary_inputs_match(boundary, self.boundary_check)
            or run.boundary_check is None
            or not run.boundary_check.audited_by_review
            or not _boundary_inputs_match(run.boundary_check, self.boundary_check)
        ):
            return "restart", run, recheck, live_head_sha

        pinned = _find_pinned_verify_only_dispatch_steps(
            runtime,
            run_id=run.id,
            round_num=self.round_num,
            verify_cmd=self.verify_cmd,
            fast_verify_cmd=self.fast_verify_cmd,
            allowed_post_kinds=frozenset({StepKind.PATH_CHECK, StepKind.PR_SYNC, StepKind.REVIEW}),
            require_post_review=True,
            expected_fast_step_id=self.fast_verify_step_id,
            expected_fast_step_seq=self.fast_verify_step_seq,
            expected_review_step_id=self.review_step_id,
            expected_review_step_seq=self.review_step_seq,
            expected_verify_step_id=self.verify_step_id,
            expected_verify_step_seq=self.verify_step_seq,
        )
        if pinned is None or pinned[1].summary != self.review_summary:
            return "restart", run, recheck, live_head_sha

        return "reuse", run, boundary, head_sha

    def maybe_post_comment(
        self,
        runtime: EngineRuntime,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo | None,
        head_sha: str,
        round_num: int,
        cfg: ConvergenceConfig,
    ) -> SameRunDispatchProof | None:
        """Post one head-aligned reused-evidence review comment once PR head identity matches."""
        if self.reuse_mode != "full":
            return None
        if not cfg.post_review_comments or pr is None:
            return self
        if validate_pr_branch_identity(spec, run.branch_name, pr) is not None:
            return self
        if not pr.head_sha or pr.head_sha != self.head_sha or pr.head_sha != head_sha:
            return self
        body = redact_text(
            f"[Round {round_num} {cfg.review_label} (reused dispatch evidence @ {head_sha[:12]})] "
            f"{self.review_summary} (reviewed SHA: {head_sha})"
        )
        runtime.safe_post_comment(
            pr_number=pr.number,
            body=body,
            spec_id=spec.id,
            run_id=run.id,
        )
        return None


def build_same_run_dispatch_proof(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    dispatch_cfg: ConvergenceConfig,
    outcome: ConvergenceOutcome,
    worktree_path: Path,
    review_profile: str,
    verify_profile: str,
    fast_verify_cmd: str | None,
    pre_dispatch_snapshot: VerifyExecutionSnapshot | None = None,
) -> SameRunDispatchProof | None:
    """Capture narrow in-memory dispatch proof for round-0 full reuse or round>=1 verify-only."""
    run = outcome.run
    if (
        not runtime.verify_executor_allows_same_host_reuse()
        or spec.is_promotion
        or dispatch_cfg.stage != "dispatch"
        or dispatch_cfg.skip_review
        or not outcome.passed
        or run.boundary_approval is not None
        or not outcome.base_sha
        or not outcome.head_sha
        or outcome.reviewed_head_sha != outcome.head_sha
    ):
        return None
    if outcome.verified_identity:
        try:
            live_profile = runtime.resolve_verify_profile(
                spec, stage="dispatch", verified_identity=outcome.verified_identity
            )
        except VerifyProfileError:
            return None
        if verify_profile != live_profile:
            return None
    resolved_wt = worktree_path.resolve()
    if run.worktree_path and Path(run.worktree_path).resolve() != resolved_wt:
        return None
    boundary_check = run.boundary_check
    if boundary_check is None or not boundary_check.passed or not boundary_check.audited_by_review:
        return None

    if outcome.round_num == 0:
        if run.autofix_round != 0:
            return None
        rev_step = _find_clean_round0_dispatch_review_step(
            runtime,
            run_id=run.id,
            verify_cmd=dispatch_cfg.verify_cmd,
            fast_verify_cmd=fast_verify_cmd,
        )
        if rev_step is None:
            return None
        return SameRunDispatchProof(
            run_id=run.id,
            worktree_path=resolved_wt,
            base_sha=outcome.base_sha,
            head_sha=outcome.head_sha,
            reviewed_head_sha=outcome.reviewed_head_sha,
            review_runner=dispatch_cfg.review_runner,
            review_profile=review_profile,
            verify_profile=verify_profile,
            verify_cmd=dispatch_cfg.verify_cmd,
            fast_verify_cmd=fast_verify_cmd,
            boundary_check=boundary_check.model_copy(deep=True),
            review_step_id=rev_step.id,
            review_summary=rev_step.summary,
            verified_identity=outcome.verified_identity,
            reuse_mode="full",
            round_num=0,
        )

    if (
        outcome.round_num < 1
        or run.autofix_round != outcome.round_num
        or dispatch_cfg.verify_with_trial_merge
        or pre_dispatch_snapshot is None
        or pre_dispatch_snapshot.verify_with_trial_merge
        or pre_dispatch_snapshot.verify_cmd != dispatch_cfg.verify_cmd
        or pre_dispatch_snapshot.fast_verify_cmd != fast_verify_cmd
    ):
        return None
    post_dispatch_snapshot = capture_verify_execution_snapshot(
        runtime, spec=spec, cfg=dispatch_cfg, worktree_path=resolved_wt
    )
    if post_dispatch_snapshot is None or post_dispatch_snapshot != pre_dispatch_snapshot:
        return None

    pinned = _find_pinned_verify_only_dispatch_steps(
        runtime,
        run_id=run.id,
        round_num=outcome.round_num,
        verify_cmd=dispatch_cfg.verify_cmd,
        fast_verify_cmd=fast_verify_cmd,
        allowed_post_kinds=frozenset(),
    )
    if pinned is None:
        return None
    fast_step, review_step, verify_step = pinned
    return SameRunDispatchProof(
        run_id=run.id,
        worktree_path=resolved_wt,
        base_sha=outcome.base_sha,
        head_sha=outcome.head_sha,
        reviewed_head_sha=outcome.reviewed_head_sha,
        review_runner=dispatch_cfg.review_runner,
        review_profile=review_profile,
        verify_profile=verify_profile,
        verify_cmd=dispatch_cfg.verify_cmd,
        fast_verify_cmd=fast_verify_cmd,
        boundary_check=boundary_check.model_copy(deep=True),
        review_step_id=review_step.id,
        review_summary=review_step.summary,
        verified_identity=outcome.verified_identity,
        reuse_mode="verify_only",
        round_num=outcome.round_num,
        verify_snapshot=pre_dispatch_snapshot,
        review_step_seq=review_step.seq,
        verify_step_id=verify_step.id,
        verify_step_seq=verify_step.seq,
        fast_verify_step_id=fast_step.id if fast_step is not None else None,
        fast_verify_step_seq=fast_step.seq if fast_step is not None else None,
    )


def dispatch_claimed_spec(
    engine: WorkflowEngine,
    spec: SpecContract,
    run: RunRecord,
    *,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
    worker_role: WorkerRole | str | None = None,
    plan: WorkPlan | None = None,
) -> RunRecord:
    """Route a claimed run to boundary-resume, promotion, dispatch, converge, or full."""
    role = _normalize_worker_role(worker_role, engine.config.worker_role)
    p = plan if plan is not None else engine.planner.consume_claimed_plan(run.id)
    resume_boundary = p is not None and p.action == RESUME_AFTER_BOUNDARY_APPROVAL
    if run.phase == RunPhase.RESEARCHING or (spec.research is not None and not spec.is_promotion):
        if resume_boundary:
            raise ValueError(f"Refusing boundary resume for research-managed Spec {spec.id}.")
        return engine.research_lane.execute_research_spec(
            spec, claimed_run=run, stop_event=stop_event
        )
    engine.runtime.require_delivery_spec(spec)
    if resume_boundary:
        return run_boundary_resumed_spec(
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
        return engine.execute_promotion(spec, claimed_run=run, stop_event=stop_event)
    if run.stage == RunStage.DISPATCH:
        return engine.dispatch_spec(
            spec, claimed_run=run, active_lessons=active_lessons, stop_event=stop_event
        )
    if run.stage == RunStage.CONVERGE:
        return engine.converge_spec(
            spec,
            handoff=p.handoff if p else None,
            pr=p.pr if p else None,
            worker_role=role,
            claimed_run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
            resume_verified_head_sha=(
                p.resume_verified_head_sha if p and p.stage == run.stage else None
            ),
        )
    return engine.execute_spec(
        spec,
        worker_role=role,
        claimed_run=run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )


def _finalize_dispatch_handoff(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    *,
    spec: SpecContract,
    wt: Path,
    out: ConvergenceOutcome,
    d_cmd: str,
    expected_remote_sha: str | None = None,
) -> RunRecord:
    """Recheck path boundaries with grant, open PR, verify mergeability, and publish handoff."""
    run = out.run
    head_sha = out.head_sha
    spec_sha = compute_spec_sha(spec)
    recheck_t0 = time.monotonic()
    recheck = runtime.sandbox.check_path_boundaries(
        wt,
        out.base_sha,
        spec,
        grant=run.boundary_approval,
        expected_head_sha=head_sha,
        spec_sha=spec_sha,
    )
    if not recheck.passed:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            recheck.reason,
            duration_ms=elapsed_ms_since(recheck_t0),
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_measured=True,
        )
        return runtime.pause_path(
            spec,
            run,
            recheck.reason,
            handoff_stage=HandoffStage.DISPATCH,
            boundary_check=recheck,
            spec_sha=spec_sha,
        )

    if runtime.store.has_pending_control_intent(spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)):
        return runtime.pause_cb(
            spec,
            run,
            (
                f"Stale dispatch verification rejected for {spec.id}: pending "
                "set_verify_profile intent requires re-verification before handoff."
            ),
            handoff_stage=HandoffStage.DISPATCH,
        )
    try:
        live_dispatch_vprof = runtime.resolve_verify_profile(
            spec, stage="dispatch", verified_identity=out.verified_identity
        )
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.DISPATCH)
    last_verified = runtime.get_last_verified_profile(run.id)
    if (
        last_verified is None
        or last_verified[0] != head_sha
        or last_verified[1] != live_dispatch_vprof
    ):
        return runtime.pause_cb(
            spec,
            run,
            (
                f"Stale dispatch verification rejected for {spec.id}: verify profile "
                "escalated before handoff publication."
            ),
            handoff_stage=HandoffStage.DISPATCH,
        )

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
    sync_t0 = time.monotonic()
    try:
        if spec.seed_binding is not None:
            consume_verified_research_seed(
                spec=spec,
                store=runtime.store,
                spec_store=runtime.spec_store,
                sandbox=runtime.sandbox,
                worktree_path=wt,
                base_sha=out.base_sha,
                project_id=runtime.project_id,
                state_dir=runtime.store.db_path.parent,
                require_existing=True,
                handoff_head=head_sha,
            )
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
            verify_profile=live_dispatch_vprof,
            publish_state=False,
            force_push=run.boundary_approval is None,
            expected_remote_sha=expected_remote_sha,
            pr_report_ctx=dispatch_pr_ctx,
        )
    except Exception as exc:
        runtime.record_step(
            run.id,
            out.round_num,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            f"Failed to open PR or prepare handoff: {exc}",
            duration_ms=elapsed_ms_since(sync_t0),
            output_excerpt=_excerpt(str(exc)),
            outcome_code=StepOutcomeCode.PR_SYNC_ERROR.value,
            duration_measured=True,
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
            duration_ms=elapsed_ms_since(sync_t0),
            diff_excerpt=_excerpt(out.diff_text),
            outcome_code=(
                StepOutcomeCode.PASSED.value
                if pr_info.mergeable
                else StepOutcomeCode.PR_MERGE_CONFLICT.value
            ),
            duration_measured=True,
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
        # Check mergeable BEFORE publishing READY_FOR_CONVERGE to fc/state
        if not pr_info.mergeable:
            msg = f"PR #{pr_info.number} has a Git merge conflict with {spec.target_branch}."
            return runtime.pause_cb(spec, run, msg, handoff_stage=HandoffStage.DISPATCH)

    if runtime.handoff_enabled():
        assert runtime.handoff_channel is not None
        if runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        ):
            return runtime.pause_cb(
                spec,
                run,
                (
                    f"Stale dispatch verification rejected for {spec.id}: pending "
                    "set_verify_profile intent requires re-verification before handoff."
                ),
                handoff_stage=HandoffStage.DISPATCH,
            )
        try:
            recheck_vprof = runtime.resolve_verify_profile(
                spec, stage="dispatch", verified_identity=out.verified_identity
            )
        except VerifyProfileError as exc:
            return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.DISPATCH)
        if recheck_vprof != live_dispatch_vprof:
            return runtime.pause_cb(
                spec,
                run,
                (
                    f"Stale dispatch verification rejected for {spec.id}: verify profile "
                    "escalated before fc/state handoff publication."
                ),
                handoff_stage=HandoffStage.DISPATCH,
            )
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


def _check_coding_policy(
    runtime: EngineRuntime, spec: SpecContract, claimed_run: RunRecord | None, stage: HandoffStage
) -> RunRecord | None:
    if runtime.is_research_managed(spec.id, spec):
        raise ValueError(
            f"Spec {spec.id} is research-managed and cannot enter ordinary coding execution."
        )
    if spec.seed_binding is not None and not is_seeded_spec_admissible(
        spec, runtime.store, project_id=runtime.project_id
    ):
        raise ValueError(f"Seeded Spec {spec.id} is not admissible for ordinary coding execution.")
    if reason := runtime.branch_policy_error(spec):
        if claimed_run is None:
            raise ValueError(reason)
        return runtime.pause_cb(spec, claimed_run, reason, handoff_stage=stage)
    return None


def run_dispatch_stage(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    *,
    spec: SpecContract,
    claimed_run: RunRecord | None = None,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Stage 1 Dispatch: Code -> Review/Verify/AutoFix -> PR -> mergeable check -> Handoff."""
    if (
        spec.research is not None
        and not spec.is_promotion
        and runtime.config.research_policy.enabled
        and runtime.research_lane is not None
    ):
        return runtime.research_lane.execute_research_spec(
            spec, claimed_run=claimed_run, stop_event=stop_event
        )
    if paused := _check_coding_policy(runtime, spec, claimed_run, HandoffStage.DISPATCH):
        return paused
    expected_remote_sha = runtime.git_ops.publication_baseline(f"fc/{spec.id}-{spec.slug}")
    run, lessons, wt, base_sha, guard = prepare_coding_execution(
        runtime,
        coding_executor,
        spec=spec,
        run_stage=RunStage.DISPATCH,
        handoff_stage=HandoffStage.DISPATCH,
        claimed_run=claimed_run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )
    if wt is None or base_sha is None or guard is None:
        return run

    try:
        d_cmd = runtime.resolve_verify_cmd(spec, stage="dispatch")
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.DISPATCH)
    skip_review = bool(spec.is_promotion and not spec.integration_review)
    conv_cfg = ConvergenceConfig(
        stage="dispatch",
        handoff_stage=HandoffStage.DISPATCH,
        max_autofix_rounds=runtime.config.max_dispatch_autofix_rounds,
        verify_cmd=d_cmd,
        coding_runner=runtime.runner,
        review_runner=runtime.review_runner,
        sync_pr=False,
        check_remote_ci=False,
        commit_round0=True,
        skip_review=skip_review,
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
        stop_event=stop_event,
    )
    if not out.passed:
        return out.run

    return _finalize_dispatch_handoff(
        runtime,
        coding_executor,
        spec=spec,
        wt=wt,
        out=out,
        d_cmd=d_cmd,
        expected_remote_sha=expected_remote_sha,
    )


def run_full_stage(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    *,
    spec: SpecContract,
    claimed_run: RunRecord | None = None,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Single-host FULL execution: single claim, single ConvergenceLoop, single MergeQueue."""
    if (
        spec.research is not None
        and not spec.is_promotion
        and runtime.config.research_policy.enabled
        and runtime.research_lane is not None
    ):
        return runtime.research_lane.execute_research_spec(
            spec, claimed_run=claimed_run, stop_event=stop_event
        )
    if paused := _check_coding_policy(runtime, spec, claimed_run, HandoffStage.CONVERGE):
        return paused
    expected_remote_sha = runtime.git_ops.publication_baseline(f"fc/{spec.id}-{spec.slug}")
    run, lessons, wt, base_sha, guard = prepare_coding_execution(
        runtime,
        coding_executor,
        spec=spec,
        run_stage=RunStage.FULL,
        handoff_stage=HandoffStage.CONVERGE,
        claimed_run=claimed_run,
        active_lessons=active_lessons,
        stop_event=stop_event,
    )
    if wt is None or base_sha is None or guard is None:
        return run

    try:
        d_plan = runtime.resolve_verify_plan(spec, stage="dispatch")
        c_plan = runtime.resolve_verify_plan(spec, stage="converge")
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE)
    d_cmd = d_plan.display_command
    c_cmd = c_plan.display_command
    d_rev_prof = runtime.resolve_review_profile(stage="dispatch", spec=spec)
    c_rev_prof = runtime.resolve_review_profile(stage="converge", spec=spec)
    d_code_prof = runtime.resolve_coding_model_effort(spec, stage="dispatch")
    c_code_prof = runtime.resolve_coding_model_effort(spec, stage="converge")
    # Choosing one converge pass does not reuse dispatch evidence. Stage-tagged
    # fingerprints apply only to reuse, but explicitly stage-dependent commands
    # still need both launch environments.
    profiles_match = (
        d_plan.commands == c_plan.commands
        and d_plan.profile_name == c_plan.profile_name
        and d_plan.timeout_sec == c_plan.timeout_sec
        and not d_plan.reads_stage
        and not c_plan.reads_stage
        and d_rev_prof == c_rev_prof
        and d_code_prof == c_code_prof
        and runtime.converge_runner is runtime.runner
        and runtime.converge_review_runner is runtime.review_runner
    )

    skip_review = bool(spec.is_promotion and not spec.integration_review)
    if profiles_match:
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_autofix_rounds,
            verify_cmd=c_cmd,
            coding_runner=runtime.runner,
            review_runner=runtime.review_runner,
            sync_pr=True,
            expected_remote_sha=expected_remote_sha,
            check_remote_ci=True,
            commit_round0=True,
            skip_review=skip_review,
            post_review_comments=True,
            commit_scope="full",
        )
        out = convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            stop_event=stop_event,
        )
    else:
        dispatch_cfg = ConvergenceConfig(
            stage="dispatch",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_dispatch_autofix_rounds,
            verify_cmd=d_cmd,
            coding_runner=runtime.runner,
            review_runner=runtime.review_runner,
            sync_pr=False,
            check_remote_ci=False,
            commit_round0=True,
            skip_review=skip_review,
            post_review_comments=False,
            commit_scope="dispatch",
        )
        try:
            d_ver_prof = runtime.resolve_verify_profile(spec, stage="dispatch")
            d_fast_cmd = _effective_fast_verify_cmd(runtime, spec, dispatch_cfg)
        except VerifyProfileError as exc:
            return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE)
        pre_dispatch_snapshot = capture_verify_execution_snapshot(
            runtime, spec=spec, cfg=dispatch_cfg, worktree_path=wt
        )
        d_out = convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=dispatch_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            stop_event=stop_event,
        )
        if not d_out.passed:
            return d_out.run
        try:
            c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
        except VerifyProfileError as exc:
            return runtime.pause_cb(spec, d_out.run, str(exc), handoff_stage=HandoffStage.CONVERGE)
        dispatch_proof = build_same_run_dispatch_proof(
            runtime,
            spec=spec,
            dispatch_cfg=dispatch_cfg,
            outcome=d_out,
            worktree_path=wt,
            review_profile=d_rev_prof,
            verify_profile=d_ver_prof,
            fast_verify_cmd=d_fast_cmd,
            pre_dispatch_snapshot=pre_dispatch_snapshot,
        )
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=runtime.config.max_autofix_rounds,
            verify_cmd=c_cmd,
            coding_runner=runtime.converge_runner,
            review_runner=runtime.converge_review_runner,
            sync_pr=True,
            expected_remote_sha=expected_remote_sha,
            check_remote_ci=True,
            commit_round0=False,
            skip_review=skip_review,
            post_review_comments=True,
            commit_scope="converge",
        )
        out = convergence.run(
            spec=spec,
            run=d_out.run,
            worktree_path=wt,
            base_sha=d_out.base_sha,
            cfg=conv_cfg,
            active_lessons=lessons,
            immutability_guard=guard,
            initial_round=d_out.round_num,
            same_run_dispatch_proof=dispatch_proof,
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


def _lookup_paused_prev_head_sha(runtime: EngineRuntime, run: RunRecord) -> str | None:
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    for ev in reversed(events):
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if payload.get("pause_revision") == run.pause_revision:
            raw_prev = payload.get("prev_head_sha")
            if isinstance(raw_prev, str) and raw_prev.strip():
                return raw_prev.strip()
            break
    if run.autofix_round > 0 and run.worktree_path:
        proc = runtime.run_target_git(
            ["rev-parse", "--verify", "HEAD~1"], cwd=Path(run.worktree_path), check=False
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


def run_boundary_resumed_spec(
    runtime: EngineRuntime,
    coding_executor: CodingExecutor,
    convergence: ConvergenceLoop,
    merge_queue: MergeQueue,
    promotion: PromotionCoordinator,
    *,
    spec: SpecContract,
    run: RunRecord,
    active_lessons: list[Lesson] | None = None,
    stop_event: threading.Event | None = None,
) -> RunRecord:
    """Resume a Gate #2 boundary-approved run directly into `ConvergenceLoop` (no re-coding)."""
    runtime.require_delivery_spec(spec)
    h_stage = HandoffStage.DISPATCH if run.stage == RunStage.DISPATCH else HandoffStage.CONVERGE
    try:
        live_spec = runtime.spec_store.get_spec(spec.id)
    except Exception as exc:
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume boundary approval: failed to load Spec {spec.id}: {exc}",
            handoff_stage=h_stage,
        )
    runtime.require_delivery_spec(live_spec)
    if (
        live_spec.archived
        or live_spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED, SpecStatus.DRAFT}
        or (live_spec.spec_review and not live_spec.spec_approved)
        or compute_spec_sha(live_spec) != compute_spec_sha(spec)
    ):
        return runtime.pause_cb(
            spec,
            run,
            f"Cannot resume boundary approval for {spec.id}: Spec approval was revoked or "
            "contract changed after claim.",
            handoff_stage=h_stage,
        )
    if policy_err := runtime.branch_policy_error(live_spec):
        return runtime.pause_cb(live_spec, run, policy_err, handoff_stage=h_stage)
    try:
        runtime.validate_retained_worktree(run)
    except (ValueError, OSError, RuntimeError) as exc:
        return runtime.pause_cb(
            spec, run, f"Cannot resume boundary approval: {exc}", handoff_stage=h_stage
        )
    prev_head_sha = _lookup_paused_prev_head_sha(runtime, run)
    if live_spec.is_promotion:
        try:
            return promotion.resume_promotion_after_boundary_approval(
                live_spec,
                run,
                initial_prev_head_sha=prev_head_sha,
                stop_event=stop_event,
            )
        except VerifyProfileError as exc:
            return runtime.pause_cb(live_spec, run, str(exc), handoff_stage=h_stage)

    if not run.worktree_path or not run.base_sha:
        return runtime.pause_cb(
            live_spec,
            run,
            f"Cannot resume {live_spec.id} ({run.id}): missing retained worktree or base_sha.",
            handoff_stage=h_stage,
        )

    wt = Path(run.worktree_path)
    base_sha = run.base_sha
    guard = SpecImmutabilityGuard(runtime.spec_store, live_spec)
    raw_lessons = (
        list(active_lessons) if active_lessons is not None else runtime.lesson_provider(spec)
    )
    lp = runtime.config.lesson_policy
    lessons = select_lessons_within_budget(
        raw_lessons,
        max_lessons=lp.max_injected_lessons,
        max_bytes=lp.max_injected_bytes,
    )
    # A fetched tracking ref is not evidence that the owner approved that revision.
    # Check live PR metadata and the actual remote separately, then push fast-forward only.
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    baseline = next(
        (
            ev.payload
            for ev in reversed(events)
            if ev.payload.get("pause_revision") == run.pause_revision
            and "publication_remote_sha" in ev.payload
        ),
        {},
    )
    # A Dispatch ledger cannot establish Converge coverage. Its previous commit
    # still exposes test deletions absent from the cumulative diff.
    stage = "dispatch" if run.stage == RunStage.DISPATCH else "converge"
    fresh_review = run.stage == RunStage.FULL and baseline.get("review_stage") != stage
    prior_round = run.autofix_round - 1
    frozen_ledger = (
        build_issue_ledger(
            [
                item
                for item in runtime.store.list_findings(run.id, round_num=prior_round)
                if item.id.startswith(f"{run.id}-{stage}-r{prior_round}-")
            ]
        )
        if not fresh_review and prior_round >= 0 and prev_head_sha
        else []
    )
    existing_pr = runtime.safe_get_pull_request(
        branch_name=run.branch_name, pr_number=run.pr_number, spec_id=spec.id, run_id=run.id
    )
    remote_sha = None
    if runtime.should_check_remote_publication() and runtime.has_target_origin():
        ls_ok, ls_sha = runtime.ls_remote_branch_sha(run.branch_name)
        remote_sha = ls_sha if ls_ok else "unavailable"
    if (
        not baseline
        or remote_sha == "unavailable"
        or baseline.get("publication_remote_sha") == "unavailable"
        or baseline.get("publication_remote_sha") != remote_sha
        or baseline.get("publication_pr_number") != (existing_pr.number if existing_pr else None)
        or (
            existing_pr is not None
            and (
                existing_pr.state != PullRequestState.OPEN
                or validate_pr_branch_identity(spec, run.branch_name, existing_pr)
                or not existing_pr.head_sha
                or existing_pr.head_sha != baseline.get("publication_pr_sha")
                or (run.pr_number is not None and existing_pr.number != run.pr_number)
            )
        )
        or any(
            runtime.run_target_git(["merge-base", "--is-ancestor", sha, "HEAD"], cwd=wt).returncode
            for sha in (remote_sha, existing_pr.head_sha if existing_pr else None)
            if sha
        )
    ):
        return runtime.pause_cb(
            spec,
            run,
            "PR or remote branch drifted since the boundary pause. Retry before publishing.",
            handoff_stage=HandoffStage.DISPATCH
            if run.stage == RunStage.DISPATCH
            else HandoffStage.CONVERGE,
        )

    if run.stage == RunStage.DISPATCH:
        try:
            d_cmd = runtime.resolve_verify_cmd(spec, stage="dispatch")
        except VerifyProfileError as exc:
            return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.DISPATCH)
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
            initial_frozen_ledger=frozen_ledger,
            stop_event=stop_event,
        )
        if not out.passed:
            return out.run
        return _finalize_dispatch_handoff(
            runtime,
            coding_executor,
            spec=spec,
            wt=wt,
            out=out,
            d_cmd=d_cmd,
        )

    # RunStage.FULL or RunStage.CONVERGE
    post_conflict = has_committed_conflict_resolution(
        runtime, spec_id=spec.id, branch_name=run.branch_name
    )
    try:
        c_cmd = runtime.resolve_verify_cmd(spec, stage="converge")
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=HandoffStage.CONVERGE)
    coding_runner = runtime.converge_runner
    review_runner = runtime.converge_review_runner
    commit_scope = "converge" if run.stage == RunStage.CONVERGE else "full"
    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=runtime.config.max_autofix_rounds,
        verify_cmd=c_cmd,
        coding_runner=coding_runner,
        review_runner=review_runner,
        sync_pr=True,
        force_push=False,
        sync_pr_after_local_checks=post_conflict,
        full_review_round=run.autofix_round if fresh_review else None,
        check_remote_ci=True,
        commit_round0=False,
        skip_review=False,
        post_review_comments=True,
        commit_scope=commit_scope,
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
        conflict_reentry_full_and_delta=post_conflict,
        initial_frozen_ledger=frozen_ledger,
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
        no_force_push=True,
        immutability_guard=guard,
        stop_event=stop_event,
    )
