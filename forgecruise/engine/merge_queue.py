"""Single fail-closed `MergeQueue` landing gate shared by Converge, Promotion, poll, and approve."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from forgecruise.engine._conflict_resolve import (
    is_conflict_auto_resolve_eligible,
    replay_conflict_attempts,
)
from forgecruise.engine._helpers import VerifyProfileError
from forgecruise.engine._merge_trial import (
    BranchFreshnessResult,
    DeferredTrialMerge,
    MergeConflictInfo,
    TrialMergeKey,
    adjudicate_deferred_trial_failure_in_lock,
    check_landing_spec_prerequisites,
    cleanup_active_worktrees,
    evaluate_branch_freshness_in_lock,
    finalize_ready_merge_in_lock,
    format_trial_merge_pause_reason,
    pause_if_pr_not_ready_for_landing,
    pause_run_for_control_gate,
    resolve_in_lock_control_gate,
    run_deferred_trial_merge_verify,
)
from forgecruise.engine._pr_guard import (
    record_external_merge,
    validate_pr_branch_identity,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.models import (
    HandoffStage,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    SpecContract,
)
from forgecruise.workspace import (
    TransientVerifyFailure,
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
        eval_spec: SpecContract | None = None,
        allow_drift_autofix: bool = False,
        defer_eligible_conflict: bool = False,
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

        def external_merge(merged_pr: PullRequestInfo) -> MergeOutcome:
            updated = self.record_external_merge(spec, run, merged_pr)
            return MergeOutcome(run=updated, merged=updated.phase == RunPhase.MERGED)

        step_round = run.autofix_round if round_num is None else round_num
        by_id = {item.id: item for item in self.runtime.sync_specs()}
        spec = by_id.get(spec.id, spec)
        self.runtime.require_delivery_spec(spec)

        if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
            return pause(reason)
        if prereq_paused := check_landing_spec_prerequisites(
            self.runtime, spec, run, by_id, handoff_stage=handoff_stage
        ):
            return MergeOutcome(run=prereq_paused)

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
            return external_merge(live_pr)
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

        if not_ready_run := pause_if_pr_not_ready_for_landing(
            self.runtime, spec, run, live_pr, handoff_stage=handoff_stage
        ):
            return MergeOutcome(run=not_ready_run)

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

        max_trial_launches = 3
        max_control_reentries = 1
        trial_launches = 0
        control_reentries = 0
        verified_trial_key: TrialMergeKey | None = None

        def _eval_fresh(
            cur_run: RunRecord, cur_verified: TrialMergeKey | None
        ) -> BranchFreshnessResult:
            return evaluate_branch_freshness_in_lock(
                self.runtime,
                spec=spec,
                run=cur_run,
                pr_number=live_pr.number,
                base_sha=base_sha,
                pinned_head_sha=live_sha or cur_run.head_sha,
                active_wt=active_wt,
                verify_cmd=resolved_cmd,
                step_round=step_round,
                stop_event=stop_event,
                defer_trial_merge_verify=True,
                verified_trial_key=cur_verified,
            )

        while True:
            if stop_event is not None and stop_event.is_set():
                return pause("Landing cancelled")

            deferred: DeferredTrialMerge | None = None
            with self.runtime.repo_locks.merge_branch(spec.target_branch):
                fresh = _eval_fresh(run, verified_trial_key)
                run = fresh.run
                if fresh.already_merged_pr is not None:
                    return external_merge(fresh.already_merged_pr)
                fresh, gated_run = resolve_in_lock_control_gate(
                    self.runtime,
                    fresh=fresh,
                    spec=spec,
                    handoff_stage=handoff_stage,
                    reevaluate=lambda cur_run=run, cur_key=verified_trial_key: _eval_fresh(
                        cur_run, cur_key
                    ),
                )
                run = fresh.run
                if fresh.already_merged_pr is not None:
                    return external_merge(fresh.already_merged_pr)
                if gated_run is not None:
                    return MergeOutcome(run=gated_run)
                if fresh.in_lock_pr_error is not None:
                    return pause(fresh.in_lock_pr_error)
                if fresh.regated_run is not None:
                    return MergeOutcome(run=fresh.regated_run)

                if fresh.deferred_trial_verify is not None:
                    deferred = fresh.deferred_trial_verify
                    if (
                        spec.is_promotion
                        and verified_trial_key is not None
                        and deferred.key.target_sha == verified_trial_key.target_sha
                        and deferred.key.envelope_digest != verified_trial_key.envelope_digest
                    ):
                        return pause(
                            "Promotion member envelope changed during verification. "
                            "Retry to re-audit."
                        )
                    if trial_launches >= max_trial_launches:
                        return pause("Target changed during merge verification, retry required")
                else:
                    drift_conflict_err = fresh.conflict_err
                    drift_conflict_info = fresh.conflict_info
                    drift_failure = fresh.verify_failure
                    drift_transient = fresh.verify_transient
                    drift_timeout_reason = fresh.verify_timeout_reason
                    if (
                        drift_conflict_err is None
                        and drift_conflict_info is None
                        and drift_failure is None
                    ):
                        merge_res = finalize_ready_merge_in_lock(
                            self.runtime,
                            spec=spec,
                            run=run,
                            fresh=fresh,
                            pr_number=live_pr.number,
                            step_round=step_round,
                            handoff_stage=handoff_stage,
                            cleanup_worktrees=lambda: self._cleanup_active_worktrees(
                                spec.id, active_wt
                            ),
                            stop_event=stop_event,
                        )
                        run = merge_res.run
                        if merge_res.already_merged_pr is not None:
                            return external_merge(merge_res.already_merged_pr)
                        if merge_res.paused_run is not None:
                            return MergeOutcome(run=merge_res.paused_run)
                        if merge_res.pause_reason is not None:
                            return pause(merge_res.pause_reason)
                        merged_run = merge_res.merged_run
                        merged_summary = merge_res.merged_summary
                        merge_err = merge_res.merge_err
                    break

            if stop_event is not None and stop_event.is_set():
                return pause("Landing cancelled")
            assert deferred is not None
            outcome = run_deferred_trial_merge_verify(
                self.runtime,
                spec=spec,
                run=run,
                deferred=deferred,
                active_wt=active_wt,
                verify_cmd=resolved_cmd,
                step_round=step_round,
                stop_event=stop_event,
            )
            run = outcome.run
            if outcome.launched:
                trial_launches += 1
            if outcome.cancelled or (stop_event is not None and stop_event.is_set()):
                return pause("Landing cancelled")
            if not outcome.launched and outcome.control_changed:
                control_reentries += 1
                verified_trial_key = None
                if control_reentries <= max_control_reentries:
                    continue
                if paused := pause_run_for_control_gate(
                    self.runtime, spec, run, handoff_stage=handoff_stage
                ):
                    return MergeOutcome(run=paused)
                return pause("Landing controls changed during merge verification, retry required")
            if outcome.verified_key is not None:
                verified_trial_key = outcome.verified_key
                continue

            with self.runtime.repo_locks.merge_branch(spec.target_branch):
                disp = adjudicate_deferred_trial_failure_in_lock(
                    self.runtime,
                    spec=spec,
                    run=run,
                    pr_number=live_pr.number,
                    deferred=deferred,
                    outcome=outcome,
                    handoff_stage=handoff_stage,
                    stop_event=stop_event,
                )
                run = disp.run
                if disp.already_merged_pr is not None:
                    return external_merge(disp.already_merged_pr)
                if disp.paused_run is not None:
                    return MergeOutcome(run=disp.paused_run)
                if disp.pause_reason is not None:
                    return pause(disp.pause_reason)
            if disp.retry_stale:
                verified_trial_key = None
                if trial_launches < max_trial_launches:
                    continue
                return pause("Target changed during merge verification, retry required")
            if outcome.publish_failure is not None:
                outcome.publish_failure()
            drift_failure = disp.verify_failure
            drift_transient = disp.verify_transient
            drift_timeout_reason = disp.verify_timeout_reason
            break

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
            effective_eval_spec = drift_conflict_info.eval_spec or eval_spec
            eligible = is_conflict_auto_resolve_eligible(
                self.runtime.config, spec, eval_spec=effective_eval_spec
            )
            if allow_drift_autofix and eligible:
                return MergeOutcome(run=run, drift_conflict=drift_conflict_info)
            if defer_eligible_conflict and eligible and self._has_conflict_budget(spec, run):
                return MergeOutcome(run=run, drift_conflict=drift_conflict_info)
            return pause(drift_conflict_info.reason)
        assert drift_failure is not None
        if (
            not spec.is_promotion
            and drift_transient is None
            and drift_timeout_reason is None
            and allow_drift_autofix
        ):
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

    def _has_conflict_budget(self, spec: SpecContract, run: RunRecord) -> bool:
        prior = replay_conflict_attempts(self.runtime, spec_id=spec.id, branch_name=run.branch_name)
        return len(prior) < self.runtime.config.max_conflict_resolve_rounds

    def _cleanup_active_worktrees(self, spec_id: str, active_wt: Path | None) -> None:
        cleanup_active_worktrees(self.runtime, spec_id, active_wt)
