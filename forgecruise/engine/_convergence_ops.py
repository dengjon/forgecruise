"""PR sync, head_sha CI polling, and verify evaluation helpers for `ConvergenceLoop`."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Sequence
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
    BoundaryNonWaivableReason,
    CheckStatus,
    CommandExecutionResult,
    FindingDelta,
    FindingDisposition,
    HandoffStage,
    PathBoundaryCheck,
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
from forgecruise.pr_report import (
    CodingPrNotes,
    PromotionMemberRow,
    PrReportContext,
)
from forgecruise.review import evaluate_convergence_progress
from forgecruise.workspace import WorkspaceError


def evaluate_round_path_boundaries(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    cfg: Any,
    immutability_guard: Any,
    boundary_spec_sha: str | None = None,
    prev_head_sha: str | None = None,
    target_sha: str | None = None,
) -> tuple[bool, RunRecord, str, PathBoundaryCheck | None]:
    """Run SpecImmutabilityGuard + PathGuard, locally committing clean waivable pauses."""
    detailed_violation = immutability_guard.check_and_restore_detailed()
    if detailed_violation is not None:
        violation_msg, violation_reason = detailed_violation
        guard_check = PathBoundaryCheck(
            passed=False,
            changed_files=list(run.changed_files),
            reason=violation_msg,
            nonwaivable_reasons=[violation_reason],
        )
        paused = coding_executor.trip_path_violation(
            spec,
            run,
            round_num,
            violation_msg,
            cfg.handoff_stage,
            boundary_check=guard_check,
        )
        return False, paused, head_sha, guard_check

    boundary = runtime.sandbox.check_path_boundaries(
        worktree_path,
        base_sha,
        eval_spec,
        grant=run.boundary_approval,
        spec_sha=boundary_spec_sha,
    )
    b_summary = (
        f"Path boundary check clean ({len(boundary.changed_files)} file(s))"
        if boundary.passed
        else boundary.reason
    )
    b_status = StepStatus.PASSED if boundary.passed else StepStatus.FAILED
    runtime.record_step(run.id, round_num, StepKind.PATH_CHECK, b_status, b_summary)
    run = runtime.store.update_run(run.model_copy(update={"changed_files": boundary.changed_files}))
    if boundary.passed:
        return True, run, head_sha, boundary

    if boundary.waivable and not spec.is_promotion:
        pause_msg = (
            f"{spec.kind.value}: {spec.title} ({spec.id})"
            if round_num == 0
            else (
                f"fix: address {cfg.commit_scope} review and verification feedback "
                f"(round {round_num})"
            )
        )
        try:
            head_sha = runtime.sandbox.commit_all(worktree_path, pause_msg)
            boundary = runtime.sandbox.check_path_boundaries(
                worktree_path,
                base_sha,
                eval_spec,
                grant=run.boundary_approval,
                spec_sha=boundary_spec_sha,
            )
            run = runtime.store.update_run(
                run.model_copy(
                    update={"head_sha": head_sha, "changed_files": boundary.changed_files}
                )
            )
        except WorkspaceError as commit_exc:
            merged_nw = sorted(
                {
                    *boundary.nonwaivable_reasons,
                    BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE,
                },
                key=lambda r: r.value,
            )
            boundary = PathBoundaryCheck.model_validate(
                {
                    **boundary.model_dump(mode="python"),
                    "passed": False,
                    "reason": f"{boundary.reason}; local commit failed: {commit_exc}",
                    "nonwaivable_reasons": merged_nw,
                }
            )
    elif run.head_sha is None:
        head_sha = runtime.sandbox.get_head_sha(worktree_path)
        run = runtime.store.update_run(run.model_copy(update={"head_sha": head_sha}))

    if boundary.passed:
        return True, run, head_sha, boundary

    paused = runtime.pause_path(
        spec,
        run,
        boundary.reason,
        boundary_check=boundary,
        handoff_stage=cfg.handoff_stage,
        spec_sha=boundary_spec_sha,
        prev_head_sha=prev_head_sha,
        target_sha=target_sha,
    )
    return False, paused, head_sha, boundary


def commit_round_and_check_stagnation(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    round_num: int,
    initial_round: int,
    first_iter: bool,
    cfg: Any,
    seen_tree_oids: dict[str, int],
    last_committed_tree_oid: str | None,
) -> tuple[RunRecord | None, str, str]:
    """Commit round changes (when configured), check tree-OID stagnation, and persist tree OID."""
    if (round_num > initial_round) or (first_iter and cfg.commit_round0):
        fix_msg = (
            f"fix: address {cfg.commit_scope} review and verification feedback (round {round_num})"
        )
        msg = f"{spec.kind.value}: {spec.title} ({spec.id})" if round_num == 0 else fix_msg
        head_sha = runtime.sandbox.commit_all(worktree_path, msg)
    else:
        head_sha = runtime.sandbox.get_head_sha(worktree_path)

    paused_tree, tree_oid = check_tree_oid_stagnation(
        runtime,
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
        return paused_tree, head_sha, tree_oid
    runtime.store.record_reviewed_tree_oid(run.id, tree_oid, round_num)
    return None, head_sha, tree_oid


def build_promotion_member_rows(
    runtime: EngineRuntime, merged_members: Sequence[SpecContract]
) -> list[PromotionMemberRow]:
    """Collect control-plane PR/merge metadata rows for Promotion member Specs."""
    rows: list[PromotionMemberRow] = []
    for member in merged_members:
        runs = runtime.store.list_runs(spec_id=member.id, phases=[RunPhase.MERGED])
        m_run = runs[0] if runs else runtime.store.get_latest_run_for_spec(member.id)
        rows.append(
            PromotionMemberRow(
                spec_id=member.id,
                title=member.title,
                owner=member.owner,
                pr_number=m_run.pr_number if m_run is not None else None,
                merge_sha=m_run.merge_sha if m_run is not None else None,
            )
        )
    return rows


def build_pr_report_context(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord | None = None,
    branch_name: str | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    diff_text: str = "",
    changed_files: Sequence[str] = (),
    path_boundary_passed: bool | None = None,
    path_boundary_reason: str = "",
    stage: str = "converge",
    verify_cmd: str | None = None,
    verify_mode: str | None = None,
    verify_status: str = "pending",
    verify_exit_code: int | None = None,
    verify_duration_ms: int | None = None,
    remote_ci_status: str = "pending",
    remote_ci_summary: str = "",
    review_status: str = "pending",
    review_label: str = "Independent Review",
    review_rounds: int = 0,
    review_summary: str = "",
    review_blocking_count: int = 0,
    review_non_blocking_count: int = 0,
    review_refuted_count: int = 0,
    autofix_rounds: int = 0,
    lessons_used_in_coding: Sequence[str] | None = None,
    coding_notes: CodingPrNotes | None = None,
    is_final: bool = False,
) -> PrReportContext:
    """Build deterministic control-plane `PrReportContext` from runtime state."""
    eff_notes = coding_notes if runtime.config.pr_report.enable_coding_notes else None
    eff_lessons = (
        list(lessons_used_in_coding)
        if lessons_used_in_coding is not None
        else (list(run.lessons_used) if run is not None else [])
    )
    eff_branch = branch_name or (run.branch_name if run is not None else None)
    return PrReportContext(
        run_id=run.id if run is not None else None,
        stage=stage,
        branch_name=eff_branch,
        base_sha=base_sha if base_sha is not None else (run.base_sha if run is not None else None),
        head_sha=head_sha if head_sha is not None else (run.head_sha if run is not None else None),
        diff_text=diff_text,
        changed_files=list(changed_files),
        protected_paths=list(runtime.config.protected_paths),
        protected_target_branch=runtime.config.is_protected_branch(spec.target_branch),
        path_boundary_passed=path_boundary_passed,
        path_boundary_reason=path_boundary_reason,
        verify_cmd=verify_cmd,
        verify_status=verify_status,
        verify_exit_code=verify_exit_code,
        verify_duration_ms=verify_duration_ms,
        verify_mode=verify_mode,
        remote_ci_status=remote_ci_status,
        remote_ci_summary=remote_ci_summary,
        review_status=review_status,
        review_label=review_label,
        review_rounds=review_rounds,
        review_summary=review_summary,
        review_blocking_count=review_blocking_count,
        review_non_blocking_count=review_non_blocking_count,
        review_refuted_count=review_refuted_count,
        autofix_rounds=autofix_rounds,
        lessons_used_in_coding=eff_lessons,
        merge_strategy=runtime.resolve_merge_strategy(spec).value,
        coding_notes=eff_notes,
        is_final=is_final,
    )


def build_post_convergence_pr_context(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    pr: PullRequestInfo | None,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    changed_files: Sequence[str],
    round_num: int,
    stage: str,
    verify_cmd: str,
    verify_mode: str | None,
    skip_review: bool,
    review_label: str,
    check_remote_ci: bool,
    coding_notes: CodingPrNotes | None = None,
    dispatch_only: bool = False,
) -> PrReportContext:
    """Assemble post-convergence `PrReportContext` from recorded timeline steps and findings."""
    steps = runtime.store.list_steps(run.id)
    findings = runtime.store.list_findings(run.id)

    review_steps = [step for step in steps if step.kind == StepKind.REVIEW]
    verify_steps = [step for step in steps if step.kind == StepKind.VERIFY]

    if skip_review:
        review_status = "skipped"
        review_rounds = 0
        review_summary = "Skipped (integration_review: false)."
    elif review_steps:
        review_status = "dispatch_passed" if dispatch_only else "passed"
        review_rounds = len(review_steps)
        review_summary = review_steps[-1].summary
    else:
        review_status = "dispatch_passed" if dispatch_only else "passed"
        review_rounds = 1
        review_summary = "Previously verified head_sha unchanged."

    if not skip_review and review_steps:
        final_round = review_steps[-1].round_num
        latest_findings = [
            f for f in findings if f.round_num == final_round and f.delta != FindingDelta.FIXED
        ]
    else:
        latest_findings = []
    blocking_count = sum(
        1
        for f in latest_findings
        if f.severity.blocks_merge and f.disposition == FindingDisposition.ACTIVE
    )
    refuted_count = sum(
        1 for f in findings if f.disposition == FindingDisposition.REFUTED_BY_VERIFIER
    )
    non_blocking_count = sum(
        1
        for f in latest_findings
        if not (f.severity.blocks_merge and f.disposition == FindingDisposition.ACTIVE)
        and f.disposition != FindingDisposition.REFUTED_BY_VERIFIER
    )

    verify_duration_ms = verify_steps[-1].duration_ms if verify_steps else run.verify_ms
    verify_status = "dispatch_passed" if dispatch_only else "passed"
    if dispatch_only or not check_remote_ci or pr is None:
        remote_ci_status = "pending" if dispatch_only else "not_applicable"
        remote_ci_summary = ""
    else:
        remote_ci_status = pr.checks_status.value
        remote_ci_summary = pr.checks_summary

    return build_pr_report_context(
        runtime,
        spec=spec,
        run=run,
        base_sha=base_sha,
        head_sha=head_sha,
        diff_text=diff_text,
        changed_files=changed_files,
        path_boundary_passed=True,
        stage=stage,
        verify_cmd=verify_cmd,
        verify_mode=verify_mode,
        verify_status=verify_status,
        verify_exit_code=0,
        verify_duration_ms=verify_duration_ms,
        remote_ci_status=remote_ci_status,
        remote_ci_summary=remote_ci_summary,
        review_status=review_status,
        review_label=review_label,
        review_rounds=review_rounds,
        review_summary=review_summary,
        review_blocking_count=blocking_count,
        review_non_blocking_count=non_blocking_count,
        review_refuted_count=refuted_count,
        autofix_rounds=round_num,
        lessons_used_in_coding=run.lessons_used,
        coding_notes=coding_notes,
        is_final=not dispatch_only,
    )


def build_pre_review_pr_context(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    changed_files: Sequence[str],
    round_num: int,
    cfg: Any,
    coding_notes: CodingPrNotes | None = None,
) -> PrReportContext:
    """Build honest pre-review `PrReportContext` from a `ConvergenceConfig`."""
    verify_mode = (
        spec.base_sync_strategy.value
        if spec.is_promotion
        else ("trial_merge" if cfg.verify_with_trial_merge else "worktree")
    )
    return build_pr_report_context(
        runtime,
        spec=spec,
        run=run,
        base_sha=base_sha,
        head_sha=head_sha,
        diff_text=diff_text,
        changed_files=changed_files,
        path_boundary_passed=True,
        stage="promotion" if spec.is_promotion else cfg.stage,
        verify_cmd=cfg.verify_cmd,
        verify_mode=verify_mode,
        verify_status="pending",
        remote_ci_status="pending" if cfg.check_remote_ci else "not_applicable",
        review_status="skipped" if cfg.skip_review else "pending",
        review_label=cfg.review_label,
        autofix_rounds=round_num,
        lessons_used_in_coding=run.lessons_used,
        coding_notes=coding_notes,
    )


def refresh_pr_body_after_convergence(
    runtime: EngineRuntime,
    spec: SpecContract,
    outcome: Any,
    changed_files: Sequence[str],
    cfg: Any,
    coding_notes: CodingPrNotes | None = None,
) -> None:
    """Refresh an open PR body with final passed evidence without pushing."""
    pr = outcome.pr
    if pr is None or not (cfg.sync_pr and runtime.config.pr_report.refresh_after_convergence):
        return
    if cfg.pr_body_renderer is None and cfg.pr_body is not None:
        return

    verify_mode = (
        spec.base_sync_strategy.value
        if spec.is_promotion
        else ("trial_merge" if cfg.verify_with_trial_merge else "worktree")
    )
    final_ctx = build_post_convergence_pr_context(
        runtime,
        spec=spec,
        run=outcome.run,
        pr=pr,
        base_sha=outcome.base_sha,
        head_sha=outcome.head_sha,
        diff_text=outcome.diff_text,
        changed_files=changed_files,
        round_num=outcome.round_num,
        stage="promotion" if spec.is_promotion else cfg.stage,
        verify_cmd=cfg.verify_cmd,
        verify_mode=verify_mode,
        skip_review=cfg.skip_review,
        review_label=cfg.review_label,
        check_remote_ci=cfg.check_remote_ci,
        coding_notes=coding_notes,
        dispatch_only=False,
    )
    body = (
        cfg.pr_body_renderer(final_ctx)
        if cfg.pr_body_renderer is not None
        else render_pr_body(spec, ctx=final_ctx, config=runtime.config.pr_report)
    )
    try:
        runtime.host.ensure_pull_request(
            spec=spec,
            branch_name=outcome.run.branch_name,
            target_branch=spec.target_branch,
            head_sha=outcome.head_sha,
            body=body,
            force_push=False,
            refresh_number=pr.number,
        )
    except Exception as exc:
        with contextlib.suppress(Exception):
            runtime.store.append_event(
                "pr.body_refresh_failed",
                f"Non-fatal error refreshing PR #{pr.number} body after convergence: {exc}",
                spec_id=spec.id,
                run_id=outcome.run.id,
                payload={"pr_number": pr.number, "error": str(exc)},
            )


def sync_pr_for_round(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract | None = None,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    changed_files: Sequence[str],
    round_num: int,
    cfg: Any,
    coding_notes: CodingPrNotes | None = None,
    boundary_spec_sha: str | None = None,
    prev_head_sha: str | None = None,
    target_sha: str | None = None,
) -> tuple[bool, PullRequestInfo | None, RunRecord]:
    boundary_recheck = runtime.sandbox.check_path_boundaries(
        worktree_path,
        base_sha,
        eval_spec or spec,
        grant=run.boundary_approval,
        spec_sha=boundary_spec_sha,
    )
    if not boundary_recheck.passed:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            boundary_recheck.reason,
        )
        run = runtime.store.update_run(
            run.model_copy(update={"changed_files": boundary_recheck.changed_files})
        )
        return (
            False,
            None,
            runtime.pause_path(
                spec,
                run,
                boundary_recheck.reason,
                boundary_check=boundary_recheck,
                handoff_stage=cfg.handoff_stage,
                spec_sha=boundary_spec_sha,
                prev_head_sha=prev_head_sha,
                target_sha=target_sha,
            ),
        )
    pre_ctx = build_pre_review_pr_context(
        runtime,
        spec,
        run,
        base_sha,
        head_sha,
        diff_text,
        changed_files,
        round_num,
        cfg,
        coding_notes,
    )
    if cfg.pr_body_renderer is not None:
        body = cfg.pr_body_renderer(pre_ctx)
    elif cfg.pr_body is not None:
        body = cfg.pr_body
    else:
        body = render_pr_body(spec, ctx=pre_ctx, config=runtime.config.pr_report)
    try:
        pr = runtime.host.ensure_pull_request(
            spec=spec,
            branch_name=run.branch_name,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            body=body,
            force_push=cfg.force_push,
        )
        if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
            runtime.push_target_branch_to_origin(
                worktree_path, run.branch_name, force=cfg.force_push
            )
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
                handoff_stage=cfg.handoff_stage,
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
        return False, pr, runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage)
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
    changed_files: Sequence[str],
    round_num: int,
    current_pr: PullRequestInfo | None,
    skip_local: bool,
    cfg: Any,
    coding_notes: CodingPrNotes | None = None,
    boundary_spec_sha: str | None = None,
    prev_head_sha: str | None = None,
    target_sha: str | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord, PullRequestInfo | None, str]:
    """Run local verify + head_sha-aligned remote CI check."""
    run = runtime.set_run_phase(run, RunPhase.VERIFYING)
    verify_step: TimelineStep | None = None
    verify_cmd = cfg.verify_cmd
    if skip_local:
        cmd_res = CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=0)
    else:
        recheck = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            eval_spec,
            grant=run.boundary_approval,
            spec_sha=boundary_spec_sha,
        )
        if not recheck.passed:
            return (
                "paused",
                runtime.pause_path(
                    spec,
                    run,
                    recheck.reason,
                    boundary_check=recheck,
                    handoff_stage=cfg.handoff_stage,
                    spec_sha=boundary_spec_sha,
                    prev_head_sha=prev_head_sha,
                    target_sha=target_sha,
                ),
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
            if cfg.verify_with_trial_merge
            else call_with_optional_stop_event(
                runtime.sandbox.run_verify,
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
            )
        )

    if not cfg.sync_pr and cfg.check_remote_ci and cmd_res.succeeded and current_pr is None:
        pr_ok, current_pr, run = sync_pr_for_round(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=last_diff,
            changed_files=changed_files,
            round_num=round_num,
            cfg=cfg,
            coding_notes=coding_notes,
            boundary_spec_sha=boundary_spec_sha,
            prev_head_sha=prev_head_sha,
            target_sha=target_sha,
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
    if cfg.check_remote_ci and current_pr is not None:
        polled_pr, poll_failed = poll_pr_for_head_sha(
            runtime,
            spec=spec,
            run=run,
            current_pr=current_pr,
            expected_head_sha=head_sha,
            attempts=cfg.ci_poll_attempts,
            sleep_sec=cfg.ci_poll_sleep_sec,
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
                handoff_stage=cfg.handoff_stage,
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
        check_remote_ci=cfg.check_remote_ci,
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
            runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage),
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
