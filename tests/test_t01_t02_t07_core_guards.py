"""S0 Exit Criteria Verification Tests: T01 (R01), T02 (R02), T07 (R07)."""

from __future__ import annotations

from pathlib import Path

import pytest

from forgecruise.budget import record_budget_consumption
from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import (
    ForbiddenError,
    OptimisticLockError,
    SelfApprovalError,
    ValidationError,
)
from forgecruise.models import (
    Actor,
    ActorRole,
    BudgetLimits,
    Clause,
    DecisionAction,
    ExceptionRootCause,
    MergeTier,
    PlanDraft,
    RunState,
)
from forgecruise.sim.clock import VirtualClock
from forgecruise.sim.sim_agent import SimAgent, SimBehavior, SimVerifier
from forgecruise.sim.sim_vcs import SimVCSProvider
from forgecruise.storage.object_store import InMemoryObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository


def _build_env(
    db_path: str | Path = ":memory:",
    *,
    agent: SimAgent | None = None,
    vcs: SimVCSProvider | None = None,
    clock: VirtualClock | None = None,
) -> tuple[ForgeCruiseEngine, SQLiteRepository, VirtualClock, SimVCSProvider, SimAgent]:
    clk = clock or VirtualClock()
    repo = SQLiteRepository(db_path)
    store = InMemoryObjectStore()
    v = vcs or SimVCSProvider()
    ag = agent or SimAgent(clock=clk)
    ver = SimVerifier()
    eng = ForgeCruiseEngine(repo=repo, object_store=store, vcs=v, agent=ag, verifier=ver, clock=clk)
    eng.create_project(
        project_id="proj-1",
        name="Core Service",
        repo_path="/workspace/core",
        production_branches=["main"],
    )
    return eng, repo, clk, v, ag


def _draft(
    title: str = "Feature X",
    *,
    clauses: list[Clause] | None = None,
    budget: BudgetLimits | None = None,
    target_branch: str = "main",
) -> PlanDraft:
    return PlanDraft(
        title=title,
        clauses=clauses
        if clauses is not None
        else [Clause(clause_id="C1", title="Implement X", description="Initial spec")],
        budget_limits=budget or BudgetLimits(),
        target_branch=target_branch,
    )


def test_t01_parallel_coauthoring_412_conflict_and_running_plan_isolation() -> None:
    """T01: Concurrent edits on Plan B -> 412 diff, merge keeps both, Plan A digest unchanged."""
    engine, repo, _, _, _ = _build_env()
    eng_a = Actor(actor_id="eng-a")
    eng_b = Actor(actor_id="eng-b")
    try:
        # Plan A approved and running
        engine.create_plan(
            project_id="proj-1", plan_id="plan-a", draft=_draft("Plan A"), actor=eng_a
        )
        rev_a = engine.create_revision(plan_id="plan-a", actor=eng_a)
        original_a_digest = rev_a.content_digest
        _, run_a, _ = engine.approve_revision(
            revision_id=rev_a.revision_id, expected_digest=original_a_digest, actor=eng_b
        )
        run_a = engine.plan_and_start_run(run_a.run_id)
        assert run_a.state == RunState.RUNNING

        # Plan B created concurrently while A is running
        plan_b = engine.create_plan(
            project_id="proj-1", plan_id="plan-b", draft=_draft("Plan B"), actor=eng_a
        )
        shared_etag = plan_b.etag

        # Session 1 saves first -> succeeds
        draft_s1 = plan_b.draft.model_copy(
            update={
                "clauses": [
                    Clause(clause_id="C1", title="Implement X", description="Session 1 edit")
                ]
            }
        )
        plan_b_v2 = engine.update_draft(
            plan_id="plan-b", draft=draft_s1, expected_etag=shared_etag, actor=eng_a
        )

        # Session 2 writes with stale etag -> 412 with structured clause diff
        draft_s2 = plan_b.draft.model_copy(
            update={
                "clauses": [
                    Clause(clause_id="C1", title="Implement X", description="Session 2 edit")
                ]
            }
        )
        with pytest.raises(OptimisticLockError) as exc_412:
            engine.update_draft(
                plan_id="plan-b", draft=draft_s2, expected_etag=shared_etag, actor=eng_b
            )
        assert exc_412.value.http_status == 412
        assert "C1" in exc_412.value.details["diff"]["clauses"]

        # Merge both opinions and resubmit with current etag
        merged_draft = plan_b_v2.draft.model_copy(
            update={
                "clauses": [
                    Clause(
                        clause_id="C1",
                        title="Implement X",
                        description="Session 1 edit + Session 2 edit",
                    )
                ]
            }
        )
        plan_b_v3 = engine.update_draft(
            plan_id="plan-b", draft=merged_draft, expected_etag=plan_b_v2.etag, actor=eng_b
        )
        assert "Session 1 edit" in plan_b_v3.draft.clauses[0].description
        assert "Session 2 edit" in plan_b_v3.draft.clauses[0].description

        # Plan A's approved snapshot digest is completely unchanged
        refreshed_rev_a = repo.get_revision(rev_a.revision_id)
        assert refreshed_rev_a is not None
        assert refreshed_rev_a.content_digest == original_a_digest
    finally:
        repo.close()


