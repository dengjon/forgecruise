"""Unit tests for reservation-first multi-dimensional research budget allocator (FEAT-085)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from forgecruise.config import ResearchPolicyConfig
from forgecruise.research.budget import (
    BUDGET_DIMENSIONS,
    BudgetExceededError,
    BudgetUsage,
    EffectiveSubprocessTimeouts,
    ResearchBudgetAllocator,
    ResearchBudgetError,
    UnmeterableBudgetError,
    aggregate_worker_usage,
    clamp_research_budget,
    enforce_worker_parallelism_cap,
    replay_allocation_id_for,
    resolve_deadline_bounded_timeouts,
    search_allocation_id_for,
    split_search_and_replay_budget,
)
from forgecruise.research.models import ResearchBudget
from forgecruise.store import RuntimeStore
from forgecruise.workspace import run_subprocess_bounded

DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
OID_40 = "1" * 40


def _policy(max_budget: ResearchBudget | None) -> ResearchPolicyConfig:
    return ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["local-sim"],
        max_budget=max_budget,
    )


def test_clamp_research_budget_fail_closed_and_unmeterable_rejection() -> None:
    req = ResearchBudget(
        wall_seconds=300,
        cpu_seconds=200,
        gpu_seconds=0,
        tokens=10_000,
        trials=20,
        parallelism=4,
        output_bytes=8 * 1024 * 1024,
    )
    # Missing policy.max_budget fails closed
    with pytest.raises(ResearchBudgetError, match="max_budget"):
        clamp_research_budget(req, _policy(None))

    # Unmeterable requested dimension fails closed
    cap = ResearchBudget(
        wall_seconds=200,
        cpu_seconds=100,
        gpu_seconds=0,
        tokens=5_000,
        trials=12,
        parallelism=2,
        output_bytes=4 * 1024 * 1024,
    )
    with pytest.raises(UnmeterableBudgetError, match="tokens"):
        clamp_research_budget(
            req,
            _policy(cap),
            meterable_dimensions={
                "wall_seconds",
                "cpu_seconds",
                "trials",
                "parallelism",
                "output_bytes",
            },
        )

    # Disallowed optional dimension (policy sets 0 while contract requests > 0) fails closed
    req_gpu = req.model_copy(update={"gpu_seconds": 30})
    with pytest.raises(UnmeterableBudgetError, match="gpu_seconds"):
        clamp_research_budget(req_gpu, _policy(cap), meterable_dimensions=BUDGET_DIMENSIONS)

    # Valid clamping takes min(contract, policy)
    clamped = clamp_research_budget(req, _policy(cap), meterable_dimensions=BUDGET_DIMENSIONS)
    assert clamped == cap


def test_split_search_and_replay_budget_prevents_replay_starvation() -> None:
    total = ResearchBudget(
        wall_seconds=100,
        cpu_seconds=80,
        gpu_seconds=40,
        tokens=4000,
        trials=12,
        parallelism=3,
        output_bytes=100_000,
    )
    split = split_search_and_replay_budget(total, replay_pairs=2)
    assert split.paired_replay_slots == 4
    assert split.replay_budget.trials == 4
    assert split.search_budget.trials == 8
    assert split.search_budget.wall_seconds + split.replay_budget.wall_seconds == 100
    assert split.search_budget.cpu_seconds + split.replay_budget.cpu_seconds == 80
    assert split.search_budget.gpu_seconds + split.replay_budget.gpu_seconds == 40
    assert split.search_budget.tokens + split.replay_budget.tokens == 4000
    assert split.search_budget.output_bytes + split.replay_budget.output_bytes == 100_000
    assert split.search_budget.parallelism == 3
    assert split.replay_budget.parallelism == 1

    # Too few trials for paired baseline+candidate confirmation slots fails closed
    tiny_trials = total.model_copy(update={"trials": 4})
    with pytest.raises(BudgetExceededError, match="paired baseline\\+candidate"):
        split_search_and_replay_budget(tiny_trials, replay_pairs=2)

    # Too few wall_seconds to reserve replay slots without starving search fails closed
    tiny_wall = total.model_copy(update={"wall_seconds": 4})
    with pytest.raises(BudgetExceededError, match="starving search"):
        split_search_and_replay_budget(tiny_wall, replay_pairs=2)


def test_simultaneous_claims_aggregate_ceiling_settlement_unknown_retention_and_cancel(
    tmp_path: Path,
) -> None:
    ceiling = ResearchBudget(
        wall_seconds=120,
        cpu_seconds=100,
        gpu_seconds=0,
        tokens=1000,
        trials=20,
        parallelism=2,
        output_bytes=200_000,
    )
    per_spec = ResearchBudget(
        wall_seconds=60,
        cpu_seconds=50,
        gpu_seconds=0,
        tokens=500,
        trials=10,
        parallelism=1,
        output_bytes=100_000,
    )
    pol = _policy(ceiling)

    with RuntimeStore(tmp_path / "budget.db") as store:
        allocator = ResearchBudgetAllocator(
            store, pol, project_id="demo", meterable_dimensions=BUDGET_DIMENSIONS
        )

        # Claim #1 succeeds and creates split search + replay reservations
        t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        res1 = allocator.reserve_attempt(
            spec_id="SPIKE-001",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="local-sim",
            contract_budget=per_spec,
            branch_name="fc/research-SPIKE-001",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert res1 is not None
        _run1, att1, bres1 = res1
        assert bres1.deadline_at == "2026-12-30T12:01:00Z"
        assert allocator.remaining_wall_seconds(att1, now=t0 + timedelta(seconds=25)) == 35

        # Claim #2 succeeds (total wall=120, parallelism=2 == ceiling)
        res2 = allocator.reserve_attempt(
            spec_id="SPIKE-002",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="local-sim",
            contract_budget=per_spec,
            branch_name="fc/research-SPIKE-002",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert res2 is not None
        _run2, att2, _bres2 = res2

        # Claim #3 exceeds atomic aggregate ceiling and fails closed
        with pytest.raises(BudgetExceededError, match="Aggregate research budget ceiling"):
            allocator.reserve_attempt(
                spec_id="SPIKE-003",
                spec_sha=DIGEST_A,
                base_oid=OID_40,
                policy_sha=DIGEST_B,
                backend="local-sim",
                contract_budget=per_spec,
                branch_name="fc/research-SPIKE-003",
                target_branch="main",
                replay_pairs=1,
                now=t0,
            )

        # Tool self-reported usage is rejected fail-closed
        with pytest.raises(ResearchBudgetError, match="untrusted budget usage source"):
            BudgetUsage(wall_seconds=10, source="tool")  # type: ignore[arg-type]

        # Mark att2 as unknown -> reservation MUST stay retained (Claim #3 still blocked!)
        allocator.retain_unknown(att2.attempt_id, settlement_id="unknown:lookup")
        summary2 = allocator.summarize_attempt_budget(att2.attempt_id)
        assert len(summary2["unknown_allocations"]) == 2
        with pytest.raises(BudgetExceededError):
            allocator.reserve_attempt(
                spec_id="SPIKE-003",
                spec_sha=DIGEST_A,
                base_oid=OID_40,
                policy_sha=DIGEST_B,
                backend="local-sim",
                contract_budget=per_spec,
                branch_name="fc/research-SPIKE-003",
                target_branch="main",
                replay_pairs=1,
                now=t0,
            )

        # Idempotent settlement by (allocation_id, settlement_id) on att1 frees capacity
        search_usage = BudgetUsage(
            wall_seconds=18, cpu_seconds=12, tokens=120, trials=4, parallelism=1, output_bytes=4096
        )
        replay_usage = BudgetUsage(
            wall_seconds=6, cpu_seconds=4, tokens=30, trials=2, parallelism=1, output_bytes=1024
        )
        assert (
            allocator.settle(
                att1.attempt_id,
                allocation_id=search_allocation_id_for(att1.attempt_id),
                settlement_id="settle:final",
                phase="search",
                usage=search_usage,
            )
            is True
        )
        # Retrying identical (allocation_id, settlement_id) is idempotent (False, no double charge)
        assert (
            allocator.settle(
                att1.attempt_id,
                allocation_id=search_allocation_id_for(att1.attempt_id),
                settlement_id="settle:final",
                phase="search",
                usage=search_usage,
            )
            is False
        )
        assert (
            allocator.settle(
                att1.attempt_id,
                allocation_id=replay_allocation_id_for(att1.attempt_id),
                settlement_id="settle:final",
                phase="replay",
                usage=replay_usage,
            )
            is True
        )

        summary1 = allocator.summarize_attempt_budget(att1.attempt_id)
        assert summary1["settled"]["wall_seconds"] == 24
        assert summary1["settled"]["trials"] == 6
        assert summary1["retained_allocations"] == []
        assert summary1["peak_parallelism"] == 1

        # Now Claim #3 succeeds because att1's reservations were settled!
        res3 = allocator.reserve_attempt(
            spec_id="SPIKE-003",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="local-sim",
            contract_budget=per_spec,
            branch_name="fc/research-SPIKE-003",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert res3 is not None
        _run3, att3, _bres3 = res3

        # Releasing att3 (e.g. cancelled staging) frees its capacity cleanly
        allocator.release_all_for_attempt(att3.attempt_id, settlement_suffix="cancel_test")
        outstanding = allocator.outstanding_usage()
        # Only att2 (unknown-retained) remains outstanding!
        assert outstanding["wall_seconds"] == 60
        assert outstanding["parallelism"] == 1


def test_closed_allocation_rejects_second_settlement_or_release_across_distinct_ids(
    tmp_path: Path,
) -> None:
    """Once an allocation is settled/released, distinct settlement_ids cannot double-charge it."""
    policy = _policy(ResearchBudget(wall_seconds=120, trials=20, parallelism=2))
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    with RuntimeStore(tmp_path / "runtime.db") as store:
        allocator = ResearchBudgetAllocator(store, policy, project_id="demo")
        res = allocator.reserve_attempt(
            spec_id="SPIKE-010",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="local-sim",
            contract_budget=ResearchBudget(wall_seconds=60, trials=8, parallelism=1),
            branch_name="fc/research-SPIKE-010",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert res is not None
        _run, att, _bres = res

        search_alloc = search_allocation_id_for(att.attempt_id)
        replay_alloc = replay_allocation_id_for(att.attempt_id)
        usage1 = BudgetUsage(wall_seconds=15, cpu_seconds=10, trials=3, parallelism=1)
        assert (
            allocator.settle(
                att.attempt_id,
                allocation_id=search_alloc,
                settlement_id="settle:search",
                phase="search",
                usage=usage1,
            )
            is True
        )
        # Distinct settlement_id on settled search_alloc MUST return False (no double charge)
        assert (
            allocator.settle(
                att.attempt_id,
                allocation_id=search_alloc,
                settlement_id="settle:cancelled",
                phase="search",
                usage=BudgetUsage(wall_seconds=99, trials=99, parallelism=1),
            )
            is False
        )
        assert (
            allocator.release(
                att.attempt_id,
                allocation_id=search_alloc,
                settlement_id="release:late",
            )
            is False
        )
        # `settle_all_for_attempt` settles ONLY the still-open replay_alloc (releases it here)
        allocator.settle_all_for_attempt(
            att.attempt_id,
            search_usage=BudgetUsage(wall_seconds=50, trials=10, parallelism=1),
            replay_usage=None,
            settlement_suffix="cancelled",
        )
        # `retain_unknown` on already-closed allocations inserts nothing
        allocator.retain_unknown(att.attempt_id, settlement_id="unknown:after_close")
        summary = allocator.summarize_attempt_budget(att.attempt_id)
        assert summary["settled"]["wall_seconds"] == 15
        assert summary["settled"]["trials"] == 3
        assert summary["retained_allocations"] == []
        assert summary["unknown_allocations"] == []
        # Verify replay_alloc was released once and search_alloc settled once
        entries = store.list_research_budget_entries(att.attempt_id)
        search_terminals = [
            e
            for e in entries
            if e["allocation_id"] == search_alloc and e["entry_kind"] in {"settle", "release"}
        ]
        replay_terminals = [
            e
            for e in entries
            if e["allocation_id"] == replay_alloc and e["entry_kind"] in {"settle", "release"}
        ]
        assert len(search_terminals) == 1
        assert len(replay_terminals) == 1


@pytest.mark.parametrize("dimension", ["cpu_seconds", "gpu_seconds", "tokens"])
def test_local_supervisor_rejects_unmetered_budget_even_with_policy_capacity(
    dimension: str,
) -> None:
    requested = ResearchBudget(wall_seconds=60, trials=6, parallelism=1).model_copy(
        update={dimension: 1}
    )
    with pytest.raises(UnmeterableBudgetError, match=dimension):
        clamp_research_budget(requested, _policy(requested))


def test_multi_worker_parallelism_caps_and_aggregate_settlement(tmp_path: Path) -> None:
    """Multi-worker adapters enforce concurrency caps and record peak workers in ledger."""
    ceiling = ResearchBudget(
        wall_seconds=300,
        cpu_seconds=400,
        gpu_seconds=200,
        tokens=20_000,
        trials=40,
        parallelism=4,
        output_bytes=16 * 1024 * 1024,
    )
    attempt_budget = ResearchBudget(
        wall_seconds=120,
        cpu_seconds=160,
        gpu_seconds=80,
        tokens=8_000,
        trials=16,
        parallelism=3,
        output_bytes=4 * 1024 * 1024,
    )
    pol = _policy(ceiling)

    assert enforce_worker_parallelism_cap(3, attempt_budget=attempt_budget, policy=pol) == 3
    with pytest.raises(BudgetExceededError, match="exceeds effective cap"):
        enforce_worker_parallelism_cap(4, attempt_budget=attempt_budget, policy=pol)
    with pytest.raises(BudgetExceededError, match="Aggregate concurrent workers"):
        enforce_worker_parallelism_cap(
            3, attempt_budget=attempt_budget, policy=pol, other_outstanding_parallelism=2
        )

    worker_usages = [
        BudgetUsage(
            wall_seconds=15,
            cpu_seconds=20,
            gpu_seconds=10,
            tokens=1200,
            trials=3,
            parallelism=1,
            output_bytes=2048,
        ),
        BudgetUsage(
            wall_seconds=22,
            cpu_seconds=25,
            gpu_seconds=12,
            tokens=1500,
            trials=4,
            parallelism=1,
            output_bytes=4096,
        ),
        BudgetUsage(
            wall_seconds=18,
            cpu_seconds=19,
            gpu_seconds=8,
            tokens=900,
            trials=2,
            parallelism=1,
            output_bytes=1024,
        ),
    ]
    agg = aggregate_worker_usage(worker_usages, max_parallelism=3, wall_seconds_override=24)
    assert agg.wall_seconds == 24
    assert agg.cpu_seconds == 64
    assert agg.gpu_seconds == 30
    assert agg.tokens == 3600
    assert agg.trials == 9
    assert agg.output_bytes == 7168
    assert agg.parallelism == 3

    with pytest.raises(BudgetExceededError, match="exceeds reserved parallelism cap"):
        aggregate_worker_usage(worker_usages, max_parallelism=2)

    with RuntimeStore(tmp_path / "workers.db") as store:
        allocator = ResearchBudgetAllocator(
            store, pol, project_id="demo", meterable_dimensions=BUDGET_DIMENSIONS
        )
        t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        claimed = allocator.reserve_attempt(
            spec_id="SPIKE-050",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="openevolve",
            contract_budget=attempt_budget,
            branch_name="fc/research-SPIKE-050",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert claimed is not None
        _run, att, _bres = claimed

        assert allocator.reserved_parallelism_for(att.attempt_id) == 3
        assert allocator.validate_worker_parallelism(att.attempt_id, requested_workers=3) == 3
        with pytest.raises(BudgetExceededError):
            allocator.validate_worker_parallelism(att.attempt_id, requested_workers=4)

        assert (
            allocator.settle_multi_worker(
                att.attempt_id,
                worker_usages=worker_usages,
                wall_seconds_override=24,
                settlement_id="settle:evolve",
            )
            is True
        )
        # Idempotent retry does not double-charge
        assert (
            allocator.settle_multi_worker(
                att.attempt_id,
                worker_usages=worker_usages,
                wall_seconds_override=24,
                settlement_id="settle:evolve",
            )
            is False
        )
        summary = allocator.summarize_attempt_budget(att.attempt_id)
        assert summary["peak_parallelism"] == 3
        assert summary["settled"]["parallelism"] == 3
        assert summary["settled"]["cpu_seconds"] == 64
        assert summary["settled"]["trials"] == 9

        before = store.get_outstanding_research_budget(project_id="demo")
        legacy = store.claim_research_attempt(
            project_id="demo",
            spec_id="SPIKE-051",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="openevolve",
            budget=attempt_budget,
            branch_name="fc/research-SPIKE-051",
            target_branch="main",
        )
        assert legacy is not None
        legacy_id = legacy[1].attempt_id
        assert store.get_outstanding_research_budget(project_id="demo") != before
        assert allocator.settle_multi_worker(legacy_id, worker_usages=worker_usages)
        assert not allocator.settle_multi_worker(legacy_id, worker_usages=worker_usages)
        assert store.get_outstanding_research_budget(project_id="demo") == before


def test_absolute_research_deadline_strictly_dominates_promote_018_idle_timeouts(
    tmp_path: Path,
) -> None:
    """Absolute `deadline_at` outranks `PROMOTE-018` idle-timeout extensions."""
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    deadline_str = "2026-12-30T12:00:30Z"

    # Requested timeout (600s) and idle timeout (1200s) are both clamped to remaining 10s
    bounded = resolve_deadline_bounded_timeouts(
        deadline_str,
        requested_timeout_sec=600.0,
        idle_timeout_sec=1200.0,
        now=t0 + timedelta(seconds=20),
    )
    assert isinstance(bounded, EffectiveSubprocessTimeouts)
    assert bounded.timeout_sec == pytest.approx(10.0)
    assert bounded.idle_timeout_sec == pytest.approx(10.0)
    assert bounded.remaining_deadline_sec == pytest.approx(10.0)
    assert bounded.clamped_by_deadline is True

    # Shorter idle timeout stays below remaining deadline
    bounded_short_idle = resolve_deadline_bounded_timeouts(
        deadline_str,
        requested_timeout_sec=600.0,
        idle_timeout_sec=4.0,
        now=t0 + timedelta(seconds=20),
    )
    assert bounded_short_idle.timeout_sec == pytest.approx(10.0)
    assert bounded_short_idle.idle_timeout_sec == pytest.approx(4.0)
    assert bounded_short_idle.clamped_by_deadline is True

    # Expired deadline fails closed immediately (idle timeout cannot extend past deadline)
    with pytest.raises(BudgetExceededError, match="idle-timeout extensions cannot override"):
        resolve_deadline_bounded_timeouts(
            deadline_str,
            requested_timeout_sec=60.0,
            idle_timeout_sec=1800.0,
            now=t0 + timedelta(seconds=31),
        )

    # Verify allocator helper delegates cleanly on a persisted attempt
    pol = _policy(ResearchBudget(wall_seconds=120, trials=10, parallelism=2))
    with RuntimeStore(tmp_path / "deadline.db") as store:
        allocator = ResearchBudgetAllocator(store, pol, project_id="demo")
        claimed = allocator.reserve_attempt(
            spec_id="SPIKE-051",
            spec_sha=DIGEST_A,
            base_oid=OID_40,
            policy_sha=DIGEST_B,
            backend="autoresearch",
            contract_budget=ResearchBudget(wall_seconds=40, trials=8, parallelism=1),
            branch_name="fc/research-SPIKE-051",
            target_branch="main",
            replay_pairs=1,
            now=t0,
        )
        assert claimed is not None
        _run, att, _bres = claimed
        att_timeouts = allocator.compute_subprocess_timeouts(
            att,
            requested_timeout_sec=3600.0,
            idle_timeout_sec=1800.0,
            now=t0 + timedelta(seconds=35),
        )
        assert att_timeouts.timeout_sec == pytest.approx(5.0)
        assert att_timeouts.idle_timeout_sec == pytest.approx(5.0)

    # Live subprocess proof: continuous stdout resets PROMOTE-018 idle_timeout_sec,
    # yet absolute deadline ceiling strictly terminates the process with timeout_reason="ceiling".
    live_deadline = datetime.now(UTC) + timedelta(seconds=0.8)
    live_bounds = resolve_deadline_bounded_timeouts(
        live_deadline,
        requested_timeout_sec=30.0,
        idle_timeout_sec=0.35,
    )
    res = run_subprocess_bounded(
        [
            sys.executable,
            "-u",
            "-c",
            "import time\nwhile True:\n    print('heartbeat', flush=True)\n    time.sleep(0.05)\n",
        ],
        timeout_sec=live_bounds.timeout_sec,
        idle_timeout_sec=live_bounds.idle_timeout_sec,
        grace_sec=0.2,
    )
    assert res.timed_out is True
    assert res.timeout_reason == "ceiling"
    assert "heartbeat" in res.stdout


def test_omitted_trials_use_policy_ceiling_before_paired_split() -> None:
    budget = ResearchBudget(wall_seconds=60)
    effective = clamp_research_budget(budget, _policy(budget.model_copy(update={"trials": 10})))
    split = split_search_and_replay_budget(effective, replay_pairs=2)
    assert split.search_budget.trials == 6
    assert split.replay_budget.trials == 4
