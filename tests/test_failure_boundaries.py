"""End-to-end assertions across unit of work boundaries."""

import pytest

from forgecruise.errors import EvidenceInvalidError
from forgecruise.models import Actor, DecisionAction, RunState
from forgecruise.ports import LookupResult
from test_state_machine_and_propagation import _draft, _setup


@pytest.fixture
def setup():
    engine, repo, _, vcs = _setup()
    author, peer = Actor(actor_id="author"), Actor(actor_id="peer")
    engine.create_plan(project_id="p1", plan_id="p", draft=_draft("Plan"), actor=author)
    rev = engine.create_revision(plan_id="p", actor=author)
    _, run, _ = engine.approve_revision(
        revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=peer
    )
    yield engine, repo, vcs, run.run_id, peer
    repo.close()


def ready(setup):
    engine, repo, _, rid, peer = setup
    bundle = repo.get_bundle(engine.drive_run(rid).active_bundle_id)
    return dict(bundle_id=bundle.bundle_id, expected_digest=bundle.bundle_digest, actor=peer)


def test_drift_persists(setup):
    e, r, v, rid, _ = setup
    args = ready(setup)
    v.push_target_branch("main")
    with pytest.raises(EvidenceInvalidError):
        e.decide_bundle(**args, action=DecisionAction.ACCEPT)
    assert r.get_run(rid).state == RunState.CHECKING
    assert not r.get_bundle(args["bundle_id"]).valid


def test_repair_reexecutes(setup):
    e, r, _, rid, _ = setup
    e.decide_bundle(
        **ready(setup),
        action=DecisionAction.RETURN,
        clauses=["C1"],
        actual="a",
        expected="b",
        reason="wrong",
    )
    assert e.drive_run(rid).state == RunState.READY
    assert len(r.list_attempts(rid)) == 2


def test_lookup_incomplete(setup, monkeypatch):
    e, r, v, rid, _ = setup
    monkeypatch.setattr(v, "lookup", lambda **kw: LookupResult(status="merged"))
    e.decide_bundle(**ready(setup), action=DecisionAction.ACCEPT)
    assert r.get_run(rid).state == RunState.BLOCKED


def test_lookup_timeout(setup, monkeypatch):
    e, r, v, rid, _ = setup

    def timeout(**kwargs):
        raise TimeoutError()

    with monkeypatch.context() as m:
        m.setattr(v, "lookup", timeout)
        e.decide_bundle(**ready(setup), action=DecisionAction.ACCEPT)
    assert r.get_run(rid).remote_pending
    assert len(r.list_merge_intents(rid)) == 1
    assert e.reconcile_run(rid).state == RunState.MERGED
    assert len(v.merge_executions) == 1


def test_publication_timeout(setup, monkeypatch):
    e, r, v, rid, _ = setup
    original = v.publish_candidate

    def timeout(**kwargs):
        original(**kwargs)
        raise TimeoutError()

    with monkeypatch.context() as m:
        m.setattr(v, "publish_candidate", timeout)
        assert e.drive_run(rid).remote_pending
    assert len(r.list_candidates(rid)) == 1
    assert e.reconcile_run(rid).state == RunState.READY
    assert len(v.publish_calls) == 1