def test_t02_approval_guards_concurrent_uniqueness_and_solo_production_guard() -> None:
    """T02: Reject invalid approvals, unique concurrent Run, and solo prod-branch guardrail."""
    engine, repo, _, _, _ = _build_env()
    eng_a = Actor(actor_id="eng-a")
    eng_b = Actor(actor_id="eng-b")
    try:
        # 1. Empty clauses rejected
        engine.create_plan(
            project_id="proj-1",
            plan_id="plan-empty",
            draft=_draft("Empty", clauses=[]),
            actor=eng_a,
        )
        with pytest.raises(ValidationError):
            engine.create_revision(plan_id="plan-empty", actor=eng_a)
        assert repo.list_runs("proj-1") == []

        # 2. Blocking comment prevents approval
        engine.create_plan(
            project_id="proj-1", plan_id="plan-1", draft=_draft("Normal"), actor=eng_a
        )
        rev = engine.create_revision(plan_id="plan-1", actor=eng_a)
        cmt = engine.add_comment(
            plan_id="plan-1", clause_id="C1", body="Need edge case", blocking=True, actor=eng_b
        )
        with pytest.raises(ValidationError):
            engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
        assert repo.list_runs("proj-1") == []
        engine.resolve_comment(comment_id=cmt.comment_id, actor=eng_b)

        # 3. Stale digest rejected
        with pytest.raises(OptimisticLockError):
            engine.approve_revision(
                revision_id=rev.revision_id, expected_digest="sha256:stale", actor=eng_b
            )
        assert repo.list_runs("proj-1") == []

        # 4. Team mode self-approval hard-rejected
        with pytest.raises(SelfApprovalError):
            engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_a
            )
        assert repo.list_runs("proj-1") == []

        # 5. Concurrent valid approvals create ONLY ONE Run
        _, run1, _ = engine.approve_revision(
            revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
        )
        _, run2, _ = engine.approve_revision(
            revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
        )
        assert run1.run_id == run2.run_id
        assert len(repo.list_runs("proj-1")) == 1

        # 6. Solo mode records solo_mode=True and disables auto-merge on production branch
        engine.create_plan(
            project_id="proj-1",
            plan_id="plan-solo",
            draft=_draft("Solo prod", target_branch="main"),
            actor=eng_a,
        )
        rev_solo = engine.create_revision(plan_id="plan-solo", actor=eng_a)
        approval_solo, run_solo, _ = engine.approve_revision(
            revision_id=rev_solo.revision_id,
            expected_digest=rev_solo.content_digest,
            actor=eng_a,
            solo_mode=True,
        )
        assert approval_solo.solo_mode is True
        assert run_solo.solo_mode is True

        run_solo = engine.drive_run(run_solo.run_id)
        assert run_solo.state == RunState.READY and run_solo.active_bundle_id
        bundle_solo = repo.get_bundle(run_solo.active_bundle_id)
        assert bundle_solo is not None
        _, accepted_solo, intent_solo = engine.decide_bundle(
            bundle_id=bundle_solo.bundle_id,
            expected_digest=bundle_solo.bundle_digest,
            action=DecisionAction.ACCEPT,
            actor=eng_a,
        )
        assert intent_solo is not None
        assert intent_solo.merge_tier == MergeTier.GUIDED_MANUAL_MERGE
        assert accepted_solo.state == RunState.ACCEPTED  # NOT auto-merged!
    finally:
        repo.close()


