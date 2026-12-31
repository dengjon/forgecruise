"""Reservation-first multi-dimensional budget allocator for opt-in research SPIKEs."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from forgecruise.config import ResearchPolicyConfig
from forgecruise.projections import parse_iso_utc
from forgecruise.research.models import ResearchBudget
from forgecruise.store import ResearchAttemptRecord, ResearchBudgetCapacityError, RuntimeStore

BUDGET_DIMENSIONS: tuple[str, ...] = (
    "wall_seconds",
    "cpu_seconds",
    "gpu_seconds",
    "tokens",
    "trials",
    "parallelism",
    "output_bytes",
)

ADDITIVE_BUDGET_DIMENSIONS: tuple[str, ...] = (
    "wall_seconds",
    "cpu_seconds",
    "gpu_seconds",
    "tokens",
    "trials",
    "output_bytes",
)

OPTIONAL_METERED_DIMENSIONS: frozenset[str] = frozenset(
    {"cpu_seconds", "gpu_seconds", "tokens", "trials"}
)

DEFAULT_METERING_DIMENSIONS: frozenset[str] = frozenset(
    {"wall_seconds", "trials", "parallelism", "output_bytes"}
)


class ResearchBudgetError(RuntimeError):
    """Base fail-closed error for research budget validation, reservation, or settlement."""


class BudgetExceededError(ResearchBudgetError):
    """Raised when clamped or aggregate research budget capacity would be exceeded."""


class UnmeterableBudgetError(ResearchBudgetError):
    """Raised when a requested budget dimension cannot be metered or is disallowed by policy."""


@dataclass(frozen=True)
class BudgetSplit:
    """Explicit partition of clamped total budget into search and confirmation-replay reserves."""

    effective_total: ResearchBudget
    search_budget: ResearchBudget
    replay_budget: ResearchBudget
    paired_replay_slots: int


@dataclass(frozen=True)
class BudgetUsage:
    """Supervisor- or provider-metered usage for deterministic budget settlement."""

    wall_seconds: int = 0
    cpu_seconds: int = 0
    gpu_seconds: int = 0
    tokens: int = 0
    trials: int = 0
    parallelism: int = 0
    output_bytes: int = 0
    source: Literal["supervisor", "provider"] = "supervisor"

    def __post_init__(self) -> None:
        if self.source not in {"supervisor", "provider"}:
            raise ResearchBudgetError(
                f"Refusing untrusted budget usage source {self.source!r}; "
                "hard budget settlement requires 'supervisor' or 'provider' measurements."
            )
        for dim in BUDGET_DIMENSIONS:
            val = getattr(self, dim)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ResearchBudgetError(
                    f"BudgetUsage.{dim} must be a non-negative integer, got {val!r}"
                )

    def as_dict(self) -> dict[str, int]:
        """Return integer dimension counters."""
        return {dim: int(getattr(self, dim)) for dim in BUDGET_DIMENSIONS}


@dataclass(frozen=True)
class EffectiveSubprocessTimeouts:
    """Subprocess timeout bounds strictly dominated by an attempt's absolute `deadline_at`."""

    timeout_sec: float
    idle_timeout_sec: float | None
    remaining_deadline_sec: float
    clamped_by_deadline: bool


@dataclass(frozen=True)
class BudgetReservation:
    """Atomic search + confirmation-replay reservation bound to a claimed research attempt."""

    attempt_id: str
    run_id: str
    epoch: int
    search_allocation_id: str
    replay_allocation_id: str
    split: BudgetSplit
    deadline_at: str


