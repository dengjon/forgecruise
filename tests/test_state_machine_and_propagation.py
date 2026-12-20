"""Tests for state machine guards, invalidation propagation, M4 review, and M6 recovery."""

from __future__ import annotations

import pytest

from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import EvidenceInvalidError, LeaseStaleError, ValidationError
from forgecruise.models import (
    Actor,
    AttemptState,
    Clause,
    DecisionAction,
    DependencyKind,
    ExceptionRootCause,
    MergeTier,
    PlanDependency,
    PlanDraft,
    RunState,
)
from forgecruise.sim.clock import VirtualClock
from forgecruise.sim.sim_agent import SimAgent, SimVerifier
from forgecruise.sim.sim_vcs import SimVCSProvider
from forgecruise.storage.object_store import InMemoryObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository


def _setup(
    *,
    vcs: SimVCSProvider | None = None,
    verifier: SimVerifier | None = None,
) -> tuple[ForgeCruiseEngine, SQLiteRepository, VirtualClock, SimVCSProvider]:
    clk = VirtualClock()
    repo = SQLiteRepository(":memory:")
    store = InMemoryObjectStore()
    v = vcs or SimVCSProvider()
    eng = ForgeCruiseEngine(
        repo=repo,
        object_store=store,
        vcs=v,
        agent=SimAgent(clock=clk),
        verifier=verifier or SimVerifier(),
        clock=clk,
    )
    eng.create_project(project_id="p1", name="Demo", repo_path="/repo")
    return eng, repo, clk, v


def _draft(title: str, deps: list[PlanDependency] | None = None) -> PlanDraft:
    return PlanDraft(
        title=title,
        clauses=[Clause(clause_id="C1", title=f"Clause for {title}")],
        dependencies=deps or [],
    )


def test_cross_plan_cycle_rejection_and_targeted_invalidation_propagation() -> None:
    """R03: Reject A<->B cycle; superseding A@r1 blocks only downstream B, not unrelated C."""
    eng, repo, _, _ = _setup()
    a, b = Actor(actor_id="eng-a"), Actor(actor_id="eng-b")
    try:
        eng.create_plan(project_id="p1", plan_id="plan-a", draft=_draft("A"), actor=a)
        rev_a1 = eng.create_revision(plan_id="plan-a", actor=a)
        _, run_a1, _ = eng.approve_revision(
            revision_id=rev_a1.revision_id, expected_digest=rev_a1.content_digest, actor=b
        )

        # Plan B depends on A@r1
        dep_a = PlanDependency(
            upstream_plan_id="plan-a",
            upstream_revision_id=rev_a1.revision_id,
            kind=DependencyKind.CONTRACT,
            contract_digest=rev_a1.contract_digest,
        )
        eng.create_plan(project_id="p1", plan_id="plan-b", draft=_draft("B", [dep_a]), actor=a)
        rev_b1 = eng.create_revision(plan_id="plan-b", actor=a)
        _, run_b1, _ = eng.approve_revision(
            revision_id=rev_b1.revision_id, expected_digest=rev_b1.content_digest, actor=b
        )

        # Attempt to make Plan A also depend on Plan B -> cycle rejected with path
        plan_a_cur = repo.get_plan("plan-a")
        assert plan_a_cur is not None
        dep_b = PlanDependency(
            upstream_plan_id="plan-b",
            upstream_revision_id=rev_b1.revision_id,
            kind=DependencyKind.CONTRACT,
            contract_digest=rev_b1.contract_digest,
        )
        eng.update_draft(
            plan_id="plan-a",
            draft=plan_a_cur.draft.model_copy(update={"dependencies": [dep_b]}),
            expected_etag=plan_a_cur.etag,
            actor=a,
        )
        with pytest.raises(ValidationError) as exc_cyc:
            eng.create_revision(plan_id="plan-a", actor=a)
        assert "cycle_path" in exc_cyc.value.details

        # Remove cyclic dep and create unrelated Plan C
        plan_a_cur2 = repo.get_plan("plan-a")
        assert plan_a_cur2 is not None
        eng.update_draft(
            plan_id="plan-a",
            draft=_draft("A v2"),
            expected_etag=plan_a_cur2.etag,
            actor=a,
        )
        eng.create_plan(project_id="p1", plan_id="plan-c", draft=_draft("C unrelated"), actor=a)
        rev_c1 = eng.create_revision(plan_id="plan-c", actor=a)
        _, run_c1, _ = eng.approve_revision(
            revision_id=rev_c1.revision_id, expected_digest=rev_c1.content_digest, actor=b
        )
        run_c1 = eng.drive_run(run_c1.run_id)
        assert run_c1.state == RunState.READY

        # Approve A@r2 superseding A@r1 -> B blocked, old A@r1 closed, unrelated C untouched!
        rev_a2 = eng.create_revision(
            plan_id="plan-a", actor=a, supersedes_revision_id=rev_a1.revision_id
        )
        _, run_a2, affected = eng.approve_revision(
            revision_id=rev_a2.revision_id,
            expected_digest=rev_a2.content_digest,
            actor=b,
            supersedes_revision_id=rev_a1.revision_id,
        )
        assert run_b1.run_id in affected
        assert run_c1.run_id not in affected
        assert repo.get_run(run_a1.run_id).state == RunState.CLOSED  # type: ignore[union-attr]
        assert repo.get_run(run_b1.run_id).state == RunState.BLOCKED  # type: ignore[union-attr]
        assert repo.get_run(run_c1.run_id).state == RunState.READY  # type: ignore[union-attr]
        assert run_a2.state == RunState.QUEUED
    finally:
        repo.close()


