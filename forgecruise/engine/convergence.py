"""Parameterized single `ConvergenceLoop` shared by Dispatch, Converge, Full, and Promotion."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._convergence_ops import (
    PrBodyRenderer,
    check_review_autofix_gate,
    check_verify_autofix_gate,
    execute_verify_and_ci,
    refresh_pr_body_after_convergence,
    sync_or_update_pr_for_round,
)
from forgecruise.engine._review_ops import execute_review_step, run_convergent_review
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.models import (
    HandoffStage,
    Lesson,
    PullRequestInfo,
    ReviewFinding,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
)
from forgecruise.ports import AgentRunner
from forgecruise.review import normalize_finding_fingerprint

__all__ = [
    "CodingExecutor",
    "ConvergenceConfig",
    "ConvergenceLoop",
    "ConvergenceOutcome",
    "SpecImmutabilityGuard",
]


@dataclass(frozen=True)
class ConvergenceConfig:
    """Parameterized configuration driving the single shared `ConvergenceLoop`."""

    stage: str
    handoff_stage: HandoffStage
    max_autofix_rounds: int
    verify_cmd: str
    coding_runner: AgentRunner
    review_runner: AgentRunner
    sync_pr: bool = True
    check_remote_ci: bool = True
    force_push: bool = True
    commit_round0: bool = True
    skip_review: bool = False
    verify_with_trial_merge: bool = False
    allow_autofix: bool = True
    skip_initial_local_checks: bool = False
    post_review_comments: bool = True
    pr_body: str | None = None
    pr_body_renderer: PrBodyRenderer | None = None
    review_label: str = "Independent Review"
    commit_scope: str = "converge"
    ci_poll_attempts: int = 3
    ci_poll_sleep_sec: float = 0.25


@dataclass(frozen=True)
class ConvergenceOutcome:
    """Result of executing `ConvergenceLoop.run()`."""

    run: RunRecord
    passed: bool
    head_sha: str
    base_sha: str
    round_num: int
    pr: PullRequestInfo | None = None
    diff_text: str = ""
    reviewed_head_sha: str | None = None
    external_merge_pr: PullRequestInfo | None = None


class ConvergenceLoop:
    """Single parameterized Commit -> PathGuard -> Review -> Verify -> Stagnation -> AutoFix."""

    def __init__(self, runtime: EngineRuntime, coding_executor: CodingExecutor) -> None:
        self.runtime = runtime
        self.coding_executor = coding_executor

    def run_convergent_review(self, **kwargs: Any) -> ReviewResult:
        return run_convergent_review(self.runtime, **kwargs)

    def run(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        worktree_path: Path,
        base_sha: str,
        cfg: ConvergenceConfig,
        active_lessons: list[Lesson],
        immutability_guard: SpecImmutabilityGuard,
        boundary_spec: SpecContract | None = None,
        initial_pr: PullRequestInfo | None = None,
        initial_round: int = 0,
        initial_prev_head_sha: str | None = None,
        initial_last_verify_fp: str | None = None,
        pre_commit_hook: Any | None = None,
        stop_event: threading.Event | None = None,
    ) -> ConvergenceOutcome:
        """Execute bounded convergence loop cleanly without post-verify commits."""
        eval_spec = boundary_spec or spec
        round_num = initial_round
        head_sha = self.runtime.sandbox.get_head_sha(worktree_path)
        prev_head_sha = initial_prev_head_sha
        current_pr = initial_pr
        frozen_ledger: list[ReviewFinding] = []
        round_counts: list[int] = []
        round_fps: list[set[str]] = []
        last_verify_fp = initial_last_verify_fp
        skip_local = cfg.skip_initial_local_checks
        last_diff = ""
        first_iter = True

        def _fail(paused_run: RunRecord) -> ConvergenceOutcome:
            return ConvergenceOutcome(paused_run, False, head_sha, base_sha, round_num)

        while True:
            violation = immutability_guard.check_and_restore()
            if violation is not None:
                return _fail(
                    self.coding_executor.trip_path_violation(
                        spec, run, round_num, violation, cfg.handoff_stage
                    )
                )
            if not first_iter:
                skip_local = False

            # 1. Path boundary check BEFORE committing or pushing
            boundary = self.runtime.sandbox.check_path_boundaries(
                worktree_path, base_sha, eval_spec
            )
            self.runtime.record_step(
                run.id,
                round_num,
                StepKind.PATH_CHECK,
                StepStatus.PASSED if boundary.passed else StepStatus.FAILED,
                (
                    f"Path boundary check clean ({len(boundary.changed_files)} file(s))"
                    if boundary.passed
                    else boundary.reason
                ),
            )
            run = self.runtime.store.update_run(
                run.model_copy(update={"changed_files": boundary.changed_files})
            )
            if not boundary.passed:
                return _fail(
                    self.runtime.pause_path(
                        spec, run, boundary.reason, handoff_stage=cfg.handoff_stage
                    )
                )

            if first_iter and pre_commit_hook is not None:
                ok_hook, base_sha, head_sha, run, boundary = pre_commit_hook(
                    base_sha, head_sha, run, boundary
                )
                if not ok_hook:
                    return _fail(run)

            # 2. Commit BEFORE review & verify (NEVER after verify!)
            if (round_num > initial_round) or (first_iter and cfg.commit_round0):
                msg = (
                    f"{spec.kind.value}: {spec.title} ({spec.id})"
                    if round_num == 0
                    else (
                        f"fix: address {cfg.commit_scope} review and verification feedback "
                        f"(round {round_num})"
                    )
                )
                head_sha = self.runtime.sandbox.commit_all(worktree_path, msg)
            else:
                head_sha = self.runtime.sandbox.get_head_sha(worktree_path)

            last_diff = self.runtime.sandbox.get_diff(worktree_path, base_sha)
            run = self.runtime.store.update_run(run.model_copy(update={"head_sha": head_sha}))

            # 3. PR sync when enabled pre-review
            pr_ok, current_pr, run, pre_review_ctx = sync_or_update_pr_for_round(
                self.runtime,
                spec=spec,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                changed_files=boundary.changed_files,
                diff_text=last_diff,
                round_num=round_num,
                current_pr=current_pr,
                cfg=cfg,
                coding_notes=self.coding_executor.get_coding_notes(run.id),
            )
            if not pr_ok:
                return _fail(run)
            first_iter = False

            # 4. Epistemically Isolated 0-Lessons Independent Review
            if not skip_local and not cfg.skip_review:
                rev_status, run, blocking = execute_review_step(
                    self.runtime,
                    spec=spec,
                    eval_spec=eval_spec,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    last_diff=last_diff,
                    changed_files=boundary.changed_files,
                    round_num=round_num,
                    stage=cfg.stage,
                    review_label=cfg.review_label,
                    review_runner=cfg.review_runner,
                    prev_head_sha=prev_head_sha,
                    frozen_ledger=frozen_ledger,
                    current_pr=current_pr,
                    post_review_comments=cfg.post_review_comments,
                    handoff_stage=cfg.handoff_stage,
                    stop_event=stop_event,
                )
                if rev_status == "paused":
                    return _fail(run)
                prev_head_sha = head_sha
                frozen_ledger = blocking
                round_counts.append(len(blocking))
                round_fps.append({normalize_finding_fingerprint(f) for f in blocking})
                if rev_status == "failed":
                    paused = check_review_autofix_gate(
                        self.runtime,
                        spec=spec,
                        run=run,
                        round_num=round_num,
                        blocking=blocking,
                        counts=round_counts,
                        fingerprints=round_fps,
                        allow_autofix=cfg.allow_autofix,
                        max_autofix_rounds=cfg.max_autofix_rounds,
                        handoff_stage=cfg.handoff_stage,
                        stop_event=stop_event,
                    )
                    if paused is not None:
                        return _fail(paused)
                    round_num += 1
                    run, cont = self.run_autofix_round(
                        spec,
                        eval_spec,
                        run,
                        worktree_path,
                        base_sha,
                        round_num,
                        active_lessons,
                        blocking,
                        "",
                        immutability_guard,
                        cfg,
                        stop_event,
                    )
                    if not cont:
                        return _fail(run)
                    continue

            # 5. Deterministic Verification + head_sha-aligned Remote CI Check
            v_status, run, refreshed_pr, failure_log = execute_verify_and_ci(
                self.runtime,
                spec=spec,
                eval_spec=eval_spec,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=last_diff,
                round_num=round_num,
                current_pr=current_pr,
                skip_local=skip_local,
                sync_pr=cfg.sync_pr,
                check_remote_ci=cfg.check_remote_ci,
                verify_cmd=cfg.verify_cmd,
                verify_with_trial_merge=cfg.verify_with_trial_merge,
                pr_body=cfg.pr_body,
                force_push=cfg.force_push,
                handoff_stage=cfg.handoff_stage,
                ci_poll_attempts=cfg.ci_poll_attempts,
                ci_poll_sleep_sec=cfg.ci_poll_sleep_sec,
                pr_context=pre_review_ctx,
                pr_body_renderer=cfg.pr_body_renderer,
                stop_event=stop_event,
            )
            current_pr = refreshed_pr
            if v_status == "paused":
                return _fail(run)
            if v_status == "external_merge":
                return ConvergenceOutcome(
                    run,
                    True,
                    head_sha,
                    base_sha,
                    round_num,
                    pr=refreshed_pr,
                    diff_text=last_diff,
                    external_merge_pr=refreshed_pr,
                )
            if v_status == "passed":
                self.runtime.store.record_verification(
                    run.id, self.runtime.verification_fingerprint(spec, head_sha, cfg.stage)
                )
                refreshed_pr = refresh_pr_body_after_convergence(
                    self.runtime,
                    spec=spec,
                    run=run,
                    current_pr=refreshed_pr,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    changed_files=boundary.changed_files,
                    diff_text=last_diff,
                    cfg=cfg,
                    coding_notes=self.coding_executor.get_coding_notes(run.id),
                )
                return ConvergenceOutcome(
                    run,
                    True,
                    head_sha,
                    base_sha,
                    round_num,
                    pr=refreshed_pr,
                    diff_text=last_diff,
                    reviewed_head_sha=head_sha,
                )

            # Verify / Remote CI failed -> stagnation, budget & Auto-Fix
            paused_verify, last_verify_fp = check_verify_autofix_gate(
                self.runtime,
                spec=spec,
                run=run,
                round_num=round_num,
                failure_log=failure_log,
                last_verify_fp=last_verify_fp,
                verify_cmd=cfg.verify_cmd,
                allow_autofix=cfg.allow_autofix,
                max_autofix_rounds=cfg.max_autofix_rounds,
                handoff_stage=cfg.handoff_stage,
                stop_event=stop_event,
            )
            if paused_verify is not None:
                return _fail(paused_verify)

            round_num += 1
            before_snap = self.runtime.sandbox.snapshot_worktree_state(worktree_path)
            run, ok = self.run_autofix_round(
                spec,
                eval_spec,
                run,
                worktree_path,
                base_sha,
                round_num,
                active_lessons,
                [],
                failure_log,
                immutability_guard,
                cfg,
                stop_event,
            )
            if not ok:
                return _fail(run)
            if self.runtime.sandbox.snapshot_worktree_state(worktree_path) == before_snap:
                msg = (
                    f"Verify stagnation guard tripped: Auto-Fix round {round_num} made "
                    f"zero worktree changes after verification failure ({cfg.verify_cmd})."
                )
                return _fail(
                    self.runtime.pause_cb(
                        spec, run, msg, handoff_stage=cfg.handoff_stage, error_excerpt=failure_log
                    )
                )
            if current_pr is not None:
                cfg = ConvergenceConfig(
                    **{**cfg.__dict__, "sync_pr": True, "skip_initial_local_checks": False}
                )

    def run_autofix_round(
        self,
        spec: SpecContract,
        eval_spec: SpecContract,
        run: RunRecord,
        worktree_path: Path,
        base_sha: str,
        round_num: int,
        active_lessons: list[Lesson],
        prior_findings: list[ReviewFinding],
        verify_failure_output: str,
        guard: SpecImmutabilityGuard,
        cfg: ConvergenceConfig,
        stop_event: threading.Event | None,
    ) -> tuple[RunRecord, bool]:
        lesson_ids = list(dict.fromkeys([*run.lessons_used, *(item.id for item in active_lessons)]))
        run = self.runtime.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.AUTO_FIXING,
                    "autofix_round": round_num,
                    "lessons_used": lesson_ids,
                }
            )
        )
        self.runtime.store.append_event(
            "run.phase_changed",
            f"Run {run.id} ({spec.id}) starting Auto-Fix round {round_num}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"phase": RunPhase.AUTO_FIXING.value, "round": round_num},
        )
        return self.coding_executor.run_coding(
            spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=round_num,
            is_autofix=True,
            active_lessons=active_lessons,
            prior_findings=prior_findings,
            verify_failure_output=verify_failure_output,
            immutability_guard=guard,
            immutability_spec=spec,
            runner=cfg.coding_runner,
            stage=cfg.stage,
            session_ref=run.coding_session_ref,
            handoff_stage=cfg.handoff_stage,
            stop_event=stop_event,
        )
