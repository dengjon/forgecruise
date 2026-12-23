"""Stage 2 verification, CI rollup, trial-merge freshness guard, and protected-branch gate."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from forgecruise.config import MergeFreshnessPolicy
from forgecruise.engine.dispatch import _DispatchMixin
from forgecruise.engine.types import (
    _excerpt,
    _format_local_verify_failure,
    _format_verify_failure,
    _normalize_verify_failure_fingerprint,
    _step_id,
)
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    HandoffStage,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    StepKind,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.workspace import WorkspaceError


@dataclass(slots=True)
class _ConvergeVerifyState:
    """Mutable loop state passed between Converge review and verify/merge-gate phases."""

    run: RunRecord
    base_sha: str
    head_sha: str
    prev_head_sha: str | None
    converge_round: int
    step_round: int
    last_verify_failure_fingerprint: str | None


class _MergeGateMixin(_DispatchMixin):
    """Authoritative verification, CI checks, trial-merge freshness, and PR approval gate."""

    def _run_converge_verify_and_merge_gate(
        self,
        *,
        spec: SpecContract,
        state: _ConvergeVerifyState,
        worktree_path: Path,
        branch_name: str,
        current_pr: PullRequestInfo,
        converge_verify_cmd: str,
        resolved_lessons: list[Lesson],
        original_spec_raw: str,
        handoff_stage: HandoffStage,
        skip_local_review_and_verify: bool,
        has_existing_run: bool,
        stop_event: threading.Event | None,
    ) -> tuple[RunRecord | None, _ConvergeVerifyState]:
        run = state.run
        base_sha = state.base_sha
        head_sha = state.head_sha
        prev_head_sha = state.prev_head_sha
        converge_round = state.converge_round
        step_round = state.step_round
        last_verify_failure_fingerprint = state.last_verify_failure_fingerprint

        # Authoritative Verification + Host CI Check Rollup
        run = self._set_run_phase(run, RunPhase.VERIFYING)
        verify_step: TimelineStep | None = None
        if skip_local_review_and_verify:
            cmd_res = CommandExecutionResult(
                command=converge_verify_cmd,
                exit_code=0,
                stdout="",
                stderr="",
                duration_ms=0,
            )
        else:
            recheck = self.check_worktree_paths(spec, worktree_path, base_sha=base_sha)
            if not recheck.passed:
                finished_run = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
                    reason=recheck.reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=recheck.reason,
                )
                return finished_run, state
            verify_step = self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=step_round,
                    kind=StepKind.VERIFY,
                    status=StepStatus.RUNNING,
                    summary=f"Executing verify_cmd: {converge_verify_cmd}",
                )
            )
            cmd_res = self.verify_worktree(
                spec,
                worktree_path,
                stage="converge",
                verify_cmd=converge_verify_cmd,
            )

        refreshed_pr = (
            self.host.get_pull_request(
                branch_name=branch_name,
                pr_number=current_pr.number,
            )
            or current_pr
        )
        if refreshed_pr.state == PullRequestState.MERGED:
            return (self._record_external_merge(spec, run, refreshed_pr)), state

        verify_ok = (
            cmd_res.succeeded
            and refreshed_pr.checks_status != CheckStatus.FAILED
            and refreshed_pr.mergeable
        )
        remote_ci_log = (
            self._fetch_remote_ci_log(refreshed_pr, fallback_head_sha=head_sha)
            if not verify_ok
            else ""
        )
        failure_log = (
            _format_verify_failure(cmd_res, refreshed_pr, remote_ci_log=remote_ci_log)
            if not verify_ok
            else ""
        )
        checks_val = refreshed_pr.checks_status.value
        verify_summary = (
            f"Verification passed ({converge_verify_cmd}) and host checks {checks_val}"
            if verify_ok
            else f"Verification failed (exit={cmd_res.exit_code}, checks={checks_val})"
        )
        if verify_step is not None:
            self.store.update_step(
                verify_step.model_copy(
                    update={
                        "status": StepStatus.PASSED if verify_ok else StepStatus.FAILED,
                        "summary": verify_summary,
                        "duration_ms": cmd_res.duration_ms,
                        "output_excerpt": _excerpt(
                            failure_log if not verify_ok else cmd_res.combined_output
                        ),
                        "finished_at": utc_now_iso(),
                    }
                )
            )
        elif not verify_ok:
            # Same-host local verify was already green, but remote CI checks failed
            now_ts = utc_now_iso()
            self.store.add_step(
                TimelineStep(
                    id=_step_id(),
                    run_id=run.id,
                    round_num=step_round,
                    kind=StepKind.VERIFY,
                    status=StepStatus.FAILED,
                    summary=verify_summary,
                    duration_ms=0,
                    output_excerpt=_excerpt(failure_log),
                    started_at=now_ts,
                    finished_at=now_ts,
                )
            )

        run = self.store.update_run(
            run.model_copy(
                update={
                    "verify_ms": run.verify_ms + cmd_res.duration_ms,
                    "pr_approved": refreshed_pr.approved,
                }
            )
        )

        if not refreshed_pr.mergeable:
            conflict_msg = (
                f"PR #{refreshed_pr.number} has merge conflicts with {spec.target_branch}."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=conflict_msg,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=conflict_msg,
            )
            return finished_run, state

        if not verify_ok:
            verify_fingerprint = _normalize_verify_failure_fingerprint(failure_log)
            if (
                verify_fingerprint
                and last_verify_failure_fingerprint is not None
                and verify_fingerprint == last_verify_failure_fingerprint
            ):
                reason = (
                    "Verify stagnation guard tripped: identical verification/CI failure "
                    f"repeated across consecutive rounds (round {converge_round}, "
                    f"fingerprint={verify_fingerprint[:12]})."
                )
                finished_run = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(failure_log),
                )
                return finished_run, state
            last_verify_failure_fingerprint = verify_fingerprint or None

            if converge_round >= self.config.max_autofix_rounds:
                reason = (
                    f"Circuit breaker tripped: verification failed after "
                    f"{converge_round} autofix round(s) ({converge_verify_cmd})."
                )
                finished_run = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(failure_log),
                )
                return finished_run, state
            if stop_event is not None and stop_event.is_set():
                shutdown_reason = (
                    f"Graceful shutdown requested before starting verify Auto-Fix round "
                    f"{step_round + 1} for {spec.id}."
                )
                finished_run = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=shutdown_reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(failure_log or shutdown_reason),
                )
                return finished_run, state
            converge_round += 1
            step_round += 1
            before_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
            run, ok = self._execute_autofix_round(
                spec=spec,
                run=run,
                worktree_path=worktree_path,
                base_sha=base_sha,
                round_num=step_round,
                active_lessons=resolved_lessons,
                prior_findings=[],
                verify_failure_output=failure_log,
                original_spec_raw=original_spec_raw,
                runner=self.converge_runner,
                session_ref=run.coding_session_ref,
                handoff_stage=handoff_stage,
                stop_event=stop_event,
            )
            if not ok:
                return (run), state
            after_verify_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
            if after_verify_autofix_snapshot == before_verify_autofix_snapshot:
                reason = (
                    f"Verify stagnation guard tripped: Auto-Fix round {converge_round} made "
                    f"zero worktree changes after verification failure ({converge_verify_cmd})."
                )
                finished_run = self._pause_needs_human(
                    spec=spec,
                    run=run,
                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    reason=reason,
                    suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                    handoff_stage=handoff_stage,
                    error_excerpt=_excerpt(failure_log),
                )
                return finished_run, state
            return None, _ConvergeVerifyState(
                run=run,
                base_sha=base_sha,
                head_sha=head_sha,
                prev_head_sha=prev_head_sha,
                converge_round=converge_round,
                step_round=step_round,
                last_verify_failure_fingerprint=last_verify_failure_fingerprint,
            )

        # All checks & independent review green -> enforce Gate #4 / CI checks gate
        if not self._is_pr_ready_to_merge(spec.target_branch, refreshed_pr):
            if self.config.is_protected_branch(spec.target_branch):
                reason = (
                    f"All checks and AI review passed; awaiting human PR approval on "
                    f"protected branch {spec.target_branch!r} (PR #{refreshed_pr.number})."
                )
                suggested_cli = f"forgecruise pr approve {spec.id}{self._cli_flag}"
            else:
                reason = (
                    f"Waiting for CI checks to pass on {spec.target_branch!r} "
                    f"(PR #{refreshed_pr.number}, checks={refreshed_pr.checks_status.value})."
                )
                suggested_cli = f"forgecruise run once --spec {spec.id}{self._cli_flag}"
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                reason=reason,
                suggested_cli=suggested_cli,
                handoff_stage=handoff_stage,
            )
            return finished_run, state

        # Per-Branch Merge Queue & Pre-Merge Freshness Guard
        self.store.append_event(
            "run.merge_queued",
            f"Queued {spec.id} (PR #{refreshed_pr.number}) for merge into {spec.target_branch!r}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"target_branch": spec.target_branch},
        )

        drift_conflict_reason: str | None = None
        drift_verify_failure: str | None = None
        with self.repo_locks.merge_branch(spec.target_branch):
            current_target_sha = self.sandbox.resolve_branch_sha(spec.target_branch)
            target_unchanged = current_target_sha == base_sha or self.sandbox.is_ancestor(
                current_target_sha, branch_name
            )
            if target_unchanged:
                return (self._complete_merge(spec, run, refreshed_pr)), state

            # Drift path: target_branch moved ahead since base_sha
            try:
                mergeable, conflict_files, _commits_ahead = self.sandbox.check_branch_mergeability(
                    branch_name, spec.target_branch
                )
            except WorkspaceError as exc:
                drift_conflict_reason = (
                    f"Failed to check mergeability for {spec.id} against updated "
                    f"{spec.target_branch!r}: {exc}"
                )
            else:
                if not mergeable:
                    files_text = (
                        ", ".join(conflict_files) if conflict_files else "(unresolved conflicts)"
                    )
                    drift_conflict_reason = (
                        f"Target branch {spec.target_branch!r} advanced with Git merge "
                        f"conflicts for {spec.id} in: {files_text}"
                    )
                elif self.config.merge_freshness_policy == MergeFreshnessPolicy.MERGE_IF_CLEAN:
                    return (self._complete_merge(spec, run, refreshed_pr)), state
                else:
                    # MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
                    drift_verify_step = self.store.add_step(
                        TimelineStep(
                            id=_step_id(),
                            run_id=run.id,
                            round_num=step_round,
                            kind=StepKind.VERIFY,
                            status=StepStatus.RUNNING,
                            summary=(
                                f"Re-verifying via trial-merge with updated "
                                f"{spec.target_branch!r} ({current_target_sha[:8]}): "
                                f"{converge_verify_cmd}"
                            ),
                        )
                    )
                    trial_res = self.sandbox.run_verify_with_trial_merge(
                        worktree_path,
                        spec.target_branch,
                        converge_verify_cmd,
                    )
                    trial_failure_log = (
                        _format_local_verify_failure(trial_res) if not trial_res.succeeded else ""
                    )
                    self.store.update_step(
                        drift_verify_step.model_copy(
                            update={
                                "status": (
                                    StepStatus.PASSED if trial_res.succeeded else StepStatus.FAILED
                                ),
                                "summary": (
                                    f"Trial-merge verification passed against "
                                    f"{spec.target_branch!r} ({current_target_sha[:8]})"
                                    if trial_res.succeeded
                                    else f"Trial-merge verification failed against "
                                    f"{spec.target_branch!r} ({current_target_sha[:8]}, "
                                    f"exit={trial_res.exit_code})"
                                ),
                                "duration_ms": trial_res.duration_ms,
                                "output_excerpt": _excerpt(
                                    trial_failure_log
                                    if not trial_res.succeeded
                                    else trial_res.combined_output
                                ),
                                "finished_at": utc_now_iso(),
                            }
                        )
                    )
                    run = self.store.update_run(
                        run.model_copy(update={"verify_ms": run.verify_ms + trial_res.duration_ms})
                    )
                    self.store.append_event(
                        "run.merge_reverified",
                        (
                            f"Trial-merge verification "
                            f"{'passed' if trial_res.succeeded else 'failed'} for {spec.id} "
                            f"against {spec.target_branch!r} ({current_target_sha[:8]})."
                        ),
                        spec_id=spec.id,
                        run_id=run.id,
                        payload={
                            "target_branch": spec.target_branch,
                            "target_sha": current_target_sha,
                            "passed": trial_res.succeeded,
                        },
                    )
                    if trial_res.succeeded:
                        return (self._complete_merge(spec, run, refreshed_pr)), state
                    drift_verify_failure = trial_failure_log

        # Merge lock released before pausing or running drift Auto-Fix
        if drift_conflict_reason is not None:
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=drift_conflict_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_conflict_reason),
            )
            return finished_run, state

        assert drift_verify_failure is not None
        verify_fingerprint = _normalize_verify_failure_fingerprint(drift_verify_failure)
        if (
            verify_fingerprint
            and last_verify_failure_fingerprint is not None
            and verify_fingerprint == last_verify_failure_fingerprint
        ):
            reason = (
                "Verify stagnation guard tripped: identical trial-merge verification "
                f"failure repeated across consecutive rounds (round {step_round}, "
                f"fingerprint={verify_fingerprint[:12]})."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_verify_failure),
            )
            return finished_run, state
        last_verify_failure_fingerprint = verify_fingerprint or None

        budget_round = step_round if has_existing_run else converge_round
        if budget_round >= self.config.max_autofix_rounds:
            reason = (
                f"Circuit breaker tripped: trial-merge verification against updated "
                f"{spec.target_branch!r} failed after {budget_round} autofix round(s) "
                f"({converge_verify_cmd})."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_verify_failure),
            )
            return finished_run, state

        if stop_event is not None and stop_event.is_set():
            shutdown_reason = (
                f"Graceful shutdown requested before starting drift Auto-Fix round "
                f"{step_round + 1} for {spec.id}."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=shutdown_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_verify_failure or shutdown_reason),
            )
            return finished_run, state

        sync_ok, new_base_sha, new_head_sha = self.sandbox.merge_target_into_worktree(
            worktree_path, spec.target_branch
        )
        if not sync_ok:
            sync_reason = (
                f"Failed to merge updated {spec.target_branch!r} into worktree "
                f"for {spec.id} before drift Auto-Fix."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=sync_reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_verify_failure),
            )
            return finished_run, state

        # Advance BOTH base_sha and prev_head_sha so sibling edits never pollute
        # path boundary checks or Round >= 1 frozen-delta review.
        # Keep persisted `run.head_sha` aligned with the live PR / origin ref until
        # `ensure_pull_request` pushes the Auto-Fix commit so pausing at NEEDS_HUMAN
        # never triggers a false `live_sha != latest.head_sha` auto-resume loop.
        base_sha = new_base_sha
        head_sha = new_head_sha
        prev_head_sha = new_head_sha
        tracked_head_sha = self._resolve_live_pr_head_sha(branch_name, refreshed_pr) or run.head_sha
        run = self.store.update_run(
            run.model_copy(
                update={
                    "base_sha": base_sha,
                    "head_sha": tracked_head_sha,
                }
            )
        )

        converge_round += 1
        step_round += 1
        before_drift_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        run, ok = self._execute_autofix_round(
            spec=spec,
            run=run,
            worktree_path=worktree_path,
            base_sha=base_sha,
            round_num=step_round,
            active_lessons=resolved_lessons,
            prior_findings=[],
            verify_failure_output=drift_verify_failure,
            original_spec_raw=original_spec_raw,
            runner=self.converge_runner,
            session_ref=run.coding_session_ref,
            handoff_stage=handoff_stage,
            stop_event=stop_event,
        )
        if not ok:
            return (run), state
        after_drift_autofix_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_drift_autofix_snapshot == before_drift_autofix_snapshot:
            reason = (
                f"Verify stagnation guard tripped: Auto-Fix round {converge_round} made "
                f"zero worktree changes after trial-merge verification failure "
                f"({converge_verify_cmd})."
            )
            finished_run = self._pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                reason=reason,
                suggested_cli=f"forgecruise run retry {spec.id}{self._cli_flag}",
                handoff_stage=handoff_stage,
                error_excerpt=_excerpt(drift_verify_failure),
            )
            return finished_run, state
        return None, _ConvergeVerifyState(
            run=run,
            base_sha=base_sha,
            head_sha=head_sha,
            prev_head_sha=prev_head_sha,
            converge_round=converge_round,
            step_round=step_round,
            last_verify_failure_fingerprint=last_verify_failure_fingerprint,
        )
