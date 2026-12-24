"""Review step runner and finding delta persistence for `ConvergenceLoop`."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from forgecruise.engine._helpers import _excerpt
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.models import (
    FindingDisposition,
    HandoffStage,
    PullRequestInfo,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_text
from forgecruise.review import (
    annotate_finding_deltas,
    build_issue_ledger,
    normalize_finding_fingerprint,
)

_MAX_COVERAGE_EVENT_FILES = 20


def _resolve_coverage_event_mode(
    result: ReviewResult,
    *,
    round_num: int,
    prev_head_sha: str | None,
    review_mode: ReviewMode | None,
    scope_policy: ReviewScopePolicy,
) -> str:
    if review_mode is not None:
        return review_mode.value
    if (
        round_num >= 1
        and prev_head_sha is not None
        and scope_policy == ReviewScopePolicy.FROZEN_DELTA
    ):
        return ReviewMode.DELTA_ATTACK.value
    if "[Shard " in result.output_log:
        return ReviewMode.SHARD.value
    return ReviewMode.FULL.value


def _format_tier1_warning_note(result: ReviewResult, *, round_num: int, review_label: str) -> str:
    t1_pct = (
        f"{result.tier1_coverage_ratio * 100.0:.1f}%"
        if result.tier1_coverage_ratio is not None
        else "N/A"
    )
    all_pct = (
        f"{result.diff_coverage_ratio * 100.0:.1f}%"
        if result.diff_coverage_ratio is not None
        else "N/A"
    )
    return redact_text(
        f"[Round {round_num} {review_label}] WARNING: Review diff coverage truncated "
        f"(Tier-1 coverage {t1_pct}, overall {all_pct}; {result.tier1_truncated_bytes} Tier-1 B / "
        f"{result.truncated_bytes} total B uncovered across {len(result.truncated_files)} file(s))."
    )


class CoverageWarningTracker:
    """Tracks deferred Tier-1 coverage warnings and posts each once on the first eligible PR."""

    def __init__(
        self, runtime: EngineRuntime, spec_id: str, run_id: str, post_review_comments: bool
    ) -> None:
        self.runtime = runtime
        self.spec_id = spec_id
        self.run_id = run_id
        self.post_review_comments = post_review_comments
        self.pending: list[str] = []
        self.posted: set[str] = set()

    def record(self, note: str, *, posted_now: bool) -> None:
        if posted_now:
            self.posted.add(note)
        elif note not in self.posted and note not in self.pending:
            self.pending.append(note)

    def flush(self, pr_info: PullRequestInfo | None) -> None:
        if not (self.post_review_comments and pr_info is not None and self.pending):
            return
        for warning_body in list(self.pending):
            if warning_body not in self.posted:
                self.runtime.safe_post_comment(
                    pr_number=pr_info.number,
                    body=warning_body,
                    spec_id=self.spec_id,
                    run_id=self.run_id,
                )
                self.posted.add(warning_body)
        self.pending.clear()


def run_convergent_review(
    runtime: EngineRuntime,
    *,
    run_id: str,
    spec: SpecContract,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    diff_text: str,
    changed_files: list[str],
    stage: str = "dispatch",
    prev_head_sha: str | None = None,
    prior_findings: list[ReviewFinding] | None = None,
    runner: AgentRunner | None = None,
    policy: Any | None = None,
    review_mode: ReviewMode | None = None,
    stop_event: threading.Event | None = None,
) -> ReviewResult:
    """Delegate 0-Lessons independent review with resolved `(model, effort)` propagation."""
    eff_model, eff_effort = runtime.resolve_review_model_effort(spec, stage=stage)
    review_spec = spec.model_copy(update={"review_model": eff_model, "review_effort": eff_effort})
    result = runtime.get_review_orchestrator(runner).execute_review(
        run_id=run_id,
        spec=review_spec,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=round_num,
        diff_text=diff_text,
        changed_files=changed_files,
        stage=stage,
        prev_head_sha=prev_head_sha,
        prior_findings=prior_findings,
        policy=policy,
        review_mode=review_mode,
        stop_event=stop_event,
    )
    if result.verdicts or any(
        f.disposition == FindingDisposition.REFUTED_BY_VERIFIER for f in result.findings
    ):
        f_ids = {f.id for f in result.findings}
        matched = [v for v in result.verdicts if v.finding_id in f_ids]
        refuted = sum(
            1 for f in result.findings if f.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        confirmed = sum(1 for v in matched if v.confirmed)
        runtime.store.append_event(
            "review.skeptic_verified",
            (
                f"Skeptic Verifier audited round {round_num} findings for {spec.id}: "
                f"{confirmed} confirmed, {refuted} refuted."
            ),
            spec_id=spec.id,
            run_id=run_id,
            payload={
                "round": round_num,
                "confirmed": confirmed,
                "refuted": refuted,
                "verdicts_total": len(result.verdicts),
            },
        )
    if result.truncated_bytes > 0 or result.tier1_truncated_bytes > 0:
        effective_policy = policy or runtime.config.review_policy
        effective_mode = _resolve_coverage_event_mode(
            result,
            round_num=round_num,
            prev_head_sha=prev_head_sha,
            review_mode=review_mode,
            scope_policy=effective_policy.scope_policy,
        )
        bounded_files = [
            redact_text(path) for path in result.truncated_files[:_MAX_COVERAGE_EVENT_FILES]
        ]
        omitted_files_count = max(0, len(result.truncated_files) - len(bounded_files))
        t1_pct = (
            f"{result.tier1_coverage_ratio * 100.0:.1f}%"
            if result.tier1_coverage_ratio is not None
            else "N/A"
        )
        all_pct = (
            f"{result.diff_coverage_ratio * 100.0:.1f}%"
            if result.diff_coverage_ratio is not None
            else "N/A"
        )
        runtime.store.append_event(
            "review.coverage_truncated",
            redact_text(
                f"Review diff coverage truncated in round {round_num} ({stage}/{effective_mode}) "
                f"for {spec.id}: Tier-1 {t1_pct} ({result.tier1_truncated_bytes} B uncovered), "
                f"overall {all_pct} ({result.truncated_bytes} B across "
                f"{len(result.truncated_files)} file(s))."
            ),
            spec_id=spec.id,
            run_id=run_id,
            payload={
                "run_id": run_id,
                "stage": stage,
                "round": round_num,
                "mode": effective_mode,
                "base_sha": base_sha,
                "head_sha": head_sha,
                "prev_head_sha": prev_head_sha,
                "diff_coverage_ratio": result.diff_coverage_ratio,
                "tier1_coverage_ratio": result.tier1_coverage_ratio,
                "truncated_bytes": result.truncated_bytes,
                "tier1_truncated_bytes": result.tier1_truncated_bytes,
                "truncated_files_count": len(result.truncated_files),
                "truncated_files": bounded_files,
                "truncated_files_omitted": omitted_files_count,
                "wall_duration_ms": result.wall_duration_ms,
                "fail_closed": result.completion_status != ReviewCompletionStatus.COMPLETE,
            },
        )
    return result


def persist_annotated_findings(
    runtime: EngineRuntime,
    run_id: str,
    round_num: int,
    raw_findings: list[ReviewFinding],
    *,
    stage: str = "converge",
) -> list[ReviewFinding]:
    """Preserve stable stage/round IDs, compute cross-round `FindingDelta`s, and persist."""
    prefix = f"{run_id}-{stage}-r{round_num}"
    already_scoped = (
        bool(raw_findings)
        and all(f.id.startswith(f"{prefix}-") for f in raw_findings)
        and len({f.id for f in raw_findings}) == len(raw_findings)
    )
    if already_scoped:
        scoped = [f.model_copy(update={"round_num": round_num}) for f in raw_findings]
    else:
        scoped = [
            f.model_copy(update={"id": f"{prefix}-f{idx}", "round_num": round_num})
            for idx, f in enumerate(raw_findings, start=1)
        ]
    by_round: dict[int, list[ReviewFinding]] = {}
    for item in runtime.store.list_findings(run_id):
        if item.round_num != round_num or not item.id.startswith(f"{prefix}-"):
            by_round.setdefault(item.round_num, []).append(item)
    by_round.setdefault(round_num, []).extend(scoped)
    annotated = annotate_finding_deltas(by_round)
    runtime.store.add_findings([f for items in annotated.values() for f in items])
    scoped_ids = {f.id for f in scoped}
    return [f for f in annotated.get(round_num, scoped) if f.id in scoped_ids]


def execute_review_step(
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
    stage: str,
    review_label: str,
    review_runner: AgentRunner,
    prev_head_sha: str | None,
    frozen_ledger: list[ReviewFinding],
    current_pr: PullRequestInfo | None,
    post_review_comments: bool,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
    coverage_warnings: CoverageWarningTracker | None = None,
) -> tuple[str, RunRecord, list[ReviewFinding], bool]:
    """Run one 0-Lessons review round, annotate deltas, and return status + blocking ledger."""
    run = runtime.set_run_phase(run, RunPhase.IN_REVIEW)
    runtime.safe_report_worktree_status(
        worktree_path, status="in_review", comment=f"{review_label} round {round_num}."
    )
    rev_step = runtime.record_step(
        run.id,
        round_num,
        StepKind.REVIEW,
        StepStatus.RUNNING,
        f"Dispatching Independent Reviewer (round {round_num})",
        finished=False,
    )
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
            stage=stage,
            prev_head_sha=prev_head_sha,
            prior_findings=frozen_ledger,
            runner=review_runner,
            stop_event=stop_event,
        )
    except Exception as exc:
        runtime.finish_step(rev_step, StepStatus.FAILED, f"Independent review failed: {exc}")
        paused = runtime.pause_cb(
            spec,
            run,
            f"Independent review failed: {exc}",
            handoff_stage=handoff_stage,
            error_excerpt=str(exc),
        )
        return "paused", paused, [], False

    persisted = persist_annotated_findings(
        runtime, run.id, round_num, rev_res.findings, stage=stage
    )
    blocking = build_issue_ledger(persisted)
    is_complete = rev_res.completion_status == ReviewCompletionStatus.COMPLETE
    review_passed = is_complete and len(blocking) == 0

    if rev_res.tier1_truncated_bytes > 0 and coverage_warnings is not None:
        warning_note = _format_tier1_warning_note(
            rev_res, round_num=round_num, review_label=review_label
        )
        coverage_warnings.record(
            warning_note, posted_now=bool(post_review_comments and current_pr is not None)
        )

    if post_review_comments and current_pr is not None:
        comment_body = f"[Round {round_num} {review_label}] {rev_res.summary}"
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
            handoff_stage=handoff_stage,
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
