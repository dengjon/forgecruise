"""Unattended progress, safety and accounting across scheduler ticks."""

import pytest

from forgecruise.errors import InfraError
from forgecruise.models import (
    Actor,
    ActorRole,
    DecisionAction,
    DependencyKind,
    ExceptionState,
    MergeIntentState,
    PlanDependency,
    RevisionStatus,
    RunState,
)
from forgecruise.sim.sim_agent import SimBehavior
from test_state_machine_and_propagation import _draft, _setup

author = Actor(actor_id="alice")
peer = Actor(actor_id="bob")
admin = Actor(actor_id="admin", role=ActorRole.ADMIN)


def create(e, name="example", deps=None):
    e.create_plan(project_id="p1", plan_id=name, draft=_draft(name, deps), actor=author)
    v = e.create_revision(plan_id=name, actor=author)
    return e.approve_revision(
        revision_id=v.revision_id, expected_digest=v.content_digest, actor=peer
    )[1]


def accept_pending(e):
    r = e.drive_run(create(e).run_id)
    b = e.repo.get_bundle(r.active_bundle_id)
    e.vcs.required_check_pending = True
    _, r, intent = e.decide_bundle(
        bundle_id=b.bundle_id,
        expected_digest=b.bundle_digest,
        actor=peer,
        action=DecisionAction.ACCEPT,
    )
    assert r.state == RunState.ACCEPTED and r.substate == "waiting_ci"
    assert not r.remote_pending and intent.state == MergeIntentState.PENDING
    return r, b


def test_wait_once_then_merge():
    e, repo, _, vcs = _setup()
    r, b = accept_pending(e)
    for _ in range(3):
        assert e.reconcile_run(r.run_id) == r
    assert not vcs.merge_executions
    vcs.required_check_pending = False
    assert e.reconcile_run(r.run_id).state == RunState.MERGED
    assert (
        len(repo.list_decisions(b.bundle_id))
        == len(vcs.publish_calls)
        == len(vcs.merge_executions)
        == 1
    )
    assert len(repo.list_merge_intents(r.run_id)) == 1
    m = e.compute_harness_metrics()
    assert m["human_coordination_avg"] == 1 and m["repeat_acceptances"] == 0


@pytest.mark.parametrize("mode", ["cancel", "drift", "protection"])
def test_pending_does_not_authorize_changed_inputs(mode):
    e, repo, _, vcs = _setup()
    r, b = accept_pending(e)
    if mode == "cancel":
        assert e.cancel_run(r.run_id, actor=author, reason="stop").state == RunState.CLOSED
    elif mode == "drift":
        vcs.push_target_branch("main")
    else:
        vcs.set_strict_protection(False)
    vcs.required_check_pending = False
    result = e.reconcile_run(r.run_id)
    assert result.state in (RunState.CLOSED, RunState.CHECKING, RunState.BLOCKED)
    assert not repo.get_bundle(b.bundle_id).valid and not vcs.merge_executions
    assert repo.list_merge_intents(r.run_id)[0].state != MergeIntentState.PENDING


@pytest.mark.parametrize("kind", [DependencyKind.MERGE_FIRST, DependencyKind.CONTRACT])
def test_close_upstream_resolves_group(kind):
    e, repo, _, _ = _setup()
    up = create(e, "up")
    dep = PlanDependency(
        upstream_plan_id="up",
        upstream_revision_id=up.revision_id,
        contract_digest=repo.get_revision(up.revision_id).contract_digest,
        kind=kind,
    )
    children = [create(e, "child" + str(i), [dep]) for i in range(2)]
    e.agent.set_script([SimBehavior(mode="exceed_tokens")])
    e.drive_run(up.run_id)
    for r in children:
        assert e.drive_run(r.run_id).substate.startswith("waiting_upstream")
    exc = repo.list_exceptions(run_id=up.run_id)[0]
    e.resolve_exception(exception_id=exc.exception_id, actor=admin, action="close", note="stop")
    assert repo.get_revision(up.revision_id).status == RevisionStatus.WITHDRAWN
    for r in children:
        assert repo.get_run(r.run_id).state == RunState.BLOCKED
        (shared,) = repo.list_exceptions(run_id=r.run_id)
        assert set(shared.affected_run_ids) == {x.run_id for x in children}
    e.resolve_exception(
        exception_id=shared.exception_id, actor=admin, action="close", note="replace"
    )
    assert all(repo.get_run(x.run_id).state == RunState.CLOSED for x in children)
    assert all(x.state != ExceptionState.OPEN for x in repo.list_exceptions())
    assert e.compute_harness_metrics()["exception_decisions"] == 2


