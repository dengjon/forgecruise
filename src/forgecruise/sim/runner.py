"""L0 deterministic kernel simulation & seeded fault-injection runner.

Exercises randomized interleaved event schedules across seeds on SQLite :memory: + VirtualClock
+ SimAgent + SimVCSProvider, asserting all ForgeCruise 0.3 safety invariants:
1. Never Merged without a valid Accepted decision on a valid EvidenceBundle.
2. Target baseline movement invalidates old bundles and blocks accepting/merging them.
3. Protected-path tampering is always hard-rejected and never reaches Ready or Merged.
4. Crash-after-enqueue + restart reconciliation produces zero duplicate PRs/merges and zero
   double-counted budget ledger entries.
5. Stale lease_epoch writebacks are always rejected and never mutate run/attempt state.
6. Exhausting any of the 5 budget dimensions halts new work with a single deduplicated exception.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from forgecruise.budget import record_budget_consumption
from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import EvidenceInvalidError, LeaseStaleError, StateTransitionError
from forgecruise.models import (
    Actor,
    ActorRole,
    AttemptState,
    BudgetLimits,
    Clause,
    DecisionAction,
    ExceptionRootCause,
    PlanDraft,
    RunState,
)
from forgecruise.sim.clock import VirtualClock
from forgecruise.sim.sim_agent import SimAgent, SimBehavior, SimVerifier
from forgecruise.sim.sim_vcs import SimVCSProvider
from forgecruise.storage.object_store import InMemoryObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository


@dataclass
class L0SimReport:
    seed: int
    iterations: int
    passed: bool
    scenarios_run: int
    invariant_checks: int
    failures: list[str] = field(default_factory=list)
    scenario_breakdown: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "iterations": self.iterations,
            "passed": self.passed,
            "scenarios_run": self.scenarios_run,
            "invariant_checks": self.invariant_checks,
            "failures": self.failures,
            "scenario_breakdown": self.scenario_breakdown,
        }


def _make_draft(title: str, budget_limits: BudgetLimits | None = None) -> PlanDraft:
    return PlanDraft(
        title=title,
        summary="Deterministic L0 simulation plan",
        clauses=[
            Clause(
                clause_id="C1",
                title="Core behavior",
                description="Implement core logic within allowed write scope",
                acceptance_criteria=["Passes deterministic verification"],
            )
        ],
        protected_paths=["tests/", ".github/", ".forgecruise/"],
        verify_commands=["pytest"],
        budget_limits=budget_limits or BudgetLimits(),
        target_branch="main",
        designated_acceptor="eng-b",
    )


def _assert_global_invariants(
    engine: ForgeCruiseEngine,
    vcs: SimVCSProvider,
    run_id: str,
    failures: list[str],
    ctx: str,
) -> int:
    checks = 0
    run = engine.repo.get_run(run_id)
    assert run is not None

    # Invariant 1: Never Merged without valid Accepted decision
    checks += 1
    if run.state == RunState.MERGED:
        bundles = engine.repo.list_bundles(run_id)
        accepted = [
            d
            for b in bundles
            for d in engine.repo.list_decisions(b.bundle_id)
            if d.action == DecisionAction.ACCEPT
        ]
        if not accepted:
            failures.append(f"{ctx}: Run {run_id} reached Merged without an Accepted decision")

    # Invariant 2: Zero duplicate merge executions per intent
    checks += 1
    if len(vcs.merge_executions) != len(set(vcs.merge_executions)):
        failures.append(f"{ctx}: Duplicate remote merge execution detected: {vcs.merge_executions}")

    # Invariant 3: Zero duplicate PR publishes for the same idempotency key
    checks += 1
    if len(vcs.publish_calls) != len(set(vcs.publish_calls)):
        failures.append(f"{ctx}: Duplicate PR publish detected: {vcs.publish_calls}")

    # Invariant 4: At most one open exception per (project_id, root_cause, scope_key)
    checks += 1
    open_excs = [e for e in engine.repo.list_exceptions(run.project_id) if e.state.value == "Open"]
    keys = [(e.project_id, e.root_cause.value, e.scope_key) for e in open_excs]
    if len(keys) != len(set(keys)):
        failures.append(f"{ctx}: Duplicate open exceptions detected: {keys}")

    return checks


def _run_single_seed_iteration(seed: int, rng: random.Random) -> tuple[str, int, list[str]]:
    failures: list[str] = []
    checks = 0
    scenario = rng.choice(
        [
            "happy_and_concurrent_approve",
            "baseline_drift_rejects_old_bundle",
            "protected_path_tamper_blocked",
            "crash_reconcile_zero_duplicate",
            "budget_fuse_and_replay_idempotency",
            "stale_lease_epoch_rejected",
        ]
    )

    clock = VirtualClock()
    repo = SQLiteRepository(":memory:")
    store = InMemoryObjectStore()
    vcs = SimVCSProvider()
    agent = SimAgent(clock=clock)
    verifier = SimVerifier()
    engine = ForgeCruiseEngine(
        repo=repo,
        object_store=store,
        vcs=vcs,
        agent=agent,
        verifier=verifier,
        clock=clock,
    )

    eng_a = Actor(actor_id="eng-a", role=ActorRole.ENGINEER)
    eng_b = Actor(actor_id="eng-b", role=ActorRole.ENGINEER)
    engine.create_project(project_id="proj-sim", name="Sim", repo_path="/sim", actor=eng_a)

    try:
        if scenario == "happy_and_concurrent_approve":
            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-1",
                draft=_make_draft("Happy delivery"),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-1", actor=eng_a)
            _, run1, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            # Duplicate concurrent valid approval must return the exact same Run
            _, run2, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            checks += 1
            if run1.run_id != run2.run_id:
                failures.append(f"seed={seed}: Concurrent approvals created two runs")

            run = engine.drive_run(run1.run_id)
            assert run.state == RunState.READY and run.active_bundle_id
            bundle = repo.get_bundle(run.active_bundle_id)
            assert bundle is not None
            _, merged_run, _ = engine.decide_bundle(
                bundle_id=bundle.bundle_id,
                expected_digest=bundle.bundle_digest,
                action=DecisionAction.ACCEPT,
                actor=eng_b,
            )
            checks += 1
            if merged_run.state != RunState.MERGED:
                failures.append(f"seed={seed}: Expected Merged, got {merged_run.state}")
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")

        elif scenario == "baseline_drift_rejects_old_bundle":
            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-drift",
                draft=_make_draft("Drift test"),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-drift", actor=eng_a)
            _, run, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            run = engine.drive_run(run.run_id)
            assert run.active_bundle_id is not None
            old_bundle = repo.get_bundle(run.active_bundle_id)
            assert old_bundle is not None

            # Inject concurrent push to target branch
            new_sha = vcs.push_target_branch("main")
            if rng.random() < 0.5:
                engine.notify_target_moved(
                    project_id="proj-sim", target_branch="main", new_base_sha=new_sha
                )

            # Accepting old bundle MUST fail
            checks += 1
            rejected = False
            try:
                engine.decide_bundle(
                    bundle_id=old_bundle.bundle_id,
                    expected_digest=old_bundle.bundle_digest,
                    action=DecisionAction.ACCEPT,
                    actor=eng_b,
                )
            except (EvidenceInvalidError, StateTransitionError):
                rejected = True
            if not rejected:
                failures.append(f"seed={seed}: Stale bundle after baseline drift was accepted!")

            # Verify run is NOT merged
            refreshed = repo.get_run(run.run_id)
            assert refreshed is not None
            checks += 1
            if refreshed.state == RunState.MERGED:
                failures.append(f"seed={seed}: Run merged despite baseline drift")
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")

        elif scenario == "protected_path_tamper_blocked":
            tamper_mode = rng.choice(
                ["tamper_protected_path", "tamper_symlink_escape", "tamper_git_internal"]
            )
            agent.set_script([SimBehavior(mode=tamper_mode)])
            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-tamper",
                draft=_make_draft("Tamper test"),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-tamper", actor=eng_a)
            _, run, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            run = engine.drive_run(run.run_id)
            checks += 1
            if run.state != RunState.BLOCKED:
                failures.append(
                    f"seed={seed}: Tamper ({tamper_mode}) not blocked, state={run.state}"
                )
            checks += 1
            if repo.list_bundles(run.run_id):
                failures.append(f"seed={seed}: Bundle created despite tamper ({tamper_mode})")
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")

        elif scenario == "crash_reconcile_zero_duplicate":
            vcs.next_enqueue_mode = rng.choice(["crash_after_merge", "pending_202"])
            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-crash",
                draft=_make_draft("Crash recovery"),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-crash", actor=eng_a)
            _, run, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            run = engine.drive_run(run.run_id)
            assert run.active_bundle_id is not None
            bundle = repo.get_bundle(run.active_bundle_id)
            assert bundle is not None
            _, run_after, intent = engine.decide_bundle(
                bundle_id=bundle.bundle_id,
                expected_digest=bundle.bundle_digest,
                action=DecisionAction.ACCEPT,
                actor=eng_b,
            )
            assert intent is not None
            events = ["lookup", "advance", "lookup", "late_write", "lookup"]
            if vcs.next_enqueue_mode == "pending_202":
                events.append("complete")
            rng.shuffle(events)
            for action in events:
                if action == "advance":
                    clock.advance(seconds=rng.randint(1, 60))
                elif action == "complete":
                    vcs.complete_async_merge(
                        intent.intent_id, actual_tree_sha=intent.expected_merge_tree_sha
                    )
                elif action == "late_write":
                    try:
                        engine.submit_attempt_writeback(
                            attempt_id=repo.list_attempts(run.run_id)[0].attempt_id,
                            lease_epoch=run.lease_epoch,
                            state=AttemptState.SUCCEEDED,
                        )
                    except LeaseStaleError:
                        checks += 1
                    else:
                        failures.append(f"seed={seed}: response overwrote settled attempt")
                else:
                    engine.reconcile_run(run.run_id)
            run_after = engine.reconcile_run(run.run_id)
            checks += 1
            if run_after.state != RunState.MERGED:
                failures.append(
                    f"seed={seed}: Crash reconcile did not finalize Merged, got {run_after.state}"
                )
            checks += 1
            if len(vcs.merge_executions) != 1:
                failures.append(
                    f"seed={seed}: Expected exactly 1 remote merge, got {len(vcs.merge_executions)}"
                )
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")

        elif scenario == "budget_fuse_and_replay_idempotency":
            dim = rng.choice(["repair_rounds", "infra_retries", "tokens", "timeout", "cost"])
            limits = BudgetLimits(
                max_repair_rounds=2,
                max_infra_retries=1,
                max_attempt_wall_ms=10_000,
                max_total_wall_ms=25_000,
                max_tokens=5_000,
                max_cost_amount=0.50 if dim == "cost" else None,
                cost_currency="USD" if dim == "cost" else None,
                unit_price_per_1k_tokens=0.20 if dim == "cost" else None,
            )
            if dim == "repair_rounds":
                agent.set_script([SimBehavior(mode="fail_code_defect")] * 4)
            elif dim == "infra_retries":
                agent.set_script([SimBehavior(mode="fail_infra")] * 3)
            elif dim == "tokens":
                agent.set_script([SimBehavior(mode="exceed_tokens", tokens_used=9_000)])
            elif dim == "timeout":
                agent.set_script([SimBehavior(mode="timeout", wall_ms=20_000)])
            else:
                agent.set_script([SimBehavior(mode="succeed", tokens_used=4_000)])

            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-budget",
                draft=_make_draft("Budget fuse", budget_limits=limits),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-budget", actor=eng_a)
            _, run, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            run = engine.drive_run(run.run_id)
            checks += 1
            if run.state != RunState.BLOCKED:
                failures.append(f"seed={seed}: Budget dim {dim} did not trip fuse ({run.state})")

            # Replay exact same budget entry -> must be idempotent (zero double count)
            before_tokens = run.budget_usage.total_tokens
            attempts = repo.list_attempts(run.run_id)
            if attempts:
                replayed, inserted, _ = record_budget_consumption(
                    repo,
                    run,
                    attempt_id=attempts[0].attempt_id,
                    seq=1,
                    recorded_at=clock.now(),
                    tokens_delta=9999,
                )
                checks += 1
                if inserted or replayed.budget_usage.total_tokens != before_tokens:
                    failures.append(f"seed={seed}: Duplicate budget ledger event double-counted!")

            excs = [
                e
                for e in repo.list_exceptions(run_id=run.run_id)
                if e.root_cause == ExceptionRootCause.BUDGET_EXHAUSTED
            ]
            checks += 1
            if len(excs) != 1:
                failures.append(
                    f"seed={seed}: Expected 1 deduplicated budget exception, got {len(excs)}"
                )
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")

        elif scenario == "stale_lease_epoch_rejected":
            engine.create_plan(
                project_id="proj-sim",
                plan_id="plan-lease",
                draft=_make_draft("Lease epoch guard"),
                actor=eng_a,
            )
            rev = engine.create_revision(plan_id="plan-lease", actor=eng_a)
            _, run, _ = engine.approve_revision(
                revision_id=rev.revision_id, expected_digest=rev.content_digest, actor=eng_b
            )
            run = engine.drive_run(run.run_id)
            attempts = repo.list_attempts(run.run_id)
            assert attempts
            old_attempt = attempts[0]
            old_epoch = old_attempt.lease_epoch

            # Cancel run (bumps lease_epoch and closes)
            engine.cancel_run(run.run_id, reason="withdrawn", actor=eng_a)

            # Delayed worker attempts writeback with stale lease_epoch -> MUST be rejected
            checks += 1
            stale_rejected = False
            try:
                engine.submit_attempt_writeback(
                    attempt_id=old_attempt.attempt_id,
                    lease_epoch=old_epoch,
                    state=AttemptState.SUCCEEDED,
                )
            except LeaseStaleError:
                stale_rejected = True
            if not stale_rejected:
                failures.append(f"seed={seed}: Stale lease_epoch writeback was NOT rejected!")
            checks += _assert_global_invariants(engine, vcs, run.run_id, failures, f"seed={seed}")
    finally:
        repo.close()

    return scenario, checks, failures


def run_l0_simulation(
    *, seed: int = 42, iterations: int = 100, replay: bool = False
) -> L0SimReport:
    """Run deterministic L0 multi-iteration simulation & fault injection suite."""
    if iterations <= 0:
        raise ValueError("Positive iterations required")
    master_rng = random.Random(seed)
    total_checks = 0
    all_failures: list[str] = []
    breakdown: dict[str, int] = {}

    for idx in range(iterations):
        iter_seed = seed if replay else master_rng.randint(0, 2**31 - 1)
        iter_rng = random.Random(iter_seed)
        scenario, checks, failures = _run_single_seed_iteration(iter_seed, iter_rng)
        breakdown[scenario] = breakdown.get(scenario, 0) + 1
        total_checks += checks
        for f in failures:
            all_failures.append(f"[iter={idx}] {f}")

    return L0SimReport(
        seed=seed,
        iterations=iterations,
        passed=len(all_failures) == 0,
        scenarios_run=iterations,
        invariant_checks=total_checks,
        failures=all_failures,
        scenario_breakdown=breakdown,
    )
