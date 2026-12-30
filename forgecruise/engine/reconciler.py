"""Startup crash recovery (`RunReconciler`) respecting SQLite leases and `fc/state` invariants."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from pathlib import Path

from forgecruise.engine._pr_guard import external_merge_error, validate_pr_branch_identity
from forgecruise.engine._runtime import EngineRuntime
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
    StepOutcomeCode,
    StepStatus,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.projections import parse_iso_utc

_PRE_PR_PHASES = frozenset(
    {RunPhase.CODING, RunPhase.IN_REVIEW, RunPhase.VERIFYING, RunPhase.AUTO_FIXING}
)
_PROTECTED_HANDOFF_STATES = frozenset({HandoffState.READY_FOR_CONVERGE, HandoffState.MERGED})


class RunReconciler:
    """Reconciles interrupted transient runs without killing live leased workers."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self.runtime = runtime

    @staticmethod
    def _has_active_lease(run: RunRecord, *, now_dt: datetime) -> bool:
        if run.lease_expires_at is None:
            return False
        expiry_dt = parse_iso_utc(run.lease_expires_at)
        return expiry_dt is not None and expiry_dt > now_dt

    def reconcile_interrupted_runs(self) -> list[RunRecord]:
        """Reconcile research state first, then expired/unleased delivery runs."""
        specs = self.runtime.sync_specs()
        recovered: list[RunRecord] = []
        if self.runtime.research_lane is not None:
            recovered.extend(self.runtime.research_lane.reconcile_research_state())
        if self.runtime.handoff_enabled():
            self._recover_boundary_handoffs({spec.id: spec for spec in specs})
        now_dt = datetime.now(UTC)
        interrupted = [
            run
            for run in self.runtime.list_active_runs()
            if run.phase != RunPhase.RESEARCHING and not self._has_active_lease(run, now_dt=now_dt)
        ]

        for run in interrupted:
            existing_spec: SpecContract | None = None
            with contextlib.suppress(Exception):
                existing_spec = self.runtime.spec_store.get_spec(run.spec_id)
            if self.runtime.is_research_managed(run.spec_id, existing_spec):
                continue
            self.runtime.reconcile_running_steps(
                run.id,
                summary_suffix=" (worker interrupted)",
            )

            is_pre_pr_promo = (
                run.pr_number is None and existing_spec is not None and existing_spec.is_promotion
            )
            pr: PullRequestInfo | None = None
            if not is_pre_pr_promo:
                pr = self.runtime.safe_get_pull_request(
                    branch_name=run.branch_name,
                    pr_number=run.pr_number,
                    spec_id=run.spec_id,
                    run_id=run.id,
                )

            if pr is not None and (
                reason := validate_pr_branch_identity(existing_spec or run, run.branch_name, pr)
            ):
                recovered.append(self._recover_mid_pr_crash(run, existing_spec, reason))
            elif pr is not None and pr.state == PullRequestState.MERGED:
                recovered.append(self._recover_external_merge(run, existing_spec, pr))
            elif (
                run.pr_number is None
                and run.boundary_approval is None
                and (
                    run.phase in _PRE_PR_PHASES
                    or (existing_spec is not None and existing_spec.is_promotion)
                )
            ):
                recovered.append(self._recover_pre_pr_crash(run, existing_spec))
            else:
                recovered.append(self._recover_mid_pr_crash(run, existing_spec))

        if recovered:
            self.runtime.sync_specs()
        return recovered

    def _recover_boundary_handoffs(self, specs: dict[str, SpecContract]) -> None:
        """Replay a committed pause only over its exact pre-publication fc/state blob."""
        host = self.runtime.config.resolved_host_id()
        store = self.runtime.store
        for run in store.list_runs(phases=[RunPhase.NEEDS_HUMAN]):
            spec = specs.get(run.spec_id)
            if (
                run.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
                or run.executor_host != host
                or spec is None
                or spec.archived
                or spec.status != SpecStatus.READY
                or store.get_latest_run_for_spec(run.spec_id) != run
            ):
                continue
            events = store.list_events_by_types(["run.needs_human"], run_ids=[run.id])
            if not events:
                continue
            payload = events[-1].payload
            if (
                "handoff_predecessor" not in payload
                or payload.get("pause_revision") != run.pause_revision
                or payload.get("gate") != run.needs_human_gate.value
                or payload.get("head_sha") != run.head_sha
                or payload.get("contract_sha") != compute_spec_sha(spec)
            ):
                continue
            with contextlib.suppress(HandoffError, OSError, ValueError):
                self.runtime.publish_handoff_state(
                    expected_blob_oid=payload["handoff_predecessor"],
                    spec=spec,
                    run=run,
                    stage=HandoffStage(payload.get("handoff_stage", "")),
                    state=HandoffState.NEEDS_HUMAN,
                    gate=run.needs_human_gate,
                    reason=run.status_reason or "",
                    error_excerpt=run.status_reason or "",
                )

    def _cleanup_persisted_worktree(self, worktree_path: Path) -> None:
        """Remove a persisted worktree only if registered with `repo_root`."""
        checker = getattr(self.runtime.sandbox, "is_registered_worktree", None)
        if callable(checker) and not checker(worktree_path):
            return
        self.runtime.sandbox.cleanup_worktree(worktree_path)

    def _recover_external_merge(
        self, run: RunRecord, existing_spec: SpecContract | None, pr: PullRequestInfo
    ) -> RunRecord:
        if reason := external_merge_error(self.runtime, existing_spec, run, pr):
            return self._recover_mid_pr_crash(run, existing_spec, reason)
        now = utc_now_iso()
        merge_sha = (pr.merge_sha or "").strip() or "merged"
        if run.worktree_path:
            self.runtime.safe_report_worktree_status(
                run.worktree_path,
                status="completed",
                comment="Recovered already-merged PR on startup.",
            )
            self._cleanup_persisted_worktree(Path(run.worktree_path))

        updated = self.runtime.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.MERGED,
                    "pr_approved": True,
                    "merge_sha": merge_sha,
                    "needs_human_gate": None,
                    "status_reason": "Recovered already-merged PR on startup.",
                    "suggested_cli": None,
                    "finished_at": now,
                }
            )
        )
        self.runtime.record_step(
            run.id,
            run.autofix_round,
            StepKind.RECOVERY,
            StepStatus.PASSED,
            "Reconciled interrupted run: PR was already merged.",
            outcome_code=StepOutcomeCode.PASSED.value,
            duration_ms=0,
            duration_measured=False,
        )
        self.runtime.finalize_archived_spec(run.spec_id, spec=existing_spec, run=updated)
        self.runtime.store.append_event(
            "run.recovered",
            f"Recovered merged run {run.id} for {run.spec_id}.",
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"outcome": "merged"},
        )
        return updated

    def _recover_pre_pr_crash(
        self, run: RunRecord, existing_spec: SpecContract | None
    ) -> RunRecord:
        persisted = Path(run.worktree_path) if run.worktree_path else None
        if persisted is not None:
            self._cleanup_persisted_worktree(persisted)
        orphan = self.runtime.sandbox.worktree_path_for(run.spec_id)
        if orphan != persisted and orphan.exists():
            self._cleanup_persisted_worktree(orphan)

        updated = self.runtime.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.ABORTED,
                    "status_reason": "Interrupted before opening PR; reset to ready.",
                    "finished_at": utc_now_iso(),
                }
            )
        )
        self.runtime.record_step(
            run.id,
            run.autofix_round,
            StepKind.RECOVERY,
            StepStatus.PASSED,
            "Reset interrupted pre-PR run back to ready queue.",
            outcome_code=StepOutcomeCode.PASSED.value,
            duration_ms=0,
            duration_measured=False,
        )
        if existing_spec is not None and existing_spec.status in {
            SpecStatus.ACTIVE,
            SpecStatus.NEEDS_HUMAN,
        }:
            self.runtime.spec_store.set_status(run.spec_id, SpecStatus.READY)
        if self.runtime.handoff_enabled():
            assert self.runtime.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                env = self.runtime.handoff_channel.get_envelope(
                    self.runtime.channel_project_id(), run.spec_id, pull_first=True
                )
                if (
                    env is not None
                    and env.executor_host == self.runtime.config.resolved_host_id()
                    and env.state not in _PROTECTED_HANDOFF_STATES
                ):
                    self.runtime.handoff_channel.clear_envelope(
                        self.runtime.channel_project_id(), run.spec_id
                    )
        self.runtime.store.append_event(
            "run.recovered",
            f"Reset interrupted pre-PR run {run.id} ({run.spec_id}) to ready.",
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"outcome": "ready"},
        )
        return updated

    def _recover_mid_pr_crash(
        self, run: RunRecord, existing_spec: SpecContract | None, reason: str | None = None
    ) -> RunRecord:
        reason = reason or (
            f"Process interrupted during {run.phase.value}; "
            "reconciled to needs_human for explicit retry."
        )
        updated = self.runtime.store.update_run(
            run.model_copy(
                update={
                    "phase": RunPhase.NEEDS_HUMAN,
                    "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                    "status_reason": reason,
                    "suggested_cli": self.runtime.build_retry_cli(run.spec_id),
                    "had_human_intervention": True,
                }
            )
        )
        self.runtime.safe_report_worktree_status(
            run.worktree_path, status="needs_human", comment=reason, needs_attention=True
        )
        if self.runtime.handoff_enabled():
            assert self.runtime.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                env = self.runtime.handoff_channel.get_envelope(
                    self.runtime.channel_project_id(), run.spec_id, pull_first=True
                )
                if env is not None and env.state in _PROTECTED_HANDOFF_STATES:
                    pass
                elif env is None or env.executor_host == self.runtime.config.resolved_host_id():
                    if run.stage == RunStage.CONVERGE or (
                        existing_spec is not None and existing_spec.is_promotion
                    ):
                        stage = HandoffStage.CONVERGE
                    elif run.stage == RunStage.DISPATCH:
                        stage = HandoffStage.DISPATCH
                    elif env is not None and env.stage in {
                        HandoffStage.DISPATCH,
                        HandoffStage.CONVERGE,
                    }:
                        stage = env.stage
                    else:
                        stage = (
                            HandoffStage.CONVERGE
                            if run.pr_number is not None
                            else HandoffStage.DISPATCH
                        )
                    if existing_spec is not None:
                        self.runtime.publish_handoff_state(
                            spec=existing_spec,
                            run=updated,
                            stage=stage,
                            state=HandoffState.NEEDS_HUMAN,
                            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            reason=reason,
                            error_excerpt=reason,
                        )
                    elif env is not None:
                        self.runtime.handoff_channel.publish_envelope(
                            env.model_copy(
                                update={
                                    "stage": stage,
                                    "state": HandoffState.NEEDS_HUMAN,
                                    "gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                                    "reason": reason,
                                    "error_excerpt": reason,
                                    "updated_at": utc_now_iso(),
                                }
                            )
                        )

        self.runtime.record_step(
            run.id,
            run.autofix_round,
            StepKind.RECOVERY,
            StepStatus.PASSED,
            reason,
            outcome_code=StepOutcomeCode.PASSED.value,
            duration_ms=0,
            duration_measured=False,
        )
        self.runtime.store.append_event(
            "run.recovered",
            reason,
            spec_id=run.spec_id,
            run_id=run.id,
            payload={"outcome": "needs_human"},
        )
        return updated
