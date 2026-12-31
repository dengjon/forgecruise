"""Durability and read-only replay of research control intents across restarts."""

from pathlib import Path

import pytest
from forgecruise.models import ControlIntentKind, ControlIntentStatus
from forgecruise.store import RuntimeStore


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        (ControlIntentKind.RESEARCH_CANCEL, {"attempt_id": "att-run-001-e1", "epoch": 1}),
        (
            ControlIntentKind.RESEARCH_DECIDE,
            {"decision_sha": "a" * 64, "revision": 0, "action": "DROP"},
        ),
    ],
)
def test_research_request_preserves_original_target_and_actor_after_restart(
    tmp_path: Path, kind: ControlIntentKind, payload: dict[str, object]
) -> None:
    db = tmp_path / "runtime.db"
    with RuntimeStore(db) as store:
        original = store.enqueue_intent(
            kind=kind, spec_id="SPIKE-020", payload=payload, actor="alice", request_id="first"
        )
    with RuntimeStore.for_inspection(db) as reader:
        pending = reader.get_intent_by_request_id(kind, "spike-020", "first")
        assert pending == original
        assert pending.status == ControlIntentStatus.PENDING
        assert reader.get_intent_by_request_id(kind, "SPIKE-021", "first") is None

    with RuntimeStore(db) as store:
        retry = store.enqueue_intent(
            kind=kind,
            spec_id="SPIKE-020",
            payload={"epoch": 2, "revision": 1},
            actor="bob",
            request_id="first",
        )
        assert retry.id == original.id
        assert retry.payload == payload and retry.actor == "alice"
        store.complete_intent(original.id, status=ControlIntentStatus.APPLIED)

    with RuntimeStore.for_inspection(db) as reader:
        applied = reader.get_intent_by_request_id(kind, "SPIKE-020", "first")
        assert applied is not None and applied.id == original.id
        assert applied.status == ControlIntentStatus.APPLIED
        assert applied.payload == payload and applied.actor == "alice"
