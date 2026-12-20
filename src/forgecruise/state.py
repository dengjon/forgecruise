"""Control-plane state transition vocabulary."""

from __future__ import annotations

import uuid

from forgecruise.models import (
    RunState,
)

ALLOWED_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.BLOCKED}),
    RunState.RUNNING: frozenset({RunState.CHECKING, RunState.REPAIR, RunState.BLOCKED}),
    RunState.CHECKING: frozenset({RunState.READY, RunState.REPAIR, RunState.BLOCKED}),
    RunState.READY: frozenset(
        {RunState.REPAIR, RunState.ACCEPTED, RunState.CHECKING, RunState.BLOCKED}
    ),
    RunState.REPAIR: frozenset({RunState.RUNNING, RunState.BLOCKED}),
    RunState.ACCEPTED: frozenset({RunState.MERGED, RunState.CHECKING, RunState.BLOCKED}),
    RunState.BLOCKED: frozenset({RunState.QUEUED, RunState.CLOSED}),
    RunState.MERGED: frozenset(),
    RunState.CLOSED: frozenset(),
}

TERMINAL_STATES: frozenset[RunState] = frozenset({RunState.MERGED, RunState.CLOSED})


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"
