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
    ReviewFinding,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
)
from forgecruise.ports import AgentRunner
from forgecruise.review import annotate_finding_deltas, build_issue_ledger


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
        prev_head_sha=prev_head_sha,
        prior_findings=prior_findings,
        policy=policy,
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
    return result


def persist_annotated_findings(
    runtime: EngineRuntime,
    run_id: str,
    round_num: int,
    raw_findings: list[ReviewFinding],
    *,
    stage: str = "converge",
) -> list[ReviewFinding]:
    """Assign collision-free IDs, compute cross-round `FindingDelta`s, and persist all rounds."""
    prefix = f"{run_id}-{stage}-r{round_num}"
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
) -> tuple[str, RunRecord, list[ReviewFinding]]:
    """Run one 0-Lessons review round, annotate deltas, and return `(status, run, blocking)`."""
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
        return "paused", paused, []

    persisted = persist_annotated_findings(
        runtime, run.id, round_num, rev_res.findings, stage=stage
    )
    if post_review_comments and current_pr is not None:
        runtime.safe_post_comment(
            pr_number=current_pr.number,
            body=f"[Round {round_num} {review_label}] {rev_res.summary}",
            spec_id=spec.id,
            run_id=run.id,
        )
    runtime.finish_step(
        rev_step,
        StepStatus.PASSED if rev_res.passed else StepStatus.FAILED,
        rev_res.summary,
        duration_ms=rev_res.duration_ms,
        output_excerpt=_excerpt(rev_res.output_log),
        lessons_injected=[],
    )
    run = runtime.store.update_run(
        run.model_copy(update={"review_ms": run.review_ms + rev_res.duration_ms})
    )
    blocking = build_issue_ledger(persisted)
    return ("passed" if rev_res.passed else "failed"), run, blocking