def resolve_deadline_bounded_timeouts(
    deadline_at: str | datetime,
    *,
    requested_timeout_sec: float | None = None,
    idle_timeout_sec: float | None = None,
    now: datetime | None = None,
) -> EffectiveSubprocessTimeouts:
    """Bound subprocess ceiling & PROMOTE-018 idle timeout by absolute `deadline_at`.

    An active research attempt's absolute `deadline_at` strictly outranks any
    activity-based `idle_timeout_sec` extension: even continuous stdout/stderr
    output can never push execution past `deadline_at`.
    """
    if isinstance(deadline_at, datetime):
        deadline_dt = (
            deadline_at.astimezone(UTC)
            if deadline_at.tzinfo is not None
            else deadline_at.replace(tzinfo=UTC)
        )
    elif isinstance(deadline_at, str) and deadline_at.strip():
        parsed = parse_iso_utc(deadline_at)
        if parsed is None:
            raise ResearchBudgetError(f"Invalid research deadline_at timestamp: {deadline_at!r}")
        deadline_dt = parsed
    else:
        raise ResearchBudgetError("Absolute research deadline_at is required to bound timeouts.")

    if requested_timeout_sec is not None and (
        isinstance(requested_timeout_sec, bool)
        or not isinstance(requested_timeout_sec, (int, float))
        or not math.isfinite(requested_timeout_sec)
        or float(requested_timeout_sec) <= 0.0
    ):
        raise ResearchBudgetError(
            f"requested_timeout_sec must be a finite positive number, got {requested_timeout_sec!r}"
        )
    if idle_timeout_sec is not None and (
        isinstance(idle_timeout_sec, bool)
        or not isinstance(idle_timeout_sec, (int, float))
        or not math.isfinite(idle_timeout_sec)
        or float(idle_timeout_sec) < 0.0
    ):
        raise ResearchBudgetError(
            f"idle_timeout_sec must be a finite non-negative number, got {idle_timeout_sec!r}"
        )

    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    remaining = (deadline_dt - now_dt).total_seconds()
    if remaining <= 0.0:
        raise BudgetExceededError(
            "Absolute research deadline_at has expired; idle-timeout extensions cannot "
            "override research deadlines."
        )

    if requested_timeout_sec is None:
        effective_timeout = remaining
        clamped_timeout = True
    else:
        req_f = float(requested_timeout_sec)
        effective_timeout = min(req_f, remaining)
        clamped_timeout = remaining < req_f

    clamped_idle = False
    if idle_timeout_sec is None or float(idle_timeout_sec) <= 0.0:
        effective_idle: float | None = None
    else:
        idle_f = float(idle_timeout_sec)
        effective_idle = min(idle_f, effective_timeout)
        clamped_idle = effective_timeout < idle_f

    return EffectiveSubprocessTimeouts(
        timeout_sec=effective_timeout,
        idle_timeout_sec=effective_idle,
        remaining_deadline_sec=remaining,
        clamped_by_deadline=clamped_timeout or clamped_idle,
    )


def enforce_worker_parallelism_cap(
    requested_workers: int,
    *,
    attempt_budget: ResearchBudget,
    policy: ResearchPolicyConfig | None = None,
    other_outstanding_parallelism: int = 0,
) -> int:
    """Enforce per-attempt and aggregate multi-worker concurrency caps fail-closed."""
    if isinstance(requested_workers, bool) or not isinstance(requested_workers, int):
        raise ResearchBudgetError(
            f"requested_workers must be a positive integer, got {requested_workers!r}"
        )
    if requested_workers < 1:
        raise ResearchBudgetError(f"requested_workers must be >= 1, got {requested_workers!r}")
    if (
        isinstance(other_outstanding_parallelism, bool)
        or not isinstance(other_outstanding_parallelism, int)
        or other_outstanding_parallelism < 0
    ):
        raise ResearchBudgetError(
            "other_outstanding_parallelism must be a non-negative integer, "
            f"got {other_outstanding_parallelism!r}"
        )

    per_attempt_cap = int(attempt_budget.parallelism)
    if policy is not None:
        if policy.max_budget is None:
            raise ResearchBudgetError(
                "Research dispatch refused: research_policy.max_budget is not configured."
            )
        policy_cap = int(policy.max_budget.parallelism)
        effective_cap = min(per_attempt_cap, policy_cap)
        if requested_workers > effective_cap:
            raise BudgetExceededError(
                f"Multi-worker parallelism ({requested_workers}) exceeds effective cap "
                f"({effective_cap}; attempt={per_attempt_cap}, policy={policy_cap})."
            )
        if other_outstanding_parallelism + requested_workers > policy_cap:
            raise BudgetExceededError(
                f"Aggregate concurrent workers ({other_outstanding_parallelism} + "
                f"{requested_workers}) exceed policy parallelism ceiling ({policy_cap})."
            )
        return requested_workers

    if requested_workers > per_attempt_cap:
        raise BudgetExceededError(
            f"Multi-worker parallelism ({requested_workers}) exceeds attempt parallelism "
            f"cap ({per_attempt_cap})."
        )
    return requested_workers


