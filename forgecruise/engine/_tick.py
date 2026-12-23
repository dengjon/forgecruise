"""Wave-parallel `tick()` execution loop with worker exception containment."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from forgecruise.config import WorkerRole
from forgecruise.engine._controls import reconcile_worker_exception
from forgecruise.engine._helpers import _normalize_worker_role
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.engine.planner import WorkPlan, WorkPlanner
from forgecruise.handoff import ClaimConflictError
from forgecruise.models import Lesson, RunRecord


def run_engine_tick(
    runtime: EngineRuntime,
    planner: WorkPlanner,
    *,
    sync_control_plane_fn: Callable[[], None],
    poll_approved_fn: Callable[..., list[RunRecord]],
    claim_fn: Callable[..., tuple[RunRecord, list[Lesson]] | None],
    run_claimed_fn: Callable[..., RunRecord],
    spec_id: str | None = None,
    worker_role: WorkerRole | str | None = None,
    owner_filter: str | None = None,
) -> list[RunRecord]:
    """Run one wave-parallel orchestration cycle honoring role, exclusivity, and budget."""
    role = _normalize_worker_role(worker_role, runtime.config.worker_role)
    owner = (
        owner_filter.strip() or None if owner_filter is not None else runtime.config.owner_filter
    )
    norm_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

    if runtime.handoff_enabled():
        sync_control_plane_fn()
        runtime.fetch_target_origin()

    processed = poll_approved_fn(spec_id=norm_id, worker_role=role, owner_filter=owner)
    budget = (
        1
        if norm_id is not None
        else max(0, runtime.config.max_concurrent_runs - len(runtime.list_active_runs()))
    )
    handled: set[str] = {r.spec_id for r in processed}

    def _run_entry(
        plan_item: WorkPlan, run_item: RunRecord, lessons_item: list[Lesson]
    ) -> RunRecord | None:
        try:
            return run_claimed_fn(
                plan_item.spec, run_item, lessons_item, worker_role=role, plan=plan_item
            )
        except ClaimConflictError:
            return None
        except Exception as exc:
            return reconcile_worker_exception(runtime, plan_item.spec, run_item, exc)

    while budget > 0:
        selected, _deferred = planner.select_dispatchable_plans(
            max_slots=budget, spec_id=norm_id, worker_role=role, owner_filter=owner
        )
        if not selected:
            break
        claimed: list[tuple[WorkPlan, RunRecord, list[Lesson]]] = []
        for item in selected:
            if item.spec.id in handled:
                continue
            res = claim_fn(item.spec, stage=item.stage, plan=item)
            if res is not None:
                claimed.append((item, res[0], res[1]))
                handled.add(item.spec.id)
        if not claimed:
            break
        if len(claimed) == 1:
            done = _run_entry(*claimed[0])
            if done is not None:
                processed.append(done)
        else:
            workers = max(1, min(len(claimed), runtime.config.max_concurrent_runs))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fc-worker") as ex:
                for fut in [ex.submit(_run_entry, *entry) for entry in claimed]:
                    done = fut.result()
                    if done is not None:
                        processed.append(done)
        budget -= len(claimed)
        if norm_id is not None:
            break
    return processed


def resolve_runner_wiring(
    *,
    config: Any,
    runner: Any,
    review_runner: Any | None,
    converge_runner: Any | None,
    converge_review_runner: Any | None,
) -> tuple[Any, Any, Any]:
    """Resolve `(review_runner, converge_runner, converge_review_runner)` without overriding."""
    eff_review = review_runner or runner
    eff_converge = converge_runner or runner
    if converge_review_runner is not None:
        eff_conv_review = converge_review_runner
    elif review_runner is not None or config.review_runner is not None:
        eff_conv_review = eff_review
    elif converge_runner is not None:
        eff_conv_review = eff_converge
    else:
        eff_conv_review = eff_review
    return eff_review, eff_converge, eff_conv_review