def test_t07_five_dimensional_budget_fuses_restart_persistence_and_idempotency(
    tmp_path: Path,
) -> None:
    """T07: 5D budget fuses survive restart, idempotent ledger, unique admin-resolved exception."""
    db_file = tmp_path / "budget.db"
    eng_a = Actor(actor_id="eng-a")
    eng_b = Actor(actor_id="eng-b")
    admin = Actor(actor_id="admin-1", role=ActorRole.ADMIN)

    # Part 1: 2 repair rounds persisted across restart + unique exception + admin increment
    agent1 = SimAgent(script=[SimBehavior(mode="fail_code_defect")] * 2)
    engine, repo, clk, vcs, _ = _build_env(db_file, agent=agent1)
    engine.create_plan(
        project_id="proj-1", plan_id="plan-rep", draft=_draft("Repair Cap"), actor=eng_a
    )
    rev = engine.create_revision(plan_id="plan-rep", actor=eng_a)
    _, run, _ = engine.approve_revision(
        revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
    )
    # Drive two failed attempts -> 2 repair rounds consumed (3rd failure trips fuse)
    run = engine.drive_run(run.run_id, max_cycles=2)
    assert run.budget_usage.repair_rounds_used == 2
    run_id = run.run_id
    repo.close()

    # Simulate process restart on same SQLite DB -> repair count MUST NOT reset!
    agent2 = SimAgent(script=[SimBehavior(mode="fail_code_defect")])
    repo2 = SQLiteRepository(db_file)
    engine2 = ForgeCruiseEngine(
        repo=repo2,
        object_store=InMemoryObjectStore(),
        vcs=vcs,
        agent=agent2,
        verifier=SimVerifier(),
        clock=clk,
    )
    try:
        reloaded = repo2.get_run(run_id)
        assert reloaded is not None
        assert reloaded.budget_usage.repair_rounds_used == 2

        blocked = engine2.drive_run(run_id)
        assert blocked.state == RunState.BLOCKED
        assert blocked.budget_usage.repair_rounds_used == 3

        excs = [
            e
            for e in repo2.list_exceptions(run_id=run_id)
            if e.root_cause == ExceptionRootCause.BUDGET_EXHAUSTED
        ]
        assert len(excs) == 1

        # Idempotent budget replay does NOT double-count
        attempts = repo2.list_attempts(run_id)
        before_tokens = blocked.budget_usage.total_tokens
        replayed, inserted, _ = record_budget_consumption(
            repo2,
            blocked,
            attempt_id=attempts[0].attempt_id,
            seq=1,
            recorded_at=clk.now(),
            tokens_delta=50_000,
        )
        assert inserted is False
        assert replayed.budget_usage.total_tokens == before_tokens

        # Non-admin cannot resolve budget exception
        with pytest.raises(ForbiddenError):
            engine2.resolve_exception(
                exception_id=excs[0].exception_id,
                actor=eng_b,
                note="please continue",
                budget_increment={"repair_rounds": 2},
            )

        # Admin grants incremental budget -> requeued
        resolved_exc, requeued = engine2.resolve_exception(
            exception_id=excs[0].exception_id,
            actor=admin,
            note="approved +2 repair rounds",
            budget_increment={"repair_rounds": 2},
        )
        assert resolved_exc.state.value == "Resolved"
        assert requeued.state == RunState.QUEUED
        assert requeued.budget_limits.max_repair_rounds == 4
    finally:
        repo2.close()

    # Part 2: Infra retry cap (1), attempt timeout, total wall cap, token cap, cost cap
    for case_name, limits, script in [
        (
            "infra_cap",
            BudgetLimits(max_infra_retries=1),
            [SimBehavior(mode="fail_infra"), SimBehavior(mode="fail_infra")],
        ),
        (
            "attempt_wall_timeout",
            BudgetLimits(max_attempt_wall_ms=5_000),
            [SimBehavior(mode="timeout", wall_ms=10_000)],
        ),
        (
            "total_wall_cap",
            BudgetLimits(max_attempt_wall_ms=10_000, max_total_wall_ms=12_000),
            [
                SimBehavior(mode="fail_code_defect", wall_ms=7_000),
                SimBehavior(mode="succeed", wall_ms=7_000),
            ],
        ),
        (
            "token_cap",
            BudgetLimits(max_tokens=3_000),
            [SimBehavior(mode="exceed_tokens", tokens_used=4_500)],
        ),
        (
            "cost_cap",
            BudgetLimits(
                max_tokens=100_000,
                max_cost_amount=0.25,
                cost_currency="USD",
                unit_price_per_1k_tokens=0.10,
            ),
            [SimBehavior(mode="succeed", tokens_used=3_000)],
        ),
    ]:
        ag = SimAgent(script=script)
        e, r, _, _, _ = _build_env(":memory:", agent=ag)
        try:
            e.create_plan(
                project_id="proj-1",
                plan_id=f"plan-{case_name}",
                draft=_draft(case_name, budget=limits),
                actor=eng_a,
            )
            rv = e.create_revision(plan_id=f"plan-{case_name}", actor=eng_a)
            _, rn, _ = e.approve_revision(
                revision_id=rv.revision_id, expected_digest=rv.content_digest, actor=eng_b
            )
            out = e.drive_run(rn.run_id)
            assert out.state == RunState.BLOCKED, f"Case {case_name} did not trip budget fuse"
            excs = e.repo.list_exceptions(run_id=rn.run_id)
            assert len(excs) == 1
            assert excs[0].root_cause == ExceptionRootCause.BUDGET_EXHAUSTED
        finally:
            r.close()