@pytest.mark.parametrize("phase", ["plan", "review"])
def test_failed_calls_charged_and_retried(phase, monkeypatch):
    e, repo, clock, _ = _setup()
    r = create(e)

    def fail(*args):
        raise InfraError(
            "Temporary provider failure", details={"tokens_used": 2000, "wall_ms": 3167}
        )

    with monkeypatch.context() as m:
        m.setattr(e.agent if phase == "plan" else e.verifier, phase, fail)
        run = e.drive_run(r.run_id)
        assert run.budget_usage.total_tokens == 2000 + sum(
            a.tokens_used for a in repo.list_attempts(r.run_id)
        )
        assert run.budget_usage.total_wall_ms >= 3167
        assert run.substate == "retry_backoff"
        assert e.drive_run(r.run_id) == run
    clock.advance(ms=60000)
    assert e.drive_run(r.run_id).state == RunState.READY
    assert len(repo.list_attempts(r.run_id)) == 1


def test_conflict_regenerates_on_new_base(monkeypatch):
    from forgecruise.errors import PatchConflictError

    e, repo, _, vcs = _setup()
    r = create(e)
    base = vcs.push_target_branch("main")
    with monkeypatch.context() as m:

        def conflict(*args):
            raise PatchConflictError("diverged")

        m.setattr(e.agent, "materialize", conflict)
        repair = e.drive_run(r.run_id, max_cycles=1)
        assert repair.state == RunState.REPAIR and repair.lease_epoch > r.lease_epoch
        assert repair.target_baseline_sha == base
        assert repair.feedback[-1]["reason"] == "patch_conflict"
    result = e.drive_run(r.run_id)
    assert result.state == RunState.READY and result.budget_usage.repair_rounds_used == 1
    assert len(repo.list_attempts(r.run_id)) == 2 and not repo.list_exceptions()


def test_wait_survives_disk_restart_and_dispatch(tmp_path):
    from threading import Event

    from forgecruise.runtime import build_local_engine, dispatch, save_local_config

    class Tick(Event):
        def wait(self, timeout=None):
            self.set()
            return True

    e = build_local_engine(tmp_path, initialize=True)
    save_local_config(tmp_path, dict(adapter="simulation", project_id="p1"))
    e.create_project(project_id="p1", name="P", repo_path=str(tmp_path))
    r, b = accept_pending(e)
    remote = e.vcs
    e.repo.close()
    restarted = build_local_engine(tmp_path)
    restarted.vcs = remote
    dispatch(restarted, Tick())
    assert restarted.repo.get_run(r.run_id).substate == "waiting_ci"
    remote.required_check_pending = False
    dispatch(restarted, Tick())
    assert restarted.repo.get_run(r.run_id).state == RunState.MERGED
    assert len(remote.enqueue_calls) == len(remote.publish_calls) == 1
    assert len(restarted.repo.list_decisions(b.bundle_id)) == 1
    restarted.repo.close()


@pytest.mark.parametrize("change", ["revoked", "signature", "failure", "head", "tree"])
def test_gate_rechecks_before_enqueue(change, monkeypatch):
    e, repo, _, vcs = _setup()
    r, b = accept_pending(e)
    vcs.required_check_pending = False
    if change == "signature":
        b.seal = "00"
        repo.execute("UPDATE bundles SET payload_json=?", (b.model_dump_json(),))
    elif change == "revoked":
        vcs.approval_dismissed = True
    else:
        original = vcs.read_snapshot

        def altered(*args):
            snapshot = original(*args)
            if change == "head":
                snapshot.head_sha = "unrelated"
            elif change == "tree":
                snapshot.remote_merge_tree_sha = "different"
            else:
                snapshot.checks[0].status = "failed"
            return snapshot

        monkeypatch.setattr(vcs, "read_snapshot", altered)
    assert e.reconcile_run(r.run_id).state == RunState.BLOCKED
    assert not vcs.enqueue_calls and len(repo.list_exceptions()) == 1
    assert not repo.get_bundle(b.bundle_id).valid


def test_wait_for_native_approval(monkeypatch):
    e, _, _, vcs = _setup()
    r, _ = accept_pending(e)
    vcs.required_check_pending = False
    original = vcs.read_snapshot
    with monkeypatch.context() as m:

        def unapproved(*args):
            return original(*args).model_copy(update={"approvals": [], "mergeable": False})

        m.setattr(vcs, "read_snapshot", unapproved)
        assert e.reconcile_run(r.run_id).substate == "waiting_native_approval"
    assert not vcs.enqueue_calls
    assert e.reconcile_run(r.run_id).state == RunState.MERGED


def test_restart_and_missing_usage_do_not_repeat_paid_calls(tmp_path, monkeypatch):
    from threading import Event

    from forgecruise.runtime import build_local_engine, dispatch, save_local_config

    e = build_local_engine(tmp_path, initialize=True)
    save_local_config(tmp_path, dict(adapter="simulation", project_id="p1"))
    e.create_project(project_id="p1", name="P", repo_path=str(tmp_path))
    r = create(e)
    unknown = create(e, "unknown")

    def crash(*args):
        assert e.repo.execute("SELECT 1 FROM outstanding_usage WHERE run_id=?", (r.run_id,))
        raise KeyboardInterrupt

    def missing(*args):
        raise InfraError("Missing provider usage", details={"wall_ms": 30})

    monkeypatch.setattr(e.agent, "plan", crash)
    with pytest.raises(KeyboardInterrupt):
        e.drive_run(r.run_id)
    monkeypatch.setattr(e.agent, "plan", missing)
    assert e.drive_run(unknown.run_id).state == RunState.BLOCKED
    e.repo.close()
    restarted = build_local_engine(tmp_path)
    stop = Event()
    stop.set()
    dispatch(restarted, stop)
    for run in [r, unknown]:
        assert restarted.drive_run(run.run_id).state == RunState.BLOCKED
        (issue,) = restarted.repo.list_exceptions(run_id=run.run_id)
        _, closed = restarted.resolve_exception(
            exception_id=issue.exception_id, actor=admin, action="close", note="audit"
        )
        assert closed.budget_usage.total_wall_ms == run.budget_limits.max_attempt_wall_ms
        assert closed.budget_usage.total_tokens == run.budget_limits.max_tokens
    assert not restarted.repo.execute("SELECT 1 FROM outstanding_usage")
    restarted.repo.close()


