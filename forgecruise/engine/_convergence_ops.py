"""PR sync, head_sha CI polling, and verify evaluation helpers for `ConvergenceLoop`."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forgecruise.engine._helpers import (
    _excerpt,
    _format_local_verify_failure,
    _format_verify_failure,
    _normalize_verify_failure_fingerprint,
    build_pr_report_context,
    call_with_optional_stop_event,
    collect_run_pr_evidence,
    render_pr_body,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    HandoffStage,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
    TimelineStep,
)
from forgecruise.pr_report import CodingPrNotes, PrReportContext
from forgecruise.review import evaluate_convergence_progress

if TYPE_CHECKING:
    from forgecruise.engine.convergence import ConvergenceConfig

PrBodyRenderer = Callable[[PrReportContext], str]


def build_pre_review_pr_context(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    base_sha: str,
    head_sha: str,
    changed_files: list[str],
    diff_text: str,
    cfg: ConvergenceConfig,
    coding_notes: CodingPrNotes | None = None,
) -> PrReportContext:
    """Build honest pre-review `PrReportContext` (`Pending` review/verify, real diff stats)."""
    return build_pr_report_context(
        runtime.config,
        spec,
        run=run,
        stage=cfg.stage,
        branch_name=run.branch_name,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=changed_files,
        diff_text=diff_text,
        path_boundary_passed=True,
        path_boundary_summary=f"Path boundary check clean ({len(changed_files)} file(s))",
        review_status="skipped" if cfg.skip_review else "pending",
        review_label=cfg.review_label,
        verify_cmd=cfg.verify_cmd,
        verify_status="pending",
        verify_with_trial_merge=cfg.verify_with_trial_merge,
        remote_ci_status="pending" if cfg.check_remote_ci else "not_applicable",
        coding_notes=coding_notes,
    )


def _resolve_pr_body(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    pr_body: str | None,
    pr_context: PrReportContext | None,
    pr_body_renderer: PrBodyRenderer | None,
) -> str:
    if pr_body is not None:
        return pr_body
    if pr_body_renderer is not None and pr_context is not None:
        return pr_body_renderer(pr_context)
    return render_pr_body(spec, ctx=pr_context, config=runtime.config.pr_report)


def sync_pr_for_round(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    head_sha: str,
    diff_text: str,
    round_num: int,
    pr_body: str | None,
    force_push: bool,
    handoff_stage: HandoffStage,
    pr_context: PrReportContext | None = None,
    pr_body_renderer: PrBodyRenderer | None = None,
) -> tuple[bool, PullRequestInfo | None, RunRecord]:
    body = _resolve_pr_body(
        runtime,
        spec=spec,
        pr_body=pr_body,
        pr_context=pr_context,
        pr_body_renderer=pr_body_renderer,
    )
    try:
        pr = runtime.host.ensure_pull_request(
            spec=spec,
            branch_name=run.branch_name,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            body=body,
            force_push=force_push,
        )
        if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
            runtime.push_target_branch_to_origin(worktree_path, run.branch_name, force=force_push)
    except Exception as exc:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            f"Failed to synchronize PR: {exc}",
        )
        return (
            False,
            None,
            runtime.pause_cb(
                spec,
                run,
                f"Failed to synchronize PR: {exc}",
                handoff_stage=handoff_stage,
                error_excerpt=str(exc),
            ),
        )

    runtime.safe_attach_worktree_reference(worktree_path, url=pr.url)
    runtime.record_step(
        run.id,
        round_num,
        StepKind.PR_SYNC,
        StepStatus.PASSED if pr.mergeable else StepStatus.FAILED,
        f"Synchronized PR #{pr.number} at {head_sha[:8]}",
        diff_excerpt=_excerpt(diff_text),
    )
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "head_sha": head_sha,
                "pr_number": pr.number,
                "pr_url": pr.url,
                "pr_approved": pr.approved,
            }
        )
    )
    if not pr.mergeable:
        msg = f"PR #{pr.number} has a Git merge conflict with {spec.target_branch}."
        return False, pr, runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage)
    return True, pr, run


def sync_or_update_pr_for_round(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    changed_files: list[str],
    diff_text: str,
    round_num: int,
    current_pr: PullRequestInfo | None,
    cfg: ConvergenceConfig,
    coding_notes: CodingPrNotes | None = None,
) -> tuple[bool, PullRequestInfo | None, RunRecord, PrReportContext]:
    """Build pre-review PR context and synchronize PR or update run PR fields."""
    pre_ctx = build_pre_review_pr_context(
        runtime,
        spec=spec,
        run=run,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=changed_files,
        diff_text=diff_text,
        cfg=cfg,
        coding_notes=coding_notes,
    )
    if cfg.sync_pr and (current_pr is None or current_pr.head_sha != head_sha):
        ok, synced_pr, run = sync_pr_for_round(
            runtime,
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            head_sha=head_sha,
            diff_text=diff_text,
            round_num=round_num,
            pr_body=cfg.pr_body,
            force_push=cfg.force_push,
            handoff_stage=cfg.handoff_stage,
            pr_context=pre_ctx,
            pr_body_renderer=cfg.pr_body_renderer,
        )
        return ok, synced_pr, run, pre_ctx
    if current_pr is not None and (
        run.pr_number != current_pr.number
        or run.pr_url != current_pr.url
        or run.pr_approved != current_pr.approved
    ):
        run = runtime.store.update_run(
            run.model_copy(
                update={
                    "pr_number": current_pr.number,
                    "pr_url": current_pr.url,
                    "pr_approved": current_pr.approved,
                }
            )
        )
    return True, current_pr, run, pre_ctx


def refresh_pr_body_after_convergence(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    current_pr: PullRequestInfo | None,
    base_sha: str,
    head_sha: str,
    changed_files: list[str],
    diff_text: str,
    cfg: ConvergenceConfig,
    coding_notes: CodingPrNotes | None = None,
) -> PullRequestInfo | None:
    """Refresh the open PR body with final passed Review + Verify evidence without force-pushing."""
    if (
        not cfg.sync_pr
        or not runtime.config.pr_report.refresh_after_convergence
        or current_pr is None
    ):
        return current_pr
    (
        review_rounds,
        review_summary,
        _blocking_count,
        non_blocking_count,
        verify_duration_ms,
        verify_summary,
    ) = collect_run_pr_evidence(runtime.store, run.id)
    final_ctx = build_pr_report_context(
        runtime.config,
        spec,
        run=run,
        stage=cfg.stage,
        branch_name=run.branch_name,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files=changed_files,
        diff_text=diff_text,
        path_boundary_passed=True,
        path_boundary_summary=f"Path boundary check clean ({len(changed_files)} file(s))",
        review_status="skipped" if cfg.skip_review else "passed",
        review_summary=review_summary,
        review_rounds=review_rounds,
        review_blocking_count=0,
        review_non_blocking_count=non_blocking_count,
        review_label=cfg.review_label,
        verify_cmd=cfg.verify_cmd,
        verify_status="passed",
        verify_exit_code=0,
        verify_duration_ms=(
            verify_duration_ms if verify_duration_ms is not None else run.verify_ms
        ),
        verify_summary=verify_summary or f"Verification passed ({cfg.verify_cmd})",
        verify_with_trial_merge=cfg.verify_with_trial_merge,
        remote_ci_status=(
            current_pr.checks_status.value if cfg.check_remote_ci else "not_applicable"
        ),
        remote_ci_summary=current_pr.checks_summary if cfg.check_remote_ci else "",
        coding_notes=coding_notes,
    )
    body = _resolve_pr_body(
        runtime,
        spec=spec,
        pr_body=cfg.pr_body,
        pr_context=final_ctx,
        pr_body_renderer=cfg.pr_body_renderer,
    )
    try:
        return runtime.host.ensure_pull_request(
            spec=spec,
            branch_name=run.branch_name,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            body=body,
            force_push=False,
        )
    except Exception as exc:
        runtime.store.append_event(
            "pr.body_refresh_failed",
            f"Non-fatal error refreshing PR #{current_pr.number} body after convergence: {exc}",
            spec_id=spec.id,
            run_id=run.id,
            payload={"pr_number": current_pr.number, "error": str(exc)},
        )
        return current_pr


def poll_pr_for_head_sha(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    current_pr: PullRequestInfo,
    expected_head_sha: str,
    attempts: int,
    sleep_sec: float,
) -> tuple[PullRequestInfo | None, bool]:
    """Poll host PR with bounded retries until `head_sha` catches up to `expected_head_sha`."""
    max_tries = 1 if isinstance(runtime.host, LocalGitAdapter) else max(1, attempts)
    last_pr: PullRequestInfo | None = None
    for idx in range(max_tries):
        fetched = runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=current_pr.number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if fetched is not None:
            last_pr = fetched
            if (
                fetched.state == PullRequestState.MERGED
                or not fetched.head_sha
                or fetched.head_sha == expected_head_sha
            ):
                return fetched, False
        if idx + 1 < max_tries and sleep_sec > 0:
            time.sleep(sleep_sec)
    return (None, True) if last_pr is None else (last_pr, False)


def evaluate_verify_result(
    runtime: EngineRuntime,
    *,
    cmd_res: CommandExecutionResult,
    refreshed_pr: PullRequestInfo | None,
    head_sha: str,
    verify_cmd: str,
    check_remote_ci: bool,
) -> tuple[bool, str, str, PullRequestInfo | None]:
    """Assemble local + remote CI verify results independently (honoring LES-003)."""
    if refreshed_pr is None or not check_remote_ci:
        ok = cmd_res.succeeded
        fail = _format_local_verify_failure(cmd_res) if not ok else ""
        summary = (
            f"Local verification passed ({verify_cmd})"
            if ok
            else f"Local verification failed (exit={cmd_res.exit_code})"
        )
        return ok, fail, summary, refreshed_pr

    synced = not refreshed_pr.head_sha or refreshed_pr.head_sha == head_sha
    eff_pr = (
        refreshed_pr
        if synced
        else refreshed_pr.model_copy(
            update={
                "checks_status": CheckStatus.PENDING,
                "checks_summary": (
                    f"Host PR head_sha ({refreshed_pr.head_sha[:8]}) lags behind "
                    f"pushed commit ({head_sha[:8]})."
                ),
            }
        )
    )
    ok = cmd_res.succeeded and eff_pr.checks_status != CheckStatus.FAILED and eff_pr.mergeable
    ci_log = runtime.fetch_remote_ci_log(eff_pr, fallback_head_sha=head_sha) if not ok else ""
    fail = _format_verify_failure(cmd_res, eff_pr, remote_ci_log=ci_log) if not ok else ""
    summary = (
        f"Verification passed ({verify_cmd}) and host checks {eff_pr.checks_status.value}"
        if ok
        else f"Verification failed (exit={cmd_res.exit_code}, checks={eff_pr.checks_status.value})"
    )
    return ok, fail, summary, eff_pr


def execute_verify_and_ci(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    last_diff: str,
    round_num: int,
    current_pr: PullRequestInfo | None,
    skip_local: bool,
    sync_pr: bool,
    check_remote_ci: bool,
    verify_cmd: str,
    verify_with_trial_merge: bool,
    pr_body: str | None,
    force_push: bool,
    handoff_stage: HandoffStage,
    ci_poll_attempts: int,
    ci_poll_sleep_sec: float,
    pr_context: PrReportContext | None = None,
    pr_body_renderer: PrBodyRenderer | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord, PullRequestInfo | None, str]:
    """Run local verify + head_sha-aligned remote CI check."""
    run = runtime.set_run_phase(run, RunPhase.VERIFYING)
    verify_step: TimelineStep | None = None
    if skip_local:
        cmd_res = CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=0)
    else:
        recheck = runtime.sandbox.check_path_boundaries(worktree_path, base_sha, eval_spec)
        if not recheck.passed:
            return (
                "paused",
                runtime.pause_path(spec, run, recheck.reason, handoff_stage=handoff_stage),
                current_pr,
                "",
            )
        verify_step = runtime.record_step(
            run.id,
            round_num,
            StepKind.VERIFY,
            StepStatus.RUNNING,
            f"Executing verify_cmd: {verify_cmd}",
            finished=False,
        )
        cmd_res = (
            call_with_optional_stop_event(
                runtime.sandbox.run_verify_with_trial_merge,
                worktree_path,
                spec.target_branch,
                verify_cmd,
                stop_event=stop_event,
            )
            if verify_with_trial_merge
            else call_with_optional_stop_event(
                runtime.sandbox.run_verify,
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
            )
        )

    if not sync_pr and check_remote_ci and cmd_res.succeeded and current_pr is None:
        pr_ok, current_pr, run = sync_pr_for_round(
            runtime,
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            head_sha=head_sha,
            diff_text=last_diff,
            round_num=round_num,
            pr_body=pr_body,
            force_push=force_push,
            handoff_stage=handoff_stage,
            pr_context=pr_context,
            pr_body_renderer=pr_body_renderer,
        )
        if not pr_ok:
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED,
                    f"Local verification passed ({verify_cmd})",
                    duration_ms=cmd_res.duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                )
            return "paused", run, current_pr, ""

    refreshed_pr = current_pr
    if check_remote_ci and current_pr is not None:
        polled_pr, poll_failed = poll_pr_for_head_sha(
            runtime,
            spec=spec,
            run=run,
            current_pr=current_pr,
            expected_head_sha=head_sha,
            attempts=ci_poll_attempts,
            sleep_sec=ci_poll_sleep_sec,
        )
        if poll_failed:
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED if cmd_res.succeeded else StepStatus.FAILED,
                    (
                        f"Local verification passed ({verify_cmd}); "
                        "PR status polling failed transiently"
                        if cmd_res.succeeded
                        else f"Local verification failed (exit={cmd_res.exit_code})"
                    ),
                    duration_ms=cmd_res.duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                )
            paused = runtime.pause_cb(
                spec,
                run,
                f"Transient host error polling PR #{current_pr.number} status.",
                handoff_stage=handoff_stage,
            )
            return "paused", paused, current_pr, ""
        assert polled_pr is not None
        refreshed_pr = polled_pr
        if refreshed_pr.state == PullRequestState.MERGED:
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED,
                    f"PR #{refreshed_pr.number} already merged.",
                    duration_ms=cmd_res.duration_ms,
                )
            return "external_merge", run, refreshed_pr, ""

    verify_ok, failure_log, verify_summary, refreshed_pr = evaluate_verify_result(
        runtime,
        cmd_res=cmd_res,
        refreshed_pr=refreshed_pr,
        head_sha=head_sha,
        verify_cmd=verify_cmd,
        check_remote_ci=check_remote_ci,
    )
    if verify_step is not None:
        runtime.finish_step(
            verify_step,
            StepStatus.PASSED if verify_ok else StepStatus.FAILED,
            verify_summary,
            duration_ms=cmd_res.duration_ms,
            output_excerpt=_excerpt(failure_log if not verify_ok else cmd_res.combined_output),
        )
    elif not verify_ok:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.VERIFY,
            StepStatus.FAILED,
            verify_summary,
            output_excerpt=_excerpt(failure_log),
        )

    updates: dict[str, Any] = {"verify_ms": run.verify_ms + cmd_res.duration_ms}
    if refreshed_pr is not None:
        updates.update(
            pr_number=refreshed_pr.number,
            pr_url=refreshed_pr.url,
            pr_approved=refreshed_pr.approved,
        )
    run = runtime.store.update_run(run.model_copy(update=updates))

    if refreshed_pr is not None and not refreshed_pr.mergeable:
        msg = f"PR #{refreshed_pr.number} has merge conflicts with {spec.target_branch}."
        return (
            "paused",
            runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage),
            refreshed_pr,
            "",
        )
    return ("passed" if verify_ok else "failed"), run, refreshed_pr, failure_log


def check_review_autofix_gate(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    round_num: int,
    blocking: list[ReviewFinding],
    counts: list[int],
    fingerprints: list[set[str]],
    allow_autofix: bool,
    max_autofix_rounds: int,
    handoff_stage: HandoffStage,
    stop_event: Any | None,
) -> RunRecord | None:
    """Return a paused `RunRecord` if review stagnation/budget/shutdown trips, else `None`."""
    brief = "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
    if runtime.config.review_policy.enforce_monotonic_convergence:
        ok, reason = evaluate_convergence_progress(
            counts,
            fingerprints,
            max_stagnant_rounds=runtime.config.review_policy.max_stagnant_rounds,
        )
        if not ok:
            return runtime.pause_cb(
                spec,
                run,
                reason,
                handoff_stage=handoff_stage,
                error_excerpt=brief or reason,
            )
    if not allow_autofix or round_num >= max_autofix_rounds:
        titles = ", ".join(f.title for f in blocking[:3])
        reason = (
            f"Circuit breaker tripped after {round_num} autofix round(s); "
            f"unresolved review findings: {titles}"
        )
        return runtime.pause_cb(
            spec, run, reason, handoff_stage=handoff_stage, error_excerpt=brief or reason
        )
    if stop_event is not None and stop_event.is_set():
        msg = (
            f"Graceful shutdown requested before starting Auto-Fix round "
            f"{round_num + 1} for {spec.id}."
        )
        return runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage)
    return None


def check_verify_autofix_gate(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    round_num: int,
    failure_log: str,
    last_verify_fp: str | None,
    verify_cmd: str,
    allow_autofix: bool,
    max_autofix_rounds: int,
    handoff_stage: HandoffStage,
    stop_event: Any | None,
) -> tuple[RunRecord | None, str | None]:
    """Return `(paused_run_or_None, next_verify_fp)` for verify stagnation/budget/shutdown."""
    verify_fp = _normalize_verify_failure_fingerprint(failure_log)
    if verify_fp and last_verify_fp is not None and verify_fp == last_verify_fp:
        msg = (
            "Verify stagnation guard tripped: identical verification/CI failure "
            f"repeated across consecutive rounds (round {round_num}, "
            f"fingerprint={verify_fp[:12]})."
        )
        return (
            runtime.pause_cb(
                spec, run, msg, handoff_stage=handoff_stage, error_excerpt=failure_log
            ),
            verify_fp,
        )
    next_fp = verify_fp or None
    if not allow_autofix or round_num >= max_autofix_rounds:
        msg = (
            f"Circuit breaker tripped: verification failed after {round_num} "
            f"autofix round(s) ({verify_cmd})."
        )
        return (
            runtime.pause_cb(
                spec, run, msg, handoff_stage=handoff_stage, error_excerpt=failure_log
            ),
            next_fp,
        )
    if stop_event is not None and stop_event.is_set():
        msg = (
            f"Graceful shutdown requested before starting verify Auto-Fix round "
            f"{round_num + 1} for {spec.id}."
        )
        return (
            runtime.pause_cb(
                spec,
                run,
                msg,
                handoff_stage=handoff_stage,
                error_excerpt=failure_log or msg,
            ),
            next_fp,
        )
    return None, next_fp