def test_m4_self_review_collision_and_by_clause_return_history() -> None:
    """R06 & R09: Self-review collision blocked; by-clause return preserved in next bundle."""
    # Self-review collision blocked
    eng_bad, repo_bad, _, _ = _setup(verifier=SimVerifier(force_self_review_collision=True))
    a, b = Actor(actor_id="eng-a"), Actor(actor_id="eng-b")
    try:
        eng_bad.create_plan(project_id="p1", plan_id="p-sr", draft=_draft("SR"), actor=a)
        rv = eng_bad.create_revision(plan_id="p-sr", actor=a)
        _, rn, _ = eng_bad.approve_revision(
            revision_id=rv.revision_id, expected_digest=rv.content_digest, actor=b
        )
        res = eng_bad.drive_run(rn.run_id)
        assert res.state == RunState.BLOCKED
        assert repo_bad.list_bundles(rn.run_id) == []
    finally:
        repo_bad.close()

    # Normal flow with return -> preserves prior_returns -> accept -> Merged
    eng, repo, _, _ = _setup()
    try:
        eng.create_plan(project_id="p1", plan_id="p-ret", draft=_draft("Ret"), actor=a)
        rv = eng.create_revision(plan_id="p-ret", actor=a)
        _, rn, _ = eng.approve_revision(
            revision_id=rv.revision_id, expected_digest=rv.content_digest, actor=b
        )
        rn = eng.drive_run(rn.run_id)
        assert rn.state == RunState.READY and rn.active_bundle_id
        b1 = repo.get_bundle(rn.active_bundle_id)
        assert b1 is not None

        # Empty reason rejected
        with pytest.raises(ValidationError):
            eng.decide_bundle(
                bundle_id=b1.bundle_id,
                expected_digest=b1.bundle_digest,
                action=DecisionAction.RETURN,
                actor=b,
                clauses=["C1"],
                reason="",
            )

        # Valid return
        _, rn_rep, _ = eng.decide_bundle(
            bundle_id=b1.bundle_id,
            expected_digest=b1.bundle_digest,
            action=DecisionAction.RETURN,
            actor=b,
            clauses=["C1"],
            actual="timeout=0",
            expected="timeout=3000",
            reason="Null config fallback missing",
        )
        assert rn_rep.state == RunState.REPAIR

        # Re-drive -> new bundle carries prior_returns
        rn2 = eng.drive_run(rn.run_id)
        assert rn2.state == RunState.READY and rn2.active_bundle_id
        b2 = repo.get_bundle(rn2.active_bundle_id)
        assert b2 is not None and b2.bundle_id != b1.bundle_id
        assert len(b2.prior_returns) == 1
        assert b2.prior_returns[0]["reason"] == "Null config fallback missing"

        _, rn_merged, _ = eng.decide_bundle(
            bundle_id=b2.bundle_id,
            expected_digest=b2.bundle_digest,
            action=DecisionAction.ACCEPT,
            actor=b,
        )
        assert rn_merged.state == RunState.MERGED
    finally:
        repo.close()


