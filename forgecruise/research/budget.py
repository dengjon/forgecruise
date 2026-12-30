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
class BudgetReservation:
    """Atomic search + confirmation-replay reservation bound to a claimed research attempt."""

    attempt_id: str
    run_id: str
    epoch: int
    search_allocation_id: str
    replay_allocation_id: str
    split: BudgetSplit
    deadline_at: str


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