def aggregate_worker_usage(
    worker_usages: Sequence[BudgetUsage],
    *,
    max_parallelism: int,
    peak_workers: int | None = None,
    wall_seconds_override: int | None = None,
    source: Literal["supervisor", "provider"] = "supervisor",
) -> BudgetUsage:
    """Aggregate concurrent worker usage into a single attempt settlement against `max_parallelism`.

    Sums additive compute/token/trial/output dimensions across all workers, uses
    supervisor wall-clock elapsed time (`wall_seconds_override`, or max worker wall
    time when omitted), and enforces `peak_workers <= max_parallelism` fail-closed.
    """
    if (
        isinstance(max_parallelism, bool)
        or not isinstance(max_parallelism, int)
        or max_parallelism < 1
    ):
        raise ResearchBudgetError(
            f"max_parallelism must be a positive integer, got {max_parallelism!r}"
        )
    if source not in {"supervisor", "provider"}:
        raise ResearchBudgetError(
            f"Refusing untrusted aggregate budget usage source {source!r}; "
            "requires 'supervisor' or 'provider'."
        )
    if peak_workers is not None and (
        isinstance(peak_workers, bool) or not isinstance(peak_workers, int) or peak_workers < 0
    ):
        raise ResearchBudgetError(
            f"peak_workers must be a non-negative integer, got {peak_workers!r}"
        )
    if wall_seconds_override is not None and (
        isinstance(wall_seconds_override, bool)
        or not isinstance(wall_seconds_override, int)
        or wall_seconds_override < 0
    ):
        raise ResearchBudgetError(
            f"wall_seconds_override must be a non-negative integer, got {wall_seconds_override!r}"
        )

    total_cpu = 0
    total_gpu = 0
    total_tokens = 0
    total_trials = 0
    total_output = 0
    max_worker_wall = 0
    summed_workers = 0
    for usage in worker_usages:
        if not isinstance(usage, BudgetUsage):
            raise ResearchBudgetError(f"Expected BudgetUsage entry, got {type(usage).__name__}")
        total_cpu += usage.cpu_seconds
        total_gpu += usage.gpu_seconds
        total_tokens += usage.tokens
        total_trials += usage.trials
        total_output += usage.output_bytes
        max_worker_wall = max(max_worker_wall, usage.wall_seconds)
        summed_workers += max(1, usage.parallelism)

    observed_peak = peak_workers if peak_workers is not None else summed_workers
    if observed_peak > max_parallelism:
        raise BudgetExceededError(
            f"Aggregate concurrent worker peak ({observed_peak}) exceeds reserved "
            f"parallelism cap ({max_parallelism})."
        )
    effective_wall = wall_seconds_override if wall_seconds_override is not None else max_worker_wall
    return BudgetUsage(
        wall_seconds=effective_wall,
        cpu_seconds=total_cpu,
        gpu_seconds=total_gpu,
        tokens=total_tokens,
        trials=total_trials,
        parallelism=observed_peak,
        output_bytes=total_output,
        source=source,
    )


def clamp_research_budget(
    contract_budget: ResearchBudget,
    policy: ResearchPolicyConfig,
    *,
    meterable_dimensions: Collection[str] | None = None,
) -> ResearchBudget:
    """Clamp `min(contract.budget, policy.max_budget)` fail-closed.

    Rejects:
    - missing `policy.max_budget`,
    - any requested dimension (`> 0`) absent from `meterable_dimensions`,
    - any optional metered dimension requested (`> 0`) while `policy.max_budget` sets it to `0`.
    """
    if policy.max_budget is None:
        raise ResearchBudgetError(
            "Research dispatch refused: research_policy.max_budget is not configured."
        )
    max_budget = policy.max_budget
    meterable = (
        frozenset(meterable_dimensions)
        if meterable_dimensions is not None
        else DEFAULT_METERING_DIMENSIONS
    )

    clamped: dict[str, int] = {}
    for dim in BUDGET_DIMENSIONS:
        requested = int(getattr(contract_budget, dim))
        ceiling = int(getattr(max_budget, dim))
        if dim == "trials" and not requested:
            requested = ceiling
        if requested > 0 and dim not in meterable:
            raise UnmeterableBudgetError(
                f"Research budget dimension {dim!r} requested ({requested}) is not meterable "
                "by the configured supervisor/provider."
            )
        if dim in OPTIONAL_METERED_DIMENSIONS and requested > 0 and ceiling == 0:
            raise UnmeterableBudgetError(
                f"Research budget dimension {dim!r} requested ({requested}), "
                "but policy.max_budget sets it to 0 (disallowed/unmeterable)."
            )
        clamped[dim] = min(requested, ceiling)
    return ResearchBudget(**clamped)


