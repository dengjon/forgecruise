"""Five-dimensional budget circuit breaker (D3 / R07).

Hard dimensions:
1. Repair rounds (default <= 2, includes human returns and M4 auto-repairs)
2. Infrastructure retries (default <= 1)
3. Wall-clock duration (single attempt & cumulative run total)
4. Cumulative token cap
5. Optional fiat cost cap (enforced when unit_price_per_1k_tokens & max_cost_amount are set;
   otherwise cost_unit='unknown' and dimensions 1-4 act as the hard fuse)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from forgecruise.errors import ValidationError
from forgecruise.models import BudgetLimits, BudgetUsage, Run
from forgecruise.ports import StateRepository


@dataclass(frozen=True)
class BudgetViolation:
    dimension: str
    limit: int | float
    actual: int | float
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "limit": self.limit,
            "actual": self.actual,
            "summary": self.summary,
        }


def compute_cost_delta(tokens: int, limits: BudgetLimits) -> tuple[float, str]:
    """Compute fiat cost delta when a locked unit price is configured."""
    if limits.unit_price_per_1k_tokens is None:
        return 0.0, "unknown"
    return float(
        (Decimal(tokens) * Decimal(str(limits.unit_price_per_1k_tokens)) / 1000).quantize(
            Decimal("0.000001")
        )
    ), "known"


def evaluate_budget_limits(
    limits: BudgetLimits,
    usage: BudgetUsage,
    *,
    attempt_wall_ms: int = 0,
) -> BudgetViolation | None:
    """Return the first tripped budget dimension, or None if all five dimensions are within cap."""
    if usage.repair_rounds_used > limits.max_repair_rounds:
        return BudgetViolation(
            dimension="repair_rounds",
            limit=limits.max_repair_rounds,
            actual=usage.repair_rounds_used,
            summary=(
                f"Repair rounds exhausted: {usage.repair_rounds_used}/{limits.max_repair_rounds}"
            ),
        )
    if usage.infra_retries_used > limits.max_infra_retries:
        return BudgetViolation(
            dimension="infra_retries",
            limit=limits.max_infra_retries,
            actual=usage.infra_retries_used,
            summary=(
                f"Infrastructure retries exhausted: "
                f"{usage.infra_retries_used}/{limits.max_infra_retries}"
            ),
        )
    if attempt_wall_ms >= limits.max_attempt_wall_ms:
        return BudgetViolation(
            dimension="attempt_wall_ms",
            limit=limits.max_attempt_wall_ms,
            actual=attempt_wall_ms,
            summary=(
                f"Single-attempt wall clock exceeded: "
                f"{attempt_wall_ms}ms > {limits.max_attempt_wall_ms}ms"
            ),
        )
    if usage.total_wall_ms >= limits.max_total_wall_ms:
        return BudgetViolation(
            dimension="total_wall_ms",
            limit=limits.max_total_wall_ms,
            actual=usage.total_wall_ms,
            summary=(
                f"Total run wall clock exceeded: "
                f"{usage.total_wall_ms}ms > {limits.max_total_wall_ms}ms"
            ),
        )
    if usage.total_tokens >= limits.max_tokens:
        return BudgetViolation(
            dimension="tokens",
            limit=limits.max_tokens,
            actual=usage.total_tokens,
            summary=f"Token budget exhausted: {usage.total_tokens} > {limits.max_tokens}",
        )
    if (
        limits.max_cost_amount is not None
        and usage.cost_unit == "known"
        and usage.total_cost_amount >= limits.max_cost_amount
    ):
        currency = limits.cost_currency or "USD"
        return BudgetViolation(
            dimension="cost_amount",
            limit=limits.max_cost_amount,
            actual=usage.total_cost_amount,
            summary=(
                f"Cost budget exhausted: {usage.total_cost_amount:.4f} {currency} > "
                f"{limits.max_cost_amount:.4f} {currency}"
            ),
        )
    return None


def record_budget_consumption(
    repo: StateRepository,
    run: Run,
    *,
    attempt_id: str,
    seq: int,
    recorded_at: datetime,
    repair_rounds_delta: int = 0,
    infra_retries_delta: int = 0,
    wall_ms_delta: int = 0,
    tokens_delta: int = 0,
) -> tuple[Run, bool, BudgetViolation | None]:
    """Idempotently record budget consumption by (attempt_id, seq) and evaluate the 5D fuse.

    Returns (updated_run, applied_new_entry, violation_or_none).
    Duplicate replays with the same (attempt_id, seq) are no-ops and never double-count.
    """
    if min(tokens_delta, wall_ms_delta, repair_rounds_delta, infra_retries_delta) < 0:
        raise ValidationError("Negative usage")
    cost_delta, cost_unit = compute_cost_delta(tokens_delta, run.budget_limits)
    inserted = repo.record_budget_entry(
        run_id=run.run_id,
        attempt_id=attempt_id,
        seq=seq,
        repair_rounds_delta=repair_rounds_delta,
        infra_retries_delta=infra_retries_delta,
        wall_ms_delta=wall_ms_delta,
        tokens_delta=tokens_delta,
        cost_amount_delta=cost_delta,
        recorded_at=recorded_at,
    )
    if not inserted:
        return run, False, evaluate_budget_limits(run.budget_limits, run.budget_usage)

    u = run.budget_usage
    effective_cost_unit = "known" if (u.cost_unit == "known" or cost_unit == "known") else "unknown"
    new_usage = BudgetUsage(
        repair_rounds_used=u.repair_rounds_used + repair_rounds_delta,
        infra_retries_used=u.infra_retries_used + infra_retries_delta,
        total_wall_ms=u.total_wall_ms + wall_ms_delta,
        total_tokens=u.total_tokens + tokens_delta,
        total_cost_amount=round(u.total_cost_amount + cost_delta, 6),
        cost_unit=effective_cost_unit,
    )
    updated_run = run.model_copy(update={"budget_usage": new_usage, "updated_at": recorded_at})
    violation = evaluate_budget_limits(
        updated_run.budget_limits,
        updated_run.budget_usage,
        attempt_wall_ms=wall_ms_delta,
    )
    return updated_run, True, violation


def apply_budget_increment(limits: BudgetLimits, increment: dict[str, Any]) -> BudgetLimits:
    """Apply authorized incremental budget grant to a Run's BudgetLimits."""
    import math

    updates = {}
    for key, value in increment.items():
        name = f"max_{key}"
        if (
            key
            not in {
                "repair_rounds",
                "infra_retries",
                "attempt_wall_ms",
                "total_wall_ms",
                "tokens",
                "cost_amount",
            }
            or getattr(limits, name) is None
            or type(value) not in (int, float)
            or value <= 0
            or not math.isfinite(value)
            or (key != "cost_amount" and type(value) is not int)
        ):
            raise ValidationError("Expected a positive increment for an enabled budget")
        updates[name] = getattr(limits, name) + value
    return BudgetLimits.model_validate({**limits.model_dump(), **updates})


def wall_limit(run: Run) -> int:
    return min(
        run.budget_limits.max_attempt_wall_ms,
        run.budget_limits.max_total_wall_ms - run.budget_usage.total_wall_ms,
    )


def token_limit(run: Run) -> int:
    limits, usage = run.budget_limits, run.budget_usage
    available = limits.max_tokens - usage.total_tokens
    if limits.unit_price_per_1k_tokens and limits.max_cost_amount is not None:
        amount = limits.max_cost_amount - usage.total_cost_amount
        available = min(available, int(amount * 1000 / limits.unit_price_per_1k_tokens))
    return available
