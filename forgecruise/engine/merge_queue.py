"""Single fail-closed `MergeQueue` landing gate shared by Converge, Promotion, poll, and approve."""

from __future__ import annotations

import contextlib
import inspect
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forgecruise.config import MergeFreshnessPolicy
from forgecruise.engine._merge_trial import (
    check_freshness_mergeability,
    format_trial_merge_pause_reason,
    is_target_unchanged,
    run_trial_merge_verify,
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
    SpecStatus,
    StepKind,
    StepStatus,
    utc_now_iso,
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

        stop_event = resolve_subprocess_stop_event(stop_event)

        def pause(message: str) -> MergeOutcome:
            paused_run = self.runtime.pause_cb(spec, run, message, handoff_stage=handoff_stage)
            return MergeOutcome(run=paused_run)

        step_round = run.autofix_round if round_num is None else round_num
        if reason := validate_pr_branch_identity(spec, run.branch_name, pr):
            return pause(reason)

        if not isinstance(self.runtime.host, LocalGitAdapter) or self.runtime.has_target_origin():
            self.runtime.fetch_target_origin()

        by_id = {
            item.id: item for item in self.runtime.spec_store.list_specs(include_archived=True)
        }
        unmet = [
            dep
            for dep in spec.depends_on
            if dep not in by_id or by_id[dep].status != SpecStatus.MERGED
        ]
        if unmet:
            reason = f"Refusing to merge {spec.id}: unmet dependencies ({', '.join(unmet)})."
            if (
                run.phase == RunPhase.NEEDS_HUMAN
                and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
            ):
                updated = self.runtime.store.update_run(
                    run.model_copy(update={"status_reason": reason})
                )
                return MergeOutcome(run=updated)
            paused = self.runtime.pause_needs_human(
                spec=spec,
                run=run,
                gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                reason=reason,
                suggested_cli=f"forgecruise run once --spec {spec.id}{self.runtime.cli_flag}",
                handoff_stage=handoff_stage,
            )
            return MergeOutcome(run=paused)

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
        if head_sha_lagging or not self.runtime.is_pr_ready_to_merge(spec.target_branch, live_pr):
            if run.phase.is_transient:
                reason = (
                    f"Waiting for host PR #{live_pr.number} head_sha to catch up "
                    f"and CI checks to settle on {spec.target_branch!r}."
                    if head_sha_lagging
                    else (
                        f"Waiting for PR #{live_pr.number} readiness on "
                        f"{spec.target_branch!r} (checks={live_pr.checks_status.value})."
                    )
                )
                cli = (
                    f"forgecruise pr approve {spec.id}{self.runtime.cli_flag}"
                    if self.runtime.config.is_protected_branch(spec.target_branch)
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
        resolved_cmd = verify_cmd or self.runtime.resolve_verify_cmd(spec, stage="converge")
        active_wt = worktree_path or (Path(run.worktree_path) if run.worktree_path else None)
        drift_conflict: str | None = None
        drift_failure: str | None = None
        drift_transient: TransientVerifyFailure | None = None
        merge_err: str | None = None
        merged_run: RunRecord | None = None
        merged_summary = ""

        with self.runtime.repo_locks.merge_branch(spec.target_branch):
            if not isinstance(self.runtime.host, LocalGitAdapter) or self.runtime.handoff_enabled():
                self.runtime.fetch_target_origin()
            if isinstance(self.runtime.host, LocalGitAdapter) and self.runtime.handoff_enabled():
                self.runtime.sync_local_target_branch_from_origin(spec.target_branch)
            cur_target_sha = self.runtime.resolve_target_branch_sha(spec.target_branch)
            unchanged = is_target_unchanged(
                self.runtime,
                base_sha or run.base_sha,
                cur_target_sha,
                run.branch_name,
                live_sha or run.head_sha,
            )
            if not unchanged:
                mergeable, conflicts, check_err = check_freshness_mergeability(
                    self.runtime,
                    run.branch_name,
                    spec.target_branch,
                    cur_target_sha,
                    live_sha or run.head_sha,
                )
                if check_err is not None:
                    drift_conflict = (
                        f"Failed to check mergeability for {spec.id} against updated "
                        f"{spec.target_branch!r}: {check_err}"
                    )
                elif not mergeable:
                    files = ", ".join(conflicts) if conflicts else "(unresolved conflicts)"
                    drift_conflict = (
                        f"Target branch {spec.target_branch!r} advanced with Git merge "
                        f"conflicts for {spec.id} in: {files}"
                    )
                elif (
                    self.runtime.config.merge_freshness_policy
                    == MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
                ):
                    run, passed, trial_fail, trial_transient = run_trial_merge_verify(
                        self.runtime,
                        spec,
                        run,
                        active_wt,
                        cur_target_sha,
                        live_sha or run.head_sha,
                        resolved_cmd,
                        step_round,
                        stop_event=stop_event,
                    )
                    if not passed:
                        drift_failure = trial_fail
                        drift_transient = trial_transient

            if drift_conflict is None and drift_failure is None:
                final_pr = self.runtime.safe_get_pull_request(
                    branch_name=run.branch_name,
                    pr_number=live_pr.number,
                    spec_id=spec.id,
                    run_id=run.id,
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
                if reason := self.runtime.approval_error(spec, run):
                    return pause(reason)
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
                run = self.runtime.set_run_phase(run, RunPhase.MERGING)
                strategy = self.runtime.resolve_merge_strategy(spec)
                merge_step = self.runtime.record_step(
                    run.id,
                    step_round,
                    StepKind.MERGE,
                    StepStatus.RUNNING,
                    f"Merging ({strategy.value}) PR #{live_pr.number} into {spec.target_branch}",
                    finished=False,
                )
                self._cleanup_active_worktrees(spec.id, active_wt)
                merge_sha: str | None = None
                try:
                    merge = self.runtime.host.merge_pull_request
                    options: dict[str, Any] = {}
                    params = inspect.signature(merge).parameters
                    if "expected_head_sha" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    ):
                        options["expected_head_sha"] = run.head_sha
                    if spec.is_promotion:
                        options["delete_source_branch"] = False
                    if "expected_target_sha" in params:
                        options["expected_target_sha"] = cur_target_sha
                    if stop_event is not None and stop_event.is_set():
                        self.runtime.finish_step(merge_step, StepStatus.FAILED, "Landing cancelled")
                        return pause("Landing cancelled")
                    merge_sha = merge(
                        pr_number=live_pr.number,
                        target_branch=spec.target_branch,
                        commit_title=f"{spec.kind.value}: {spec.title} ({spec.id})",
                        merge_strategy=strategy,
                        **options,
                    )
                except Exception as exc:
                    rechecked_pr = self.runtime.safe_get_pull_request(
                        branch_name=run.branch_name,
                        pr_number=live_pr.number,
                        spec_id=spec.id,
                        run_id=run.id,
                    )
                    if (
                        rechecked_pr is not None
                        and rechecked_pr.state == PullRequestState.MERGED
                        and not validate_pr_branch_identity(spec, run.branch_name, rechecked_pr)
                        and (not rechecked_pr.head_sha or rechecked_pr.head_sha == run.head_sha)
                        and (
                            rechecked_pr.merge_sha
                            or not isinstance(self.runtime.host, LocalGitAdapter)
                        )
                    ):
                        merge_sha = (rechecked_pr.merge_sha or "").strip() or "merged"
                        if (
                            not isinstance(self.runtime.host, LocalGitAdapter)
                            or self.runtime.has_target_origin()
                        ):
                            with contextlib.suppress(Exception):
                                self.runtime.fetch_target_origin()
                    else:
                        self.runtime.finish_step(
                            merge_step, StepStatus.FAILED, f"Merge failed: {exc}"
                        )
                        merge_err = f"Failed to {strategy.value}-merge PR #{live_pr.number}: {exc}"

                if merge_err is None:
                    assert merge_sha is not None
                    if (
                        isinstance(self.runtime.host, LocalGitAdapter)
                        and self.runtime.handoff_enabled()
                    ):
                        try:
                            self.runtime.push_target_branch_to_origin(
                                self.runtime.repo_root, spec.target_branch, force=False
                            )
                        except WorkspaceError as exc:
                            merge_err = (
                                f"Merged PR #{live_pr.number} locally into {spec.target_branch!r}, "
                                f"but failed to push {spec.target_branch!r} to origin: {exc}"
                            )
                            self.runtime.finish_step(merge_step, StepStatus.FAILED, merge_err)

                    if merge_err is None:
                        merged_summary = (
                            f"Merged PR #{live_pr.number} into {spec.target_branch} "
                            f"({merge_sha[:8]})"
                        )
                        now_ts = utc_now_iso()
                        self.runtime.finish_step(merge_step, StepStatus.PASSED, merged_summary)
                        merged_run = self.runtime.store.update_run(
                            run.model_copy(
                                update={
                                    "phase": RunPhase.MERGED,
                                    "pr_approved": True,
                                    "merge_sha": merge_sha,
                                    "needs_human_gate": None,
                                    "status_reason": (
                                        f"Merged into {spec.target_branch} ({merge_sha[:8]})."
                                    ),
                                    "suggested_cli": None,
                                    "finished_at": now_ts,
                                }
                            )
                        )
                        self.runtime.store.append_event(
                            "run.merged",
                            f"Merged {spec.id} into {spec.target_branch} ({merge_sha[:8]}).",
                            spec_id=spec.id,
                            run_id=run.id,
                            payload={"merge_sha": merge_sha, "pr_number": live_pr.number},
                        )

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
        if drift_conflict is not None:
            return pause(drift_conflict)
        assert drift_failure is not None
        if drift_transient is None and allow_drift_autofix:
            return MergeOutcome(run=run, drift_verify_failure=drift_failure)
        reason = format_trial_merge_pause_reason(spec.target_branch, resolved_cmd, drift_transient)
        return MergeOutcome(
            run=self.runtime.pause_cb(
                spec, run, reason, handoff_stage=handoff_stage, error_excerpt=drift_failure
            )
        )

    def record_external_merge(
        self, spec: SpecContract, run: RunRecord, pr: PullRequestInfo
    ) -> RunRecord:
        return record_external_merge(self.runtime, spec, run, pr)

    def _cleanup_active_worktrees(self, spec_id: str, active_wt: Path | None) -> None:
        if active_wt is not None:
            self.runtime.sandbox.cleanup_worktree(active_wt)
        canonical = self.runtime.sandbox.worktree_path_for(spec_id)
        if canonical != active_wt and canonical.exists():
            self.runtime.sandbox.cleanup_worktree(canonical)
