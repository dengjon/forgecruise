"""ForgeCruise engine operations."""

from __future__ import annotations

import secrets
import threading
from datetime import timedelta
from typing import Any

from forgecruise.budget import (
    BudgetViolation,
    apply_budget_increment,
    evaluate_budget_limits,
    record_budget_consumption,
)
from forgecruise.delivery import Delivery
from forgecruise.errors import (
    ForbiddenError,
    GateBlockedError,
    InfraError,
    LeaseStaleError,
    NotFoundError,
    ProtectedPathViolationError,
    StateTransitionError,
    ValidationError,
)
from forgecruise.evidence import Issuer
from forgecruise.invariants import (
    validate_task_graph,
)
from forgecruise.merging import Merging
from forgecruise.metering import Metering
from forgecruise.models import (
    Actor,
    ActorRole,
    Attempt,
    AttemptState,
    DependencyKind,
    ExceptionRecord,
    ExceptionRootCause,
    ExceptionState,
    ExperimentRecord,
    ExperimentState,
    HarnessEvent,
    NodeState,
    PlanDraft,
    RevisionStatus,
    Run,
    RunState,
)
from forgecruise.planning import Planning
from forgecruise.ports import (
    AgentRunner,
    ArtifactStore,
    Clock,
    StateRepository,
    SystemClock,
    VCSProvider,
    Verifier,
)
from forgecruise.scheduler import Scheduler
from forgecruise.state import ALLOWED_TRANSITIONS, TERMINAL_STATES, _new_id


