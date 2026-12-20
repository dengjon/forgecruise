"""L0 deterministic kernel simulation & seeded fault-injection regression tests."""

from __future__ import annotations

from forgecruise.sim.clock import VirtualClock
from forgecruise.sim.runner import run_l0_simulation


def test_virtual_clock_instant_time_advancement() -> None:
    clock = VirtualClock()
    t0 = clock.now()
    m0 = clock.monotonic_ms()

    clock.advance(seconds=30)
    assert clock.monotonic_ms() == m0 + 30_000

    # Instant 7-day GC grace / L2 observation window advance
    clock.advance(days=7)
    assert (clock.now() - t0).days == 7


def test_l0_hundred_seed_simulation_all_invariants_pass_and_reproducible() -> None:
    """S0 Exit Criterion: 100+ randomized seed fault-injection runs with zero violations."""
    report_a = run_l0_simulation(seed=42, iterations=120)
    assert report_a.passed is True, f"L0 simulation failures: {report_a.failures}"
    assert report_a.scenarios_run == 120
    assert report_a.invariant_checks >= 500
    assert len(report_a.scenario_breakdown) == 6

    # Reproducibility check: same seed produces identical report
    report_b = run_l0_simulation(seed=42, iterations=120)
    assert report_a.to_dict() == report_b.to_dict()
