"""Public WorkflowEngine orchestration facade combining all stage collaborators."""

from __future__ import annotations

import contextlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from forgecruise.config import WorkerRole
from forgecruise.engine.converge import _ConvergeMixin
from forgecruise.engine.types import _normalize_worker_role
from forgecruise.handoff import ClaimConflictError, HandoffError
from forgecruise.models import (
    CheckStatus,
    Lesson,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecStatus,
    utc_now_iso,
)


class WorkflowEngine(_ConvergeMixin):
    """Single-writer orchestrator splitting execution into Dispatch (Stage 1) and Converge (2)."""

    def run_claimed_spec(
        self,
        spec: SpecContract,
        run: RunRecord,
        active_lessons: list[Lesson] | None = None,
        *,
        stop_event: threading.Event | None = None,
        worker_role: WorkerRole | str | None = None,
    ) -> RunRecord:
        """Dispatch a pre-claimed `RunRecord` to the matching execution state machine."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        if spec.is_promotion:
            return self.execute_promotion(
                spec,
                claimed_run=run,
                stop_event=stop_event,
            )
        if run.stage == RunStage.DISPATCH:
            return self.dispatch_spec(
                spec,
                claimed_run=run,
                active_lessons=active_lessons,
                stop_event=stop_event,
            )
        if run.stage == RunStage.CONVERGE:
            return self.converge_spec(
                spec,
                worker_role=effective_role,
                claimed_run=run,
                active_lessons=active_lessons,
                stop_event=stop_event,
            )
        return self.execute_spec(
            spec,
            worker_role=effective_role,
            claimed_run=run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )

    def tick(
        self,
        *,
        spec_id: str | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[RunRecord]:
        """Run one wave-parallel orchestration cycle honoring role, exclusivity, and budget."""
        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        effective_owner = (
            owner_filter.strip() or None if owner_filter is not None else self.config.owner_filter
        )
        normalized_spec_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

        if self._handoff_enabled():
            self.sync_control_plane()
            self._fetch_target_origin()

        # 1. Poll awaiting-approval / externally merged PRs first (do not consume slots)
        processed = self.poll_approved_prs(
            spec_id=normalized_spec_id,
            worker_role=effective_role,
            owner_filter=effective_owner,
        )

        # 2. Compute remaining concurrency budget and dispatch in waves
        active_count = len(self._list_active_runs())
        remaining_budget = (
            1
            if normalized_spec_id is not None
            else max(0, self.config.max_concurrent_runs - active_count)
        )
        handled_ids: set[str] = {run.spec_id for run in processed}

        def _execute_claimed(
            spec_item: SpecContract,
            run_item: RunRecord,
            lessons_item: list[Lesson],
        ) -> RunRecord | None:
            try:
                return self.run_claimed_spec(
                    spec_item,
                    run_item,
                    lessons_item,
                    worker_role=effective_role,
                )
            except ClaimConflictError:
                return None

        while remaining_budget > 0:
            selected, _deferred = self.select_dispatchable_specs(
                max_slots=remaining_budget,
                spec_id=normalized_spec_id,
                worker_role=effective_role,
                owner_filter=effective_owner,
            )
            if not selected:
                break

            envelopes = self._read_handoff_envelopes(pull_first=False)
            claimed: list[tuple[SpecContract, RunRecord, list[Lesson]]] = []
            for candidate in selected:
                if candidate.id in handled_ids:
                    continue
                claim_stage = self._resolve_claim_stage(
                    candidate,
                    effective_role=effective_role,
                    envelopes_by_id=envelopes,
                )
                claim_result = self.claim_spec_run(candidate, stage=claim_stage)
                if claim_result is None:
                    continue
                run_record, active_lessons = claim_result
                claimed.append((candidate, run_record, active_lessons))
                handled_ids.add(candidate.id)

            if not claimed:
                break

            if len(claimed) == 1:
                spec_item, run_item, lessons_item = claimed[0]
                finished = _execute_claimed(spec_item, run_item, lessons_item)
                if finished is not None:
                    processed.append(finished)
            else:
                max_workers = max(1, min(len(claimed), self.config.max_concurrent_runs))
                with ThreadPoolExecutor(
                    max_workers=max_workers,
                    thread_name_prefix="fc-worker",
                ) as executor:
                    futures = [
                        executor.submit(_execute_claimed, spec_item, run_item, lessons_item)
                        for spec_item, run_item, lessons_item in claimed
                    ]
                    for fut in futures:
                        finished = fut.result()
                        if finished is not None:
                            processed.append(finished)

            remaining_budget -= len(claimed)
            if normalized_spec_id is not None:
                break

        return processed

    def execute_spec(
        self,
        spec: SpecContract,
        *,
        worker_role: WorkerRole | str | None = None,
        claimed_run: RunRecord | None = None,
        active_lessons: list[Lesson] | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        """Execute full Dispatch -> Converge lifecycle for `spec` (single-host or solo mode)."""
        if spec.is_promotion:
            return self.execute_promotion(
                spec,
                claimed_run=claimed_run,
                stop_event=stop_event,
            )

        effective_role = _normalize_worker_role(worker_role, self.config.worker_role)
        outcome = self._dispatch_spec_internal(
            spec,
            run_stage=RunStage.FULL,
            keep_worktree_on_success=True,
            claimed_run=claimed_run,
            active_lessons=active_lessons,
            stop_event=stop_event,
        )
        if outcome.envelope is None:
            return outcome.run

        return self.converge_spec(
            spec,
            handoff=outcome.envelope,
            pr=outcome.pr,
            worker_role=effective_role,
            active_lessons=active_lessons,
            stop_event=stop_event,
            _existing_run=outcome.run,
            _existing_worktree=outcome.worktree_path,
            _existing_base_sha=outcome.base_sha,
            _existing_reviewed_head_sha=outcome.reviewed_head_sha,
        )

    def approve_pr(self, spec_id: str, *, approver: str = "engineer") -> RunRecord:
        """Record human PR approval for `spec_id` and drive merge if awaiting approval."""
        spec = self.spec_store.get_spec(spec_id)
        run = self.store.get_latest_run_for_spec(spec.id)
        if run is None or run.pr_number is None:
            raise ValueError(f"Spec {spec.id} does not have an open Pull Request to approve")

        pr = self.host.approve_pull_request(pr_number=run.pr_number, approver=approver)
        run = self.store.update_run(run.model_copy(update={"pr_approved": pr.approved}))
        self.store.append_event(
            "pr.approved",
            f"PR #{pr.number} for {spec.id} approved by {approver}.",
            spec_id=spec.id,
            run_id=run.id,
        )

        if (
            run.phase == RunPhase.NEEDS_HUMAN
            and run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
            and pr.approved
            and pr.checks_status == CheckStatus.PASSED
            and pr.mergeable
        ):
            return self._complete_merge(spec, run, pr)
        return run

    def retry_spec(self, spec_id: str) -> SpecContract:
        """Reset a `needs_human` Spec back to `ready` and abort the paused run."""
        spec = self.spec_store.get_spec(spec_id)
        latest = self.store.get_latest_run_for_spec(spec.id)
        if latest is not None and (
            latest.phase == RunPhase.NEEDS_HUMAN
            or (latest.stage == RunStage.DISPATCH and latest.finished_at is not None)
        ):
            if latest.worktree_path:
                self.sandbox.cleanup_worktree(Path(latest.worktree_path))
            self.store.update_run(
                latest.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Superseded by human retry.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self._channel_project_id(), spec.id)
        updated_spec = (
            self.spec_store.set_status(spec.id, SpecStatus.READY)
            if spec.status != SpecStatus.READY
            else spec
        )
        self.sync_specs()
        self.store.append_event(
            "spec.retried",
            f"Reset {spec.id} to ready for retry.",
            spec_id=spec.id,
        )
        return updated_spec

    def abort_spec(self, spec_id: str) -> SpecContract:
        """Abort any in-flight or paused run for `spec_id` and return Spec to `closed`."""
        spec = self.spec_store.get_spec(spec_id)
        latest = self.store.get_latest_run_for_spec(spec.id)
        if latest is not None and latest.phase not in {RunPhase.MERGED, RunPhase.ABORTED}:
            if latest.worktree_path:
                self.sandbox.cleanup_worktree(Path(latest.worktree_path))
            self.store.update_run(
                latest.model_copy(
                    update={
                        "phase": RunPhase.ABORTED,
                        "status_reason": "Aborted by engineer.",
                        "finished_at": utc_now_iso(),
                    }
                )
            )
        if self._handoff_enabled():
            assert self.handoff_channel is not None
            with contextlib.suppress(HandoffError):
                self.handoff_channel.clear_envelope(self._channel_project_id(), spec.id)
        updated_spec = self.spec_store.set_status(spec.id, SpecStatus.CLOSED)
        self.sync_specs()
        self.store.append_event(
            "run.aborted",
            f"Aborted execution and closed {spec.id}.",
            spec_id=spec.id,
            run_id=latest.id if latest else None,
        )
        return updated_spec