class ForgeCruiseEngine(Planning, Delivery, Merging, Metering):
    def __init__(
        self,
        *,
        repo: StateRepository,
        object_store: ArtifactStore,
        vcs: VCSProvider,
        agent: AgentRunner,
        verifier: Verifier,
        clock: Clock | None = None,
        signing_key: bytes | None = None,
    ) -> None:
        self.issuer = Issuer(signing_key or secrets.token_bytes(32))
        self.locks: dict[str, threading.RLock] = {}
        self.repo = repo
        self.scheduler = Scheduler(self)
        self.object_store = object_store
        self.vcs = vcs
        self.agent = agent
        self.verifier = verifier
        self.clock: Clock = clock or SystemClock()
        self.heartbeat = None

    def _emit(
        self,
        *,
        event_type: str,
        project_id: str,
        aggregate_id: str,
        actor: str,
        cause: str = "",
        data: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> HarnessEvent:
        ev = HarnessEvent(
            id=event_id or _new_id("ev"),
            type=event_type,
            project=project_id,
            aggregate=aggregate_id,
            at=self.clock.now(),
            actor=actor,
            cause=cause,
            data=data or {},
        )
        from forgecruise.receipts import checkpoint

        with self.repo.transaction():
            event = self.repo.append_event(ev)
            checkpoint(self.repo, event)
            return event

    def _transition_run(
        self,
        run: Run,
        target: RunState,
        *,
        actor: str,
        cause: str = "",
        substate: str = "",
        bump_lease: bool = False,
        updates: dict[str, Any] | None = None,
        event_type: str | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> Run:
        if run.state != target and target not in ALLOWED_TRANSITIONS[run.state]:
            raise StateTransitionError(
                f"Invalid run transition {run.state.value} -> {target.value} on {run.run_id}",
                details={"run_id": run.run_id, "from": run.state.value, "to": target.value},
            )
        prev_state = run.state
        patch: dict[str, Any] = {
            "state": target,
            "substate": substate,
            "retry_at": None,
            "version": run.version + 1,
            "updated_at": self.clock.now(),
        }
        if bump_lease:
            patch["lease_epoch"] = run.lease_epoch + 1
        if updates:
            patch.update(updates)
        updated = run.model_copy(update=patch)
        self.repo.save_run(updated)
        if target == RunState.CLOSED:
            # Shared issues stay actionable until the last affected run has finished.
            for issue in self.repo.list_exceptions(run_id=run.run_id):
                if issue.state == ExceptionState.OPEN and all(
                    self.repo.get_run(rid).state in TERMINAL_STATES
                    for rid in {issue.run_id, *issue.affected_run_ids}
                ):
                    self.repo.save_exception(
                        issue.model_copy(
                            update={
                                "state": ExceptionState.DISMISSED,
                                "resolved_at": self.clock.now(),
                                "resolved_by": actor,
                                "resolution_note": "All affected runs closed",
                            }
                        )
                    )
            revision = self.repo.get_revision(run.revision_id)
            if revision.status == RevisionStatus.APPROVED:
                self._invalidate_run_artifacts(run, "closed")
                self.repo.save_revision(
                    revision.model_copy(update={"status": RevisionStatus.WITHDRAWN})
                )
                self._propagate_upstream_invalidation(
                    project_id=run.project_id,
                    superseded_revision_id=run.revision_id,
                    new_revision_id="withdrawn",
                    actor=actor,
                )
        self._emit(
            event_type=event_type or f"Run{target.value}",
            project_id=updated.project_id,
            aggregate_id=updated.run_id,
            actor=actor,
            cause=cause,
            data={
                "from": prev_state.value,
                "to": target.value,
                "substate": substate,
                "lease_epoch": updated.lease_epoch,
                **(event_data or {}),
            },
        )
        return updated

    def _block_run_with_exception(
        self,
        run: Run,
        *,
        root_cause: ExceptionRootCause,
        scope_key: str,
        summary: str,
        details: dict[str, Any],
        recovery_condition: str,
        actor: str,
        cause: str = "",
        assigned_role: ActorRole = ActorRole.ADMIN,
        bump_lease: bool = True,
    ) -> tuple[Run, ExceptionRecord]:
        exc = ExceptionRecord(
            exception_id=_new_id("exc"),
            project_id=run.project_id,
            run_id=run.run_id,
            root_cause=root_cause,
            scope_key=scope_key,
            summary=summary,
            details=details,
            recovery_condition=recovery_condition,
            affected_run_ids=[run.run_id],
            assigned_role=assigned_role,
            created_at=self.clock.now(),
        )
        stored_exc = self.repo.upsert_open_exception(exc)
        if run.state != RunState.BLOCKED and run.state not in TERMINAL_STATES:
            run = self._transition_run(
                run,
                RunState.BLOCKED,
                actor=actor,
                cause=cause or stored_exc.exception_id,
                substate=root_cause.value,
                bump_lease=bump_lease,
                event_type="RunBlocked",
                event_data={
                    "root_cause": root_cause.value,
                    "exception_id": stored_exc.exception_id,
                    "summary": summary,
                },
            )
        else:
            self._emit(
                event_type="ExceptionUpdated",
                project_id=run.project_id,
                aggregate_id=run.run_id,
                actor=actor,
                cause=stored_exc.exception_id,
                data={"root_cause": root_cause.value, "summary": summary},
            )
        return run, stored_exc

    def _dependency_wait(self, run, revision, *, require_all_merged):
        waiting = []
        for dep in revision.dependencies:
            upstream = self.repo.get_revision(dep.upstream_revision_id)
            parent = self.repo.get_run_by_revision(dep.upstream_revision_id)
            if (
                not upstream
                or upstream.status != RevisionStatus.APPROVED
                or upstream.contract_digest != dep.contract_digest
                or not parent
                or parent.state == RunState.CLOSED
            ):
                return self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.DEPENDENCY_INVALIDATED,
                    scope_key="upstream:" + dep.upstream_revision_id,
                    summary="Upstream can no longer merge",
                    details={"upstream": dep.upstream_revision_id},
                    recovery_condition="Rebind to an approved revision",
                    actor="scheduler",
                )[0]
            if (
                require_all_merged or dep.kind == DependencyKind.MERGE_FIRST
            ) and parent.state != RunState.MERGED:
                waiting.append(dep.upstream_revision_id)
        if not waiting:
            return None
        prefix = "waiting_upstream_merge:" if require_all_merged else "waiting_upstream:"
        substate = prefix + ",".join(waiting)
        if run.substate == substate:
            return run
        return self._transition_run(
            run, run.state, actor="scheduler", substate=substate, event_type="DependencyWaiting"
        )

    def _trip_budget_fuse(
        self,
        run: Run,
        violation: BudgetViolation,
        *,
        actor: str,
        cause: str = "",
    ) -> tuple[Run, ExceptionRecord]:
        return self._block_run_with_exception(
            run,
            root_cause=ExceptionRootCause.BUDGET_EXHAUSTED,
            scope_key=f"budget:{run.run_id}",
            summary=violation.summary,
            details=violation.to_dict(),
            recovery_condition="Authorized admin grants incremental budget or closes run",
            actor=actor,
            cause=cause,
            assigned_role=ActorRole.ADMIN,
        )

    def _record_and_guard_budget(
        self,
        run: Run,
        *,
        attempt_id: str,
        seq: int,
        actor: str,
        repair_rounds_delta: int = 0,
        infra_retries_delta: int = 0,
        wall_ms_delta: int = 0,
        tokens_delta: int = 0,
        guard: bool = True,
    ) -> tuple[Run, BudgetViolation | None]:
        updated, applied, violation = record_budget_consumption(
            self.repo,
            run,
            attempt_id=attempt_id,
            seq=seq,
            recorded_at=self.clock.now(),
            repair_rounds_delta=repair_rounds_delta,
            infra_retries_delta=infra_retries_delta,
            wall_ms_delta=wall_ms_delta,
            tokens_delta=tokens_delta,
        )
        self.repo.save_run(updated)
        if applied:
            self._emit(
                event_type="UsageRecorded",
                project_id=run.project_id,
                aggregate_id=run.run_id,
                actor=actor,
                cause=attempt_id,
                data={
                    "tokens": tokens_delta,
                    "wall_ms": wall_ms_delta,
                    "repairs": repair_rounds_delta,
                    "retries": infra_retries_delta,
                    "currency": run.budget_limits.cost_currency,
                    "cost": updated.budget_usage.total_cost_amount
                    - run.budget_usage.total_cost_amount
                    if updated.budget_usage.cost_unit == "known"
                    else None,
                },
            )
        if guard and violation is not None and updated.state not in TERMINAL_STATES:
            blocked_run, _ = self._trip_budget_fuse(
                updated, violation, actor=actor, cause=attempt_id
            )
            return blocked_run, violation
        return updated, None

    def plan_and_start_run(self, run_id: str, *, actor: Actor | None = None) -> Run:
        """Transition Queued/Repair -> Running after verifying deps, budget, and TaskGraph."""
        actor_id = actor.actor_id if actor else "scheduler"
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state not in (RunState.QUEUED, RunState.REPAIR):
                raise StateTransitionError(
                    f"Run {run_id!r} must be Queued or Repair to start, got {run.state.value}"
                )
            rev = self.repo.get_revision(run.revision_id)
            assert rev is not None
            if rev.status != RevisionStatus.APPROVED:
                blocked, _ = self._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.DEPENDENCY_INVALIDATED,
                    scope_key=f"revision:{rev.revision_id}",
                    summary=f"Revision {rev.revision_id} is no longer Approved ({rev.status})",
                    details={"revision_id": rev.revision_id, "status": rev.status.value},
                    recovery_condition="Close superseded run",
                    actor=actor_id,
                )
                return blocked

            violation = evaluate_budget_limits(run.budget_limits, run.budget_usage)
            if violation is not None:
                blocked, _ = self._trip_budget_fuse(run, violation, actor=actor_id)
                return blocked

            wait = self._dependency_wait(run, rev, require_all_merged=False)
            if wait:
                return wait

            graph = self.repo.get_task_graph(run.run_id)
            epoch = run.lease_epoch
        if graph is None:
            run, planned = self._meter_phase(
                run, "plan", actor_id, lambda current: self.agent.plan(current, rev)
            )
            if planned is None:
                return run
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run.lease_epoch != epoch:
                raise LeaseStaleError("Stale plan")
            if graph is None:
                graph = planned
                try:
                    validate_task_graph(graph, rev)
                except ProtectedPathViolationError as exc:
                    blocked, _ = self._block_run_with_exception(
                        run,
                        root_cause=ExceptionRootCause.TAMPER_DETECTED,
                        scope_key=f"tamper:{run.run_id}",
                        summary=exc.message,
                        details=exc.details,
                        recovery_condition="Reject tampering task graph and revise plan",
                        actor=actor_id,
                    )
                    self._emit(
                        event_type="SecurityTamperBlocked",
                        project_id=run.project_id,
                        aggregate_id=run.run_id,
                        actor=actor_id,
                        data=exc.details,
                    )
                    return blocked
                graph = graph.model_copy(update={"graph_digest": graph.compute_digest()})
                self.repo.save_task_graph(graph)
            else:
                # Reset failed/pending nodes when resuming from Repair
                failed = set(run.feedback[-1].get("clauses", [])) if run.feedback else set()
                reopen = {
                    n.node_id
                    for n in graph.nodes
                    if not failed or failed.intersection(n.clause_ids)
                }
                if run.feedback and "errors" in run.feedback[-1]:
                    reopen = {failure["node"] for failure in run.feedback[-1]["errors"]}
                for _ in graph.nodes:
                    reopen.update(
                        n.node_id for n in graph.nodes if reopen.intersection(n.depends_on)
                    )
                reset_nodes = [
                    n.model_copy(update={"state": NodeState.PENDING})
                    if n.state != NodeState.SUCCEEDED
                    or run.state == RunState.REPAIR
                    and (not run.feedback or n.node_id in reopen)
                    else n
                    for n in graph.nodes
                ]
                graph = graph.model_copy(update={"nodes": reset_nodes})
                self.repo.save_task_graph(graph)

            return self._transition_run(
                run,
                RunState.RUNNING,
                actor=actor_id,
                substate="executing_nodes",
            )

    def submit_attempt_writeback(
        self,
        *,
        attempt_id: str,
        lease_epoch: int,
        state: AttemptState,
        wall_ms: int = 0,
        tokens_used: int = 0,
        error: str | None = None,
    ) -> Attempt:
        """Persist an attempt writeback strictly guarded by WHERE attempt_id=? AND lease_epoch=?."""
        with self.repo.transaction():
            attempt = self.repo.get_attempt(attempt_id)
            if attempt is None:
                raise NotFoundError(f"Attempt {attempt_id!r} not found")
            run = self.repo.get_run(attempt.run_id)
            assert run is not None
            if (
                run.state != RunState.RUNNING
                or attempt.state != AttemptState.RUNNING
                or run.lease_epoch != lease_epoch
                or attempt.lease_epoch != lease_epoch
            ):
                raise LeaseStaleError(
                    f"Rejected stale writeback for attempt {attempt_id!r}: "
                    f"writeback lease_epoch={lease_epoch}, current={run.lease_epoch}, "
                    f"run_state={run.state.value}",
                    details={
                        "attempt_id": attempt_id,
                        "writeback_lease_epoch": lease_epoch,
                        "current_lease_epoch": run.lease_epoch,
                        "run_state": run.state.value,
                    },
                )
            updated = attempt.model_copy(
                update={
                    "state": state,
                    "wall_ms": wall_ms,
                    "tokens_used": tokens_used,
                    "error": error,
                    "ended_at": self.clock.now(),
                }
            )
            self.repo.save_attempt(updated, expected_lease_epoch=lease_epoch)
            return updated

    def drive_run(self, run_id: str, *, actor: Actor | None = None, max_cycles: int = 10) -> Run:
        with self.locks.setdefault(run_id, threading.RLock()):
            run = self.repo.get_run(run_id)
            if run and (run.remote_pending or (run.retry_at and self.clock.now() < run.retry_at)):
                return run
            try:
                return self._drive(run_id, actor, max_cycles)
            except (ProtectedPathViolationError, InfraError, OSError) as exc:
                with self.repo.transaction():
                    current = self.repo.get_run(run_id)
                    if not current or current.state in TERMINAL_STATES or current.remote_pending:
                        raise
                    if current.state == RunState.BLOCKED:
                        return current
                    if isinstance(exc, (InfraError, OSError)):
                        current, violation = self._record_and_guard_budget(
                            current,
                            attempt_id=_new_id("retry"),
                            seq=1,
                            actor="scheduler",
                            infra_retries_delta=1,
                        )
                        if violation:
                            return current
                        delay = min(60, 2 ** min(current.budget_usage.infra_retries_used, 6))
                        return self._transition_run(
                            current,
                            current.state,
                            actor="scheduler",
                            substate="retry_backoff",
                            updates={"retry_at": self.clock.now() + timedelta(seconds=delay)},
                            event_type="RetryScheduled",
                            event_data={"delay_seconds": delay, "error": type(exc).__name__},
                        )
                    kind = ExceptionRootCause.TAMPER_DETECTED
                    return self._block_run_with_exception(
                        current,
                        root_cause=kind,
                        scope_key=f"{kind}:{run_id}",
                        summary=type(exc).__name__,
                        details={},
                        recovery_condition="Review runtime and isolation",
                        actor="scheduler",
                    )[0]

    def _drive(self, run_id, actor, max_cycles):
        """Execute a run forward until it reaches Ready, Blocked, Merged, Closed, or waiting."""
        actor_id = actor.actor_id if actor else "scheduler"
        for _ in range(max_cycles):
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state in (
                RunState.READY,
                RunState.ACCEPTED,
                RunState.MERGED,
                RunState.BLOCKED,
                RunState.CLOSED,
            ):
                return run
            if run.state in (RunState.QUEUED, RunState.REPAIR):
                run = self.plan_and_start_run(run_id, actor=actor)
                if run.state != RunState.RUNNING:
                    return run
            if run.state == RunState.RUNNING:
                run = self.scheduler.execute(run.run_id, actor_id)
                if run.state != RunState.CHECKING:
                    if run.state == RunState.REPAIR:
                        continue
                    return run
            if run.state == RunState.CHECKING:
                run = self._checking_phase(run.run_id, actor_id=actor_id)
                if run.state == RunState.REPAIR:
                    continue
                return run
        final = self.repo.get_run(run_id)
        assert final is not None
        return final

    def cancel_run(self, run_id: str, *, reason: str, actor: Actor) -> Run:
        running = [
            a.attempt_id for a in self.repo.list_attempts(run_id) if a.state == AttemptState.RUNNING
        ]
        result = self._cancel(run_id, reason, actor)
        if result.state == RunState.CLOSED:
            for key in [
                run_id + ":plan",
                run_id + ":verify",
                run_id + ":review",
                *running,
            ]:
                self.agent.stop(key)
        return result

    def _cancel(self, run_id, reason, actor):
        """Withdraw/cancel a run. Honors 'waiting_remote_verdict' if remote request in flight."""
        with self.repo.transaction():
            run = self.repo.get_run(run_id)
            if run is None:
                raise NotFoundError(f"Run {run_id!r} not found")
            if run.state in TERMINAL_STATES:
                raise StateTransitionError(f"Run {run_id!r} is already terminal ({run.state})")
            revision = self.repo.get_revision(run.revision_id)
            if (
                actor.role not in (ActorRole.SYSTEM, ActorRole.ADMIN)
                and actor.actor_id != revision.author
            ):
                raise ForbiddenError("Only owner or admin may cancel")
            if not reason.strip():
                raise ValidationError("Reason required")
            if run.remote_pending or (
                run.state == RunState.ACCEPTED
                and run.substate not in ("waiting_ci", "waiting_native_approval")
            ):
                updated = run.model_copy(
                    update={
                        "substate": "waiting_remote_verdict",
                        "cancel_requested": True,
                        "updated_at": self.clock.now(),
                    }
                )
                self.repo.save_run(updated)
                self._emit(
                    event_type="RunCancelDeferred",
                    project_id=run.project_id,
                    aggregate_id=run.run_id,
                    actor=actor.actor_id,
                    data={"reason": reason, "status": "waiting_remote_verdict"},
                )
                return updated

            run = self._settle_interrupted(run, actor.actor_id, cancel=True)
            self._invalidate_run_artifacts(run, "cancelled")
            if run.state != RunState.BLOCKED:
                run = self._transition_run(
                    run,
                    RunState.BLOCKED,
                    actor=actor.actor_id,
                    substate="cancelling",
                    bump_lease=True,
                )
            return self._transition_run(
                run,
                RunState.CLOSED,
                actor=actor.actor_id,
                substate="cancelled",
                bump_lease=True,
                event_data={"reason": reason},
            )

    def resolve_exception(
        self,
        *,
        exception_id: str,
        actor: Actor,
        note: str,
        action: str = "requeue",
        budget_increment: dict[str, Any] | None = None,
    ) -> tuple[ExceptionRecord, Run]:
        """Resolve an open exception; strictly enforces admin or solo-mode authority (R11)."""
        with self.repo.transaction():
            exc = self.repo.get_exception(exception_id)
            if exc is None:
                raise NotFoundError(f"Exception {exception_id!r} not found")
            if action == "requeue" and exc.root_cause in (
                ExceptionRootCause.MERGE_TREE_MISMATCH,
                ExceptionRootCause.DEPENDENCY_INVALIDATED,
                ExceptionRootCause.TAMPER_DETECTED,
            ):
                raise GateBlockedError("Close and approve a corrected revision")
            if action not in ("close", "requeue") or not note.strip():
                raise ValidationError("Action and reason required")
            if exc.state != ExceptionState.OPEN:
                raise StateTransitionError(f"Exception {exception_id!r} is already {exc.state}")

            now = self.clock.now()
            resolved_exc = exc.model_copy(
                update={
                    "state": ExceptionState.RESOLVED,
                    "resolved_by": actor.actor_id,
                    "resolution_note": note,
                    "budget_increment": budget_increment,
                    "resolved_at": now,
                }
            )
            self.repo.save_exception(resolved_exc)

            results = {}
            primary = True
            for rid in dict.fromkeys([exc.run_id, *exc.affected_run_ids]):
                before = self.repo.get_run(rid)
                results[rid] = self._apply_resolution(
                    exc, before, actor, action, budget_increment, primary
                )
                if before.state == RunState.BLOCKED:
                    primary = False
            return resolved_exc, results[exc.run_id]

    def _apply_resolution(self, exc, run, actor, action, budget_increment, primary):
        exception_id = exc.exception_id
        if run is None or run.project_id != exc.project_id:
            raise NotFoundError("Affected run not found")

        is_authorized = actor.role == ActorRole.ADMIN or (
            run.solo_mode and actor.role in (ActorRole.SOLO, ActorRole.ADMIN)
        )
        if not is_authorized:
            raise ForbiddenError(
                f"Actor {actor.actor_id!r} with role {actor.role.value!r} cannot resolve "
                f"exception {exception_id!r}",
                details={"actor": actor.actor_id, "role": actor.role.value},
            )
        if run.state in TERMINAL_STATES:
            return run
        if run.remote_pending:
            raise GateBlockedError("Remote reconciliation required")
        run = self._settle_interrupted(run, actor.actor_id)
        new_limits = (
            apply_budget_increment(run.budget_limits, budget_increment)
            if budget_increment
            else run.budget_limits
        )

        if run.state == RunState.BLOCKED:
            if action == "requeue" and (
                evaluate_budget_limits(new_limits, run.budget_usage)
                or any(
                    x.state == ExceptionState.OPEN
                    for x in self.repo.list_exceptions(run_id=run.run_id)
                )
            ):
                raise GateBlockedError("Unresolved conditions or insufficient budget")
            target = RunState.CLOSED if action == "close" else RunState.QUEUED
            run = self._transition_run(
                run,
                target,
                actor=actor.actor_id,
                cause=exception_id,
                substate="exception_resolved",
                bump_lease=True,
                updates={"budget_limits": new_limits},
                event_type="ExceptionResolved" if primary else "ExceptionResolutionApplied",
                event_data={
                    "exception_id": exception_id,
                    "action": action,
                    "budget_increment": budget_increment,
                },
            )
        return run

    def compute_harness_metrics(self, project_id: str | None = None) -> dict[str, Any]:
        from forgecruise.harness import metrics

        return metrics(self, project_id)

    def propose_experiment(
        self,
        *,
        project_id: str,
        hypothesis: str,
        baseline_policy: str,
        candidate_policy: str,
        stop_condition: str,
        rollback_policy: str,
        actor: Actor,
    ) -> ExperimentRecord:
        if any(
            forbidden in hypothesis.lower()
            for forbidden in ("bypass protection", "raise budget", "skip m4", "disable review")
        ):
            raise GateBlockedError(
                "Harness proposal may not modify permissions, budget caps, or repository gates"
            )
        now = self.clock.now()
        exp = ExperimentRecord(
            experiment_id=_new_id("exp"),
            project_id=project_id,
            hypothesis=hypothesis,
            baseline_policy=baseline_policy,
            candidate_policy=candidate_policy,
            stop_condition=stop_condition,
            rollback_policy=rollback_policy,
            state=ExperimentState.PROPOSED,
            created_at=now,
            updated_at=now,
        )
        with self.repo.transaction():
            if (baseline_policy, candidate_policy, rollback_policy) != (
                "policy-v1",
                "policy-v2",
                "policy-v1",
            ) or stop_condition != "regression_detected":
                raise GateBlockedError("Only reviewed scheduling profiles are permitted")
            if any(
                x.state
                not in (
                    ExperimentState.ROLLED_BACK,
                    ExperimentState.L1_FAILED,
                    ExperimentState.REJECTED,
                )
                for x in self.repo.list_experiments(project_id)
            ):
                raise GateBlockedError("An experiment is already active")
            from forgecruise.models import Clause

            plan = self.create_plan(
                project_id=project_id,
                plan_id=exp.experiment_id,
                actor=actor,
                draft=PlanDraft(
                    title="Harness · " + hypothesis,
                    summary="Compare scheduling with one and two slots. Stop on regression.",
                    clauses=[
                        Clause(
                            clause_id="L1", title="Improve delivery time without lowering quality"
                        )
                    ],
                ),
            )
            self.create_revision(plan_id=plan.plan_id, actor=actor)
            exp = exp.model_copy(update={"proposal_plan_id": plan.plan_id})
            self.repo.save_experiment(exp)
            self._emit(
                event_type="ExperimentProposed",
                project_id=project_id,
                aggregate_id=exp.experiment_id,
                actor=actor.actor_id,
                data={"baseline": baseline_policy, "candidate": candidate_policy},
            )
        return exp