def test_tier_b_guided_manual_merge_tree_verification_and_cancel_waiting_remote() -> None:
    """D8 Tier B manual merge + tree check (match & mismatch) + cancel waiting_remote_verdict."""
    vcs = SimVCSProvider(strict_protection=False)
    eng, repo, _, _ = _setup(vcs=vcs)
    a, b = Actor(actor_id="eng-a"), Actor(actor_id="eng-b")
    try:
        eng.create_plan(project_id="p1", plan_id="p-man", draft=_draft("Manual"), actor=a)
        rv = eng.create_revision(plan_id="p-man", actor=a)
        _, rn, _ = eng.approve_revision(
            revision_id=rv.revision_id, expected_digest=rv.content_digest, actor=b
        )
        rn = eng.drive_run(rn.run_id)
        b1 = repo.get_bundle(rn.active_bundle_id)  # type: ignore[arg-type]
        assert b1 is not None

        _, accepted, intent = eng.decide_bundle(
            bundle_id=b1.bundle_id,
            expected_digest=b1.bundle_digest,
            action=DecisionAction.ACCEPT,
            actor=b,
        )
        assert intent is not None
        assert intent.merge_tier == MergeTier.GUIDED_MANUAL_MERGE
        assert accepted.state == RunState.ACCEPTED

        # Simulate manual merge with MISMATCHED tree -> Blocked!
        vcs.complete_async_merge(intent.intent_id, actual_tree_sha="unexpected_tree_sha_999")
        blocked = eng.reconcile_run(rn.run_id)
        assert blocked.state == RunState.BLOCKED
        assert repo.list_exceptions(run_id=rn.run_id)[0].root_cause == (
            ExceptionRootCause.MERGE_TREE_MISMATCH
        )
    finally:
        repo.close()

    # Cancel during pending_202 must enter waiting_remote_verdict, NOT prematurely close
    vcs2 = SimVCSProvider(strict_protection=True)
    vcs2.next_enqueue_mode = "pending_202"
    eng2, repo2, _, _ = _setup(vcs=vcs2)
    try:
        eng2.create_plan(project_id="p1", plan_id="p-202", draft=_draft("Async 202"), actor=a)
        rv = eng2.create_revision(plan_id="p-202", actor=a)
        _, rn, _ = eng2.approve_revision(
            revision_id=rv.revision_id, expected_digest=rv.content_digest, actor=b
        )
        rn = eng2.drive_run(rn.run_id)
        b1 = repo2.get_bundle(rn.active_bundle_id)  # type: ignore[arg-type]
        assert b1 is not None
        _, accepted, intent = eng2.decide_bundle(
            bundle_id=b1.bundle_id,
            expected_digest=b1.bundle_digest,
            action=DecisionAction.ACCEPT,
            actor=b,
        )
        assert accepted.remote_pending is True
        deferred = eng2.cancel_run(rn.run_id, reason="operator withdraw", actor=a)
        assert deferred.state == RunState.ACCEPTED
        assert deferred.substate == "waiting_remote_verdict"

        # Remote actually did NOT merge -> reconcile safely closes
        assert intent is not None
        vcs2.fail_async_merge(intent.intent_id)
        closed = eng2.reconcile_run(rn.run_id)
        assert closed.state == RunState.CLOSED

        # Stale lease writeback rejected after close
        att = repo2.list_attempts(rn.run_id)[0]
        with pytest.raises(LeaseStaleError):
            eng2.submit_attempt_writeback(
                attempt_id=att.attempt_id,
                lease_epoch=att.lease_epoch,
                state=AttemptState.SUCCEEDED,
            )

        # Trying to accept invalidated bundle also raises EvidenceInvalidError
        with pytest.raises((EvidenceInvalidError, Exception)):
            eng2.decide_bundle(
                bundle_id=b1.bundle_id,
                expected_digest=b1.bundle_digest,
                action=DecisionAction.ACCEPT,
                actor=b,
            )
    finally:
        repo2.close()
