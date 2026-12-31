"""PR sync, head_sha CI polling, and verify evaluation helpers for `ConvergenceLoop`."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forgecruise.engine._conflict_resolve import (
    ConflictResolutionOutcome,
    check_run_lease_valid,
    is_conflict_auto_resolve_eligible,
    probe_pinned_conflict,
    resolve_merge_conflict,
)
from forgecruise.engine._helpers import (
    VerifyProfileError,
    _excerpt,
    _format_fast_verify_failure,
    _format_local_verify_failure,
    _format_verify_failure,
    call_with_optional_stop_event,
    elapsed_ms_since,
    extract_verify_timeout_reason,
    format_verify_commands,
    format_verify_timeout_tag,
    render_pr_body,
    run_verify_commands_supervised,
    scoped_forced_verify_profile,
)
from forgecruise.engine._review_ops import (
    evaluate_pre_round_audit_guard,
    maybe_execute_advisory_council,
)
from forgecruise.engine._runtime import EngineRuntime, MergeConflictInfo
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    ControlIntentKind,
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
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.pr_report import (
    CodingPrNotes,
    PromotionMemberRow,
    PrReportContext,
)
from forgecruise.projections import redact_text
from forgecruise.review import build_issue_ledger, evaluate_convergence_progress
from forgecruise.workspace import (
    WorkspaceError,
    analyze_review_boundary_anchor_conflicts,
    extract_transient_verify_failure,
    verify_infra_error,
)


@dataclass(frozen=True)
class ConvergenceConfig:
    """Parameterized configuration driving the single shared `ConvergenceLoop`."""

    stage: str
    handoff_stage: HandoffStage
    max_autofix_rounds: int
    verify_cmd: str
    coding_runner: AgentRunner
    review_runner: AgentRunner
    fast_verify_cmd: str | None = None
    sync_pr: bool = True
    sync_pr_after_local_checks: bool = False
    check_remote_ci: bool = True
    force_push: bool = True
    commit_round0: bool = True
    skip_review: bool = False
    verify_with_trial_merge: bool = False
    allow_autofix: bool = True
    skip_initial_local_checks: bool = False
    reused_identity: str | None = None
    reused_verify_profile: str | None = None
    post_review_comments: bool = True
    pr_body: str | None = None
    pr_body_renderer: Callable[[PrReportContext], str] | None = None
    review_label: str = "Independent Review"
    commit_scope: str = "converge"
    ci_poll_attempts: int = 3
    ci_poll_sleep_sec: float = 0.25
    full_review_round: int | None = None
    expected_remote_sha: str | None = None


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
    force_push: bool = True
    verified_identity: str | None = None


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
        protected_target_branch=runtime.requires_human_approval(spec.target_branch),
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

    stage_key = "converge" if stage == "promotion" else stage
    other_stage_key = "dispatch" if stage_key == "converge" else "converge"
    other_stage_run_prefix = f"{run.id}-{other_stage_key}-r"
    if not skip_review and review_steps:
        final_round = review_steps[-1].round_num
        round_findings = [
            f for f in findings if f.round_num == final_round and f.delta != FindingDelta.FIXED
        ]
        stage_prefix = f"{run.id}-{stage_key}-r{final_round}-"
        other_prefix = f"{run.id}-{other_stage_key}-r{final_round}-"
        if any(f.id.startswith(stage_prefix) for f in round_findings):
            latest_findings = [f for f in round_findings if f.id.startswith(stage_prefix)]
        elif any(f.id.startswith(other_prefix) for f in round_findings):
            latest_findings = [f for f in round_findings if not f.id.startswith(other_prefix)]
        else:
            latest_findings = round_findings
    else:
        latest_findings = []
    blocking_count = sum(
        1
        for f in latest_findings
        if f.severity.blocks_merge and f.disposition == FindingDisposition.ACTIVE
    )
    scoped_all_findings = (
        [f for f in findings if not f.id.startswith(other_stage_run_prefix)]
        if any(f.id.startswith(f"{run.id}-{stage_key}-r") for f in findings)
        else findings
    )
    refuted_count = sum(
        1 for f in scoped_all_findings if f.disposition == FindingDisposition.REFUTED_BY_VERIFIER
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


def resume_review_after_fast_verify(
    runtime: EngineRuntime,
    run: RunRecord,
    stage: str,
    prev_head_sha: str | None,
    ledger: list[ReviewFinding],
) -> tuple[str | None, list[ReviewFinding]]:
    """Recover the review baseline when Auto-Fix advanced without a review."""
    events = runtime.store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
    pause = next(
        (
            e.payload
            for e in reversed(events)
            if e.payload.get("pause_revision") == run.pause_revision
        ),
        {},
    )
    if pause.get("review_stage") != stage:
        return prev_head_sha, ledger

    # A stage-aware pause records the actual baseline. An absent SHA means
    # no review yet, even if the legacy resume path inferred HEAD~1.
    baseline = pause.get("prev_head_sha")
    if not isinstance(baseline, str) or not baseline.strip():
        return None, []

    # A clean review has no findings. Select the completed review first so
    # we never revive older blockers after a clean round.
    for step in reversed(runtime.store.list_steps(run.id)):
        if (
            step.kind == StepKind.REVIEW
            and step.status in {StepStatus.PASSED, StepStatus.FAILED}
            and step.round_num < run.autofix_round
        ):
            prefix = f"{run.id}-{stage}-r{step.round_num}-"
            findings = runtime.store.list_findings(run.id, round_num=step.round_num)
            return baseline.strip(), build_issue_ledger(
                [item for item in findings if item.id.startswith(prefix)]
            )
    return prev_head_sha, ledger


def evaluate_round_path_boundary(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    effective_spec_sha: str,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    initial_round: int,
    first_iter: bool,
    prev_head_sha: str | None,
    cfg: Any,
    skip_next_commit: bool = False,
    boundary_spec_resolver: Callable[[str, str], tuple[SpecContract, str]] | None = None,
    boundary_spec_sha_resolver: Callable[[str, str], str] | None = None,
) -> tuple[bool, RunRecord, PathBoundaryCheck, str]:
    """Run Step-1 PathGuard, committing locally on waivable pauses for exact-SHA approval."""
    path_t0 = time.monotonic()
    boundary = runtime.sandbox.check_path_boundaries(
        worktree_path,
        base_sha,
        eval_spec,
        grant=run.boundary_approval,
        spec_sha=effective_spec_sha,
    )
    b_summary = (
        f"Path boundary check clean ({len(boundary.changed_files)} file(s))"
        if boundary.passed
        else boundary.reason
    )
    b_status = StepStatus.PASSED if boundary.passed else StepStatus.FAILED
    runtime.record_step(
        run.id,
        round_num,
        StepKind.PATH_CHECK,
        b_status,
        b_summary,
        duration_ms=elapsed_ms_since(path_t0),
        outcome_code=(
            StepOutcomeCode.PASSED.value
            if boundary.passed
            else StepOutcomeCode.BOUNDARY_VIOLATION.value
        ),
        duration_measured=True,
    )
    run = runtime.store.update_run(
        run.model_copy(update={"changed_files": boundary.changed_files, "boundary_check": boundary})
    )
    if boundary.passed:
        return True, run, boundary, head_sha

    pause_spec_sha = effective_spec_sha
    if boundary.waivable and runtime.is_worktree_retained_on_needs_human():
        if not skip_next_commit and (
            (round_num > initial_round) or (first_iter and cfg.commit_round0)
        ):
            pause_msg = (
                f"{spec.kind.value}: {spec.title} ({spec.id})"
                if round_num == 0
                else (
                    f"fix: address {cfg.commit_scope} review and verification "
                    f"feedback (round {round_num})"
                )
            )
            head_sha = runtime.sandbox.commit_all(worktree_path, pause_msg)
        else:
            head_sha = runtime.sandbox.get_head_sha(worktree_path)
        pause_eval_spec = eval_spec
        if boundary_spec_resolver is not None:
            pause_eval_spec, pause_spec_sha = boundary_spec_resolver(base_sha, head_sha)
        elif boundary_spec_sha_resolver is not None:
            pause_spec_sha = boundary_spec_sha_resolver(base_sha, head_sha)
        boundary = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            pause_eval_spec,
            grant=run.boundary_approval,
            spec_sha=pause_spec_sha,
        )
        run = runtime.store.update_run(
            run.model_copy(
                update={
                    "head_sha": head_sha,
                    "changed_files": boundary.changed_files,
                    "boundary_check": boundary,
                }
            )
        )
        if boundary.passed:
            return True, run, boundary, head_sha
    paused = runtime.pause_path(
        spec,
        run,
        boundary.reason,
        handoff_stage=cfg.handoff_stage,
        boundary_check=boundary,
        spec_sha=pause_spec_sha,
        prev_head_sha=prev_head_sha,
        # A pending full review still has no same-stage coverage on a second pause.
        review_stage=None if cfg.full_review_round == round_num else cfg.stage,
    )
    return False, paused, boundary, head_sha


def finalize_passed_convergence(
    runtime: EngineRuntime,
    spec: SpecContract,
    eval_spec: SpecContract,
    worktree_path: Path,
    outcome: Any,
    changed_files: list[str],
    cfg: Any,
    council_plan: Any,
    skip_local: bool,
    coding_notes: CodingPrNotes | None,
    stop_event: threading.Event | None,
    prev_head_sha: str | None = None,
) -> tuple[bool, RunRecord]:
    """Run optional Advisory Council, record verification fingerprint, and refresh PR body."""
    # Reused verification can reach advisory seats without starting a local step.
    runtime.ensure_claim_heartbeat(outcome.run.id)
    adv_status, run = maybe_execute_advisory_council(
        runtime,
        spec,
        eval_spec,
        outcome.run,
        worktree_path,
        outcome.base_sha,
        outcome.head_sha,
        outcome.diff_text,
        changed_files,
        outcome.round_num,
        cfg,
        skip_local,
        council_plan,
        outcome.pr,
        stop_event,
        prev_head_sha,
    )
    if adv_status == "paused":
        return False, run
    if runtime.store.has_pending_control_intent(spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)):
        reason = (
            f"Stale verification rejected for {spec.id}: pending set_verify_profile intent "
            "requires re-verification before recording verified_runs."
        )
        paused = runtime.pause_cb(spec, run, reason, handoff_stage=cfg.handoff_stage)
        return False, paused
    forced_profile = runtime.get_forced_verify_profile(spec.id)
    try:
        live_vprof = runtime.resolve_verify_profile(
            spec,
            stage=cfg.stage,
            verified_identity=outcome.verified_identity,
            forced_verify_profile=forced_profile,
        )
        fp = runtime.verification_fingerprint(
            spec,
            outcome.head_sha,
            cfg.stage,
            boundary_approval=run.boundary_approval,
            council_plan=council_plan,
            resolved_verify_profile=live_vprof,
        )
    except VerifyProfileError as exc:
        paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
        return False, paused
    last_verified = runtime.get_last_verified_profile(run.id)
    if (
        last_verified is None
        or last_verified[0] != outcome.head_sha
        or last_verified[1] != live_vprof
        or not runtime.store.record_verification_if_current(
            run.id, fp, spec_id=spec.id, expected_profile=forced_profile
        )
    ):
        reason = (
            f"Stale verification rejected for {spec.id}: verify profile escalated or "
            "escalation pending before recording verified_runs."
        )
        paused = runtime.pause_cb(spec, run, reason, handoff_stage=cfg.handoff_stage)
        return False, paused
    pr_info = outcome.pr
    pr_head_synced = not cfg.check_remote_ci or (
        pr_info is not None and (not pr_info.head_sha or pr_info.head_sha == outcome.head_sha)
    )
    if pr_head_synced:
        refresh_pr_body_after_convergence(runtime, spec, outcome, changed_files, cfg, coding_notes)
    return True, run


def sync_pr_for_round(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    diff_text: str,
    changed_files: Sequence[str],
    round_num: int,
    cfg: Any,
    coding_notes: CodingPrNotes | None = None,
    eval_spec: SpecContract | None = None,
    spec_sha: str | None = None,
    pause_on_conflict: bool = True,
) -> tuple[bool, PullRequestInfo | None, RunRecord]:
    effective_spec_sha = spec_sha or compute_spec_sha(spec)
    recheck_t0 = time.monotonic()
    recheck = runtime.sandbox.check_path_boundaries(
        worktree_path,
        base_sha,
        eval_spec or spec,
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
        return (
            False,
            None,
            runtime.pause_path(
                spec,
                run,
                recheck.reason,
                handoff_stage=cfg.handoff_stage,
                boundary_check=recheck,
                spec_sha=effective_spec_sha,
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
    sync_t0 = time.monotonic()
    try:
        publication_host = runtime.git_ops.publish_candidate(
            worktree_path,
            run.branch_name,
            head_sha,
            force=cfg.force_push,
            expected_remote_sha=cfg.expected_remote_sha,
            handoff=runtime.handoff_enabled(),
        )
        pr = publication_host.ensure_pull_request(
            spec=spec,
            branch_name=run.branch_name,
            target_branch=spec.target_branch,
            head_sha=head_sha,
            body=body,
            force_push=cfg.force_push,
        )
    except Exception as exc:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.PR_SYNC,
            StepStatus.FAILED,
            f"Failed to synchronize PR: {exc}",
            duration_ms=elapsed_ms_since(sync_t0),
            output_excerpt=_excerpt(str(exc)),
            outcome_code=StepOutcomeCode.PR_SYNC_ERROR.value,
            duration_measured=True,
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
    # Bounded wait when host PR head_sha lags behind freshly pushed commit.
    if pr.head_sha and pr.head_sha != head_sha:
        polled, _failed = poll_pr_for_head_sha(
            runtime,
            spec=spec,
            run=run,
            current_pr=pr,
            expected_head_sha=head_sha,
            attempts=cfg.ci_poll_attempts,
            sleep_sec=cfg.ci_poll_sleep_sec,
        )
        if polled is not None:
            pr = polled

    head_synced = not pr.head_sha or pr.head_sha == head_sha
    # Never treat stale host `mergeable=False` as a conflict when `pr.head_sha != head_sha`.
    step_passed = pr.mergeable or not head_synced
    runtime.record_step(
        run.id,
        round_num,
        StepKind.PR_SYNC,
        StepStatus.PASSED if step_passed else StepStatus.FAILED,
        f"Synchronized PR #{pr.number} at {head_sha[:8]}",
        duration_ms=elapsed_ms_since(sync_t0),
        diff_excerpt=_excerpt(diff_text),
        outcome_code=(
            StepOutcomeCode.PASSED.value if step_passed else StepOutcomeCode.PR_MERGE_CONFLICT.value
        ),
        duration_measured=True,
    )
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "head_sha": head_sha,
                "pr_number": pr.number,
                "pr_url": pr.url,
                "pr_approved": pr.approved if head_synced else False,
            }
        )
    )
    if head_synced and not pr.mergeable:
        if pause_on_conflict:
            msg = f"PR #{pr.number} has a Git merge conflict with {spec.target_branch}."
            return False, pr, runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage)
        return False, pr, run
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
    """Assemble local verify + same-SHA CI outcomes independently of `pr.mergeable` (LES-003)."""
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
    ci_failed = synced and eff_pr.checks_status == CheckStatus.FAILED
    ok = cmd_res.succeeded and not ci_failed
    ci_log = runtime.fetch_remote_ci_log(eff_pr, fallback_head_sha=head_sha) if ci_failed else ""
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
    spec_sha: str | None = None,
    stop_event: threading.Event | None = None,
    evidence: ConvergenceSkipState | None = None,
    head_pushed: bool | None = None,
) -> tuple[str, RunRecord, PullRequestInfo | None, str]:
    """Run local verify + head_sha-aligned remote CI check, strictly separated from conflicts."""
    run = runtime.set_run_phase(run, RunPhase.VERIFYING)
    verify_step: TimelineStep | None = None
    pre_forced_profile = runtime.get_forced_verify_profile(spec.id)
    try:
        verify_plan = runtime.resolve_verify_plan(
            spec, stage=cfg.stage, forced_verify_profile=pre_forced_profile
        )
    except VerifyProfileError as exc:
        return (
            "paused",
            runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage),
            current_pr,
            "",
        )
    if verify_plan.escalated or cfg.verify_cmd == verify_plan.display_command:
        verify_commands = verify_plan.commands
    else:
        verify_commands = (cfg.verify_cmd,)
    verify_cmd = format_verify_commands(verify_commands)
    effective_spec_sha = spec_sha or compute_spec_sha(spec)
    verify_t0 = time.monotonic()
    local_exit_code: int | None = None
    is_pushed = (
        head_pushed
        if head_pushed is not None
        else (
            current_pr is not None and (not current_pr.head_sha or current_pr.head_sha == head_sha)
        )
    )
    verify_profile_name = verify_plan.profile_name or "default"
    status_target_sha = runtime.resolve_verify_target_sha(spec.target_branch) or base_sha
    reused_identity = (
        evidence.verified_identity
        if (evidence is not None and evidence.verified_identity is not None)
        else getattr(cfg, "reused_identity", None)
    )
    expected_reused_prof = (
        evidence.reused_verify_profile
        if (evidence is not None and evidence.reused_verify_profile is not None)
        else getattr(cfg, "reused_verify_profile", None)
    )
    if skip_local:
        pending_escalation = runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        )
        attested_vprof = runtime.resolve_verify_profile(
            spec,
            stage=cfg.stage,
            verified_identity=reused_identity,
            forced_verify_profile=pre_forced_profile,
        )
        reused_mismatch = (
            expected_reused_prof is not None and attested_vprof != expected_reused_prof
        )
        if pending_escalation or reused_mismatch:
            reason = (
                f"Stale reused verification rejected for {spec.id}: verify profile escalated "
                "or pending set_verify_profile intent requires fresh verification."
            )
            return (
                "paused",
                runtime.pause_cb(spec, run, reason, handoff_stage=cfg.handoff_stage),
                current_pr,
                "",
            )
        cmd_res = CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=0)
    else:
        recheck = runtime.sandbox.check_path_boundaries(
            worktree_path,
            base_sha,
            eval_spec,
            grant=run.boundary_approval,
            expected_head_sha=head_sha,
            spec_sha=effective_spec_sha,
        )
        if not recheck.passed:
            return (
                "paused",
                runtime.pause_path(
                    spec,
                    run,
                    recheck.reason,
                    handoff_stage=cfg.handoff_stage,
                    boundary_check=recheck,
                    spec_sha=effective_spec_sha,
                ),
                current_pr,
                "",
            )
        trial = None
        if spec.is_promotion and cfg.verify_with_trial_merge:
            target_sha = runtime.resolve_target_branch_sha(spec.target_branch)
            audited = runtime.audit_promotion(spec, run, target_sha, stop_event=stop_event)
            if isinstance(audited, RunRecord):
                return "paused", audited, current_pr, ""
            if isinstance(audited, MergeConflictInfo):
                runtime.store.append_event(
                    "run.merge_conflict_detected",
                    audited.reason,
                    spec_id=spec.id,
                    run_id=run.id,
                    payload={
                        "pr_number": current_pr.number if current_pr is not None else run.pr_number,
                        "target_branch": audited.target_branch,
                        "target_sha": audited.target_sha,
                        "head_sha": audited.head_sha,
                        "conflict_files": list(audited.conflict_files),
                    },
                )
                return "conflict", run, current_pr, ""
            trial = audited
            status_target_sha = trial.target_sha
        verify_step = runtime.record_step(
            run.id,
            round_num,
            StepKind.VERIFY,
            StepStatus.RUNNING,
            f"Executing verify_cmd: {verify_cmd}",
            finished=False,
            duration_measured=False,
        )
        if is_pushed:
            runtime.safe_publish_commit_status(
                head_sha,
                "pending",
                description=f"Running local verification ({verify_cmd})",
                target_branch=spec.target_branch,
                target_sha=status_target_sha,
                profile_name=verify_profile_name,
                spec_id=spec.id,
                run_id=run.id,
            )
        verify_t0 = time.monotonic()
        verify_timeout_sec = verify_plan.timeout_sec
        try:
            if trial is not None:
                verify_ctx = runtime.build_verify_context(
                    spec,
                    base_sha=trial.target_sha,
                    target_sha=trial.target_sha,
                    head_sha=trial.head_sha,
                    verify_stage="merge_trial",
                    forced_verify_profile=pre_forced_profile,
                )
                trial_arg: str | Sequence[str] = (
                    verify_commands[0] if len(verify_commands) == 1 else verify_commands
                )
                cmd_res = runtime.verify_merge_trial(
                    trial,
                    trial_arg,
                    stop_event=stop_event,
                    verify_context=verify_ctx,
                    timeout_sec=verify_timeout_sec,
                )
            elif cfg.verify_with_trial_merge:
                resolved_target_sha = runtime.resolve_verify_target_sha(spec.target_branch)
                verify_ctx = runtime.build_verify_context(
                    spec,
                    base_sha=base_sha,
                    target_sha=resolved_target_sha,
                    head_sha=head_sha,
                    verify_stage="merge_trial",
                    forced_verify_profile=pre_forced_profile,
                )
                cmd_res = run_verify_commands_supervised(
                    verify_commands,
                    run_one=lambda cmd, step_timeout: call_with_optional_stop_event(
                        runtime.sandbox.run_verify_with_trial_merge,
                        worktree_path,
                        spec.target_branch,
                        cmd,
                        stop_event=stop_event,
                        verify_context=verify_ctx,
                        timeout_sec=step_timeout,
                    ),
                    timeout_sec=verify_timeout_sec,
                    stop_event=stop_event,
                    display_command=verify_cmd,
                )
            else:
                exec_stage = "promotion" if spec.is_promotion else cfg.stage
                resolved_target_sha = runtime.resolve_verify_target_sha(spec.target_branch)
                verify_ctx = runtime.build_verify_context(
                    spec,
                    base_sha=base_sha,
                    target_sha=resolved_target_sha,
                    head_sha=head_sha,
                    verify_stage=exec_stage,
                    forced_verify_profile=pre_forced_profile,
                )
                cmd_res = run_verify_commands_supervised(
                    verify_commands,
                    run_one=lambda cmd, step_timeout: call_with_optional_stop_event(
                        runtime.sandbox.run_verify,
                        worktree_path,
                        cmd,
                        stop_event=stop_event,
                        verify_context=verify_ctx,
                        timeout_sec=step_timeout,
                    ),
                    timeout_sec=verify_timeout_sec,
                    stop_event=stop_event,
                    display_command=verify_cmd,
                )
        except (WorkspaceError, OSError, ValueError) as exc:
            cmd_res = verify_infra_error(
                verify_cmd, redact_text(str(exc)), elapsed_ms_since(verify_t0)
            )
        local_exit_code = cmd_res.exit_code

        post_forced_profile = runtime.get_forced_verify_profile(spec.id)
        pending_profile_intent = runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        )
        if post_forced_profile != pre_forced_profile or pending_profile_intent:
            step_duration_ms = (
                cmd_res.duration_ms if cmd_res.duration_ms > 0 else elapsed_ms_since(verify_t0)
            )
            escalated_label = post_forced_profile or "pending"
            stale_reason = (
                f"Stale in-flight verification rejected for {spec.id}: verify profile escalated "
                f"during verification ({pre_forced_profile or 'default'} -> {escalated_label}); "
                "re-verification under the escalated profile is required."
            )
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.FAILED,
                    stale_reason,
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                    outcome_code=StepOutcomeCode.INTERRUPTED_RECOVERY.value,
                    local_exit_code=local_exit_code,
                    duration_measured=True,
                )
            run = runtime.store.update_run(
                run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
            )
            paused = runtime.pause_cb(
                spec,
                run,
                stale_reason,
                handoff_stage=cfg.handoff_stage,
                error_excerpt=stale_reason,
            )
            return "paused", paused, current_pr, ""

    step_duration_ms = (
        cmd_res.duration_ms if cmd_res.duration_ms > 0 else elapsed_ms_since(verify_t0)
    )
    transient_failure = extract_transient_verify_failure(cmd_res)
    if transient_failure is not None:
        transient_tag = (
            f"transient verification infra failure "
            f"({transient_failure.reason_code}, "
            f"attempts={transient_failure.attempts}/{transient_failure.max_attempts})"
        )
        local_fail = _format_local_verify_failure(cmd_res)
        failure_excerpt = f"[{transient_tag}]\n{local_fail}"
        step_summary = (
            f"Local verification failed due to {transient_tag} (exit={cmd_res.exit_code})"
        )
        if verify_step is not None:
            runtime.finish_step(
                verify_step,
                StepStatus.FAILED,
                step_summary,
                duration_ms=step_duration_ms,
                output_excerpt=_excerpt(failure_excerpt),
                outcome_code=StepOutcomeCode.VERIFY_TRANSIENT_INFRA.value,
                local_exit_code=local_exit_code,
                duration_measured=True,
            )
        else:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.VERIFY,
                StepStatus.FAILED,
                step_summary,
                duration_ms=step_duration_ms,
                output_excerpt=_excerpt(failure_excerpt),
                outcome_code=StepOutcomeCode.VERIFY_TRANSIENT_INFRA.value,
                local_exit_code=local_exit_code,
                duration_measured=True,
            )
        run = runtime.store.update_run(
            run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
        )
        if is_pushed:
            runtime.safe_publish_commit_status(
                head_sha,
                "failure",
                description=f"Local verification infra failure ({transient_failure.reason_code})",
                target_branch=spec.target_branch,
                target_sha=status_target_sha,
                profile_name=verify_profile_name,
                spec_id=spec.id,
                run_id=run.id,
            )
        pause_reason = (
            f"Verification paused due to {transient_tag} ({verify_cmd}); Auto-Fix skipped."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            pause_reason,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=failure_excerpt,
        )
        return "paused", paused, current_pr, ""

    verify_timeout_reason = extract_verify_timeout_reason(cmd_res)
    if verify_timeout_reason is not None:
        timeout_tag = format_verify_timeout_tag(verify_timeout_reason)
        local_fail = _format_local_verify_failure(cmd_res)
        failure_excerpt = f"[{timeout_tag}]\n{local_fail}"
        step_summary = (
            f"Local verification timed out ({verify_timeout_reason}: {timeout_tag}, "
            f"exit={cmd_res.exit_code})"
        )
        if verify_step is not None:
            runtime.finish_step(
                verify_step,
                StepStatus.FAILED,
                step_summary,
                duration_ms=step_duration_ms,
                output_excerpt=_excerpt(failure_excerpt),
                outcome_code=StepOutcomeCode.VERIFY_TIMEOUT.value,
                local_exit_code=local_exit_code,
                duration_measured=True,
            )
        else:
            runtime.record_step(
                run.id,
                round_num,
                StepKind.VERIFY,
                StepStatus.FAILED,
                step_summary,
                duration_ms=step_duration_ms,
                output_excerpt=_excerpt(failure_excerpt),
                outcome_code=StepOutcomeCode.VERIFY_TIMEOUT.value,
                local_exit_code=local_exit_code,
                duration_measured=True,
            )
        run = runtime.store.update_run(
            run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
        )
        if is_pushed:
            runtime.safe_publish_commit_status(
                head_sha,
                "failure",
                description=f"Local verification timed out ({verify_timeout_reason})",
                target_branch=spec.target_branch,
                target_sha=status_target_sha,
                profile_name=verify_profile_name,
                spec_id=spec.id,
                run_id=run.id,
            )
        pause_reason = f"Verification paused due to {timeout_tag} ({verify_cmd}); Auto-Fix skipped."
        paused = runtime.pause_cb(
            spec,
            run,
            pause_reason,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=failure_excerpt,
        )
        return "paused", paused, current_pr, ""

    sync_deferred = bool(getattr(cfg, "sync_pr_after_local_checks", False))
    needs_post_local_sync = (
        sync_deferred and cfg.sync_pr and (current_pr is None or current_pr.head_sha != head_sha)
    ) or (not cfg.sync_pr and cfg.check_remote_ci and current_pr is None)
    if needs_post_local_sync and cmd_res.succeeded:
        if stop_event is not None and stop_event.is_set():
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED,
                    f"Local verification passed ({verify_cmd}); shutdown before push",
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                    outcome_code=StepOutcomeCode.PASSED.value,
                    local_exit_code=local_exit_code,
                    duration_measured=True,
                )
            msg = f"Graceful shutdown requested before pushing {spec.id} ({head_sha[:8]})."
            return (
                "paused",
                runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage),
                current_pr,
                "",
            )
        if lease_err := check_run_lease_valid(runtime, run):
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED,
                    f"Local verification passed ({verify_cmd}); lease lost before push",
                    duration_ms=step_duration_ms,
                    outcome_code=StepOutcomeCode.PASSED.value,
                    local_exit_code=local_exit_code,
                    duration_measured=True,
                )
            db_run = runtime.store.get_run(run.id)
            if db_run is not None and not db_run.phase.is_transient:
                return "paused", db_run, current_pr, ""
            return (
                "paused",
                runtime.pause_cb(
                    spec, run, f"Refusing push: {lease_err}", handoff_stage=cfg.handoff_stage
                ),
                current_pr,
                "",
            )
        pr_ok, current_pr, run = sync_pr_for_round(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            spec_sha=effective_spec_sha,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=last_diff,
            changed_files=changed_files,
            round_num=round_num,
            cfg=cfg,
            coding_notes=coding_notes,
            pause_on_conflict=False,
        )
        if not pr_ok:
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.PASSED,
                    f"Local verification passed ({verify_cmd})",
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                    outcome_code=StepOutcomeCode.PASSED.value,
                    local_exit_code=local_exit_code,
                    duration_measured=True,
                )
            run = runtime.store.update_run(
                run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
            )
            if current_pr is not None and not current_pr.mergeable:
                return "conflict", run, current_pr, ""
            return "paused", run, current_pr, ""
        is_pushed = True
        if evidence is not None:
            evidence.pushed_head_sha = head_sha

    if is_pushed:
        pre_status_forced = runtime.get_forced_verify_profile(spec.id)
        pre_status_pending = runtime.store.has_pending_control_intent(
            spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
        )
        if pre_status_forced != pre_forced_profile or pre_status_pending:
            escalated_label = pre_status_forced or "pending"
            stale_reason = (
                f"Stale verification rejected for {spec.id}: verify profile escalated "
                f"before status publication ({pre_forced_profile or 'default'} -> "
                f"{escalated_label}); re-verification under the escalated profile is required."
            )
            if verify_step is not None:
                runtime.finish_step(
                    verify_step,
                    StepStatus.FAILED,
                    stale_reason,
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                    outcome_code=StepOutcomeCode.INTERRUPTED_RECOVERY.value,
                    local_exit_code=local_exit_code,
                    duration_measured=True,
                )
            run = runtime.store.update_run(
                run.model_copy(update={"verify_ms": run.verify_ms + cmd_res.duration_ms})
            )
            paused = runtime.pause_cb(
                spec,
                run,
                stale_reason,
                handoff_stage=cfg.handoff_stage,
                error_excerpt=stale_reason,
            )
            return "paused", paused, current_pr, ""
        status_state = "success" if cmd_res.succeeded else "failure"
        status_detail = (
            f"Local verification passed ({verify_cmd})"
            if cmd_res.succeeded
            else f"Local verification failed (exit={cmd_res.exit_code})"
        )
        runtime.safe_publish_commit_status(
            head_sha,
            status_state,
            description=status_detail,
            target_branch=spec.target_branch,
            target_sha=status_target_sha,
            profile_name=verify_profile_name,
            spec_id=spec.id,
            run_id=run.id,
        )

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
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(cmd_res.combined_output),
                    outcome_code=(
                        StepOutcomeCode.PASSED.value
                        if cmd_res.succeeded
                        else StepOutcomeCode.VERIFY_FAILED.value
                    ),
                    local_exit_code=local_exit_code,
                    duration_measured=True,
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
                    duration_ms=step_duration_ms,
                    outcome_code=StepOutcomeCode.PASSED.value,
                    local_exit_code=local_exit_code,
                    remote_checks_status=refreshed_pr.checks_status,
                    duration_measured=True,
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
    remote_checks_status = (
        refreshed_pr.checks_status if (refreshed_pr is not None and cfg.check_remote_ci) else None
    )
    verify_outcome = (
        StepOutcomeCode.PASSED.value if verify_ok else StepOutcomeCode.VERIFY_FAILED.value
    )
    if verify_step is not None:
        runtime.finish_step(
            verify_step,
            StepStatus.PASSED if verify_ok else StepStatus.FAILED,
            verify_summary,
            duration_ms=step_duration_ms,
            output_excerpt=_excerpt(failure_log if not verify_ok else cmd_res.combined_output),
            outcome_code=verify_outcome,
            local_exit_code=local_exit_code,
            remote_checks_status=remote_checks_status,
            duration_measured=True,
        )
    elif not verify_ok:
        runtime.record_step(
            run.id,
            round_num,
            StepKind.VERIFY,
            StepStatus.FAILED,
            verify_summary,
            duration_ms=elapsed_ms_since(verify_t0),
            output_excerpt=_excerpt(failure_log),
            outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            local_exit_code=local_exit_code,
            remote_checks_status=remote_checks_status,
            duration_measured=True,
        )

    synced_pr = refreshed_pr is not None and (
        not refreshed_pr.head_sha or refreshed_pr.head_sha == head_sha
    )
    updates: dict[str, Any] = {"verify_ms": run.verify_ms + cmd_res.duration_ms}
    if refreshed_pr is not None:
        updates.update(
            pr_number=refreshed_pr.number,
            pr_url=refreshed_pr.url,
            pr_approved=refreshed_pr.approved if synced_pr else False,
        )
    run = runtime.store.update_run(run.model_copy(update=updates))

    # Never swallow real verify_cmd or same-SHA CI failures behind a conflict signal.
    if not verify_ok:
        return "failed", run, refreshed_pr, failure_log

    if synced_pr and refreshed_pr is not None and not refreshed_pr.mergeable:
        runtime.store.append_event(
            "run.merge_conflict_detected",
            f"PR #{refreshed_pr.number} reports a merge conflict with {spec.target_branch}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={
                "pr_number": refreshed_pr.number,
                "target_branch": spec.target_branch,
                "head_sha": head_sha,
            },
        )
        return "conflict", run, refreshed_pr, ""
    post_ci_forced = runtime.get_forced_verify_profile(spec.id)
    post_ci_pending = runtime.store.has_pending_control_intent(
        spec.id, (ControlIntentKind.SET_VERIFY_PROFILE,)
    )
    if post_ci_forced != pre_forced_profile or post_ci_pending:
        escalated_label = post_ci_forced or "pending"
        stale_reason = (
            f"Stale verification rejected for {spec.id}: verify profile escalated "
            f"before verification completion ({pre_forced_profile or 'default'} -> "
            f"{escalated_label}); re-verification under the escalated profile is required."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            stale_reason,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=stale_reason,
        )
        return "paused", paused, refreshed_pr, ""

    if evidence is not None and not skip_local:
        evidence.verified_identity = getattr(cmd_res, "runtime_identity", None)
    eff_verified_identity = (
        reused_identity if skip_local else getattr(cmd_res, "runtime_identity", None)
    )
    try:
        recorded_vprof = runtime.resolve_verify_profile(
            spec,
            stage=cfg.stage,
            verified_identity=eff_verified_identity,
            forced_verify_profile=pre_forced_profile,
        )
    except VerifyProfileError as exc:
        paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
        return "paused", paused, refreshed_pr, ""
    runtime.record_last_verified_profile(run.id, head_sha, recorded_vprof)
    return "passed", run, refreshed_pr, ""


def execute_fast_verify(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    fast_verify_cmd: str,
    cfg: Any,
    spec_sha: str | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord, str]:
    """Run opt-in pre-review `fast_verify_cmd` inside the worktree without writing `verified_runs`.

    Records a `StepKind.VERIFY` timeline step and updates `verify_ms`, but never substitutes
    for authoritative post-review `verify_cmd`, `trial_merge`, or Remote CI.
    """
    run = runtime.set_run_phase(run, RunPhase.VERIFYING)
    effective_spec_sha = spec_sha or compute_spec_sha(spec)
    recheck = runtime.sandbox.check_path_boundaries(
        worktree_path,
        base_sha,
        eval_spec,
        grant=run.boundary_approval,
        expected_head_sha=head_sha,
        spec_sha=effective_spec_sha,
    )
    if not recheck.passed:
        return (
            "paused",
            runtime.pause_path(
                spec,
                run,
                recheck.reason,
                handoff_stage=cfg.handoff_stage,
                boundary_check=recheck,
                spec_sha=effective_spec_sha,
            ),
            "",
        )

    safe_cmd = redact_text(fast_verify_cmd)
    verify_step = runtime.record_step(
        run.id,
        round_num,
        StepKind.VERIFY,
        StepStatus.RUNNING,
        f"Executing fast_verify_cmd: {safe_cmd}",
        finished=False,
        duration_measured=False,
    )
    verify_t0 = time.monotonic()
    exec_stage = "promotion" if spec.is_promotion else cfg.stage
    resolved_target_sha = runtime.resolve_verify_target_sha(spec.target_branch)
    try:
        verify_ctx = runtime.build_verify_context(
            spec,
            base_sha=base_sha,
            target_sha=resolved_target_sha,
            head_sha=head_sha,
            verify_stage=exec_stage,
        )
        verify_timeout_sec = runtime.resolve_verify_timeout_sec(spec)
    except VerifyProfileError as exc:
        runtime.finish_step(
            verify_step,
            StepStatus.FAILED,
            str(exc),
            duration_ms=elapsed_ms_since(verify_t0),
            output_excerpt=_excerpt(str(exc)),
            outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            duration_measured=True,
        )
        return (
            "paused",
            runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage),
            "",
        )
    try:
        cmd_res = call_with_optional_stop_event(
            runtime.sandbox.run_verify,
            worktree_path,
            fast_verify_cmd,
            stop_event=stop_event,
            verify_context=verify_ctx,
            timeout_sec=verify_timeout_sec,
        )
    except (WorkspaceError, OSError, ValueError) as exc:
        cmd_res = verify_infra_error(
            fast_verify_cmd, redact_text(str(exc)), elapsed_ms_since(verify_t0)
        )
    step_duration_ms = (
        cmd_res.duration_ms if cmd_res.duration_ms > 0 else elapsed_ms_since(verify_t0)
    )

    transient_failure = extract_transient_verify_failure(cmd_res)
    if transient_failure is not None:
        transient_tag = (
            f"transient verification infra failure "
            f"({transient_failure.reason_code}, "
            f"attempts={transient_failure.attempts}/{transient_failure.max_attempts})"
        )
        local_fail = _format_fast_verify_failure(cmd_res)
        failure_excerpt = f"[{transient_tag}]\n{local_fail}"
        step_summary = (
            f"Fast pre-review verification failed due to {transient_tag} (exit={cmd_res.exit_code})"
        )
        runtime.finish_step(
            verify_step,
            StepStatus.FAILED,
            step_summary,
            duration_ms=step_duration_ms,
            output_excerpt=_excerpt(failure_excerpt),
            outcome_code=StepOutcomeCode.VERIFY_TRANSIENT_INFRA.value,
            local_exit_code=cmd_res.exit_code,
            duration_measured=True,
        )
        run = runtime.store.update_run(
            run.model_copy(update={"verify_ms": run.verify_ms + step_duration_ms})
        )
        pause_reason = (
            f"Fast pre-review verification paused due to {transient_tag} "
            f"({safe_cmd}); Auto-Fix skipped."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            pause_reason,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=failure_excerpt,
        )
        return "paused", paused, ""

    verify_timeout_reason = extract_verify_timeout_reason(cmd_res)
    if verify_timeout_reason is not None:
        timeout_tag = format_verify_timeout_tag(verify_timeout_reason)
        local_fail = _format_fast_verify_failure(cmd_res)
        failure_excerpt = f"[{timeout_tag}]\n{local_fail}"
        step_summary = (
            f"Fast pre-review verification timed out ({verify_timeout_reason}: {timeout_tag}, "
            f"exit={cmd_res.exit_code})"
        )
        runtime.finish_step(
            verify_step,
            StepStatus.FAILED,
            step_summary,
            duration_ms=step_duration_ms,
            output_excerpt=_excerpt(failure_excerpt),
            outcome_code=StepOutcomeCode.VERIFY_TIMEOUT.value,
            local_exit_code=cmd_res.exit_code,
            duration_measured=True,
        )
        run = runtime.store.update_run(
            run.model_copy(update={"verify_ms": run.verify_ms + step_duration_ms})
        )
        pause_reason = (
            f"Fast pre-review verification paused due to {timeout_tag} "
            f"({safe_cmd}); Auto-Fix skipped."
        )
        paused = runtime.pause_cb(
            spec,
            run,
            pause_reason,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=failure_excerpt,
        )
        return "paused", paused, ""

    run = runtime.store.update_run(
        run.model_copy(update={"verify_ms": run.verify_ms + step_duration_ms})
    )
    if cmd_res.succeeded:
        runtime.finish_step(
            verify_step,
            StepStatus.PASSED,
            f"Fast pre-review verification passed ({safe_cmd})",
            duration_ms=step_duration_ms,
            output_excerpt=_excerpt(cmd_res.combined_output),
            outcome_code=StepOutcomeCode.PASSED.value,
            local_exit_code=cmd_res.exit_code,
            duration_measured=True,
        )
        return "passed", run, ""

    failure_log = _format_fast_verify_failure(cmd_res)
    runtime.finish_step(
        verify_step,
        StepStatus.FAILED,
        f"Fast pre-review verification failed (exit={cmd_res.exit_code})",
        duration_ms=step_duration_ms,
        output_excerpt=_excerpt(failure_log),
        outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
        local_exit_code=cmd_res.exit_code,
        duration_measured=True,
    )
    return "failed", run, failure_log


def _enrich_review_pause_with_anchor_conflicts(
    runtime: EngineRuntime,
    *,
    base_reason: str,
    eval_spec: SpecContract,
    blocking: Sequence[ReviewFinding],
    worktree_path: Path | None,
    base_sha: str | None,
    immutability_guard: Any | None,
) -> tuple[str, dict[str, Any] | None]:
    """Lazily attach bounded, redacted static boundary-anchor conflict diagnostics on pause."""
    try:
        protected_paths = getattr(
            runtime.sandbox, "protected_paths", runtime.config.protected_paths
        )
        boundary_policy = getattr(
            runtime.sandbox, "boundary_policy", runtime.config.boundary_policy
        )
        git_bin = getattr(runtime.sandbox, "git_bin", "git")
        raw_timeout = getattr(runtime.sandbox, "git_timeout_sec", 30.0)
        timeout_sec = (
            min(float(raw_timeout), 30.0) if isinstance(raw_timeout, (int, float)) else 30.0
        )
        guard_rel = getattr(immutability_guard, "relative", None)
        excluded_paths: tuple[str | Path, ...] = (guard_rel,) if guard_rel is not None else ()
        report = analyze_review_boundary_anchor_conflicts(
            findings=blocking,
            eval_spec=eval_spec,
            protected_paths=protected_paths,
            boundary_policy=boundary_policy,
            worktree_path=worktree_path,
            base_sha=base_sha,
            excluded_paths=excluded_paths,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
        )
        if not report.has_conflicts:
            return base_reason, None
        enriched_reason = f"{base_reason} {report.summary}" if report.summary else base_reason
        return enriched_reason, (dict(report.event_payload) if report.event_payload else None)
    except Exception:
        return base_reason, None


def _pause_cb_optional_payload(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    reason: str,
    *,
    handoff_stage: HandoffStage,
    error_excerpt: str,
    extra_event_payload: dict[str, Any] | None = None,
) -> RunRecord:
    if extra_event_payload is not None:
        return runtime.pause_cb(
            spec,
            run,
            reason,
            handoff_stage=handoff_stage,
            error_excerpt=error_excerpt,
            extra_event_payload=extra_event_payload,
        )
    return runtime.pause_cb(
        spec,
        run,
        reason,
        handoff_stage=handoff_stage,
        error_excerpt=error_excerpt,
    )


def handle_review_failure_and_autofix(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    spec_sha: str,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    round_num: int,
    blocking: list[ReviewFinding],
    counts: list[int],
    fingerprints: list[set[str]],
    prior_ledger_closed: list[bool],
    active_lessons: list[Any],
    immutability_guard: Any,
    cfg: Any,
    stop_event: threading.Event | None = None,
) -> tuple[bool, RunRecord, int]:
    """Run review stagnation/budget gate and bounded Auto-Fix; return `(ok, run, next_round)`."""
    paused = check_review_autofix_gate(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        round_num=round_num,
        blocking=blocking,
        counts=counts,
        fingerprints=fingerprints,
        prior_ledger_closed=prior_ledger_closed,
        allow_autofix=cfg.allow_autofix,
        max_autofix_rounds=cfg.max_autofix_rounds,
        stage=cfg.stage,
        handoff_stage=cfg.handoff_stage,
        stop_event=stop_event,
        worktree_path=worktree_path,
        base_sha=base_sha,
        immutability_guard=immutability_guard,
    )
    if paused is not None:
        return False, paused, round_num

    next_round = round_num + 1
    brief = "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
    zero_msg = (
        f"Convergence guard tripped: Auto-Fix round {next_round} made "
        "zero worktree changes after review failure."
    )
    run, cont = execute_autofix_round(
        runtime,
        coding_executor,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        round_num=next_round,
        active_lessons=active_lessons,
        prior_findings=blocking,
        verify_failure_output="",
        guard=immutability_guard,
        cfg=cfg,
        stop_event=stop_event,
        boundary_spec_sha=spec_sha,
        zero_change_msg=zero_msg,
        zero_change_excerpt=brief,
        zero_change_enricher=lambda msg: _enrich_review_pause_with_anchor_conflicts(
            runtime,
            base_reason=msg,
            eval_spec=eval_spec,
            blocking=blocking,
            worktree_path=worktree_path,
            base_sha=base_sha,
            immutability_guard=immutability_guard,
        ),
    )
    return cont, run, next_round


def handle_verify_failure_and_autofix(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    spec_sha: str,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    round_num: int,
    failure_log: str,
    verify_cmd: str,
    zero_change_label: str,
    active_lessons: list[Any],
    immutability_guard: Any,
    cfg: Any,
    stop_event: threading.Event | None = None,
) -> tuple[bool, RunRecord, int]:
    """Run verify budget/shutdown gate and bounded Auto-Fix; return `(ok, run, round)`."""
    paused_verify = check_verify_autofix_gate(
        runtime,
        spec=spec,
        run=run,
        round_num=round_num,
        failure_log=failure_log,
        verify_cmd=verify_cmd,
        allow_autofix=cfg.allow_autofix,
        max_autofix_rounds=cfg.max_autofix_rounds,
        stage=cfg.stage,
        handoff_stage=cfg.handoff_stage,
        stop_event=stop_event,
    )
    if paused_verify is not None:
        return False, paused_verify, round_num

    next_round = round_num + 1
    zero_msg = (
        f"Verify stagnation guard tripped: Auto-Fix round {next_round} made "
        f"zero worktree changes after {zero_change_label} ({verify_cmd})."
    )
    run, ok = execute_autofix_round(
        runtime,
        coding_executor,
        spec=spec,
        eval_spec=eval_spec,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        round_num=next_round,
        active_lessons=active_lessons,
        prior_findings=[],
        verify_failure_output=failure_log,
        guard=immutability_guard,
        cfg=cfg,
        stop_event=stop_event,
        boundary_spec_sha=spec_sha,
        zero_change_msg=zero_msg,
        zero_change_excerpt=failure_log,
    )
    return ok, run, next_round


def run_pre_review_fast_verify(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    spec_sha: str,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    skip_local: bool,
    active_lessons: list[Any],
    immutability_guard: Any,
    cfg: Any,
    stop_event: threading.Event | None = None,
) -> tuple[str, RunRecord, int]:
    """Run opt-in `fast_verify_cmd` before PR sync & Review, routing failures to Auto-Fix."""
    raw_cmd = cfg.fast_verify_cmd
    try:
        fast_cmd = (
            (raw_cmd.strip() or None)
            if raw_cmd is not None
            else runtime.resolve_fast_verify_cmd(spec)
        )
    except VerifyProfileError as exc:
        paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
        return "paused", paused, round_num
    if not fast_cmd or skip_local:
        return "passed", run, round_num

    fv_status, run, failure_log = execute_fast_verify(
        runtime,
        spec=spec,
        eval_spec=eval_spec,
        spec_sha=spec_sha,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=round_num,
        fast_verify_cmd=fast_cmd,
        cfg=cfg,
        stop_event=stop_event,
    )
    if fv_status == "paused":
        return "paused", run, round_num
    if fv_status == "passed":
        return "passed", run, round_num

    ok, run, next_round = handle_verify_failure_and_autofix(
        runtime,
        coding_executor,
        spec=spec,
        eval_spec=eval_spec,
        spec_sha=spec_sha,
        run=run,
        worktree_path=worktree_path,
        base_sha=base_sha,
        round_num=round_num,
        failure_log=failure_log,
        verify_cmd=redact_text(fast_cmd),
        zero_change_label="fast pre-review verification failure",
        active_lessons=active_lessons,
        immutability_guard=immutability_guard,
        cfg=cfg,
        stop_event=stop_event,
    )
    return ("autofixed" if ok else "paused"), run, next_round


def handle_convergence_conflict(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    run: RunRecord,
    pr: PullRequestInfo | None,
    worktree_path: Path,
    head_sha: str,
    round_num: int,
    active_lessons: list[Any],
    immutability_guard: Any,
    cfg: Any,
    stop_event: threading.Event | None,
    base_sha: str = "",
    boundary_spec_resolver: Callable[[str, str], tuple[SpecContract, str]] | None = None,
) -> ConflictResolutionOutcome:
    """Verify host-reported conflict locally and resolve iff verified in-scope and eligible."""
    pr_label = f"PR #{pr.number}" if pr is not None else f"Branch {run.branch_name}"
    if cfg.stage == "dispatch" or not is_conflict_auto_resolve_eligible(
        runtime.config, spec, eval_spec=eval_spec
    ):
        msg = f"{pr_label} has a Git merge conflict with {spec.target_branch}."
        paused = runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage)
        return ConflictResolutionOutcome(
            resolved=False,
            run=paused,
            base_sha=run.base_sha or "",
            head_sha=head_sha,
            reason=msg,
        )

    probe = probe_pinned_conflict(
        runtime,
        target_branch=spec.target_branch,
        head_sha=head_sha,
        fetch=True,
    )
    if probe.status != "conflict":
        detail = (
            "local merge-tree probe returned clean (preserving host mergeability gate)"
            if probe.status == "clean"
            else f"local merge-tree probe error: {probe.error}"
        )
        msg = (
            f"{pr_label} reported unmergeable with {spec.target_branch}, "
            f"but {detail}; pausing without invoking conflict resolver."
        )
        paused = runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage)
        return ConflictResolutionOutcome(
            resolved=False,
            run=paused,
            base_sha=run.base_sha or "",
            head_sha=head_sha,
            reason=msg,
        )

    audit_base = base_sha or run.base_sha or ""
    if spec.is_promotion:
        from forgecruise.engine._promotion_ops import _invalidate_promotion_approvals

        # The fresh probe may have fetched a different target since preflight.
        try:
            history_err = runtime._check_promotion_target_history(
                spec, audit_base, probe.target_sha
            )
        except WorkspaceError as exc:
            history_err = str(exc)
        if history_err is not None:
            paused = runtime.pause_cb(
                spec,
                _invalidate_promotion_approvals(run),
                history_err,
                handoff_stage=cfg.handoff_stage,
            )
            return ConflictResolutionOutcome(
                resolved=False,
                run=paused,
                base_sha=audit_base,
                head_sha=head_sha,
                reason=history_err,
            )

    if isinstance(runtime.host, LocalGitAdapter) and runtime.handoff_enabled():
        try:
            runtime.sync_local_target_branch_from_origin(spec.target_branch)
        except WorkspaceError as exc:
            paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
            return ConflictResolutionOutcome(
                resolved=False,
                run=paused,
                base_sha=run.base_sha or "",
                head_sha=head_sha,
                reason=str(exc),
            )

    live_eval_spec = eval_spec
    if spec.is_promotion and probe.target_sha:
        from forgecruise.engine.promotion import PromotionEnvelope

        try:
            _, live_eval_spec, _ = PromotionEnvelope(runtime).compute_promotion_envelope_and_digest(
                spec,
                source_sha=head_sha,
                target_sha=probe.target_sha,
                audit_base_sha=audit_base,
            )
        except WorkspaceError as exc:
            paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
            return ConflictResolutionOutcome(
                resolved=False,
                run=paused,
                base_sha=run.base_sha or "",
                head_sha=head_sha,
                reason=str(exc),
            )
    elif boundary_spec_resolver is not None:
        try:
            live_eval_spec, _ = boundary_spec_resolver(audit_base, head_sha)
        except WorkspaceError as exc:
            paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
            return ConflictResolutionOutcome(
                resolved=False,
                run=paused,
                base_sha=run.base_sha or "",
                head_sha=head_sha,
                reason=str(exc),
            )
    if (spec.is_promotion or boundary_spec_resolver is not None) and (
        not is_conflict_auto_resolve_eligible(runtime.config, spec, eval_spec=live_eval_spec)
    ):
        msg = f"{pr_label} has a Git merge conflict with {spec.target_branch}."
        paused = runtime.pause_cb(spec, run, msg, handoff_stage=cfg.handoff_stage)
        return ConflictResolutionOutcome(
            resolved=False,
            run=paused,
            base_sha=run.base_sha or "",
            head_sha=head_sha,
            reason=msg,
        )

    return resolve_merge_conflict(
        runtime,
        spec=spec,
        eval_spec=live_eval_spec,
        run=run,
        worktree_path=worktree_path,
        target_sha=probe.target_sha,
        head_sha=head_sha,
        round_num=round_num,
        active_lessons=active_lessons,
        immutability_guard=immutability_guard,
        coding_runner=cfg.coding_runner,
        stage=cfg.stage,
        handoff_stage=cfg.handoff_stage,
        stop_event=stop_event,
    )


def build_post_conflict_convergence_cfg(cfg: Any) -> Any:
    """Return a copy of `ConvergenceConfig` enforcing non-force push after local checks."""
    return type(cfg)(
        **{
            **cfg.__dict__,
            "force_push": False,
            "sync_pr": True,
            "sync_pr_after_local_checks": True,
            "commit_round0": False,
            "skip_initial_local_checks": False,
        }
    )


@dataclass
class ConvergenceSkipState:
    """Split skip flags keeping round-0 full reuse isolated from round>=1 verify-only reuse."""

    skip_fast_verify: bool
    skip_review_and_finalize_audit: bool
    skip_local_verify: bool
    reused_proof: Any | None = None
    verify_only_proof: Any | None = None
    verified_identity: str | None = None
    reused_verify_profile: str | None = None
    pushed_head_sha: str | None = None
    last_probed_conflict_pair: tuple[str, str] | None = None

    @classmethod
    def from_initial(
        cls,
        skip_initial: bool,
        initial_pr: PullRequestInfo | None = None,
    ) -> ConvergenceSkipState:
        pushed = initial_pr.head_sha if (initial_pr is not None and initial_pr.head_sha) else None
        return cls(skip_initial, skip_initial, skip_initial, pushed_head_sha=pushed)

    def clear_all(self) -> None:
        self.skip_fast_verify = False
        self.skip_review_and_finalize_audit = False
        self.skip_local_verify = False
        self.reused_proof = None
        self.verify_only_proof = None
        self.verified_identity = None
        self.reused_verify_profile = None

    def clear_with_push(self) -> None:
        self.clear_all()
        self.pushed_head_sha = None

    def activate_full(self, proof: Any) -> None:
        self.skip_fast_verify = True
        self.skip_review_and_finalize_audit = True
        self.skip_local_verify = True
        self.verified_identity = proof.verified_identity
        self.reused_verify_profile = getattr(proof, "verify_profile", None)
        self.reused_proof = proof
        self.verify_only_proof = None

    def activate_verify_only(self, proof: Any) -> None:
        self.skip_fast_verify = True
        self.skip_review_and_finalize_audit = False
        self.skip_local_verify = False
        self.reused_proof = None
        self.verify_only_proof = proof


def build_drift_restart_convergence_cfg(cfg: Any, *, verify_cmd: str, round_num: int) -> Any:
    """Return a copy of `ConvergenceConfig` forcing a full restart after benign verify drift."""
    return type(cfg)(
        **{
            **cfg.__dict__,
            "verify_cmd": verify_cmd,
            "full_review_round": round_num,
            "skip_initial_local_checks": False,
        }
    )


def consume_dispatch_proof_for_round(
    runtime: EngineRuntime,
    proof: Any,
    spec_ctx: tuple[SpecContract, SpecContract, str],
    candidate: tuple[Path, str, str, int, int],
    run: RunRecord,
    boundary: PathBoundaryCheck,
    cfg: Any,
    council_plan: Any,
    skips: ConvergenceSkipState,
) -> tuple[bool, RunRecord, PathBoundaryCheck]:
    """Consume an in-memory dispatch proof once before Step 2.5 and update `skips`."""
    status, updated_run, updated_boundary, active_proof = proof.consume(
        runtime,
        spec_ctx=spec_ctx,
        candidate=candidate,
        run=run,
        boundary=boundary,
        cfg=cfg,
        council_plan=council_plan,
    )
    if status == "paused":
        return True, updated_run, updated_boundary
    if status == "reuse":
        skips.activate_full(active_proof)
    elif status == "reuse_verify_only":
        skips.activate_verify_only(active_proof)
    return False, updated_run, updated_boundary


def revalidate_verify_only_before_step5(
    runtime: EngineRuntime,
    coding_executor: Any,
    skips: ConvergenceSkipState,
    spec_ctx: tuple[SpecContract, SpecContract, str],
    candidate: tuple[Path, str, str, int, int],
    run: RunRecord,
    boundary: PathBoundaryCheck,
    cfg: Any,
    immutability_guard: Any,
) -> tuple[str, RunRecord, PathBoundaryCheck, str]:
    """Revalidate a pending `verify_only` proof right before Step 5 and update `skips`."""
    head_sha = candidate[2]
    if skips.verify_only_proof is None:
        return "ok", run, boundary, head_sha
    proof, skips.verify_only_proof = skips.verify_only_proof, None
    status, updated_run, updated_boundary, live_head = proof.revalidate_before_verify(
        runtime,
        coding_executor,
        spec_ctx=spec_ctx,
        candidate=candidate,
        run=run,
        boundary=boundary,
        cfg=cfg,
        immutability_guard=immutability_guard,
    )
    if status == "paused":
        return "paused", updated_run, updated_boundary, live_head
    if status == "restart":
        skips.clear_all()
        return "restart", updated_run, updated_boundary, live_head
    skips.verified_identity = proof.verified_identity
    skips.reused_verify_profile = getattr(proof, "verify_profile", None)
    skips.skip_local_verify = True
    return "ok", updated_run, updated_boundary, live_head


def evaluate_pre_round_audit_and_skips(
    runtime: EngineRuntime,
    spec: SpecContract,
    run: RunRecord,
    head_sha: str,
    base_sha: str,
    cfg: Any,
    council_plan: Any,
    skips: ConvergenceSkipState,
) -> RunRecord | None:
    """Run Step-4 pre-round audit guard and update split skip/proof state fail-closed."""
    try:
        paused_audit, skips.skip_review_and_finalize_audit = evaluate_pre_round_audit_guard(
            runtime,
            spec=spec,
            run=run,
            head_sha=head_sha,
            base_sha=base_sha,
            cfg=cfg,
            skip_local=skips.skip_review_and_finalize_audit,
            council_plan=council_plan,
        )
    except VerifyProfileError as exc:
        return runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
    if paused_audit is not None:
        return paused_audit
    if not skips.skip_review_and_finalize_audit:
        skips.reused_proof = None
        if skips.verify_only_proof is None:
            skips.skip_local_verify = False
    return None


def run_step5_verify_with_revalidation(
    runtime: EngineRuntime,
    coding_executor: Any,
    skips: ConvergenceSkipState,
    spec_ctx: tuple[SpecContract, SpecContract, str],
    candidate: tuple[Path, str, str, int, int],
    run: RunRecord,
    boundary: PathBoundaryCheck,
    last_diff: str,
    current_pr: PullRequestInfo | None,
    cfg: Any,
    coding_notes: CodingPrNotes | None,
    immutability_guard: Any,
    stop_event: threading.Event | None,
    head_pushed: bool | None = None,
) -> tuple[str, RunRecord, PathBoundaryCheck, str, PullRequestInfo | None, str]:
    """Run mandatory pre-Step-5 `verify_only` revalidation, then execute Step 5 verify + CI."""
    spec, eval_spec, effective_spec_sha = spec_ctx
    worktree_path, base_sha, head_sha, round_num, _initial_round = candidate
    v_reval, run, boundary, head_sha = revalidate_verify_only_before_step5(
        runtime,
        coding_executor,
        skips,
        spec_ctx,
        candidate,
        run,
        boundary,
        cfg,
        immutability_guard,
    )
    if v_reval in {"paused", "restart"}:
        if v_reval == "restart":
            skips.pushed_head_sha = None
            try:
                runtime.resolve_verify_plan(spec, stage=cfg.stage)
            except VerifyProfileError as exc:
                paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
                return "paused", paused, boundary, head_sha, current_pr, ""
        return v_reval, run, boundary, head_sha, current_pr, ""
    effective_pushed = (
        head_pushed if head_pushed is not None else (skips.pushed_head_sha == head_sha)
    )
    v_status, run, refreshed_pr, failure_log = execute_verify_and_ci(
        runtime,
        evidence=skips,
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
        skip_local=skips.skip_local_verify,
        cfg=cfg,
        coding_notes=coding_notes,
        stop_event=stop_event,
        head_pushed=effective_pushed,
    )
    if refreshed_pr is not None and (
        not refreshed_pr.head_sha or refreshed_pr.head_sha == head_sha
    ):
        skips.pushed_head_sha = head_sha
    return v_status, run, boundary, head_sha, refreshed_pr, failure_log


def check_immutability_and_paths(
    runtime: EngineRuntime,
    coding_executor: Any,
    *,
    spec: SpecContract,
    eval_spec: SpecContract,
    effective_spec_sha: str,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    round_num: int,
    initial_round: int,
    first_iter: bool,
    skip_next_commit: bool,
    prev_head_sha: str | None,
    immutability_guard: Any,
    cfg: Any,
    boundary_spec_resolver: Callable[[str, str], tuple[SpecContract, str]] | None = None,
    boundary_spec_sha_resolver: Callable[[str, str], str] | None = None,
) -> tuple[bool, RunRecord, PathBoundaryCheck | None, str]:
    """Run `SpecImmutabilityGuard` + path boundary check before committing or pushing."""
    guard_detail = immutability_guard.check_and_restore_detail()
    if guard_detail is not None:
        violation, nw_reason = guard_detail
        return (
            False,
            coding_executor.trip_path_violation(
                spec,
                run,
                round_num,
                violation,
                cfg.handoff_stage,
                nonwaivable_reason=nw_reason,
                spec_sha=effective_spec_sha,
            ),
            None,
            head_sha,
        )
    return evaluate_round_path_boundary(
        runtime,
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
        skip_next_commit=skip_next_commit,
        prev_head_sha=prev_head_sha,
        cfg=cfg,
        boundary_spec_resolver=boundary_spec_resolver,
        boundary_spec_sha_resolver=boundary_spec_sha_resolver,
    )


def commit_round_changes(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    worktree_path: Path,
    round_num: int,
    initial_round: int,
    first_iter: bool,
    skip_next_commit: bool,
    cfg: Any,
) -> str:
    """Commit worktree edits when required for this round, or return existing HEAD SHA."""
    if not skip_next_commit and ((round_num > initial_round) or (first_iter and cfg.commit_round0)):
        fix_msg = (
            f"fix: address {cfg.commit_scope} review and verification feedback (round {round_num})"
        )
        msg = f"{spec.kind.value}: {spec.title} ({spec.id})" if round_num == 0 else fix_msg
        return runtime.sandbox.commit_all(worktree_path, msg)
    return runtime.sandbox.get_head_sha(worktree_path)


def commit_and_check_stagnation(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    run: RunRecord,
    worktree_path: Path,
    round_num: int,
    initial_round: int,
    first_iter: bool,
    skip_next_commit: bool,
    seen_tree_oids: dict[str, int],
    last_committed_tree_oid: str | None,
    cfg: Any,
) -> tuple[str, RunRecord | None, str]:
    """Commit when required, run tree-OID anti-stagnation guard, and persist tree OID."""
    head_sha = commit_round_changes(
        runtime,
        spec=spec,
        worktree_path=worktree_path,
        round_num=round_num,
        initial_round=initial_round,
        first_iter=first_iter,
        skip_next_commit=skip_next_commit,
        cfg=cfg,
    )
    if skip_next_commit:
        tree_oid = runtime.sandbox.get_tree_oid(worktree_path, "HEAD")
        seen_tree_oids[tree_oid] = round_num
        runtime.store.record_reviewed_tree_oid(run.id, tree_oid, round_num)
        return head_sha, None, tree_oid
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
    if paused_tree is None:
        runtime.store.record_reviewed_tree_oid(run.id, tree_oid, round_num)
    return head_sha, paused_tree, tree_oid


def sync_existing_pr_metadata(
    runtime: EngineRuntime,
    run: RunRecord,
    current_pr: PullRequestInfo,
    head_sha: str,
) -> RunRecord:
    """Update run PR metadata without backfilling `pr_approved` from a lagging `head_sha`."""
    pr_synced = not current_pr.head_sha or current_pr.head_sha == head_sha
    eff_approved = current_pr.approved if pr_synced else False
    if (run.pr_number, run.pr_url, run.pr_approved) != (
        current_pr.number,
        current_pr.url,
        eff_approved,
    ):
        return runtime.store.update_run(
            run.model_copy(
                update={
                    "pr_number": current_pr.number,
                    "pr_url": current_pr.url,
                    "pr_approved": eff_approved,
                }
            )
        )
    return run


def sync_pr_pre_review_step(
    runtime: EngineRuntime,
    *,
    spec: SpecContract,
    eval_spec: SpecContract | None = None,
    spec_sha: str | None = None,
    run: RunRecord,
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    last_diff: str,
    changed_files: Sequence[str],
    round_num: int,
    current_pr: PullRequestInfo | None,
    cfg: Any,
    coding_notes: CodingPrNotes | None,
    cov_warns: Any,
    skips: ConvergenceSkipState | None = None,
) -> tuple[str, PullRequestInfo | None, RunRecord]:
    """Run pre-review PR sync or metadata refresh; return `('ok'|'conflict'|'failed', pr, run)`."""
    if cfg.sync_pr_after_local_checks:
        return "ok", current_pr, run
    active_pr = current_pr
    if cfg.sync_pr and (current_pr is None or current_pr.head_sha != head_sha):
        pr_ok, synced_pr, run = sync_pr_for_round(
            runtime,
            spec=spec,
            eval_spec=eval_spec,
            spec_sha=spec_sha,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            diff_text=last_diff,
            changed_files=changed_files,
            round_num=round_num,
            cfg=cfg,
            coding_notes=coding_notes,
            pause_on_conflict=(cfg.stage == "dispatch"),
        )
        if not pr_ok:
            if synced_pr is not None and not synced_pr.mergeable:
                return "conflict", synced_pr, run
            return "failed", synced_pr, run
        if skips is not None and synced_pr is not None:
            skips.pushed_head_sha = head_sha
        cov_warns.flush(synced_pr)
        active_pr = synced_pr
    elif current_pr is not None:
        if skips is not None and cfg.sync_pr:
            skips.pushed_head_sha = head_sha
        run = sync_existing_pr_metadata(runtime, run, current_pr, head_sha)
        active_pr = current_pr

    pr_head_matches = active_pr is not None and (
        not active_pr.head_sha or active_pr.head_sha == head_sha
    )
    if cfg.stage != "dispatch" and pr_head_matches and active_pr is not None:
        if not active_pr.mergeable:
            runtime.store.append_event(
                "run.merge_conflict_detected",
                f"PR #{active_pr.number} reports a merge conflict with {spec.target_branch}.",
                spec_id=spec.id,
                run_id=run.id,
                payload={
                    "pr_number": active_pr.number,
                    "target_branch": spec.target_branch,
                    "head_sha": head_sha,
                },
            )
            return "conflict", active_pr, run
        if is_conflict_auto_resolve_eligible(runtime.config, spec, eval_spec=eval_spec):
            try:
                target_sha = (
                    runtime.sandbox.resolve_branch_sha(spec.target_branch)
                    if runtime.handoff_enabled()
                    else runtime.resolve_target_branch_sha(spec.target_branch)
                )
            except WorkspaceError:
                target_sha = ""
            if target_sha:
                probe_key = (target_sha, head_sha)
                if skips is None or skips.last_probed_conflict_pair != probe_key:
                    probe = runtime.sandbox.probe_merge_tree(target_sha, head_sha)
                    if probe.status == "clean" and skips is not None:
                        skips.last_probed_conflict_pair = probe_key
                    elif probe.status == "conflict":
                        if skips is not None:
                            skips.last_probed_conflict_pair = probe_key
                        runtime.store.append_event(
                            "run.merge_conflict_detected",
                            (
                                f"Local merge-tree probe detected a merge conflict for "
                                f"PR #{active_pr.number} against {spec.target_branch!r} "
                                f"({target_sha[:8]})."
                            ),
                            spec_id=spec.id,
                            run_id=run.id,
                            payload={
                                "pr_number": active_pr.number,
                                "target_branch": spec.target_branch,
                                "target_sha": target_sha,
                                "head_sha": head_sha,
                                "conflict_files": list(probe.conflict_files),
                            },
                        )
                        return "conflict", active_pr, run
    return "ok", active_pr, run


AUTOFIX_ROUND_ARG_NAMES = (
    "spec",
    "eval_spec",
    "run",
    "worktree_path",
    "base_sha",
    "round_num",
    "active_lessons",
    "prior_findings",
    "verify_failure_output",
    "guard",
    "cfg",
    "stop_event",
)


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
    boundary_spec_sha: str | None = None,
    zero_change_msg: str | None = None,
    zero_change_excerpt: str = "",
    zero_change_enricher: Callable[[str], tuple[str, dict[str, Any] | None]] | None = None,
) -> tuple[RunRecord, bool]:
    """Run one Auto-Fix round with optional before/after worktree snapshot stagnation guard."""
    run = runtime.store.update_run(
        run.model_copy(
            update={
                "phase": RunPhase.AUTO_FIXING,
                "autofix_round": round_num,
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
    active_forced = runtime.get_forced_verify_profile(spec.id)
    try:
        runtime.resolve_verify_plan(spec, stage=cfg.stage, forced_verify_profile=active_forced)
    except VerifyProfileError as exc:
        paused = runtime.pause_cb(spec, run, str(exc), handoff_stage=cfg.handoff_stage)
        return paused, False
    before_snap = (
        runtime.sandbox.snapshot_worktree_state(worktree_path)
        if zero_change_msg is not None
        else None
    )
    with scoped_forced_verify_profile(spec.id, active_forced):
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
            boundary_spec_sha=boundary_spec_sha,
            stop_event=stop_event,
        )
    if not ok:
        return run, False
    if (
        before_snap is not None
        and zero_change_msg is not None
        and runtime.sandbox.snapshot_worktree_state(worktree_path) == before_snap
    ):
        pause_msg = zero_change_msg
        extra_payload: dict[str, Any] | None = None
        if zero_change_enricher is not None:
            try:
                pause_msg, extra_payload = zero_change_enricher(zero_change_msg)
            except Exception:
                pause_msg, extra_payload = zero_change_msg, None
        paused = _pause_cb_optional_payload(
            runtime,
            spec,
            run,
            pause_msg,
            handoff_stage=cfg.handoff_stage,
            error_excerpt=zero_change_excerpt or pause_msg,
            extra_event_payload=extra_payload,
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
    resumed_prior_oscillation = (
        round_num > 0
        and current_tree_oid in seen_tree_oids
        and seen_tree_oids[current_tree_oid] < round_num
    )
    if round_num > initial_round or resumed_prior_oscillation:
        if (
            round_num > initial_round
            and last_committed_tree_oid is not None
            and current_tree_oid == last_committed_tree_oid
        ):
            msg = (
                f"Convergence guard tripped: Auto-Fix round {round_num} produced an empty or "
                f"tree-equivalent commit (tree OID {current_tree_oid[:12]} unchanged)."
            )
            return (
                runtime.pause_cb(spec, run, msg, handoff_stage=handoff_stage, error_excerpt=msg),
                current_tree_oid,
            )
        if current_tree_oid in seen_tree_oids and seen_tree_oids[current_tree_oid] < round_num:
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


def _format_circuit_breaker_budget_detail(
    *,
    run: RunRecord,
    stage: str | None,
    handoff_stage: HandoffStage,
    round_num: int,
    allow_autofix: bool,
    max_autofix_rounds: int,
) -> tuple[bool, str]:
    """Return `(autofix_disabled, budget_detail)` for circuit-breaker pause reasons."""
    effective_stage = (stage or "").strip() or handoff_stage.value
    effective_cap = 0 if not allow_autofix else max(0, max_autofix_rounds)
    autofix_disabled = (not allow_autofix) or (effective_cap == 0)
    detail = f"{effective_stage} {round_num}/{effective_cap}"
    run_ceiling = getattr(run, "max_autofix_rounds", None)
    if (
        isinstance(run_ceiling, int)
        and not isinstance(run_ceiling, bool)
        and run_ceiling != effective_cap
    ):
        detail = f"{detail}, run max_autofix_rounds={run_ceiling}"
    return autofix_disabled, detail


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
    stage: str | None = None,
    prior_ledger_closed: list[bool] | None = None,
    eval_spec: SpecContract | None = None,
    worktree_path: Path | None = None,
    base_sha: str | None = None,
    immutability_guard: Any | None = None,
) -> RunRecord | None:
    """Return a paused `RunRecord` if review stagnation/budget/shutdown trips, else `None`."""
    brief = "\n".join(f"- [{f.severity.value}] {f.title}" for f in blocking[:5])
    effective_eval_spec = eval_spec or spec
    ok, reason = evaluate_convergence_progress(
        counts,
        fingerprints,
        round_prior_ledger_closed=prior_ledger_closed,
    )
    if not ok:
        enriched_reason, extra_payload = _enrich_review_pause_with_anchor_conflicts(
            runtime,
            base_reason=reason,
            eval_spec=effective_eval_spec,
            blocking=blocking,
            worktree_path=worktree_path,
            base_sha=base_sha,
            immutability_guard=immutability_guard,
        )
        return _pause_cb_optional_payload(
            runtime,
            spec,
            run,
            enriched_reason,
            handoff_stage=handoff_stage,
            error_excerpt=brief or enriched_reason,
            extra_event_payload=extra_payload,
        )
    if reason:
        runtime.store.append_event(
            "review.convergence_warning",
            reason,
            spec_id=spec.id,
            run_id=run.id,
            payload={"round": round_num, "blocking_counts": list(counts)},
        )
    effective_cap = 0 if not allow_autofix else max(0, max_autofix_rounds)
    if not allow_autofix or round_num >= effective_cap:
        titles = ", ".join(f.title for f in blocking[:3])
        autofix_disabled, budget_detail = _format_circuit_breaker_budget_detail(
            run=run,
            stage=stage,
            handoff_stage=handoff_stage,
            round_num=round_num,
            allow_autofix=allow_autofix,
            max_autofix_rounds=max_autofix_rounds,
        )
        if autofix_disabled:
            reason = (
                f"Circuit breaker tripped: autofix disabled ({budget_detail}); "
                f"unresolved review findings: {titles}"
            )
        else:
            reason = (
                f"Circuit breaker tripped after {round_num} autofix round(s) "
                f"({budget_detail}); unresolved review findings: {titles}"
            )
        enriched_reason, extra_payload = _enrich_review_pause_with_anchor_conflicts(
            runtime,
            base_reason=reason,
            eval_spec=effective_eval_spec,
            blocking=blocking,
            worktree_path=worktree_path,
            base_sha=base_sha,
            immutability_guard=immutability_guard,
        )
        return _pause_cb_optional_payload(
            runtime,
            spec,
            run,
            enriched_reason,
            handoff_stage=handoff_stage,
            error_excerpt=brief or enriched_reason,
            extra_event_payload=extra_payload,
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
    verify_cmd: str,
    allow_autofix: bool,
    max_autofix_rounds: int,
    handoff_stage: HandoffStage,
    stop_event: Any | None,
    stage: str | None = None,
) -> RunRecord | None:
    """Return a paused `RunRecord` if verify budget or shutdown trips, else `None`."""
    effective_cap = 0 if not allow_autofix else max(0, max_autofix_rounds)
    if not allow_autofix or round_num >= effective_cap:
        autofix_disabled, budget_detail = _format_circuit_breaker_budget_detail(
            run=run,
            stage=stage,
            handoff_stage=handoff_stage,
            round_num=round_num,
            allow_autofix=allow_autofix,
            max_autofix_rounds=max_autofix_rounds,
        )
        if autofix_disabled:
            msg = (
                f"Circuit breaker tripped: verification failed with autofix disabled "
                f"({budget_detail}) ({verify_cmd})."
            )
        else:
            msg = (
                f"Circuit breaker tripped: verification failed after {round_num} "
                f"autofix round(s) ({budget_detail}) ({verify_cmd})."
            )
        return runtime.pause_cb(
            spec, run, msg, handoff_stage=handoff_stage, error_excerpt=failure_log
        )
    if stop_event is not None and stop_event.is_set():
        msg = (
            f"Graceful shutdown requested before starting verify Auto-Fix round "
            f"{round_num + 1} for {spec.id}."
        )
        return runtime.pause_cb(
            spec,
            run,
            msg,
            handoff_stage=handoff_stage,
            error_excerpt=failure_log or msg,
        )
    return None
