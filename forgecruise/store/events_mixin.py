"""Append-only runtime event ledger and async SSE subscriber broker."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from forgecruise.models import RuntimeEvent, utc_now_iso
from forgecruise.store.specs_mixin import _SpecsMixin


class _EventsMixin(_SpecsMixin):
    """Append-only SQLite event log with thread-safe asyncio subscriber queues."""

    def append_event(
        self,
        event_type: str,
        message: str,
        *,
        spec_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> RuntimeEvent:
        """Persist an event to SQLite and broadcast it to all live async SSE subscribers."""
        created_at = utc_now_iso()
        clean_payload = payload or {}
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO events (event_type, spec_id, run_id, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    spec_id,
                    run_id,
                    message,
                    json.dumps(clean_payload),
                    created_at,
                ),
            )
            event_id = int(cursor.lastrowid or 0)
            subscribers_snapshot = list(self._subscribers)

        event = RuntimeEvent(
            id=event_id,
            event_type=event_type,
            spec_id=spec_id,
            run_id=run_id,
            message=message,
            payload=clean_payload,
            created_at=created_at,
        )

        for loop, queue in subscribers_snapshot:
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, event)

        return event

    def list_events(self, *, since_id: int = 0, limit: int = 100) -> list[RuntimeEvent]:
        """List events strictly newer than `since_id` in ascending ID order."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM events
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (since_id, limit),
            ).fetchall()
        return [
            RuntimeEvent(
                id=int(row["id"]),
                event_type=row["event_type"],
                spec_id=row["spec_id"],
                run_id=row["run_id"],
                message=row["message"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def latest_event_id(self) -> int:
        """Return the highest event ID currently persisted, or 0 if empty."""
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"]) if row else 0

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[RuntimeEvent]]:
        """Register an async queue receiving live `RuntimeEvent` broadcasts."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue()
        entry = (loop, queue)
        with self._lock:
            self._subscribers.add(entry)
        try:
            yield queue
        finally:
            with self._lock:
                self._subscribers.discard(entry)
