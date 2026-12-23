"""Startup crash reconciliation for runs interrupted in transient phases."""

from __future__ import annotations

import contextlib
from pathlib import Path

from forgecruise.engine.primitives import _PrimitivesMixin
from forgecruise.engine.types import _step_id
from forgecruise.handoff import HandoffError
from forgecruise.models import (
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)


class _ReconcilerMixin(_PrimitivesMixin):
    """Recover interrupted transient runs cleanly on orchestrator startup."""

    def reconcile_interrupted_runs(self) -> list[RunRecord]:
        """Reconcile transient in-flight runs left behind by an interrupted process."""
        self.sync_specs()
        transient_phases = [phase for phase in RunPhase if phase.is_transient]
        interrupted = [
            run
            for run in self.store.list_runs(phases=transient_phases)
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]
        recovered: list[RunRecord] = []

        for run in interrupted:
            existing_spec: SpecContract | None = None
            try:
                existing_spec = self.spec_store.get_spec(run.spec_id)
            except Exception:
                existing_spec = None

            is_pre_pr_promotion = (
                run.pr_number is None and existing_spec is not None and existing_spec.is_promotion
            )
            pr: PullRequestInfo | None = None
            if not is_pre_pr_promotion:
                try:
                    pr = self.host.get_pull_request(
                        branch_name=run.branch_name,
                        pr_number=run.pr_number,
                    )
                except Exception:
                    pr = None

            now = utc_now_iso()
            if pr is not None and pr.state == PullRequestState.MERGED:
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.MERGED,
                            "status_reason": "Recovered already-merged PR on startup.",
                            "finished_at": now,
                        }
                    )
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary="Reconciled interrupted run: PR was already merged.",
                        started_at=now,
                        finished_at=now,
                    )
                )
                if run.worktree_path:
                    self._safe_report_worktree_status(
                        run.worktree_path,
                        status="completed",
                        comment="Recovered already-merged PR on startup.",
                    )
                    self.sandbox.cleanup_worktree(Path(run.worktree_path))
                self.spec_store.archive_spec(run.spec_id)
                self._finalize_archived_spec(run.spec_id)
                self.store.append_event(
                    "run.recovered",
                    f"Recovered merged run {run.id} for {run.spec_id}.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "merged"},
                )
                recovered.append(updated)
            elif run.pr_number is None and (
                run.phase == RunPhase.CODING
                or (existing_spec is not None and existing_spec.is_promotion)
            ):
                # Interrupted before opening a PR: abort stale run and reset Spec to ready
                if run.worktree_path:
                    self.sandbox.cleanup_worktree(Path(run.worktree_path))
                else:
                    orphan_worktree = self.sandbox.worktree_path_for(run.spec_id)
                    if orphan_worktree.exists():
                        self.sandbox.cleanup_worktree(orphan_worktree)
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.ABORTED,
                            "status_reason": "Interrupted before opening PR; reset to ready.",
                            "finished_at": now,
                        }
                    )
                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary="Reset interrupted pre-PR run back to ready queue.",
                        started_at=now,
                        finished_at=now,
                    )
                )
                if existing_spec is not None and existing_spec.status in {
                    SpecStatus.ACTIVE,
                    SpecStatus.NEEDS_HUMAN,
                }:
                    self.spec_store.set_status(run.spec_id, SpecStatus.READY)
                if self._handoff_enabled():
                    assert self.handoff_channel is not None
                    with contextlib.suppress(HandoffError):
                        envelope = self.handoff_channel.get_envelope(
                            self._channel_project_id(),
                            run.spec_id,
                            pull_first=True,
                        )
                        if (
                            envelope is not None
                            and envelope.executor_host == self.config.resolved_host_id()
                            and envelope.state
                            not in {HandoffState.MERGED, HandoffState.READY_FOR_CONVERGE}
                        ):
                            self.handoff_channel.clear_envelope(
                                self._channel_project_id(),
                                run.spec_id,
                            )
                self.store.append_event(
                    "run.recovered",
                    f"Reset interrupted pre-PR run {run.id} ({run.spec_id}) to ready.",
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "ready"},
                )
                recovered.append(updated)
            else:
                # Interrupted mid-flight with an active branch/PR: pause safely for human review
                reason = (
                    f"Process interrupted during {run.phase.value}; "
                    "reconciled to needs_human for explicit retry."
                )
                cli_hint = f"forgecruise run retry {run.spec_id}{self._cli_flag}"
                updated = self.store.update_run(
                    run.model_copy(
                        update={
                            "phase": RunPhase.NEEDS_HUMAN,
                            "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            "status_reason": reason,
                            "suggested_cli": cli_hint,
                        }
                    )
                )
                self._safe_report_worktree_status(
                    run.worktree_path,
                    status="needs_human",
                    comment=reason,
                    needs_attention=True,
                )
                if self._handoff_enabled():
                    assert self.handoff_channel is not None
                    with contextlib.suppress(HandoffError):
                        envelope = self.handoff_channel.get_envelope(
                            self._channel_project_id(),
                            run.spec_id,
                            pull_first=True,
                        )
                        if (
                            envelope is None
                            or envelope.executor_host == self.config.resolved_host_id()
                        ):
                            if run.stage == RunStage.CONVERGE or (
                                existing_spec is not None and existing_spec.is_promotion
                            ):
                                recovery_stage = HandoffStage.CONVERGE
                            elif run.stage == RunStage.DISPATCH:
                                recovery_stage = HandoffStage.DISPATCH
                            elif envelope is not None and envelope.stage in {
                                HandoffStage.DISPATCH,
                                HandoffStage.CONVERGE,
                            }:
                                recovery_stage = envelope.stage
                            else:
                                recovery_stage = (
                                    HandoffStage.CONVERGE
                                    if run.pr_number is not None
                                    else HandoffStage.DISPATCH
                                )
                            if existing_spec is not None:
                                self._publish_handoff_state(
                                    spec=existing_spec,
                                    run=updated,
                                    stage=recovery_stage,
                                    state=HandoffState.NEEDS_HUMAN,
                                    gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                    reason=reason,
                                    error_excerpt=reason,
                                )
                            elif envelope is not None:
                                self.handoff_channel.publish_envelope(
                                    envelope.model_copy(
                                        update={
                                            "stage": recovery_stage,
                                            "state": HandoffState.NEEDS_HUMAN,
                                            "gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                            "reason": reason,
                                            "error_excerpt": reason,
                                            "updated_at": utc_now_iso(),
                                        }
                                    )
                                )
                self.store.add_step(
                    TimelineStep(
                        id=_step_id(),
                        run_id=run.id,
                        round_num=run.autofix_round,
                        kind=StepKind.RECOVERY,
                        status=StepStatus.PASSED,
                        summary=reason,
                        started_at=now,
                        finished_at=now,
                    )
                )
                self.store.append_event(
                    "run.recovered",
                    reason,
                    spec_id=run.spec_id,
                    run_id=run.id,
                    payload={"outcome": "needs_human"},
                )
                recovered.append(updated)

        if recovered:
            self.sync_specs()
        return recovered
