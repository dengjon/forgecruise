"""PR sync, head_sha CI polling, and verify evaluation helpers for `ConvergenceLoop`."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from forgecruise.engine._helpers import (
    _excerpt,
    _format_local_verify_failure,
    _format_verify_failure,
    _normalize_verify_failure_fingerprint,
    call_with_optional_stop_event,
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
from forgecruise.review import evaluate_convergence_progress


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
) -> tuple[bool, PullRequestInfo | None, RunRecord]:
    body = pr_body if pr_body is not None else render_pr_body(spec)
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


def execute_autofix_round(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    round_num: int,
    active_lessons: list[Any],
    prior_findings: list[ReviewFinding],
    verify_failure_output: str,
    guard: Any,
    cfg: Any,
    stop_event: threading.Event | None,
    zero_change_msg: str | None = None,
    zero_change_excerpt: str = "",
) -> tuple[RunRecord, bool]:
    """Run one Auto-Fix round with optional before/after worktree snapshot stagnation guard."""
    lesson_ids = list(dict.fromkeys([*run.lessons_used, *(item.id for item in active_lessons)]))
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "phase": RunPhase.AUTO_FIXING,
                "autofix_round": round_num,
                "lessons_used": lesson_ids,
            }
        )
    )
    runtime.store.append_event(
        "run.phase_changed",
        f"Run {run.id} ({spec.id}) starting Auto-Fix round {round_num}.",
        spec_id=spec.id,
        run_id=run.id,
        payload={"phase": RunPhase.AUTO_FIXING.value, "round": round_num},
    )
    before_snap = (
        runtime.sandbox.snapshot_worktree_state(worktree_path)
        if zero_change_msg is not None
        else None
    )
    run, ok = coding_executor.run_coding(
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
    if not ok:
        return run, False
    if (
        before_snap is not None
        and zero_change_msg is not None
        and runtime.sandbox.snapshot_worktree_state(worktree_path) == before_snap
    ):
        paused = runtime.pause_cb(
            spec,
            run,
            zero_change_msg,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=zero_change_excerpt or zero_change_msg,
        )
        return paused, False
    return run, True


def check_tree_oid_stagnation(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    round_num: int,
    initial_round: int,
    seen_tree_oids: dict[str, int],
    last_committed_tree_oid: str | None,
    handoff_stage: HandoffStage,
) -> tuple[RunRecord | None, str]:
    """Check `HEAD^{tree}` against prior rounds to block empty/tree-equivalent or A->B->A loops."""
    current_tree_oid = runtime.sandbox.get_tree_oid(worktree_path, "HEAD")
    if round_num > initial_round:
        if last_committed_tree_oid is not None and current_tree_oid == last_committed_tree_oid:
            msg = (
                f"Convergence guard tripped: Auto-Fix round {round_num} produced an empty or "
                f"tree-equivalent commit (tree OID {current_tree_oid[:12]} unchanged)."
            )
            return (
                runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage, error_excerpt=msg),
                current_tree_oid,
            )
        if current_tree_oid in seen_tree_oids:
            prior_round = seen_tree_oids[current_tree_oid]
            msg = (
                f"Convergence guard tripped: Auto-Fix round {round_num} reverted worktree to "
                f"prior tree OID {current_tree_oid[:12]} from round {prior_round} "
                "(A -> B -> A tree oscillation)."
            )
            return (
                runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage, error_excerpt=msg),
                current_tree_oid,
            )
    seen_tree_oids[current_tree_oid] = round_num
    return None, current_tree_oid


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
    prior_ledger_closed: list[bool] | None = None,
) -> RunRecord | None:
    """Return a paused `RunRecord` if review stagnation/budget/shutdown trips, else `None`."""
    brief = "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
    if runtime.config.review_policy.enforce_monotonic_convergence:
        ok, reason = evaluate_convergence_progress(
            counts,
            fingerprints,
            max_stagnant_rounds=runtime.config.review_policy.max_stagnant_rounds,
            round_prior_ledger_closed=prior_ledger_closed,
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