def split_search_and_replay_budget(
    effective_budget: ResearchBudget,
    *,
    replay_pairs: int = 1,
    replay_wall_fraction: float = 0.25,
    min_replay_wall_seconds: int = 1,
    replay_output_bytes: int | None = None,
) -> BudgetSplit:
    """Partition `effective_budget` into search vs confirmation-replay reserves without starvation.

    Accounts for paired baseline + candidate confirmation replay slots (`2 * replay_pairs`).
    """
    if isinstance(replay_pairs, bool) or replay_pairs < 0:
        raise ValueError(f"replay_pairs must be a non-negative integer, got {replay_pairs!r}")
    if not math.isfinite(replay_wall_fraction) or not (0.0 < replay_wall_fraction < 1.0):
        raise ValueError(f"replay_wall_fraction must be in (0, 1), got {replay_wall_fraction!r}")
    if isinstance(min_replay_wall_seconds, bool) or min_replay_wall_seconds < 1:
        raise ValueError("min_replay_wall_seconds must be >= 1")

    paired_slots = replay_pairs * 2

    # Wall seconds: guarantee both paired replay floor and >= 1s for search.
    required_replay_wall = (
        max(min_replay_wall_seconds, paired_slots)
        if replay_pairs > 0
        else max(1, min_replay_wall_seconds)
    )
    if required_replay_wall >= effective_budget.wall_seconds:
        raise BudgetExceededError(
            f"Effective wall_seconds ({effective_budget.wall_seconds}) is too small to reserve "
            f"confirmation replay capacity ({required_replay_wall}s for {paired_slots} paired "
            "slots) without starving search."
        )
    desired_replay_wall = max(
        required_replay_wall,
        int(math.ceil(effective_budget.wall_seconds * replay_wall_fraction)),
    )
    replay_wall = min(desired_replay_wall, effective_budget.wall_seconds - 1)
    search_wall = effective_budget.wall_seconds - replay_wall

    # Trials: reserve paired baseline + candidate slots explicitly when trial budget is set.
    if effective_budget.trials > 0 and replay_pairs > 0:
        replay_trials = paired_slots
        if replay_trials >= effective_budget.trials:
            raise BudgetExceededError(
                f"Effective trials ({effective_budget.trials}) is too small to reserve "
                f"{replay_trials} paired baseline+candidate confirmation slots without "
                "starving search."
            )
        search_trials = effective_budget.trials - replay_trials
    else:
        replay_trials = 0
        search_trials = effective_budget.trials

    # Optional compute/token dimensions: preserve replay slice whenever non-zero and paired.
    def _split_optional(total: int, label: str) -> tuple[int, int]:
        if total == 0 or replay_pairs == 0:
            return total, 0
        if total < 2:
            raise BudgetExceededError(
                f"Effective {label} ({total}) is too small to reserve confirmation replay "
                "capacity without starving search."
            )
        replay_share = min(
            total - 1,
            max(1, int(math.ceil(total * replay_wall_fraction))),
        )
        return total - replay_share, replay_share

    search_cpu, replay_cpu = _split_optional(effective_budget.cpu_seconds, "cpu_seconds")
    search_gpu, replay_gpu = _split_optional(effective_budget.gpu_seconds, "gpu_seconds")
    search_tokens, replay_tokens = _split_optional(effective_budget.tokens, "tokens")

    # Output bytes: guarantee controller replay outputs never starve search output quota.
    if replay_output_bytes is not None:
        if replay_output_bytes < 1 or replay_output_bytes >= effective_budget.output_bytes:
            raise BudgetExceededError(
                f"Requested replay_output_bytes ({replay_output_bytes}) cannot fit within "
                f"effective output_bytes ({effective_budget.output_bytes})."
            )
        replay_out = replay_output_bytes
    else:
        if effective_budget.output_bytes < 2:
            raise BudgetExceededError(
                f"Effective output_bytes ({effective_budget.output_bytes}) is too small to "
                "split search and confirmation replay output quotas."
            )
        desired_out = max(1024, int(math.ceil(effective_budget.output_bytes * 0.1)))
        replay_out = (
            desired_out
            if desired_out < effective_budget.output_bytes
            else max(1, effective_budget.output_bytes // 4)
        )
    search_out = effective_budget.output_bytes - replay_out

    search_budget = ResearchBudget(
        wall_seconds=search_wall,
        cpu_seconds=search_cpu,
        gpu_seconds=search_gpu,
        tokens=search_tokens,
        trials=search_trials,
        parallelism=effective_budget.parallelism,
        output_bytes=search_out,
    )
    replay_budget = ResearchBudget(
        wall_seconds=replay_wall,
        cpu_seconds=replay_cpu,
        gpu_seconds=replay_gpu,
        tokens=replay_tokens,
        trials=replay_trials,
        parallelism=1,
        output_bytes=replay_out,
    )
    return BudgetSplit(
        effective_total=effective_budget,
        search_budget=search_budget,
        replay_budget=replay_budget,
        paired_replay_slots=paired_slots,
    )


def search_allocation_id_for(attempt_id: str) -> str:
    """Return deterministic search reservation allocation_id for `attempt_id`."""
    return f"alloc:{attempt_id}:search"


def replay_allocation_id_for(attempt_id: str) -> str:
    """Return deterministic confirmation-replay reservation allocation_id for `attempt_id`."""
    return f"alloc:{attempt_id}:replay"


class ResearchBudgetAllocator:
    """SQLite-backed reservation-first allocator enforcing atomic aggregate ceilings."""

    def __init__(
        self,
        store: RuntimeStore,
        policy: ResearchPolicyConfig,
        *,
        project_id: str,
        meterable_dimensions: Collection[str] | None = None,
        lease_generation: int = 0,
    ) -> None:
        self.store = store
        self.lease_generation = lease_generation
        self.policy = policy
        self.project_id = project_id.strip()
        if not self.project_id:
            raise ValueError("project_id cannot be empty")
        self.meterable_dimensions = (
            frozenset(meterable_dimensions)
            if meterable_dimensions is not None
            else DEFAULT_METERING_DIMENSIONS
        )

    def plan_budget(
        self,
        contract_budget: ResearchBudget,
        *,
        replay_pairs: int = 1,
        replay_wall_fraction: float = 0.25,
        min_replay_wall_seconds: int = 1,
        replay_output_bytes: int | None = None,
    ) -> BudgetSplit:
        """Clamp `contract_budget` against `policy.max_budget` and split search vs replay."""
        clamped = clamp_research_budget(
            contract_budget,
            self.policy,
            meterable_dimensions=self.meterable_dimensions,
        )
        return split_search_and_replay_budget(
            clamped,
            replay_pairs=replay_pairs,
            replay_wall_fraction=replay_wall_fraction,
            min_replay_wall_seconds=min_replay_wall_seconds,
            replay_output_bytes=replay_output_bytes,
        )

    def reserve_attempt(
        self,
        *,
        spec_id: str,
        spec_sha: str,
        base_oid: str,
        policy_sha: str,
        backend: str,
        contract_budget: ResearchBudget,
        branch_name: str,
        target_branch: str,
        executor_host: str | None = None,
        replay_pairs: int = 1,
        replay_wall_fraction: float = 0.25,
        min_replay_wall_seconds: int = 1,
        replay_output_bytes: int | None = None,
        lease_ttl_sec: float | int = 600,
        lease_owner_pid: int | None = None,
        now: datetime | None = None,
    ) -> tuple[Any, ResearchAttemptRecord, BudgetReservation] | None:
        """Atomically clamp, split, verify aggregate ceilings, and claim a staging attempt."""
        split = self.plan_budget(
            contract_budget,
            replay_pairs=replay_pairs,
            replay_wall_fraction=replay_wall_fraction,
            min_replay_wall_seconds=min_replay_wall_seconds,
            replay_output_bytes=replay_output_bytes,
        )
        assert self.policy.max_budget is not None
        now_dt = now or datetime.now(UTC)
        deadline_dt = now_dt + timedelta(seconds=split.effective_total.wall_seconds)
        deadline_at = (
            deadline_dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        )

        try:
            claimed = self.store.claim_research_attempt(
                project_id=self.project_id,
                spec_id=spec_id,
                spec_sha=spec_sha,
                base_oid=base_oid,
                policy_sha=policy_sha,
                backend=backend,
                budget=split.effective_total,
                search_budget=split.search_budget,
                replay_budget=split.replay_budget,
                aggregate_ceiling=self.policy.max_budget,
                branch_name=branch_name,
                target_branch=target_branch,
                executor_host=executor_host,
                deadline_at=deadline_at,
                lease_ttl_sec=lease_ttl_sec,
                lease_owner_pid=lease_owner_pid,
            )
        except ResearchBudgetCapacityError as exc:
            raise BudgetExceededError(str(exc)) from exc
        if claimed is None:
            return None
        run, attempt = claimed
        reservation = BudgetReservation(
            attempt_id=attempt.attempt_id,
            run_id=run.id,
            epoch=attempt.epoch,
            search_allocation_id=search_allocation_id_for(attempt.attempt_id),
            replay_allocation_id=replay_allocation_id_for(attempt.attempt_id),
            split=split,
            deadline_at=attempt.deadline_at or deadline_at,
        )
        return run, attempt, reservation

    def settle(
        self,
        attempt_id: str,
        *,
        allocation_id: str,
        settlement_id: str,
        phase: str,
        usage: BudgetUsage,
    ) -> bool:
        """Idempotently settle supervisor/provider usage for `(allocation_id, settlement_id)`."""
        return self.store.record_research_budget_settlement(
            lease_generation=self.lease_generation,
            attempt_id=attempt_id,
            allocation_id=allocation_id,
            settlement_id=settlement_id,
            phase=phase,
            entry_kind="settle",
            usage=usage.as_dict(),
        )

    def release(
        self,
        attempt_id: str,
        *,
        allocation_id: str,
        settlement_id: str,
        phase: str = "release",
    ) -> bool:
        """Idempotently release an unused reservation (0 actual usage)."""
        return self.store.record_research_budget_settlement(
            lease_generation=self.lease_generation,
            attempt_id=attempt_id,
            allocation_id=allocation_id,
            settlement_id=settlement_id,
            phase=phase,
            entry_kind="release",
            usage={dim: 0 for dim in BUDGET_DIMENSIONS},
        )

    @staticmethod
    def _closed_allocations(entries: Sequence[Mapping[str, Any]]) -> set[str]:
        return {
            str(row["allocation_id"])
            for row in entries
            if str(row.get("entry_kind")) in {"settle", "release"}
        }

    def release_all_for_attempt(
        self,
        attempt_id: str,
        *,
        settlement_suffix: str = "aborted",
        phase: str = "release",
    ) -> None:
        """Idempotently release every open reservation belonging to `attempt_id`."""
        entries = self.store.list_research_budget_entries(attempt_id)
        closed = self._closed_allocations(entries)
        alloc_ids = sorted(
            {
                str(row["allocation_id"])
                for row in entries
                if str(row["allocation_id"]) not in closed
            }
        )
        for alloc_id in alloc_ids:
            self.release(
                attempt_id,
                allocation_id=alloc_id,
                settlement_id=f"release:{settlement_suffix}",
                phase=phase,
            )

    def settle_all_for_attempt(
        self,
        attempt_id: str,
        *,
        search_usage: BudgetUsage,
        replay_usage: BudgetUsage | None = None,
        settlement_suffix: str = "final",
    ) -> None:
        """Idempotently settle open search + replay allocations for `attempt_id`."""
        entries = self.store.list_research_budget_entries(attempt_id)
        closed = self._closed_allocations(entries)
        alloc_ids = {
            str(row["allocation_id"]) for row in entries if str(row["allocation_id"]) not in closed
        }
        search_alloc = search_allocation_id_for(attempt_id)
        replay_alloc = replay_allocation_id_for(attempt_id)
        if search_alloc in alloc_ids:
            self.settle(
                attempt_id,
                allocation_id=search_alloc,
                settlement_id=f"settle:{settlement_suffix}",
                phase="search",
                usage=search_usage,
            )
        if replay_alloc in alloc_ids:
            if replay_usage is not None:
                self.settle(
                    attempt_id,
                    allocation_id=replay_alloc,
                    settlement_id=f"settle:{settlement_suffix}",
                    phase="replay",
                    usage=replay_usage,
                )
            else:
                self.release(
                    attempt_id,
                    allocation_id=replay_alloc,
                    settlement_id=f"release:{settlement_suffix}",
                    phase="replay",
                )
        legacy_alloc = f"alloc:{attempt_id}"
        if legacy_alloc in alloc_ids:
            self.settle(
                attempt_id,
                allocation_id=legacy_alloc,
                settlement_id=f"settle:{settlement_suffix}",
                phase="settlement",
                usage=search_usage,
            )

    def retain_unknown(
        self,
        attempt_id: str,
        *,
        allocation_id: str | None = None,
        settlement_id: str = "unknown:0",
    ) -> None:
        """Retain active reservations on `unknown` status so ceilings cannot be oversubscribed."""
        entries = self.store.list_research_budget_entries(attempt_id)
        closed = self._closed_allocations(entries)
        target_allocs = (
            [allocation_id]
            if allocation_id is not None
            else sorted(
                {
                    str(row["allocation_id"])
                    for row in entries
                    if row["entry_kind"] == "reserve" and str(row["allocation_id"]) not in closed
                }
            )
        )
        by_alloc = {
            str(row["allocation_id"]): row
            for row in entries
            if row["entry_kind"] == "reserve" and str(row["allocation_id"]) not in closed
        }
        for alloc_id in target_allocs:
            if alloc_id in closed:
                continue
            reserve_row = by_alloc.get(alloc_id)
            if reserve_row is None:
                continue
            self.store.record_research_budget_settlement(
                lease_generation=self.lease_generation,
                attempt_id=attempt_id,
                allocation_id=alloc_id,
                settlement_id=settlement_id,
                phase="unknown",
                entry_kind="unknown_hold",
                usage={dim: int(reserve_row[dim]) for dim in BUDGET_DIMENSIONS},
            )

    def _worker_reservation(
        self, attempt_id: str, allocation_id: str | None = None
    ) -> tuple[str, int]:
        reserves = {
            str(row["allocation_id"]): int(row["parallelism"])
            for row in self.store.list_research_budget_entries(attempt_id)
            if row.get("entry_kind") == "reserve"
        }
        target = allocation_id or search_allocation_id_for(attempt_id)
        if allocation_id is None and target not in reserves:
            target = f"alloc:{attempt_id}"
        return target, reserves.get(target, 0)

    def reserved_parallelism_for(self, attempt_id: str) -> int:
        """Return the reserved concurrency cap for the search or legacy allocation."""
        return self._worker_reservation(attempt_id)[1]

    def validate_worker_parallelism(
        self,
        attempt_id: str,
        *,
        requested_workers: int,
    ) -> int:
        """Verify `requested_workers` stays within `attempt_id`'s reserved concurrency cap."""
        reserved_cap = self.reserved_parallelism_for(attempt_id)
        if reserved_cap < 1:
            raise ResearchBudgetError(
                f"No active parallelism reservation found for research attempt {attempt_id!r}."
            )
        if isinstance(requested_workers, bool) or not isinstance(requested_workers, int):
            raise ResearchBudgetError(
                f"requested_workers must be a positive integer, got {requested_workers!r}"
            )
        if requested_workers < 1:
            raise ResearchBudgetError(f"requested_workers must be >= 1, got {requested_workers!r}")
        effective_cap = reserved_cap
        if self.policy.max_budget is not None:
            effective_cap = min(reserved_cap, int(self.policy.max_budget.parallelism))
        if requested_workers > effective_cap:
            raise BudgetExceededError(
                f"Requested multi-worker parallelism ({requested_workers}) for {attempt_id!r} "
                f"exceeds reserved/policy cap ({effective_cap})."
            )
        return requested_workers

    def settle_multi_worker(
        self,
        attempt_id: str,
        *,
        worker_usages: Sequence[BudgetUsage],
        peak_workers: int | None = None,
        wall_seconds_override: int | None = None,
        allocation_id: str | None = None,
        settlement_id: str = "settle:workers",
        phase: str = "search",
        source: Literal["supervisor", "provider"] = "supervisor",
    ) -> bool:
        """Aggregate multi-worker usage, verify parallelism cap, and settle idempotently."""
        target_alloc, reserved_cap = self._worker_reservation(attempt_id, allocation_id)
        if reserved_cap < 1:
            raise ResearchBudgetError(
                f"No active parallelism reservation found for research attempt {attempt_id!r}."
            )
        effective_cap = (
            min(reserved_cap, int(self.policy.max_budget.parallelism))
            if self.policy.max_budget is not None
            else reserved_cap
        )
        aggregated = aggregate_worker_usage(
            worker_usages,
            max_parallelism=effective_cap,
            peak_workers=peak_workers,
            wall_seconds_override=wall_seconds_override,
            source=source,
        )
        return self.settle(
            attempt_id,
            allocation_id=target_alloc,
            settlement_id=settlement_id,
            phase=phase,
            usage=aggregated,
        )

    @staticmethod
    def compute_subprocess_timeouts(
        attempt: ResearchAttemptRecord,
        *,
        requested_timeout_sec: float | None = None,
        idle_timeout_sec: float | None = None,
        now: datetime | None = None,
    ) -> EffectiveSubprocessTimeouts:
        """Compute subprocess timeouts strictly bounded by `attempt.deadline_at`."""
        if not attempt.deadline_at:
            raise ResearchBudgetError(
                f"Research attempt {attempt.attempt_id!r} has no absolute deadline_at."
            )
        return resolve_deadline_bounded_timeouts(
            attempt.deadline_at,
            requested_timeout_sec=requested_timeout_sec,
            idle_timeout_sec=idle_timeout_sec,
            now=now,
        )

    def outstanding_usage(self) -> dict[str, int]:
        """Return current aggregate outstanding reserved/unknown budget across the project."""
        return self.store.get_outstanding_research_budget(project_id=self.project_id)

    @staticmethod
    def remaining_wall_seconds(
        attempt: ResearchAttemptRecord,
        *,
        now: datetime | None = None,
    ) -> int:
        """Compute remaining wall-clock budget across restarts from `attempt.deadline_at`."""
        if not attempt.deadline_at:
            return 0
        deadline_dt = parse_iso_utc(attempt.deadline_at)
        if deadline_dt is None:
            return 0
        now_dt = now or datetime.now(UTC)
        delta = (deadline_dt - now_dt).total_seconds()
        return max(0, int(math.floor(delta)))

    @staticmethod
    def elapsed_wall_seconds(
        attempt: ResearchAttemptRecord,
        *,
        now: datetime | None = None,
    ) -> int:
        """Compute supervisor-observed elapsed wall seconds since attempt creation."""
        created_dt = parse_iso_utc(attempt.created_at)
        if created_dt is None:
            return 0
        now_dt = now or datetime.now(UTC)
        return max(0, int(math.ceil((now_dt - created_dt).total_seconds())))

    def summarize_attempt_budget(self, attempt_id: str) -> dict[str, Any]:
        """Return reserved, settled, retained-unknown, and peak parallelism summary."""
        entries = self.store.list_research_budget_entries(attempt_id)
        reserved = {dim: 0 for dim in BUDGET_DIMENSIONS}
        settled = {dim: 0 for dim in BUDGET_DIMENSIONS}
        peak_parallelism = 0
        by_alloc_kinds: dict[str, set[str]] = {}
        reserve_rows: dict[str, dict[str, Any]] = {}

        for row in entries:
            alloc_id = str(row["allocation_id"])
            kind = str(row["entry_kind"])
            by_alloc_kinds.setdefault(alloc_id, set()).add(kind)
            if kind == "reserve":
                reserve_rows[alloc_id] = row
                for dim in ADDITIVE_BUDGET_DIMENSIONS:
                    reserved[dim] += int(row[dim])
                reserved["parallelism"] = max(reserved["parallelism"], int(row["parallelism"]))
            elif kind == "settle":
                for dim in ADDITIVE_BUDGET_DIMENSIONS:
                    settled[dim] += int(row[dim])
                settled["parallelism"] = max(settled["parallelism"], int(row["parallelism"]))
                peak_parallelism = max(peak_parallelism, int(row["parallelism"]))

        retained_allocations: list[str] = []
        unknown_allocations: list[str] = []
        for alloc_id, kinds in sorted(by_alloc_kinds.items()):
            if "settle" not in kinds and "release" not in kinds:
                retained_allocations.append(alloc_id)
                if "unknown_hold" in kinds:
                    unknown_allocations.append(alloc_id)
                if alloc_id in reserve_rows:
                    peak_parallelism = max(
                        peak_parallelism, int(reserve_rows[alloc_id]["parallelism"])
                    )

        return {
            "attempt_id": attempt_id,
            "reserved": reserved,
            "settled": settled,
            "peak_parallelism": peak_parallelism,
            "retained_allocations": retained_allocations,
            "unknown_allocations": unknown_allocations,
            "entries_count": len(entries),
        }
