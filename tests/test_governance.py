"""Governance and immutable snapshot invariants which must hold outside HTTP."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

import pytest

from forgecruise.errors import (
    EvidenceInvalidError,
    ForbiddenError,
    GateBlockedError,
    ValidationError,
)
from forgecruise.harness import change, observe
from forgecruise.models import (
    Actor,
    ActorRole,
    DecisionAction,
    DependencyKind,
    ExperimentState,
    PlanDependency,
    RunState,
)
from forgecruise.runtime import build_local_engine, exclusive, save_local_config
from forgecruise.sim.sim_agent import SimAgent
from forgecruise.storage.migrations import MIGRATION_V1
from forgecruise.storage.sqlite_repo import SQLiteRepository
from test_state_machine_and_propagation import _draft, _setup

author = Actor(actor_id="owner")
peer = Actor(actor_id="peer", role=ActorRole.ADMIN)


def propose(engine):
    return engine.propose_experiment(
        project_id="p1",
        hypothesis="Reduce latency",
        baseline_policy="policy-v1",
        candidate_policy="policy-v2",
        rollback_policy="policy-v1",
        stop_condition="regression_detected",
        actor=author,
    )


def freeze(e, plan_id="demo", draft=None):
    e.create_plan(project_id="p1", plan_id=plan_id, draft=draft or _draft(plan_id), actor=author)
    return e.create_revision(plan_id=plan_id, actor=author)


def approve(e, rev):
    return e.approve_revision(
        revision_id=rev.revision_id, actor=peer, expected_digest=rev.content_digest
    )[1]


def test_concurrent_approval_and_diamond():
    e, r, _, _ = _setup()
    rev = freeze(e)
    rendezvous = Barrier(2)

    def approve_once(_):
        rendezvous.wait(timeout=3)
        return approve(e, rev).run_id

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(approve_once, range(2)))
    assert ids[0] == ids[1]
    assert len(r.list_approvals(rev.revision_id)) == 1
    finished = set()

    class Diamond(SimAgent):
        def start(self, run, revision, node, attempt):
            assert set(node.depends_on) <= finished
            if node.node_id in ("n_left", "n_right"):
                rendezvous.wait(timeout=3)
            result = super().start(run, revision, node, attempt)
            finished.add(node.node_id)
            return result

    e.agent = Diamond(graph_mode="diamond")
    assert e.drive_run(ids[0]).state == RunState.READY
    assert len(finished) == 4
    r.close()


def test_exact_grant_and_stale_contract():
    e, r, _, _ = _setup()
    rev = freeze(
        e, draft=_draft("locked").model_copy(update={"approved_paths": ["tests/check.py"]})
    )
    with pytest.raises(ForbiddenError):
        approve(e, rev)
    with pytest.raises(ValidationError):
        e.grant_paths(rev.revision_id, ["tests/"], peer)
    e.grant_paths(rev.revision_id, rev.approved_paths, peer)
    approve(e, rev)
    dep = PlanDependency(
        upstream_plan_id="demo",
        upstream_revision_id=rev.revision_id,
        contract_digest="wrong",
        kind=DependencyKind.CONTRACT,
    )
    with pytest.raises(ValidationError):
        freeze(e, "other", _draft("other", [dep]))
    r.close()


def test_manifest_rejects_rehashed_item():
    e, r, _, _ = _setup()
    run = e.drive_run(approve(e, freeze(e)).run_id)
    b = r.get_bundle(run.active_bundle_id)
    b.items[0].signature = "00"
    b.bundle_digest = b.compute_digest()
    r.execute("UPDATE bundles SET payload_json=?", (b.model_dump_json(),))
    with pytest.raises(EvidenceInvalidError):
        e.decide_bundle(
            bundle_id=b.bundle_id,
            expected_digest=b.bundle_digest,
            actor=peer,
            action=DecisionAction.ACCEPT,
        )
    assert not r.list_decisions(b.bundle_id)
    r.close()


@pytest.mark.parametrize("phase", ["publish_candidate", "enqueue"])
def test_disk_reopen_after_remote_effect(tmp_path: Path, phase):
    cfg = dict(adapter="simulation", project_id="p1")
    state = tmp_path / "state"

    class PowerLoss(BaseException):
        pass

    with exclusive(state):
        e = build_local_engine(state, initialize=True)
        save_local_config(state, cfg)
        e.create_project(project_id="p1", name="P", repo_path=str(tmp_path))
        run = approve(e, freeze(e))
        remote = e.vcs
        original = getattr(remote, phase)

        def crash(**kw):
            original(**kw)
            raise PowerLoss

        setattr(remote, phase, crash)
        with pytest.raises(PowerLoss):
            ready = e.drive_run(run.run_id)
            b = e.repo.get_bundle(ready.active_bundle_id)
            e.decide_bundle(
                bundle_id=b.bundle_id,
                expected_digest=b.bundle_digest,
                actor=peer,
                action=DecisionAction.ACCEPT,
            )
        e.repo.close()
    with exclusive(state):
        restarted = build_local_engine(state)
        restarted.vcs = remote
        assert restarted.repo.get_run(run.run_id).remote_pending
        end = restarted.reconcile_run(run.run_id)
        assert end.state == (RunState.READY if phase == "publish_candidate" else RunState.MERGED)
        assert len(remote.publish_calls) == 1
        assert len(remote.merge_executions) == int(phase == "enqueue")
        restarted.repo.close()


def test_v1_migrates_without_shared_auth(tmp_path):
    path = tmp_path / "v1.db"
    db = sqlite3.connect(path)
    db.executescript(
        MIGRATION_V1
        + "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,applied_at TEXT);"
        "INSERT INTO schema_migrations VALUES(1,'fixture');"
    )
    db.close()
    repo = SQLiteRepository(path)
    assert repo.schema_version() == 3
    assert repo.execute("SELECT * FROM members") == []
    repo.close()


def test_experiment_governance_and_observation(monkeypatch):
    e, r, c, _ = _setup()
    proposal = propose(e)
    with pytest.raises(GateBlockedError):
        change(e, proposal.experiment_id, "eval-l1", peer)
    approve(e, r.list_revisions(proposal.proposal_plan_id)[0])

    def outcome(seed, policy):
        return dict(
            seed=seed,
            passed=True,
            first_pass_acceptance_rate=1,
            total_repair_rounds=0,
            scenarios={"normal": {"duration_ms": 100 if policy == "policy-v1" else 70}},
        )

    monkeypatch.setattr("forgecruise.l1.run_l1", outcome)
    exp = change(e, proposal.experiment_id, "eval-l1", peer)
    assert exp.state == ExperimentState.L2_OBSERVING
    from collections import Counter

    rows = []
    for policy in ["policy-v1", "policy-v2"]:
        before = policy == "policy-v1"
        start = c.now() + timedelta(days=-1 if before else 1)
        for _ in range(10):
            rows.append(
                dict(
                    policy=policy,
                    risk="normal",
                    start=start,
                    end=start + timedelta(seconds=1),
                    decision="BundleAccepted",
                    actions=int(before),
                    merged=True,
                    cancelled=False,
                    repairs=0,
                    wall=0,
                    tokens=0,
                    unknown=0,
                    cost=Counter(),
                    reasons=Counter(),
                    regression=False,
                )
            )
    assert observe(exp, rows, c.now() + timedelta(days=2))[0] == ExperimentState.L2_OBSERVING
    assert observe(exp, rows, c.now() + timedelta(days=9))[0] == ExperimentState.COMPLETED
    rows[-1]["regression"] = True
    assert observe(exp, rows, c.now() + timedelta(days=2))[0] == ExperimentState.ROLLED_BACK
    r.close()


def test_provider_handoff_preserves_prior_outputs():
    from forgecruise.models import TaskGraph, TaskNode
    from forgecruise.sim.sim_agent import SimBehavior

    e, r, _, _ = _setup()
    graph = TaskGraph(
        graph_id="graph",
        run_id="run",
        nodes=[
            TaskNode(node_id="a", clause_ids=["C1"], write_paths=["src/a"]),
            TaskNode(node_id="b", clause_ids=["C1"], depends_on=["a"], write_paths=["src/b"]),
        ],
    )
    e.agent = SimAgent(
        custom_graph=graph,
        script=[
            SimBehavior(changed_paths=["src/a"]),
            SimBehavior(mode="fail_code_defect", changed_paths=["src/b"]),
        ],
    )
    e.agent.adapter_name = "codex-fixture"
    run = approve(e, freeze(e))
    assert e.drive_run(run.run_id, max_cycles=1).state == RunState.REPAIR
    first = r.list_attempts(run.run_id)[0]
    e.agent = SimAgent()
    e.agent.adapter_name = "antigravity-fixture"
    assert e.drive_run(run.run_id).state == RunState.READY
    assert r.get_attempt(first.attempt_id) == first
    assert sum(a.node_id == "a" for a in r.list_attempts(run.run_id)) == 1
    assert r.list_attempts(run.run_id)[-1].agent_adapter == "antigravity-fixture"
    r.close()
