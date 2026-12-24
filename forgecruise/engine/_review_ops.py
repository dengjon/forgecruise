"""Review step runner and finding delta persistence for `ConvergenceLoop`."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from forgecruise.council import (
    CouncilExecutionPlan,
    CouncilExecutionResult,
    CouncilIncompleteError,
    build_engine_seat_spec,
    compute_engine_council_verdict,
    execute_council_seats,
    format_engine_council_comment,
)
from forgecruise.engine._helpers import _excerpt
from forgecruise.engine._pr_guard import validate_pr_branch_identity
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
from forgecruise.projections import redact_text
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    annotate_finding_deltas,
    build_issue_ledger,
    enforce_evidence_requirement,
)
from forgecruise.workspace import resolve_subprocess_stop_event


def _emit_council_completed_event(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run_id: str,
    round_num: int,
    stage: str,
    head_sha: str,
    result: CouncilExecutionResult,
) -> None:
    """Emit redacted `review.council_completed` runtime event for Blocking or Advisory Council."""
    trigger_val = result.plan.trigger.value if result.plan.trigger is not None else None
    succeeded_n = sum(
        1 for seat in result.seat_results if seat.status == "ok" and seat.review_result is not None
    )
    failed_n = result.plan.seats - succeeded_n
    blocking_n = sum(
        1
        for item in result.findings
        if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
    )
    non_blocking_n = sum(
        1
        for item in result.findings
        if item.disposition == FindingDisposition.ACTIVE and not item.severity.blocks_merge
    )
    message = redact_text(
        f"Council review ({result.plan.effective_mode}, trigger={trigger_val}) "
        f"finished round {round_num} for {spec.id} at {head_sha[:8]}: "
        f"verdict={result.verdict.value} ({succeeded_n}/{result.plan.seats} seat(s) ok, "
        f"{blocking_n} blocking, {non_blocking_n} non-blocking)."
    )
    runtime.store.append_event(
        "review.council_completed",
        message,
        spec_id=spec.id,
        run_id=run_id,
        payload={
            "round": round_num,
            "stage": stage,
            "mode": result.plan.effective_mode,
            "trigger": trigger_val,
            "verdict": result.verdict.value,
            "head_sha": head_sha,
            "expected_seats": result.plan.seats,
            "succeeded_seats": succeeded_n,
            "failed_seats": failed_n,
            "blocking_findings": blocking_n,
            "non_blocking_findings": non_blocking_n,
            "plan_digest": result.plan.plan_digest(),
            "error_summary": redact_text(result.error_summary) if result.error_summary else "",
            "seats": [
                {
                    "seat_index": seat.seat_index,
                    "seat_id": seat.charter.seat_id,
                    "runner": seat.runner_name,
                    "model": seat.requested_model,
                    "effort": seat.requested_effort.value if seat.requested_effort else None,
                    "status": seat.status,
                    "duration_ms": seat.duration_ms,
                    "findings": (
                        len(seat.review_result.findings) if seat.review_result is not None else 0
                    ),
                    "error": redact_text(seat.error) if seat.error else None,
                }
                for seat in result.seat_results
            ],
        },
    )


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
    council_plan: CouncilExecutionPlan | None = None,
    on_council_completed: Callable[[CouncilExecutionResult], None] | None = None,
) -> ReviewResult:
    """Delegate 0-Lessons independent review with resolved `(model, effort)` propagation."""
    eff_model, eff_effort = runtime.resolve_review_model_effort(spec, stage=stage)
    review_spec = spec.model_copy(update={"review_model": eff_model, "review_effort": eff_effort})
    orchestrator = runtime.get_review_orchestrator(runner)
    eff_plan = (
        council_plan
        if council_plan is not None
        else runtime.resolve_council_plan(spec, stage=stage, review_runner=orchestrator.runner)
    )
    council_runner_resolver = (
        runtime.build_council_runner_resolver(eff_plan, primary_runner=orchestrator.runner)
        if eff_plan.is_active and eff_plan.effective_mode == "blocking"
        else None
    )

    def _handle_council_completed(council_res: CouncilExecutionResult) -> None:
        _emit_council_completed_event(
            runtime,
            spec=spec,
            run_id=run_id,
            round_num=round_num,
            stage=stage,
            head_sha=head_sha,
            result=council_res,
        )
        if on_council_completed is not None:
            on_council_completed(council_res)

    result = orchestrator.execute_review(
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
        stage=stage,
        council_plan=eff_plan,
        council_runner_resolver=council_runner_resolver,
        on_council_completed=_handle_council_completed,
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
    council_plan: CouncilExecutionPlan | None = None,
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
            stage=stage,
            prev_head_sha=prev_head_sha,
            prior_findings=frozen_ledger,
            runner=review_runner,
            stop_event=stop_event,
            council_plan=council_plan,
            on_council_completed=council_results.append,
        )
    except Exception as exc:
        safe_err = redact_text(str(exc)) or type(exc).__name__
        if (
            isinstance(exc, CouncilIncompleteError)
            and exc.execution_result is not None
            and post_review_comments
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
            handoff_stage=handoff_stage,
            error_excerpt=safe_err,
        )
        return "paused", paused, []

    persisted = persist_annotated_findings(
        runtime, run.id, round_num, rev_res.findings, stage=stage
    )
    if post_review_comments and current_pr is not None:
        if council_results:
            comment_body = format_engine_council_comment(
                council_results[-1],
                head_sha=head_sha,
                round_num=round_num,
                findings=persisted,
            )
        else:
            comment_body = f"[Round {round_num} {review_label}] {rev_res.summary}"
        runtime.safe_post_comment(
            pr_number=current_pr.number,
            body=comment_body,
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


def execute_advisory_council(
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
    review_runner: AgentRunner,
    council_plan: CouncilExecutionPlan,
    current_pr: PullRequestInfo | None,
    post_review_comments: bool,
    handoff_stage: HandoffStage,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord]:
    """Run isolated Advisory Council once per converged candidate without StepKind.REVIEW writes."""
    assert council_plan.trigger is not None
    current_head = runtime.sandbox.get_head_sha(worktree_path)
    if current_head != head_sha:
        reason = (
            f"Advisory Council aborted: worktree HEAD ({current_head[:12]}) != "
            f"converged head_sha ({head_sha[:12]})."
        )
        return (
            "paused",
            runtime.pause_cb(spec, run, reason, handoff_stage=handoff_stage, error_excerpt=reason),
        )

    orchestrator = runtime.get_review_orchestrator(review_runner)
    seat_runner_fn = runtime.build_council_runner_resolver(
        council_plan, primary_runner=orchestrator.runner
    )
    effective_timeout = eval_spec.review_timeout_sec or runtime.config.review_timeout_sec
    trigger_reason = council_plan.trigger

    before_snapshot = runtime.sandbox.snapshot_worktree_state(worktree_path)
    council_exc: Exception | None = None
    council_res: CouncilExecutionResult | None = None
    try:
        council_res = execute_council_seats(
            plan=council_plan,
            run_id=f"{run.id}-advisory",
            round_num=round_num,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=last_diff,
            changed_files=changed_files,
            timeout_sec=effective_timeout,
            build_seat_spec_fn=lambda charter, member: build_engine_seat_spec(
                eval_spec,
                charter,
                trigger=trigger_reason,
                member_model=member.model,
                member_effort=member.effort,
            ),
            runner_for_member_fn=seat_runner_fn,
            invoke_fn=orchestrator._invoke_review,
            stop_event=stop_event,
        )
    except Exception as exc:
        council_exc = exc

    after_snapshot = runtime.sandbox.snapshot_worktree_state(worktree_path)
    if after_snapshot != before_snapshot:
        violation = ReadOnlyReviewViolationError(
            f"Advisory Council mutated read-only worktree during round {round_num} "
            f"(snapshot {before_snapshot[:12]} -> {after_snapshot[:12]})."
        )
        safe_msg = redact_text(str(violation))
        return (
            "paused",
            runtime.pause_cb(
                spec,
                run,
                safe_msg,
                handoff_stage=handoff_stage,
                error_excerpt=safe_msg,
            ),
        )

    immediate_stop = resolve_subprocess_stop_event(stop_event)
    if council_exc is not None or (immediate_stop is not None and immediate_stop.is_set()):
        safe_err = redact_text(str(council_exc) if council_exc else "Advisory Council cancelled")
        return (
            "paused",
            runtime.pause_cb(
                spec,
                run,
                f"Advisory Council aborted: {safe_err}",
                handoff_stage=handoff_stage,
                error_excerpt=safe_err,
            ),
        )

    assert council_res is not None
    final_findings = (
        enforce_evidence_requirement(council_res.findings)
        if council_res.complete and runtime.config.review_policy.require_evidence_trace
        else list(council_res.findings)
    )
    final_verdict = compute_engine_council_verdict(
        complete=council_res.complete,
        findings=final_findings,
    )
    final_council_res = CouncilExecutionResult(
        plan=council_res.plan,
        seat_results=council_res.seat_results,
        findings=final_findings,
        merged_result=council_res.merged_result.model_copy(update={"findings": final_findings}),
        verdict=final_verdict,
        complete=council_res.complete,
        duration_ms=council_res.duration_ms,
        error_summary=council_res.error_summary,
    )
    _emit_council_completed_event(
        runtime,
        spec=spec,
        run_id=run.id,
        round_num=round_num,
        stage=stage,
        head_sha=head_sha,
        result=final_council_res,
    )

    if (
        post_review_comments
        and current_pr is not None
        and validate_pr_branch_identity(spec, run.branch_name, current_pr) is None
        and bool(current_pr.head_sha and current_pr.head_sha == head_sha)
    ):
        runtime.safe_post_comment(
            pr_number=current_pr.number,
            body=format_engine_council_comment(
                final_council_res,
                head_sha=head_sha,
                round_num=round_num,
                findings=final_findings,
                verdict=final_verdict,
            ),
            spec_id=spec.id,
            run_id=run.id,
        )

    return "ok", run


def maybe_execute_advisory_council(
    runtime: EngineRuntime,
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
    skip_local: bool,
    council_plan: CouncilExecutionPlan,
    current_pr: PullRequestInfo | None,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord]:
    """Run Advisory Council when enabled for the converged candidate, else no-op."""
    if not (
        cfg.stage == "converge"
        and not cfg.skip_review
        and not skip_local
        and council_plan.is_active
        and council_plan.effective_mode == "advisory"
    ):
        return "ok", run
    return execute_advisory_council(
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
        stage=cfg.stage,
        review_runner=cfg.review_runner,
        council_plan=council_plan,
        current_pr=current_pr,
        post_review_comments=cfg.post_review_comments,
        handoff_stage=cfg.handoff_stage,
        stop_event=stop_event,
    )
