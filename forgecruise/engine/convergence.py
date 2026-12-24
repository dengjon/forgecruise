"""Parameterized single `ConvergenceLoop` shared by Dispatch, Converge, Full, and Promotion."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from forgecruise.engine._coding import CodingExecutor, SpecImmutabilityGuard
from forgecruise.engine._convergence_ops import (
    ConvergenceConfig,
    ConvergenceOutcome,
    check_review_autofix_gate,
    check_tree_oid_stagnation,
    check_verify_autofix_gate,
    evaluate_round_path_boundary,
    execute_autofix_round,
    execute_verify_and_ci,
    refresh_pr_body_after_convergence,
    sync_pr_for_round,
)
from forgecruise.engine._review_ops import (
    CoverageWarningTracker,
    evaluate_pre_round_audit_guard,
    execute_review_step_for_cfg,
    run_convergent_review,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.models import (
    Lesson,
    PullRequestInfo,
    ReviewFinding,
    ReviewResult,
    RunRecord,
    SpecContract,
    compute_spec_sha,
)
from forgecruise.review import normalize_finding_fingerprint

__all__ = [
    "CodingExecutor",
    "ConvergenceConfig",
    "ConvergenceLoop",
    "ConvergenceOutcome",
    "SpecImmutabilityGuard",
]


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
        boundary_spec_sha: str | None = None,
        boundary_spec_sha_resolver: Callable[[str, str], str] | None = None,
        initial_pr: PullRequestInfo | None = None,
        initial_round: int = 0,
        initial_prev_head_sha: str | None = None,
        initial_frozen_ledger: list[ReviewFinding] | None = None,
        initial_last_verify_fp: str | None = None,
        pre_commit_hook: Any | None = None,
        stop_event: threading.Event | None = None,
    ) -> ConvergenceOutcome:
        """Execute bounded convergence loop cleanly without post-verify commits."""
        eval_spec, round_num = boundary_spec or spec, initial_round
        head_sha = self.runtime.sandbox.get_head_sha(worktree_path)

        def _resolve_spec_sha(cur_base: str, cur_head: str) -> str:
            if boundary_spec_sha_resolver is not None:
                return boundary_spec_sha_resolver(cur_base, cur_head)
            return boundary_spec_sha or compute_spec_sha(spec)

        effective_spec_sha = _resolve_spec_sha(base_sha, head_sha)
        prev_head_sha, current_pr = initial_prev_head_sha, initial_pr
        frozen_ledger: list[ReviewFinding] = list(initial_frozen_ledger or [])
        round_counts, round_fps, round_prior_closed = [], [], []
        seen_tree_oids = dict(self.runtime.store.get_review_audit_state(run.id).reviewed_tree_oids)
        last_committed_tree_oid: str | None = None
        last_verify_fp, skip_local = initial_last_verify_fp, cfg.skip_initial_local_checks
        last_diff, first_iter = "", True
        cov_warns = CoverageWarningTracker(self.runtime, spec.id, run.id, cfg.post_review_comments)

        def _fail(paused_run: RunRecord) -> ConvergenceOutcome:
            return ConvergenceOutcome(paused_run, False, head_sha, base_sha, round_num)

        while True:
            effective_spec_sha = _resolve_spec_sha(base_sha, head_sha)
            guard_detail = immutability_guard.check_and_restore_detail()
            if guard_detail is not None:
                violation, nw_reason = guard_detail
                return _fail(
                    self.coding_executor.trip_path_violation(
                        spec,
                        run,
                        round_num,
                        violation,
                        cfg.handoff_stage,
                        nonwaivable_reason=nw_reason,
                        spec_sha=effective_spec_sha,
                    )
                )
            if not first_iter:
                skip_local = False

            # 1. Path boundary check BEFORE committing or pushing
            ok_boundary, run, boundary, head_sha = evaluate_round_path_boundary(
                self.runtime,
                spec=spec,
                eval_spec=eval_spec,
                effective_spec_sha=effective_spec_sha,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                initial_round=initial_round,
                first_iter=first_iter,
                prev_head_sha=prev_head_sha,
                cfg=cfg,
                boundary_spec_sha_resolver=boundary_spec_sha_resolver,
            )
            if not ok_boundary:
                return _fail(run)

            if first_iter and pre_commit_hook is not None:
                ok_hook, base_sha, head_sha, run, boundary = pre_commit_hook(
                    base_sha, head_sha, run, boundary
                )
                if not ok_hook:
                    return _fail(run)
                effective_spec_sha = _resolve_spec_sha(base_sha, head_sha)

            # 2. Commit BEFORE review & verify (NEVER after verify!)
            if (round_num > initial_round) or (first_iter and cfg.commit_round0):
                fix_msg = (
                    f"fix: address {cfg.commit_scope} review and verification feedback "
                    f"(round {round_num})"
                )
                msg = f"{spec.kind.value}: {spec.title} ({spec.id})" if round_num == 0 else fix_msg
                head_sha = self.runtime.sandbox.commit_all(worktree_path, msg)
            else:
                head_sha = self.runtime.sandbox.get_head_sha(worktree_path)
            effective_spec_sha = _resolve_spec_sha(base_sha, head_sha)

            # Tree-OID anti-stagnation guard BEFORE PR sync:
            # catches empty/tree-equivalent commits and A -> B -> A tree reverts.
            paused_tree, last_committed_tree_oid = check_tree_oid_stagnation(
                self.runtime,
                spec=spec,
                run=run,
                worktree_path=worktree_path,
                round_num=round_num,
                initial_round=initial_round,
                seen_tree_oids=seen_tree_oids,
                last_committed_tree_oid=last_committed_tree_oid,
                handoff_stage=cfg.handoff_stage,
            )
            if paused_tree is not None:
                return _fail(paused_tree)
            self.runtime.store.record_reviewed_tree_oid(run.id, last_committed_tree_oid, round_num)

            last_diff = self.runtime.sandbox.get_diff(worktree_path, base_sha)
            run = self.runtime.store.update_run(run.model_copy(update={"head_sha": head_sha}))
            notes = self.coding_executor.get_coding_notes(run.id)

            # 3. PR sync when enabled pre-review
            if cfg.sync_pr and (current_pr is None or current_pr.head_sha != head_sha):
                pr_ok, current_pr, run = sync_pr_for_round(
                    self.runtime,
                    spec=spec,
                    eval_spec=eval_spec,
                    spec_sha=effective_spec_sha,
                    run=run,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    diff_text=last_diff,
                    changed_files=boundary.changed_files,
                    round_num=round_num,
                    cfg=cfg,
                    coding_notes=notes,
                )
                if not pr_ok:
                    return _fail(run)
                cov_warns.flush(current_pr)
            elif current_pr is not None and (
                (run.pr_number, run.pr_url, run.pr_approved)
                != (current_pr.number, current_pr.url, current_pr.approved)
            ):
                pr_upd = {
                    "pr_number": current_pr.number,
                    "pr_url": current_pr.url,
                    "pr_approved": current_pr.approved,
                }
                run = self.runtime.store.update_run(run.model_copy(update=pr_upd))
            first_iter = False

            # 4. Epistemically Isolated 0-Lessons Independent Review (+ one-time Final Audit)
            paused_audit, skip_local = evaluate_pre_round_audit_guard(
                self.runtime,
                spec=spec,
                run=run,
                head_sha=head_sha,
                base_sha=base_sha,
                cfg=cfg,
                skip_local=skip_local,
            )
            if paused_audit is not None:
                return _fail(paused_audit)
            if not skip_local and not cfg.skip_review:
                rev_status, run, blocking, prior_closed = execute_review_step_for_cfg(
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
                    cfg=cfg,
                    prev_head_sha=prev_head_sha,
                    frozen_ledger=frozen_ledger,
                    current_pr=current_pr,
                    boundary_check=boundary,
                    stop_event=stop_event,
                    coverage_warnings=cov_warns,
                )
                if rev_status == "paused":
                    return _fail(run)
                prev_head_sha = head_sha
                frozen_ledger = blocking
                round_counts.append(len(blocking))
                round_fps.append({normalize_finding_fingerprint(f) for f in blocking})
                round_prior_closed.append(prior_closed)
                if rev_status == "failed":
                    paused = check_review_autofix_gate(
                        self.runtime,
                        spec=spec,
                        run=run,
                        round_num=round_num,
                        blocking=blocking,
                        counts=round_counts,
                        fingerprints=round_fps,
                        prior_ledger_closed=round_prior_closed,
                        allow_autofix=cfg.allow_autofix,
                        max_autofix_rounds=cfg.max_autofix_rounds,
                        handoff_stage=cfg.handoff_stage,
                        stop_event=stop_event,
                    )
                    if paused is not None:
                        return _fail(paused)
                    round_num += 1
                    brief = "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
                    zero_msg = (
                        f"Convergence guard tripped: Auto-Fix round {round_num} made "
                        "zero worktree changes after review failure."
                    )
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
                        boundary_spec_sha=effective_spec_sha,
                        zero_change_msg=zero_msg,
                        zero_change_excerpt=brief,
                    )
                    if not cont:
                        return _fail(run)
                    continue

            # 5. Deterministic Verification + head_sha-aligned Remote CI Check
            v_status, run, refreshed_pr, failure_log = execute_verify_and_ci(
                self.runtime,
                spec=spec,
                eval_spec=eval_spec,
                spec_sha=effective_spec_sha,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=last_diff,
                changed_files=boundary.changed_files,
                round_num=round_num,
                current_pr=current_pr,
                skip_local=skip_local,
                cfg=cfg,
                coding_notes=notes,
                stop_event=stop_event,
            )
            current_pr = refreshed_pr
            cov_warns.flush(current_pr)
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
                    run.id,
                    self.runtime.verification_fingerprint(
                        spec,
                        head_sha,
                        cfg.stage,
                        boundary_approval=run.boundary_approval,
                    ),
                )
                outcome = ConvergenceOutcome(
                    run,
                    True,
                    head_sha,
                    base_sha,
                    round_num,
                    pr=refreshed_pr,
                    diff_text=last_diff,
                    reviewed_head_sha=head_sha,
                )
                refresh_pr_body_after_convergence(
                    self.runtime, spec, outcome, boundary.changed_files, cfg, notes
                )
                return outcome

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
                boundary_spec_sha=effective_spec_sha,
                zero_change_msg=(
                    f"Verify stagnation guard tripped: Auto-Fix round {round_num} made "
                    f"zero worktree changes after verification failure ({cfg.verify_cmd})."
                ),
                zero_change_excerpt=failure_log,
            )
            if not ok:
                return _fail(run)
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
        *,
        boundary_spec_sha: str | None = None,
        zero_change_msg: str | None = None,
        zero_change_excerpt: str = "",
    ) -> tuple[RunRecord, bool]:
        return execute_autofix_round(
            self.runtime,
            self.coding_executor,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=round_num,
            active_lessons=active_lessons,
            prior_findings=prior_findings,
            verify_failure_output=verify_failure_output,
            guard=guard,
            cfg=cfg,
            stop_event=stop_event,
            boundary_spec_sha=boundary_spec_sha,
            zero_change_msg=zero_change_msg,
            zero_change_excerpt=zero_change_excerpt,
        )
