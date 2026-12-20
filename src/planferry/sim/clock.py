"""Deterministic VirtualClock for instant advancement of timeouts, leases, and GC/L2 windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


class VirtualClock:
    """Deterministic controllable clock implementing the Clock protocol."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self._monotonic_ms = 0

    def now(self) -> datetime:
        return self._now

    def monotonic_ms(self) -> int:
        return self._monotonic_ms

    def advance(
        self,
        *,
        ms: int = 0,
        seconds: float = 0.0,
        minutes: float = 0.0,
        hours: float = 0.0,
        days: float = 0.0,
    ) -> datetime:
        delta = timedelta(
            milliseconds=ms,
            seconds=seconds,
            minutes=minutes,
            hours=hours,
            days=days,
        )
        if delta.total_seconds() < 0:
            raise ValueError("VirtualClock cannot advance backwards")
        self._now = self._now + delta
        self._monotonic_ms += int(delta.total_seconds() * 1000)
        return self._now

    def set_time(self, moment: datetime) -> None:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        delta_ms = int((moment - self._now).total_seconds() * 1000)
        if delta_ms > 0:
            self._monotonic_ms += delta_ms
        self._now = moment
