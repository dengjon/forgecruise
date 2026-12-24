"""Thin 1-cycle `tick()` delegation facade onto `ConcurrentScheduler` and runner wiring."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from forgecruise.config import WorkerRole
from forgecruise.engine._helpers import _normalize_worker_role
from forgecruise.models import RunRecord

if TYPE_CHECKING:
    from forgecruise.engine.workflow import WorkflowEngine


def run_engine_tick(
    engine: WorkflowEngine,
    *,
    spec_id: str | None = None,
    worker_role: WorkerRole | str | None = None,
    owner_filter: str | None = None,
    sync_control_plane: bool = True,
) -> list[RunRecord]:
    """Delegate a single orchestration cycle directly to the unified `ConcurrentScheduler`."""
    from forgecruise.scheduler import ConcurrentScheduler

    role = _normalize_worker_role(worker_role, engine.config.worker_role)
    owner = owner_filter.strip() or None if owner_filter is not None else engine.config.owner_filter
    norm_id = spec_id.strip().upper() if spec_id and spec_id.strip() else None

    fetched = False

    def _fetch() -> None:
        nonlocal fetched
        if fetched:
            return
        fetched = True
        if sync_control_plane and engine.runtime.handoff_enabled():
            engine.sync_control_plane()
            engine._fetch_target_origin()

    fetch_cb = _fetch if (sync_control_plane and engine.runtime.handoff_enabled()) else None
    budget = (
        1
        if norm_id is not None
        else max(0, engine.config.max_concurrent_runs - len(engine.runtime.list_active_runs()))
    )
    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        fetch_fn=fetch_cb,
        worker_role=role,
        owner_filter=owner,
        spec_id=norm_id,
    )
    scheduler.run_forever(drain=True, max_dispatches=budget)
    return scheduler.completed_runs


def resolve_runner_wiring(
    *,
    config: Any,
    runner: Any,
    review_runner: Any | None,
    converge_runner: Any | None,
    converge_review_runner: Any | None,
) -> tuple[Any, Any, Any]:
    """Resolve `(review_runner, converge_runner, converge_review_runner)` without overriding."""
    from forgecruise.ade.orca import OrcaAgentRunner

    eff_review = review_runner or runner
    if isinstance(eff_review, OrcaAgentRunner):
        from forgecruise.engine._helpers import resolve_stage_runner_config
        from forgecruise.factory import build_runner

        rev_kind, rev_model, rev_effort, _ = resolve_stage_runner_config(
            config, "review", execution_stage="dispatch"
        )
        eff_review = build_runner(
            rev_kind,
            model=rev_model,
            effort=rev_effort,
            review_timeout_sec=config.review_timeout_sec,
        )
    eff_converge = converge_runner or runner
    if converge_review_runner is not None:
        eff_conv_review = converge_review_runner
    elif review_runner is not None or config.review_runner is not None:
        eff_conv_review = eff_review
    elif converge_runner is not None:
        eff_conv_review = eff_converge
    else:
        eff_conv_review = eff_review
    if isinstance(eff_conv_review, OrcaAgentRunner):
        eff_conv_review = eff_review
    return eff_review, eff_converge, eff_conv_review
