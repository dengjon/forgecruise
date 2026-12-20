"""Lease-bound waves. Workers never write run state or touch remote credentials."""

from concurrent.futures import ThreadPoolExecutor
from graphlib import TopologicalSorter
from threading import BoundedSemaphore
from uuid import uuid4

from forgecruise.budget import token_limit
from forgecruise.errors import (
    InfraError,
    LeaseStaleError,
    PatchConflictError,
    ProtectedPathViolationError,
)
from forgecruise.invariants import normalize_repo_path, paths_overlap, validate_patch_paths
from forgecruise.models import Attempt, AttemptState, ExceptionRootCause, NodeState, RunState
from forgecruise.ports import AgentExecutionResult


def latest_outputs(repo, graph, parents=None):
    edges = {n.node_id: n.depends_on for n in graph.nodes}
    selected = set(edges if parents is None else parents)
    order = list(TopologicalSorter(edges).static_order())
    for node in reversed(order):
        if node in selected:
            selected.update(edges[node])
    latest = {
        a.node_id: a for a in repo.list_attempts(graph.run_id) if a.state == AttemptState.SUCCEEDED
    }
    return [latest[node] for node in order if node in selected]


class Scheduler:
    def __init__(self, engine):
        self.engine = engine
        self.repo = engine.repo
        self.slots = BoundedSemaphore(2)

    def execute(self, run_id, actor):
        e = self.engine
        while True:
            with self.repo.transaction():
                run = self.repo.get_run(run_id)
                if run.state != RunState.RUNNING:
                    return run
                rev = self.repo.get_revision(run.revision_id)
                graph = self.repo.get_task_graph(run_id)
                done = {n.node_id for n in graph.nodes if n.state == NodeState.SUCCEEDED}
                if len(done) == len(graph.nodes):
                    wait = e._dependency_wait(run, rev, require_all_merged=True)
                    if wait:
                        return wait
                    return e._transition_run(
                        run, RunState.CHECKING, actor=actor, substate="verifying"
                    )
                wave = []
                locked = []
                for node in graph.nodes:
                    if node.node_id in done or not done.issuperset(node.depends_on):
                        continue
                    paths = list(map(normalize_repo_path, node.write_paths))
                    if any(paths_overlap(a, b) for a in paths for b in locked):
                        continue
                    locked.extend(paths)
                    wave.append(node)
                    if len(wave) >= min(2, run.budget_limits.max_concurrent_slots):
                        break
                if not wave:
                    raise InfraError("No viable scheduling frontier")
                limits = run.budget_limits
                usage = run.budget_usage
                tokens = token_limit(run)
                wall = limits.max_total_wall_ms - usage.total_wall_ms
                if min(tokens, wall) < 1:
                    raise InfraError("No reservable budget remains")
                wave = wave[: min(tokens, wall)]
                wall = min(wall // len(wave), limits.max_attempt_wall_ms)
                tokens //= len(wave)
                tickets = []
                prior = self.repo.list_attempts(run_id)
                for node in wave:
                    ticket = Attempt(
                        attempt_id="att-" + uuid4().hex,
                        run_id=run_id,
                        node_id=node.node_id,
                        attempt_seq=1
                        + max(
                            (a.attempt_seq for a in prior if a.node_id == node.node_id), default=0
                        ),
                        lease_epoch=run.lease_epoch,
                        agent_adapter=e.agent.adapter_name,
                        session_id=uuid4().hex,
                        state=AttemptState.RUNNING,
                        started_at=e.clock.now(),
                    )
                    self.repo.save_attempt(ticket)
                    self.repo.execute(
                        "INSERT INTO reservations VALUES(?,?,?,?)",
                        (ticket.attempt_id, run_id, tokens, wall),
                    )
                    tickets.append(ticket)
                    e._emit(
                        event_type="AttemptStarted",
                        project_id=run.project_id,
                        aggregate_id=run_id,
                        actor=actor,
                        cause=ticket.attempt_id,
                        data={"node": node.node_id, "tokens": tokens, "wall": wall},
                    )
                self.repo.save_task_graph(
                    graph.model_copy(
                        update={
                            "nodes": [
                                n.model_copy(update={"state": NodeState.RUNNING})
                                if n in wave
                                else n
                                for n in graph.nodes
                            ]
                        }
                    )
                )
            e.heartbeat = e.clock.now()
            scoped = run.model_copy(
                update={
                    "budget_limits": limits.model_copy(
                        update={
                            "max_tokens": usage.total_tokens + tokens,
                            "max_attempt_wall_ms": wall,
                        }
                    )
                }
            )

            def start(node, ticket, scoped=scoped, rev=rev, graph=graph):
                with self.slots:
                    result = None
                    if self.repo.get_run(run_id).lease_epoch != ticket.lease_epoch:
                        raise LeaseStaleError("Attempt cancelled")
                    try:
                        if hasattr(e.agent, "prepare_node"):
                            e.agent.prepare_node(
                                scoped,
                                rev,
                                node,
                                latest_outputs(self.repo, graph, node.depends_on),
                                e.object_store,
                            )
                        result = e.agent.start(scoped, rev, node, ticket)
                        paths = validate_patch_paths(
                            result.changed_paths,
                            node.write_paths,
                            rev.protected_paths,
                            symlinks=result.symlinks,
                            approved_paths=rev.approved_paths,
                        )
                        if result.succeeded and not result.patch_bytes:
                            raise InfraError("Missing candidate patch")
                        return result, paths, False
                    except PatchConflictError:
                        return (
                            AgentExecutionResult(
                                False, ticket.session_id, 0, 0, error="patch_conflict"
                            ),
                            [],
                            False,
                        )
                    except (ProtectedPathViolationError, OSError, InfraError) as exc:
                        report = {
                            **(e.agent.inspect(ticket.attempt_id) or {}),
                            **getattr(exc, "details", {}),
                        }
                        rejected = isinstance(exc, ProtectedPathViolationError)
                        missing = (
                            str(exc) == "Missing provider usage"
                            or report.get("error") == "Missing provider usage"
                        )
                        return (
                            AgentExecutionResult(
                                False,
                                ticket.session_id,
                                result.wall_ms if result else report.get("wall_ms", 0),
                                result.tokens_used if result else report.get("tokens_used", 0),
                                infra_failure=not rejected,
                                error="Missing provider usage"
                                if missing
                                else str(exc)
                                if rejected
                                else type(exc).__name__,
                            ),
                            [],
                            rejected,
                        )

            with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                futures = [pool.submit(start, n, t) for n, t in zip(wave, tickets, strict=True)]
                results = [f.result() for f in futures]
            with self.repo.transaction():
                run = self.repo.get_run(run_id)
                if run.lease_epoch != tickets[0].lease_epoch or run.state != RunState.RUNNING:
                    raise LeaseStaleError("Result belongs to a cancelled lease")
                defects = []
                tamper = []
                completed = set()
                for (result, paths, rejected), ticket in zip(results, tickets, strict=True):
                    run, violation = e._record_and_guard_budget(
                        run,
                        attempt_id=ticket.attempt_id,
                        seq=4 if result.error == "Missing provider usage" else 1,
                        actor=actor,
                        wall_ms_delta=result.wall_ms,
                        tokens_delta=result.tokens_used,
                    )
                    self.repo.execute(
                        "DELETE FROM reservations WHERE attempt_id=?", (ticket.attempt_id,)
                    )
                    state = AttemptState.FAILED
                    patch = None
                    if rejected:
                        state = AttemptState.REJECTED
                        tamper.append(result.error)
                    if result.error == "Missing provider usage":
                        self.repo.execute(
                            "INSERT INTO reservations VALUES(?,?,?,?)",
                            (
                                ticket.attempt_id,
                                run_id,
                                max(0, tokens - result.tokens_used),
                                max(0, wall - result.wall_ms),
                            ),
                        )
                        if not rejected and not violation:
                            run, _ = e._block_run_with_exception(
                                run,
                                root_cause=ExceptionRootCause.INFRA_FAILURE,
                                scope_key=f"meter:{run_id}",
                                summary="Provider usage unavailable",
                                details={},
                                recovery_condition="Reconcile provider usage",
                                actor=actor,
                            )
                    elif rejected:
                        pass
                    elif result.timed_out or violation:
                        state = AttemptState.TIMED_OUT
                        if not violation:
                            from forgecruise.budget import BudgetViolation

                            run, _ = e._trip_budget_fuse(
                                run,
                                BudgetViolation(
                                    "attempt_wall_ms", wall, result.wall_ms, "Timed out"
                                ),
                                actor=actor,
                                cause=ticket.attempt_id,
                            )
                    elif result.infra_failure:
                        run, _ = e._record_and_guard_budget(
                            run,
                            attempt_id=ticket.attempt_id,
                            seq=2,
                            actor=actor,
                            infra_retries_delta=1,
                        )
                    elif not result.succeeded:
                        defects.append({"node": ticket.node_id, "reason": result.error})
                    else:
                        state = AttemptState.SUCCEEDED
                        completed.add(ticket.node_id)
                        patch = e.object_store.put(result.patch_bytes, "text/x-diff")
                    self.repo.save_attempt(
                        ticket.model_copy(
                            update=dict(
                                state=state,
                                session_id=result.session_id,
                                patch_digest=patch,
                                changed_paths=paths,
                                error=result.error,
                                wall_ms=result.wall_ms,
                                tokens_used=result.tokens_used,
                                ended_at=e.clock.now(),
                            )
                        ),
                        expected_lease_epoch=ticket.lease_epoch,
                    )
                    e._emit(
                        event_type="AttemptFinished",
                        project_id=run.project_id,
                        aggregate_id=run_id,
                        cause=ticket.attempt_id,
                        actor=actor,
                        data={"state": state, "node": ticket.node_id, "error": result.error},
                    )
                self.repo.save_task_graph(
                    graph.model_copy(
                        update={
                            "nodes": [
                                n.model_copy(update={"state": NodeState.SUCCEEDED})
                                if n.node_id in completed
                                else n
                                for n in graph.nodes
                            ]
                        }
                    )
                )
                if tamper:
                    e._emit(
                        event_type="SecurityTamperBlocked",
                        project_id=run.project_id,
                        aggregate_id=run_id,
                        actor=actor,
                        data={"violations": tamper},
                    )
                    return e._block_run_with_exception(
                        run,
                        root_cause=ExceptionRootCause.TAMPER_DETECTED,
                        scope_key="tamper:" + run_id,
                        summary="Protected path violation",
                        details={"errors": tamper},
                        recovery_condition="Review rejected changes",
                        actor=actor,
                    )[0]
                if run.state == RunState.BLOCKED:
                    return run
                if any(d["reason"] == "patch_conflict" for d in defects):
                    return e._repair_conflict(run, actor, run.target_baseline_sha)
                if defects:
                    run, violation = e._record_and_guard_budget(
                        run,
                        attempt_id=tickets[0].attempt_id,
                        seq=3,
                        actor=actor,
                        repair_rounds_delta=1,
                    )
                    if violation:
                        return run
                    return e._transition_run(
                        run,
                        RunState.REPAIR,
                        actor=actor,
                        bump_lease=True,
                        updates={"feedback": [*run.feedback, {"errors": defects}]},
                    )