def test_stall_health_distinguishes_human_and_external_waits():
    from forgecruise.health import health, progress

    e, repo, clock, _ = _setup()
    r, b = accept_pending(e)
    e.heartbeat = clock.now()
    assert health(e, False, True)["status"] == "ok"
    clock.advance(minutes=31)
    report = health(e, False, True)
    assert report["stalled_runs"] == 1 and report["dispatcher"] == "stale"
    assert report["status"] == "degraded" and r.run_id not in str(report)
    assert progress(r, clock.now())["next_action"] == "poll_native_gates"
    ready = r.model_copy(update={"state": RunState.READY})
    assert not progress(ready, clock.now())["stalled"]
    assert repo.get_bundle(b.bundle_id).valid
    assert health(e, True, True)["dispatcher"] == "paused"


def test_legacy_orphan_gets_actionable_exception():
    from threading import Event

    from forgecruise.runtime import dispatch

    e, repo, _, _ = _setup()
    r = create(e)
    repo.save_run(
        r.model_copy(update={"state": RunState.BLOCKED, "substate": "dependency_invalidated"})
    )
    stop = Event()
    stop.set()
    dispatch(e, stop)
    dispatch(e, stop)
    (exc,) = repo.list_exceptions(run_id=r.run_id)
    assert exc.state == ExceptionState.OPEN and exc.root_cause.value == "dependency_invalidated"


def test_verification_exhaustion_stops_before_review(monkeypatch):
    e, repo, _, _ = _setup()
    r = create(e)
    verify = e.verifier.verify

    def expensive(*args):
        result = verify(*args)
        result.tokens_used = r.budget_limits.max_tokens
        return result

    monkeypatch.setattr(e.verifier, "verify", expensive)
    monkeypatch.setattr(e.verifier, "review", lambda *args: pytest.fail("no remaining budget"))
    assert e.drive_run(r.run_id).state == RunState.BLOCKED
    assert not repo.execute("SELECT 1 FROM outstanding_usage")


def test_ci_race_at_adapter_preflight(monkeypatch):
    from forgecruise.ports import EnqueueResult

    e, repo, _, vcs = _setup()
    r, b = accept_pending(e)
    vcs.required_check_pending = False
    with monkeypatch.context() as m:
        m.setattr(vcs, "enqueue", lambda **kwargs: EnqueueResult("rejected", deferred_ci=True))
        held = e.reconcile_run(r.run_id)
        assert held.substate == "waiting_ci" and not held.remote_pending
        assert repo.get_bundle(b.bundle_id).valid
    assert e.reconcile_run(r.run_id).state == RunState.MERGED
    assert len(vcs.publish_calls) == len(vcs.merge_executions) == 1


def test_repeat_acceptance_after_real_drift():
    e, repo, _, vcs = _setup()
    r, _ = accept_pending(e)
    vcs.push_target_branch("main")
    vcs.required_check_pending = False
    assert e.reconcile_run(r.run_id).state == RunState.CHECKING
    b = repo.get_bundle(e.drive_run(r.run_id).active_bundle_id)
    e.decide_bundle(
        bundle_id=b.bundle_id,
        expected_digest=b.bundle_digest,
        actor=peer,
        action=DecisionAction.ACCEPT,
    )
    metrics = e.compute_harness_metrics()
    assert metrics["acceptances"] == 2 and metrics["repeat_acceptances"] == 1
    assert metrics["human_coordination_avg"] == 2 and metrics["extra_interventions_avg"] == 1


def test_retry_fuse_charges_each_failed_invocation(monkeypatch):
    e, repo, clock, _ = _setup()
    r = create(e)

    def fail(*args):
        raise InfraError("transient", details={"tokens_used": 43, "wall_ms": 11})

    monkeypatch.setattr(e.agent, "plan", fail)
    assert e.drive_run(r.run_id).substate == "retry_backoff"
    clock.advance(minutes=1)
    blocked = e.drive_run(r.run_id)
    assert blocked.state == RunState.BLOCKED and blocked.budget_usage.total_tokens == 86
    assert e.compute_harness_metrics()["total_tokens"] == 86
    assert not repo.execute("SELECT 1 FROM outstanding_usage")
