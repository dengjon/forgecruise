"""Read-only progress diagnostics. A stale poll never authorizes another write."""

from forgecruise.models import MergeTier, RunState
from forgecruise.state import TERMINAL_STATES


def progress(run, now):
    age = max(0, int((now - run.updated_at).total_seconds()))
    threshold = max(60, run.budget_limits.max_attempt_wall_ms // 1000 + 30)
    if run.state in TERMINAL_STATES:
        action = "complete"
        threshold = None
    elif run.remote_pending:
        action = "reconcile_remote"
        threshold = 1800
    elif run.state == RunState.READY:
        action = "await_acceptance"
        threshold = None
    elif run.state == RunState.BLOCKED:
        action = "resolve_exception"
        threshold = None
    elif run.state == RunState.ACCEPTED:
        if run.substate == MergeTier.GUIDED_MANUAL_MERGE:
            action = "await_manual_merge"
            threshold = None
        elif run.substate in ("waiting_ci", "waiting_native_approval"):
            action = "poll_native_gates"
            threshold = 1800
        else:
            action = "reconcile_remote"
            threshold = 1800
    elif run.substate.startswith("waiting_upstream"):
        action = "check_dependencies"
        threshold = 1800
    elif run.retry_at and now < run.retry_at:
        action = "retry_after_backoff"
        threshold = None
    else:
        action = {
            RunState.QUEUED: "plan",
            RunState.REPAIR: "repair",
            RunState.RUNNING: "execute",
            RunState.CHECKING: "verify",
        }[run.state]
    return dict(
        next_action=action, age_seconds=age, stalled=threshold is not None and age >= threshold
    )


def health(engine, paused, managed):
    now = engine.clock.now()
    age = None
    stalled = sum(progress(run, now)["stalled"] for run in engine.repo.list_runs())
    if paused:
        dispatcher = "paused"
    elif not managed:
        dispatcher = "external"
    elif engine.heartbeat is None:
        dispatcher = "starting"
    else:
        age = max(0, int((now - engine.heartbeat).total_seconds()))
        # A synchronous worker can legitimately hold the dispatch loop for one attempt.
        pending = engine.repo.execute("SELECT MAX(wall_ms) FROM outstanding_usage")[0][0] or 0
        dispatcher = "stale" if age > 30 + pending // 1000 else "running"
    return dict(
        status="degraded" if stalled or dispatcher == "stale" else "ok",
        dispatcher=dispatcher,
        heartbeat_age_seconds=age,
        stalled_runs=stalled,
    )
