"""Event-driven concurrent scheduler and OS single-writer process lock for ForgeCruise."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import selectors
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from forgecruise.config import WorkerRole
from forgecruise.engine import WorkflowEngine, _normalize_worker_role
from forgecruise.handoff import ClaimConflictError
from forgecruise.models import (
    Lesson,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    utc_now_iso,
)


class OrchestratorLockError(RuntimeError):
    """Raised when another ForgeCruise orchestrator already holds the project lock."""


class ProcessFileLock:
    """Non-blocking single-writer OS file lock backed by `fcntl.flock(LOCK_EX | LOCK_NB)`.

    The lock file inode is intentionally never unlinked on release so concurrent
    orchestrators always contend on the same inode without POSIX unlink races.
    """

    def __init__(self, lock_path: Path, mode: str = "daemon") -> None:
        self.lock_path = lock_path
        self.mode = mode
        self._fd: int | None = None

    @property
    def locked(self) -> bool:
        """Return True while this lock instance currently holds the OS flock."""
        return self._fd is not None

    @staticmethod
    def _read_holder_details(fd: int) -> str:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
        except OSError:
            return ""
        if not raw:
            return ""
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if not isinstance(parsed, dict):
            return raw
        parts: list[str] = []
        if parsed.get("pid") is not None:
            parts.append(f"pid={parsed['pid']}")
        if parsed.get("mode"):
            parts.append(f"mode={parsed['mode']}")
        if parsed.get("started_at"):
            parts.append(f"started_at={parsed['started_at']}")
        return ", ".join(parts) if parts else raw

    def acquire(self) -> ProcessFileLock:
        """Acquire an exclusive non-blocking lock, writing JSON holder metadata."""
        if self._fd is not None:
            return self

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (
                errno.EAGAIN,
                errno.EACCES,
                errno.EWOULDBLOCK,
            ):
                holder = self._read_holder_details(fd)
                os.close(fd)
                detail_suffix = f" ({holder})" if holder else ""
                raise OrchestratorLockError(
                    f"Another ForgeCruise orchestrator is already running for this project "
                    f"(lock: {self.lock_path}{detail_suffix})."
                ) from exc
            os.close(fd)
            raise

        metadata = {
            "pid": os.getpid(),
            "mode": self.mode,
            "started_at": utc_now_iso(),
        }
        payload = (json.dumps(metadata, sort_keys=True) + "\n").encode("utf-8")
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            with contextlib.suppress(OSError):
                os.fsync(fd)
        except Exception:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise

        self._fd = fd
        return self

    def release(self) -> None:
        """Release the OS lock and close its descriptor without unlinking the file inode."""
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> ProcessFileLock:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


@dataclass
class SchedulerSummary:
    """Execution summary returned by `ConcurrentScheduler.run_forever`."""

    cycles: int = 0
    executed_runs: int = 0
    interrupted_in_flight: int = 0


@dataclass
class _InFlightEntry:
    spec: SpecContract
    run: RunRecord
    future: Future[RunRecord | None]


class _CooperativeStopEvent(threading.Event):
    """`threading.Event` view whose `is_set()` reflects a lock-free stop predicate."""

    def __init__(self, predicate: Callable[[], bool]) -> None:
        super().__init__()
        self._predicate = predicate

    def is_set(self) -> bool:
        return self._predicate() or super().is_set()


class _WakeupPipe:
    """Async-signal-safe and thread-safe wakeup notification backed by a non-blocking pipe."""

    def __init__(self) -> None:
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        os.set_blocking(w_fd, False)
        self._r_fd: int | None = r_fd
        self._w_fd: int | None = w_fd
        self._selector = selectors.DefaultSelector()
        self._selector.register(r_fd, selectors.EVENT_READ)
        self._close_lock = threading.Lock()

    def notify_from_signal(self) -> None:
        """Wake the scheduler loop without acquiring any lock (async-signal-safe)."""
        fd = self._w_fd
        if fd is None:
            return
        with contextlib.suppress(OSError):
            os.write(fd, b"\x01")

    def notify_from_thread(self) -> None:
        """Wake the scheduler loop safely from a background worker thread."""
        with self._close_lock:
            fd = self._w_fd
            if fd is None:
                return
            with contextlib.suppress(OSError):
                os.write(fd, b"\x01")

    def drain(self) -> None:
        """Consume all pending wakeup bytes on the scheduler thread."""
        fd = self._r_fd
        if fd is None:
            return
        while True:
            try:
                chunk = os.read(fd, 1024)
                if not chunk:
                    break
            except OSError:
                break

    def wait(self, timeout: float) -> bool:
        """Block up to `timeout` seconds until notified or timed out."""
        if self._r_fd is None:
            return False
        try:
            return bool(self._selector.select(timeout=max(0.0, timeout)))
        except OSError:
            return False

    def close(self) -> None:
        """Close the selector and pipe endpoints safely with respect to worker threads."""
        with self._close_lock:
            r_fd = self._r_fd
            w_fd = self._w_fd
            self._r_fd = None
            self._w_fd = None
            with contextlib.suppress(Exception):
                if r_fd is not None:
                    self._selector.unregister(r_fd)
            with contextlib.suppress(Exception):
                self._selector.close()
            if w_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(w_fd)
            if r_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(r_fd)


class ConcurrentScheduler:
    """Event-driven persistent-pool scheduler eliminating head-of-line barrier blocking."""

    def __init__(
        self,
        engine: WorkflowEngine,
        *,
        interval: float = 5.0,
        fetch_fn: Callable[[], None] | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
        on_run_complete: Callable[[RunRecord], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_draining: Callable[[int, float], None] | None = None,
        stop_event: threading.Event | None = None,
        force_stop_event: threading.Event | None = None,
    ) -> None:
        self.engine = engine
        self.interval = max(0.05, float(interval))
        self._fetch_fn = fetch_fn
        self._worker_role = worker_role
        self._owner_filter = owner_filter
        self._on_run_complete = on_run_complete
        self._on_error = on_error
        self._on_draining = on_draining

        self._stop_requested = False
        self._force_stop_requested = False
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._force_stop_event = (
            force_stop_event if force_stop_event is not None else threading.Event()
        )
        self._worker_stop_event = _CooperativeStopEvent(self._is_stop_requested)
        self._wakeup_pipe: _WakeupPipe | None = None
        self._in_flight: dict[str, _InFlightEntry] = {}
        self._last_fetch_monotonic: float | None = None
        self._last_deferred: dict[str, str] = {}
        self._completed_runs: list[RunRecord] = []
        self._executed_runs = 0

    @property
    def completed_runs(self) -> list[RunRecord]:
        """Return copies of all `RunRecord` results produced during the latest run."""
        return list(self._completed_runs)

    def _is_stop_requested(self) -> bool:
        return self._stop_requested or self._stop_event.is_set()

    def _is_force_stop_requested(self) -> bool:
        return self._force_stop_requested or self._force_stop_event.is_set()

    def _sync_stop_events(self) -> None:
        """Propagate lock-free signal flags to `threading.Event`s outside signal handlers."""
        if self._stop_requested and not self._stop_event.is_set():
            self._stop_event.set()
        if self._force_stop_requested and not self._force_stop_event.is_set():
            self._force_stop_event.set()

    def request_stop(self, force: bool = False) -> None:
        """Signal graceful (or forced) shutdown using async-signal-safe primitives only."""
        self._stop_requested = True
        if force:
            self._force_stop_requested = True
        pipe = self._wakeup_pipe
        if pipe is not None:
            pipe.notify_from_signal()

    def _record_completed_run(self, run: RunRecord) -> None:
        self._executed_runs += 1
        self._completed_runs.append(run)
        if self._on_run_complete is not None:
            self._on_run_complete(run)

    def _report_error(
        self,
        message: str,
        *,
        spec_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        with contextlib.suppress(Exception):
            self.engine.store.append_event(
                "daemon.error",
                message,
                spec_id=spec_id,
                run_id=run_id,
                payload=payload,
            )
        if self._on_error is not None:
            with contextlib.suppress(Exception):
                self._on_error(message)

    def _maybe_fetch(self) -> None:
        if self._fetch_fn is None:
            return
        now = time.monotonic()
        if (
            self._last_fetch_monotonic is not None
            and (now - self._last_fetch_monotonic) < self.interval
        ):
            return
        self._last_fetch_monotonic = now
        try:
            self._fetch_fn()
        except Exception as exc:
            self._report_error(f"Daemon fetch error: {exc}")

    def _emit_deferred_events(self, deferred: list[tuple[str, str]]) -> None:
        current: dict[str, str] = {}
        for spec_id, reason in deferred:
            current[spec_id] = reason
            if self._last_deferred.get(spec_id) != reason:
                with contextlib.suppress(Exception):
                    self.engine.store.append_event(
                        "scheduler.deferred",
                        reason,
                        spec_id=spec_id,
                        payload={"reason": reason},
                    )
        self._last_deferred = current

    def _run_worker(
        self,
        spec: SpecContract,
        run: RunRecord,
        active_lessons: list[Lesson],
    ) -> RunRecord | None:
        try:
            return self.engine.run_claimed_spec(
                spec,
                run,
                active_lessons,
                stop_event=self._worker_stop_event,
                worker_role=self._worker_role,
            )
        except ClaimConflictError:
            return None

    def _handle_worker_crash(self, entry: _InFlightEntry, exc: Exception) -> RunRecord | None:
        err_msg = f"Worker crashed on {entry.spec.id} ({entry.run.id}): {exc}"
        self._report_error(
            err_msg,
            spec_id=entry.spec.id,
            run_id=entry.run.id,
            payload={"error": str(exc), "exception_type": type(exc).__name__},
        )
        try:
            latest = self.engine.store.get_run(entry.run.id) or entry.run
            if latest.phase.is_transient:
                cli_hint = f"forgecruise run retry {entry.spec.id}{self.engine._cli_flag}"
                updated = self.engine.store.update_run(
                    latest.model_copy(
                        update={
                            "phase": RunPhase.NEEDS_HUMAN,
                            "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                            "status_reason": err_msg,
                            "suggested_cli": cli_hint,
                            "finished_at": utc_now_iso(),
                        }
                    )
                )
                self.engine.store.append_event(
                    "run.needs_human",
                    err_msg,
                    spec_id=entry.spec.id,
                    run_id=entry.run.id,
                    payload={"gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED.value},
                )
                with contextlib.suppress(Exception):
                    self.engine.sync_specs()
                return updated
            return latest
        except Exception as store_exc:
            self._report_error(
                f"Failed to reconcile crashed worker {entry.spec.id} ({entry.run.id}): {store_exc}",
                spec_id=entry.spec.id,
                run_id=entry.run.id,
            )
            return None

    def _reap_completed(self) -> int:
        completed_ids = [
            spec_id for spec_id, entry in self._in_flight.items() if entry.future.done()
        ]
        for spec_id in completed_ids:
            entry = self._in_flight.pop(spec_id)
            try:
                finished = entry.future.result()
            except Exception as exc:
                finished = self._handle_worker_crash(entry, exc)
            if finished is not None:
                self._record_completed_run(finished)
        return len(completed_ids)

    def _drain_gracefully(self, executor: ThreadPoolExecutor, wakeup_pipe: _WakeupPipe) -> int:
        self._sync_stop_events()
        self._reap_completed()
        if self._in_flight:
            grace_sec = max(0.0, float(self.engine.config.shutdown_grace_sec))
            if self._on_draining is not None:
                with contextlib.suppress(Exception):
                    self._on_draining(len(self._in_flight), grace_sec)
            deadline = time.monotonic() + grace_sec
            while self._in_flight and not self._is_force_stop_requested():
                wakeup_pipe.drain()
                self._reap_completed()
                if not self._in_flight or self._is_force_stop_requested():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                wakeup_pipe.wait(timeout=min(0.25, remaining))

        self._reap_completed()
        interrupted = len(self._in_flight)
        if interrupted > 0:
            executor.shutdown(wait=False, cancel_futures=True)
        else:
            executor.shutdown(wait=True)
        return interrupted

    def run_forever(
        self,
        *,
        max_cycles: int | None = None,
        drain: bool = False,
    ) -> SchedulerSummary:
        """Run the event-driven scheduling loop until stopped, `max_cycles`, or drained."""
        self._executed_runs = 0
        self._completed_runs = []
        self._last_deferred = {}
        self._last_fetch_monotonic = None

        max_workers = max(1, int(self.engine.config.max_concurrent_runs))
        effective_role = _normalize_worker_role(self._worker_role, self.engine.config.worker_role)
        executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="fc-worker",
        )
        wakeup_pipe = _WakeupPipe()
        self._wakeup_pipe = wakeup_pipe
        cycles = 0
        interrupted = 0

        def _notify_worker_done(_fut: Future[RunRecord | None]) -> None:
            wakeup_pipe.notify_from_thread()

        try:
            while not self._is_stop_requested():
                # Drain wakeup pipe before reaping/dispatching so no callback wakeup is lost
                wakeup_pipe.drain()
                if self._is_stop_requested():
                    break

                self._reap_completed()
                approved_runs: list[RunRecord] = []
                dispatched_count = 0

                try:
                    self._maybe_fetch()
                    approved_runs = self.engine.poll_approved_prs(
                        exclude_spec_ids=set(self._in_flight),
                        worker_role=effective_role,
                        owner_filter=self._owner_filter,
                    )
                    for run in approved_runs:
                        self._record_completed_run(run)

                    free_slots = max(0, max_workers - len(self._in_flight))
                    if free_slots > 0 and not self._is_stop_requested():
                        in_flight_specs = [entry.spec for entry in self._in_flight.values()]
                        selected, deferred = self.engine.select_dispatchable_specs(
                            max_slots=free_slots,
                            in_flight_specs=in_flight_specs,
                            worker_role=effective_role,
                            owner_filter=self._owner_filter,
                        )
                        self._emit_deferred_events(deferred)

                        if selected:
                            envelopes = self.engine._read_handoff_envelopes(pull_first=False)
                            for candidate in selected:
                                if candidate.id in self._in_flight or self._is_stop_requested():
                                    continue
                                claim_stage = self.engine._resolve_claim_stage(
                                    candidate,
                                    effective_role=effective_role,
                                    envelopes_by_id=envelopes,
                                )
                                claim_result = self.engine.claim_spec_run(
                                    candidate,
                                    stage=claim_stage,
                                )
                                if claim_result is None:
                                    continue
                                run_record, active_lessons = claim_result
                                fut = executor.submit(
                                    self._run_worker,
                                    candidate,
                                    run_record,
                                    active_lessons,
                                )
                                self._in_flight[candidate.id] = _InFlightEntry(
                                    spec=candidate,
                                    run=run_record,
                                    future=fut,
                                )
                                fut.add_done_callback(_notify_worker_done)
                                dispatched_count += 1
                except Exception as exc:
                    if drain:
                        raise
                    self._report_error(f"Daemon tick error: {exc}")

                cycles += 1
                if max_cycles is not None and cycles >= max_cycles:
                    break
                if self._is_stop_requested():
                    break
                if drain and not self._in_flight and dispatched_count == 0 and not approved_runs:
                    break

                wakeup_pipe.wait(timeout=self.interval)
        finally:
            try:
                interrupted = self._drain_gracefully(executor, wakeup_pipe)
            finally:
                self._wakeup_pipe = None
                wakeup_pipe.close()
                self._sync_stop_events()

        return SchedulerSummary(
            cycles=cycles,
            executed_runs=self._executed_runs,
            interrupted_in_flight=interrupted,
        )
