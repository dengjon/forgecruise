"""Single fail-closed `MergeQueue` landing gate shared by Converge, Promotion, poll, and approve."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from forgecruise.engine._conflict_resolve import is_conflict_auto_resolve_eligible
from forgecruise.engine._helpers import (
    VerifyProfileError,
    check_merge_after_prerequisites,
    format_merge_after_hold_reason,
    format_spike_pause,
)
from forgecruise.engine._merge_trial import (
    BranchFreshnessResult,
    MergeConflictInfo,
    evaluate_branch_freshness_in_lock,
    execute_merge_step_in_lock,
    format_trial_merge_pause_reason,
    is_pr_checks_and_approval_ready,
    pause_on_landing_approval_error,
    reserve_merge_or_pause,
    resolve_in_lock_control_gate,
)
from forgecruise.engine._pr_guard import (
    pre_merge_error,
    record_external_merge,
    validate_pr_branch_identity,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    HandoffStage,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.workspace import (
    TransientVerifyFailure,
    WorkspaceError,
    resolve_subprocess_stop_event,
)


@dataclass(frozen=True)
class MergeOutcome:
    """Typed outcome of a `MergeQueue.land()` attempt."""

    run: RunRecord
    merged: bool = False
    drift_verify_failure: str | None = None
    drift_conflict: MergeConflictInfo | None = None
    needs_converge_recheck: bool = False


class MergeQueue:
    """Fail-closed per-branch landing gate enforcing fetch, deps, live SHA, freshness & ordering."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self.runtime = runtime

    def land(
        self,
        spec: SpecContract,
        run: RunRecord,
        pr: PullRequestInfo,
        *,
        worktree_path: Path | None = None,
        base_sha: str | None = None,
        verify_cmd: str | None = None,
        allow_drift_autofix: bool = False,
        round_num: int | None = None,
        handoff_stage: HandoffStage = HandoffStage.CONVERGE,
        pause_on_drift: bool = False,
        stop_event: threading.Event | None = None,
    ) -> MergeOutcome:
        """Land PR: fetch -> deps -> live SHA -> freshness -> cleanup -> merge -> MERGED."""

        self.runtime.require_delivery_spec(spec)
        stop_event = resolve_subprocess_stop_event(stop_event)

        def pause(message: str) -> MergeOutcome:
            paused_run = self.runtime.pause_cb(spec, run, message, handoff_stage=handoff_stage)
            return MergeOutcome(run=paused_run)

        def pause_awaiting(
            message: str,
            *,
            suggested_cli: str,
            extra_payload: dict[str, object] | None = None,
        ) -> MergeOutcome:
            if (
                run.phase == RunPhase.NEEDS_HUMAN
                and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
            ):
                if run.status_reason == message and run.suggested_cli == suggested_cli:
                    return MergeOutcome(run=run)
                updated = self.runtime.store.update_run(
                    run.model_copy(
                        update={"status_reason": message, "suggested_cli": suggested_cli}
                    )
                )
                return MergeOutcome(run=updated)
            paused = self.runtime.pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                reason=message,
                suggested_cli=suggested_cli,
                handoff_stage=handoff_stage,
                extra_event_payload=extra_payload,
            )
            return MergeOutcome(run=paused)

        step_round = run.autofix_round if round_num is None else round_num
        by_id = {item.id: item for item in self.runtime.sync_specs()}
        spec = by_id.get(spec.id, spec)
        self.runtime.require_delivery_spec(spec)

        if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
            return pause(reason)

        if spec.kind == SpecKind.SPIKE:
            spike_reason, spike_cli = format_spike_pause(spec.id, self.runtime.cli_flag)
            return pause_awaiting(
                spike_reason,
                suggested_cli=spike_cli,
                extra_payload={"reason_code": "spike_non_mergeable"},
            )

        if policy_err := self.runtime.branch_policy_error(spec):
            return pause(policy_err)

        if not isinstance(self.runtime.host, LocalGitAdapter) or self.runtime.has_target_origin():
            self.runtime.fetch_target_origin()

        unmet = [
            dep
            for dep in spec.depends_on
            if dep not in by_id or by_id[dep].status != SpecStatus.MERGED
        ]
        if unmet:
            return pause_awaiting(
                f"Refusing to merge {spec.id}: unmet dependencies ({', '.join(unmet)}).",
                suggested_cli=f"forgecruise run once --spec {spec.id}{self.runtime.cli_flag}",
            )

        closed_ma, pending_ma = check_merge_after_prerequisites(spec, by_id)
        if closed_ma or pending_ma:
            ma_reason, ma_payload = format_merge_after_hold_reason(spec.id, closed_ma, pending_ma)
            return pause_awaiting(
                ma_reason,
                suggested_cli=f"forgecruise run once --spec {spec.id}{self.runtime.cli_flag}",
                extra_payload=ma_payload,
            )

        live_pr = self.runtime.safe_get_pull_request(
            branch_name=run.branch_name,
            pr_number=pr.number,
            spec_id=spec.id,
            run_id=run.id,
        )
        if live_pr is None or live_pr.number != pr.number:
            return MergeOutcome(
                run=self.runtime.pause_cb(
                    spec, run, f"Cannot confirm live PR #{pr.number}", handoff_stage=handoff_stage
                )
            )
        if reason := validate_pr_branch_identity(spec, run.branch_name, live_pr):
            return pause(reason)
        if live_pr.state == PullRequestState.MERGED:
            updated = self.record_external_merge(spec, run, live_pr)
            return MergeOutcome(run=updated, merged=updated.phase == RunPhase.MERGED)
        if live_pr.state != PullRequestState.OPEN:
            reason = f"Cannot merge PR #{live_pr.number}: PR state is {live_pr.state.value}."
            return pause(reason)

        live_sha = self.runtime.resolve_live_pr_head_sha(run.branch_name, live_pr)
        if not run.head_sha or not live_sha:
            return MergeOutcome(
                run=self.runtime.pause_cb(
                    spec, run, "Cannot confirm reviewed PR head_sha", handoff_stage=handoff_stage
                )
            )
        if live_sha != run.head_sha:
            reason = (
                f"Refusing to merge PR #{live_pr.number}: live head_sha ({live_sha[:8]}) "
                f"differs from reviewed head_sha ({run.head_sha[:8]})."
            )
            self.runtime.store.append_event(
                "run.merge_blocked",
                reason,
                spec_id=spec.id,
                run_id=run.id,
                payload={"live_sha": live_sha, "reviewed_sha": run.head_sha},
            )
            res_run = (
                self.runtime.pause_cb(spec, run, reason, handoff_stage=handoff_stage)
                if (run.phase.is_transient or pause_on_drift or spec.is_promotion)
                else run
            )
            return MergeOutcome(run=res_run, needs_converge_recheck=not spec.is_promotion)

        head_sha_lagging = bool(
            live_pr.head_sha and run.head_sha and live_pr.head_sha != run.head_sha
        )
        stale_spike_approval = self.runtime.has_stale_spike_approval(spec, run, live_pr)
        if (
            head_sha_lagging
            or stale_spike_approval
            or not is_pr_checks_and_approval_ready(self.runtime, spec.target_branch, live_pr)
        ):
            if run.phase.is_transient:
                needs_approval = self.runtime.requires_human_approval(spec.target_branch)
                if head_sha_lagging:
                    reason = (
                        f"Waiting for host PR #{live_pr.number} head_sha to catch up "
                        f"and CI checks to settle on {spec.target_branch!r}."
                    )
                elif stale_spike_approval:
                    reason = (
                        f"Prior SPIKE PR #{live_pr.number} approval was invalidated on "
                        f"conversion; fresh human PR approval required on {spec.target_branch!r}."
                    )
                elif needs_approval and not live_pr.approved:
                    reason = (
                        f"All checks and review passed; awaiting human PR approval on "
                        f"{spec.target_branch!r} (PR #{live_pr.number})."
                    )
                else:
                    reason = (
                        f"Waiting for PR #{live_pr.number} readiness on "
                        f"{spec.target_branch!r} (checks={live_pr.checks_status.value})."
                    )
                cli = (
                    f"forgecruise pr approve {spec.id}{self.runtime.cli_flag}"
                    if needs_approval and not head_sha_lagging
                    else f"forgecruise run once --spec {spec.id}{self.runtime.cli_flag}"
                )
                return MergeOutcome(
                    run=self.runtime.pause_needs_human(
                        spec=spec,
                        run=run,
                        gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                        reason=reason,
                        suggested_cli=cli,
                        handoff_stage=handoff_stage,
                    )
                )
            return MergeOutcome(run=run)

        self.runtime.store.append_event(
            "run.merge_queued",
            f"Queued {spec.id} (PR #{live_pr.number}) for merge into {spec.target_branch!r}.",
            spec_id=spec.id,
            run_id=run.id,
            payload={"target_branch": spec.target_branch},
        )
        try:
            verify_plan = self.runtime.resolve_verify_plan(spec, stage="converge")
        except VerifyProfileError as exc:
            return pause(str(exc))
        resolved_cmd = (
            verify_plan.display_command
            if (verify_plan.escalated or verify_cmd is None)
            else verify_cmd
        )
        active_wt = worktree_path or (Path(run.worktree_path) if run.worktree_path else None)
        drift_conflict_err: str | None = None
        drift_conflict_info: MergeConflictInfo | None = None
        drift_failure: str | None = None
        drift_transient: TransientVerifyFailure | None = None
        drift_timeout_reason: Literal["idle", "ceiling"] | None = None
        merge_err: str | None = None
        merged_run: RunRecord | None = None
        merged_summary = ""

        with self.runtime.repo_locks.merge_branch(spec.target_branch):

            def _eval_fresh() -> BranchFreshnessResult:
                return evaluate_branch_freshness_in_lock(
                    self.runtime,
                    spec=spec,
                    run=run,
                    pr_number=live_pr.number,
                    base_sha=base_sha,
                    pinned_head_sha=live_sha or run.head_sha,
                    active_wt=active_wt,
                    verify_cmd=resolved_cmd,
                    step_round=step_round,
                    stop_event=stop_event,
                )

            fresh = _eval_fresh()
            run = fresh.run
            if fresh.already_merged_pr is not None:
                updated = self.record_external_merge(spec, run, fresh.already_merged_pr)
                return MergeOutcome(run=updated, merged=updated.phase == RunPhase.MERGED)
            fresh, gated_run = resolve_in_lock_control_gate(
                self.runtime,
                fresh=fresh,
                spec=spec,
                handoff_stage=handoff_stage,
                reevaluate=_eval_fresh,
            )
            run = fresh.run
            if fresh.already_merged_pr is not None:
                updated = self.record_external_merge(spec, run, fresh.already_merged_pr)
                return MergeOutcome(run=updated, merged=updated.phase == RunPhase.MERGED)
            if gated_run is not None:
                return MergeOutcome(run=gated_run)
            if fresh.in_lock_pr_error is not None:
                return pause(fresh.in_lock_pr_error)
            if fresh.regated_run is not None:
                return MergeOutcome(run=fresh.regated_run)
            cur_target_sha = fresh.cur_target_sha
            drift_conflict_err = fresh.conflict_err
            drift_conflict_info = fresh.conflict_info
            drift_failure = fresh.verify_failure
            drift_transient = fresh.verify_transient
            drift_timeout_reason = fresh.verify_timeout_reason

            if drift_conflict_err is None and drift_conflict_info is None and drift_failure is None:
                final_pr = (
                    self.runtime.safe_get_pull_request(
                        branch_name=run.branch_name,
                        pr_number=live_pr.number,
                        spec_id=spec.id,
                        run_id=run.id,
                    )
                    if fresh.trial_verify_ran
                    else fresh.in_lock_pr
                )
                if (
                    final_pr is not None
                    and final_pr.number == live_pr.number
                    and final_pr.state == PullRequestState.MERGED
                ):
                    updated = self.record_external_merge(spec, run, final_pr)
                    return MergeOutcome(run=updated, merged=updated.phase == RunPhase.MERGED)
                if reason := pre_merge_error(self.runtime, spec, run, live_pr.number, final_pr):
                    return pause(reason)
                if paused := pause_on_landing_approval_error(
                    self.runtime, spec, run, handoff_stage=handoff_stage
                ):
                    return MergeOutcome(run=paused)
                if (
                    not isinstance(self.runtime.host, LocalGitAdapter)
                    or self.runtime.handoff_enabled()
                ):
                    try:
                        self.runtime.git_ops.verify_remote_target(
                            spec.target_branch, cur_target_sha
                        )
                    except WorkspaceError as exc:
                        return pause(str(exc))
                if self.runtime.resolve_target_branch_sha(spec.target_branch) != cur_target_sha:
                    return pause("Target changed during merge verification, retry required")
                if stop_event is not None and stop_event.is_set():
                    return pause("Landing cancelled")
                if spec.is_promotion and (
                    fresh.trial is None
                    or not self.runtime.promotion_envelope_matches(run, fresh.trial)
                ):
                    return pause(
                        "Promotion member envelope changed during verification. Retry to re-audit."
                    )
                strategy = self.runtime.resolve_merge_strategy(spec)
                if error := self.runtime.merge_strategy_error(strategy):
                    return pause(error)
                run = reserve_merge_or_pause(self.runtime, spec, run, handoff_stage=handoff_stage)
                if run.phase != RunPhase.MERGING:
                    return MergeOutcome(run=run)
                merged_run, merged_summary, merge_err, cancelled_in_merge = (
                    execute_merge_step_in_lock(
                        self.runtime,
                        spec=spec,
                        run=run,
                        pr_number=live_pr.number,
                        step_round=step_round,
                        cur_target_sha=cur_target_sha,
                        strategy=strategy,
                        cleanup_worktrees=lambda: self._cleanup_active_worktrees(
                            spec.id, active_wt
                        ),
                        stop_event=stop_event,
                    )
                )
                if cancelled_in_merge:
                    return pause("Landing cancelled")

        if merged_run is not None:
            if active_wt is not None:
                self.runtime.safe_report_worktree_status(
                    active_wt, status="completed", comment=merged_summary
                )
            self.runtime.finalize_archived_spec(spec.id, spec=spec, run=merged_run)
            with contextlib.suppress(Exception):
                self.runtime.sync_specs()
            return MergeOutcome(run=merged_run, merged=True)

        if merge_err is not None:
            return pause(merge_err)
        if drift_conflict_err is not None:
            return pause(drift_conflict_err)
        if drift_conflict_info is not None:
            if allow_drift_autofix and is_conflict_auto_resolve_eligible(self.runtime.config, spec):
                return MergeOutcome(run=run, drift_conflict=drift_conflict_info)
            return pause(drift_conflict_info.reason)
        assert drift_failure is not None
        if drift_transient is None and drift_timeout_reason is None and allow_drift_autofix:
            return MergeOutcome(run=run, drift_verify_failure=drift_failure)
        reason = format_trial_merge_pause_reason(
            spec.target_branch,
            resolved_cmd,
            drift_transient,
            timeout_reason=drift_timeout_reason,
        )
        return MergeOutcome(
            run=self.runtime.pause_cb(
                spec, run, reason, handoff_stage=handoff_stage, error_excerpt=drift_failure
            )
        )

    def record_external_merge(
        self, spec: SpecContract, run: RunRecord, pr: PullRequestInfo
    ) -> RunRecord:
        self.runtime.require_delivery_spec(spec)
        return record_external_merge(self.runtime, spec, run, pr)

    def _cleanup_active_worktrees(self, spec_id: str, active_wt: Path | None) -> None:
        checker = getattr(self.runtime.sandbox, "is_registered_worktree", None)
        if active_wt is not None and (not callable(checker) or checker(active_wt)):
            self.runtime.sandbox.cleanup_worktree(active_wt)
        canonical = self.runtime.sandbox.worktree_path_for(spec_id)
        if (
            canonical != active_wt
            and canonical.exists()
            and (not callable(checker) or checker(canonical))
        ):
            self.runtime.sandbox.cleanup_worktree(canonical)
