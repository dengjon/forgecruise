"""Read-only SSE event formatting, `fc/state` polling, and multi-project event hub."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import StreamingResponse

from forgecruise.config import (
    ConfigError,
    HandoffMode,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
    list_workspace_projects,
    load_workspace_project_context,
)
from forgecruise.handoff import GitStateChannel, HandoffError
from forgecruise.models import HandoffEnvelope, RuntimeEvent
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError
from forgecruise.store import RuntimeStore


def format_sse(event: RuntimeEvent) -> str:
    """Serialize a `RuntimeEvent` into a Server-Sent Events frame."""
    data_json = event.model_dump_json()
    return f"id: {event.id}\nevent: {event.event_type}\ndata: {data_json}\n\n"


def load_handoff_envelopes_for_context(
    ctx: WorkspaceContext,
    cfg: ProjectConfig,
) -> dict[str, HandoffEnvelope]:
    """Read cached/local `fc/state` envelopes strictly read-only (zero Git mutations)."""
    if cfg.handoff_mode != HandoffMode.GIT_STATE:
        return {}
    channel = GitStateChannel(
        ctx.workspace_root,
        handoff_branch=cfg.handoff_branch,
        single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
    )
    project_filter = ctx.project_id if ctx.mode == WorkspaceMode.MULTI_PROJECT else None
    try:
        envelopes = channel.list_envelopes(project_id=project_filter, pull_first=False)
    except HandoffError:
        return {}
    return {item.spec_id.upper(): item for item in envelopes}


def _envelope_fingerprint(env: HandoffEnvelope) -> tuple[Any, ...]:
    return (
        env.updated_at,
        env.stage.value,
        env.state.value,
        env.gate.value if env.gate else None,
        env.head_sha,
        env.pr_number,
        env.reason,
        env.error_excerpt,
        env.executor_host,
        env.owner,
    )


class _WorkspaceEventHub:
    """Monotonic in-memory ledger aggregating SQLite WAL and `fc/state` updates across projects."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        stores: Mapping[str, RuntimeStore] | None = None,
        max_buffer: int = 2000,
    ) -> None:
        self._workspace_root = workspace_root
        self._injected_stores = dict(stores) if stores is not None else {}
        self._max_buffer = max_buffer
        self._lock = threading.RLock()
        self._next_id = 1
        self._events: list[RuntimeEvent] = []
        self._last_raw_id: dict[str, int] = {}
        self._handoff_fingerprints: dict[tuple[str, str], tuple[Any, ...]] = {}
        self._initialized = False

    @contextmanager
    def _open_store(self, ctx: WorkspaceContext) -> Iterator[RuntimeStore]:
        proj_id = ctx.project_id or ctx.config.project_name
        injected = self._injected_stores.get(proj_id)
        if injected is not None:
            yield injected
            return
        with RuntimeStore(ctx.runtime_db) as store:
            yield store

    def _append_locked(self, event: RuntimeEvent) -> None:
        assigned = event.model_copy(update={"id": self._next_id})
        self._next_id += 1
        self._events.append(assigned)
        if len(self._events) > self._max_buffer:
            self._events = self._events[-self._max_buffer :]

    def _make_handoff_event(self, proj_id: str, env: HandoffEnvelope) -> RuntimeEvent:
        return RuntimeEvent(
            id=0,
            project_id=proj_id,
            event_type="handoff.updated",
            spec_id=env.spec_id,
            message=(
                f"Remote {env.stage.value} ({env.state.value}) "
                f"on {env.executor_host}" + (f": {env.reason}" if env.reason else "")
            ),
            payload={
                "stage": env.stage.value,
                "state": env.state.value,
                "executor_host": env.executor_host,
                "gate": env.gate.value if env.gate else None,
                "owner": env.owner,
                "error_excerpt": env.error_excerpt,
            },
            created_at=env.updated_at,
        )

    def sync(self) -> None:
        """Poll all registered projects' SQLite WAL and `fc/state` envelopes read-only."""
        with self._lock:
            proj_ids = list_workspace_projects(self._workspace_root)
            pending_wal: list[tuple[str, str, int, RuntimeEvent]] = []
            pending_handoff: list[RuntimeEvent] = []

            for proj_id in proj_ids:
                try:
                    ctx = load_workspace_project_context(self._workspace_root, proj_id)
                except ConfigError:
                    continue

                if proj_id in self._injected_stores or ctx.runtime_db.is_file():
                    try:
                        with self._open_store(ctx) as store:
                            last_id = self._last_raw_id.get(proj_id, 0)
                            batch = store.list_events(since_id=last_id, limit=500)
                            for ev in batch:
                                if ev.id > last_id:
                                    last_id = ev.id
                                pending_wal.append(
                                    (
                                        ev.created_at,
                                        proj_id,
                                        ev.id,
                                        ev.model_copy(update={"project_id": proj_id}),
                                    )
                                )
                            self._last_raw_id[proj_id] = last_id
                    except Exception:
                        pass

                envelopes = load_handoff_envelopes_for_context(ctx, ctx.config)
                for spec_id, env in envelopes.items():
                    key = (proj_id, spec_id)
                    fp = _envelope_fingerprint(env)
                    prev = self._handoff_fingerprints.get(key)
                    if prev is None:
                        self._handoff_fingerprints[key] = fp
                        if self._initialized:
                            pending_handoff.append(self._make_handoff_event(proj_id, env))
                    elif prev != fp:
                        self._handoff_fingerprints[key] = fp
                        pending_handoff.append(self._make_handoff_event(proj_id, env))

            pending_wal.sort(key=lambda item: (item[0], item[1], item[2]))
            for _ts, _pid, _raw_id, ev in pending_wal:
                self._append_locked(ev)
            for ev in pending_handoff:
                self._append_locked(ev)
            self._initialized = True

    def latest_event_id(self) -> int:
        self.sync()
        with self._lock:
            return self._next_id - 1

    def list_events(
        self,
        *,
        since_id: int = 0,
        limit: int = 200,
        project: str | None = None,
        owner: str | None = None,
        owner_specs: set[tuple[str, str]] | None = None,
    ) -> list[RuntimeEvent]:
        self.sync()
        proj_norm = project.strip().lower() if project else None
        owner_norm = owner.strip().lower() if owner else None
        with self._lock:
            matched: list[RuntimeEvent] = []
            for ev in self._events:
                if ev.id <= since_id:
                    continue
                if proj_norm is not None and (ev.project_id or "").lower() != proj_norm:
                    continue
                if owner_norm is not None:
                    payload_owner = ev.payload.get("owner")
                    matches_payload = (
                        isinstance(payload_owner, str)
                        and payload_owner.strip().lower() == owner_norm
                    )
                    matches_spec = (
                        owner_specs is not None
                        and ev.project_id is not None
                        and ev.spec_id is not None
                        and (ev.project_id, ev.spec_id.upper()) in owner_specs
                    )
                    if not (matches_payload or matches_spec):
                        continue
                matched.append(ev)
                if len(matched) >= limit:
                    break
            return matched


SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def build_single_project_sse_response(
    *,
    request: Request,
    runtime: RuntimeStore,
    spec_store: FilesystemSpecStore,
    project_id: str | None,
    cursor: int,
    max_events: int | None,
    target_owner: str | None,
    matches_owner_fn: Callable[[str | None, str | None], bool],
) -> StreamingResponse:
    """Stream SSE events from a single project's `RuntimeStore` subscription + WAL polling."""

    def _matches_event(item: RuntimeEvent) -> bool:
        if target_owner is None:
            return True
        payload_owner = item.payload.get("owner")
        if isinstance(payload_owner, str) and matches_owner_fn(payload_owner, target_owner):
            return True
        if item.spec_id is None:
            return False
        try:
            spec = spec_store.get_spec(item.spec_id)
        except SpecNotFoundError:
            return False
        return matches_owner_fn(spec.owner, target_owner)

    def _tag_event(item: RuntimeEvent) -> RuntimeEvent:
        if project_id is not None and item.project_id is None:
            return item.model_copy(update={"project_id": project_id})
        return item

    async def _event_generator() -> AsyncIterator[str]:
        nonlocal cursor
        emitted_count = 0
        yield ": connected\n\n"

        async with runtime.subscribe() as queue:
            backlog = runtime.list_events(since_id=cursor, limit=200)
            for item in backlog:
                cursor = max(cursor, item.id)
                if not _matches_event(item):
                    continue
                yield format_sse(_tag_event(item))
                emitted_count += 1
                if max_events is not None and emitted_count >= max_events:
                    return

            while True:
                if await request.is_disconnected():
                    return
                try:
                    live = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if live.id > cursor:
                        cursor = live.id
                        if not _matches_event(live):
                            continue
                        yield format_sse(_tag_event(live))
                        emitted_count += 1
                        if max_events is not None and emitted_count >= max_events:
                            return
                except TimeoutError:
                    polled = runtime.list_events(since_id=cursor, limit=50)
                    if polled:
                        for item in polled:
                            cursor = max(cursor, item.id)
                            if not _matches_event(item):
                                continue
                            yield format_sse(_tag_event(item))
                            emitted_count += 1
                            if max_events is not None and emitted_count >= max_events:
                                return
                    else:
                        yield ": heartbeat\n\n"

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


def build_workspace_sse_response(
    *,
    request: Request,
    event_hub: _WorkspaceEventHub,
    cursor: int,
    max_events: int | None,
    target_project: str | None,
    target_owner: str | None,
    owner_spec_keys_fn: Callable[[str | None, str | None], set[tuple[str, str]] | None],
) -> StreamingResponse:
    """Stream SSE events aggregated across all workspace projects from `_WorkspaceEventHub`."""

    async def _event_generator() -> AsyncIterator[str]:
        nonlocal cursor
        emitted_count = 0
        idle_ticks = 0
        yield ": connected\n\n"

        while True:
            if await request.is_disconnected():
                return
            owner_specs = owner_spec_keys_fn(target_project, target_owner)
            batch = event_hub.list_events(
                since_id=cursor,
                limit=200,
                project=target_project,
                owner=target_owner,
                owner_specs=owner_specs,
            )
            if batch:
                idle_ticks = 0
                for item in batch:
                    cursor = max(cursor, item.id)
                    yield format_sse(item)
                    emitted_count += 1
                    if max_events is not None and emitted_count >= max_events:
                        return
            else:
                idle_ticks += 1
                if idle_ticks >= 10:
                    idle_ticks = 0
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.15)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
