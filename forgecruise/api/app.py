"""Strictly read-only unified FastAPI `/api/*` surface, async SSE broadcaster, and SPA mount."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.types import Receive, Scope, Send

from forgecruise import __version__
from forgecruise.config import (
    BoundaryPolicyConfig,
    ConfigError,
    HandoffMode,
    WorkspaceContext,
    WorkspaceMode,
    deep_merge_config_dicts,
    find_workspace_root,
    list_workspace_projects,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    resolve_workspace,
)
from forgecruise.demo import create_demo_workspace  # noqa: F401 (re-export compatibility)
from forgecruise.engine._helpers import resolve_effective_runner_identity
from forgecruise.harness.diagnostics import build_harness_snapshot, merge_failure_clusters
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.models import (
    AllowedPathsMode,
    FailureCluster,
    HandoffEnvelope,
    HarnessSnapshot,
    Lesson,
    LessonHealthSummary,
    LessonStatus,
    OverviewResponse,
    ProjectSummary,
    ResearchDetailResponse,
    ResearchPortfolioSummary,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    RuntimeEvent,
    SpecStatus,
    SpecView,
    Suggestion,
    TestIntegrityMode,
)
from forgecruise.projections import (
    HandoffSnapshotResult,
    ReadOnlyStoreResult,
    hydrate_cluster_evidence_excerpts,
    load_handoff_envelopes_readonly,
    load_project_harness_data,
    matches_owner_filter,
    merge_research_portfolios,
    open_readonly_runtime_store,
    pick_newer_iso,
    query_project_harness_snapshot,
    query_project_spec_views,
    query_spec_research_detail,
    redact_harness_snapshot,
    redact_repo_url,
    redact_run_detail,
    redact_run_record,
    redact_runtime_event,
    redact_text,
    resolve_lesson_evidence_scope,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError
from forgecruise.store import SSE_QUEUE_MAXSIZE, RuntimeStore

logger = logging.getLogger(__name__)

DEFAULT_SSE_POLL_INTERVAL_SEC = 0.5
DEFAULT_SSE_INIT_WAIT_SEC = 0.15
DEFAULT_SSE_HEARTBEAT_SEC = 1.5
DEFAULT_SSE_MAX_BUFFER = 2000
DEFAULT_SSE_MAX_CLIENTS = 64

_TRANSIENT_PHASES: tuple[RunPhase, ...] = tuple(p for p in RunPhase if p.is_transient)
_VALID_PHASE_NAMES: str = ", ".join(["live", *(p.value for p in RunPhase)])
_RUN_SEQ_RE = re.compile(r"^run-(\d+)$", re.IGNORECASE)
_RESET_SENTINEL = object()
_SHUTDOWN_SENTINEL = object()


class HealthResponse(BaseModel):
    """Health payload served by `GET /api/health`."""

    model_config = ConfigDict(extra="forbid")

    status: str
    version: str
    project_name: str
    event_epoch: str | None = None


def _default_web_dist() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "dist"


def _normalize_filter(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _summarize_allowed_paths_mode(
    modes: set[AllowedPathsMode],
    fallback: AllowedPathsMode,
) -> Literal["hard", "advisory", "mixed"]:
    if not modes:
        return "advisory" if fallback == AllowedPathsMode.ADVISORY else "hard"
    if len(modes) > 1:
        return "mixed"
    only = next(iter(modes))
    return "advisory" if only == AllowedPathsMode.ADVISORY else "hard"


def _summarize_test_integrity_mode(
    modes: set[TestIntegrityMode],
    fallback: TestIntegrityMode,
) -> Literal["audit", "hard", "off", "mixed"]:
    if not modes:
        if fallback == TestIntegrityMode.HARD:
            return "hard"
        if fallback == TestIntegrityMode.OFF:
            return "off"
        return "audit"
    if len(modes) > 1:
        return "mixed"
    only = next(iter(modes))
    if only == TestIntegrityMode.HARD:
        return "hard"
    if only == TestIntegrityMode.OFF:
        return "off"
    return "audit"


def _resolve_workspace_fallback_boundary_policy(
    ws_policy: BoundaryPolicyConfig,
    local_overrides: Mapping[str, Any],
) -> BoundaryPolicyConfig:
    if "boundary_policy" not in local_overrides:
        return ws_policy
    raw_local = local_overrides["boundary_policy"]
    if raw_local is None:
        return BoundaryPolicyConfig()
    if isinstance(raw_local, Mapping):
        merged = deep_merge_config_dicts(
            ws_policy.model_dump(mode="python"),
            raw_local,
            source="local.yaml.boundary_policy",
        )
        cleaned = {k: v for k, v in merged.items() if v is not None}
        return BoundaryPolicyConfig.model_validate(cleaned)
    return ws_policy


def _is_active_run(run: RunRecord) -> bool:
    if not run.phase.is_transient:
        return False
    return not (run.stage == RunStage.DISPATCH and run.finished_at is not None)


def _run_sort_key(run: RunRecord) -> tuple[str, int, int, str, str]:
    """Deterministic cross-project descending sort key (`run-1000 > run-999`)."""
    match = _RUN_SEQ_RE.match(run.id)
    if match:
        return (run.started_at, 1, int(match.group(1)), run.id, run.project_id or "")
    return (run.started_at, 0, 0, run.id, run.project_id or "")


def _parse_phase_filter(phase: str | None) -> list[RunPhase] | None:
    cleaned = _normalize_filter(phase)
    if cleaned is None:
        return None
    parsed: list[RunPhase] = []
    seen: set[RunPhase] = set()
    for raw_token in cleaned.split(","):
        token = raw_token.strip().lower()
        if not token:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid run phase filter {phase!r}. Valid values: {_VALID_PHASE_NAMES}",
            )
        if token == "live":
            for item in _TRANSIENT_PHASES:
                if item not in seen:
                    seen.add(item)
                    parsed.append(item)
            continue
        try:
            resolved = RunPhase(token)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown run phase {token!r}. Valid values: {_VALID_PHASE_NAMES}",
            ) from exc
        if resolved not in seen:
            seen.add(resolved)
            parsed.append(resolved)
    return parsed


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


def _format_sse_event(epoch: str, event: RuntimeEvent) -> str:
    data_json = event.model_dump_json()
    return f"id: {epoch}:{event.id}\nevent: {event.event_type}\ndata: {data_json}\n\n"


def _format_sse_reset(epoch: str, latest_event_id: int, reason: str) -> str:
    payload = json.dumps(
        {
            "event_type": "reset",
            "reason": reason,
            "event_epoch": epoch,
            "latest_event_id": latest_event_id,
        },
        separators=(",", ":"),
    )
    return f"id: {epoch}:{latest_event_id}\nevent: reset\ndata: {payload}\n\n"


def _parse_cursor(
    last_event_id_header: str | None,
    since_id: int,
    query_epoch: str | None,
) -> tuple[str | None, int, bool]:
    """Parse SSE cursor giving `Last-Event-ID` precedence over `since_id`.

    Returns `(client_epoch, cursor_seq, malformed)`.
    """
    raw_header = (last_event_id_header or "").strip()
    if raw_header:
        if ":" in raw_header:
            ep_part, seq_part = raw_header.split(":", 1)
            ep_clean = ep_part.strip()
            seq_clean = seq_part.strip()
            if ep_clean and seq_clean.isdigit():
                return ep_clean, int(seq_clean), False
            return None, 0, True
        if raw_header.isdigit():
            return None, int(raw_header), False
        return None, 0, True

    clean_epoch = query_epoch.strip() if query_epoch and query_epoch.strip() else None
    return clean_epoch, since_id, False


def _mount_static_spa(app: FastAPI, web_dist_dir: Path | None) -> None:
    dist_dir = web_dist_dir if web_dist_dir is not None else _default_web_dist()
    index_html = dist_dir / "index.html"
    if dist_dir.is_dir() and index_html.is_file():
        assets_dir = dist_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/", include_in_schema=False)
        def serve_spa_root() -> FileResponse:
            return FileResponse(index_html)

        @app.get("/{spa_path:path}", include_in_schema=False)
        def serve_spa_fallback(spa_path: str) -> FileResponse:
            if spa_path == "api" or spa_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API endpoint not found")
            candidate = (dist_dir / spa_path).resolve()
            if candidate.is_relative_to(dist_dir.resolve()) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_html)
    else:

        @app.get("/api", include_in_schema=False)
        @app.get("/api/", include_in_schema=False)
        def api_root_not_found() -> None:
            raise HTTPException(status_code=404, detail="API endpoint not found")


@dataclass(frozen=True)
class _BufferedEvent:
    event: RuntimeEvent
    project_key: str | None = None
    owner: str | None = None


@dataclass
class _ClientSubscription:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[Any]
    overflowed: bool = False


class _ReadOnlyStorePool:
    """Thread-safe pool of strictly read-only (`mode=ro`) SQLite stores with clean shutdown."""

    def __init__(self, injected_stores: Mapping[str, RuntimeStore] | None = None) -> None:
        self._lock = threading.RLock()
        self._injected_ro: dict[str, RuntimeStore] = {}
        self._injected_db_paths: dict[str, Path] = {}
        if injected_stores:
            for key, store in injected_stores.items():
                if store.read_only:
                    self._injected_ro[key] = store
                else:
                    # Never hold or execute queries on a writable RuntimeStore inside the HTTP API.
                    self._injected_db_paths[key] = store.db_path
        self._opened: dict[Path, RuntimeStore] = {}
        self._identity: dict[Path, tuple[int, int]] = {}

    def _effective_db_path(self, key: str, default_db: Path) -> Path:
        return self._injected_db_paths.get(key, default_db)

    def acquire(self, key: str, db_path: Path) -> ReadOnlyStoreResult:
        """Return a cached or freshly opened strictly read-only `RuntimeStore`."""
        with self._lock:
            injected = self._injected_ro.get(key)
            if injected is not None:
                return ReadOnlyStoreResult(store=injected, status="ok", error=None)

            target_path = self._effective_db_path(key, db_path)
            resolved = target_path.expanduser().resolve()
            try:
                stat = resolved.stat()
                identity = (stat.st_dev, stat.st_ino)
            except FileNotFoundError:
                identity = None
            except OSError as exc:
                return ReadOnlyStoreResult(store=None, status="error", error=str(exc))
            cached = self._opened.get(resolved)
            if cached is not None and identity == self._identity.get(resolved):
                try:
                    cached.latest_event_id()
                    return ReadOnlyStoreResult(store=cached, status="ok", error=None)
                except Exception as exc:
                    return ReadOnlyStoreResult(store=None, status="error", error=str(exc))
            if cached is not None:
                # Do not close a handle while an overlapping request still owns it.
                self._opened.pop(resolved)
                self._identity.pop(resolved, None)
            if identity is None:
                return ReadOnlyStoreResult(store=None, status="missing", error=None)
            opened = open_readonly_runtime_store(resolved)
            if opened.store is not None and opened.status == "ok":
                self._opened[resolved] = opened.store
                self._identity[resolved] = identity
            return opened

    def close_all(self) -> None:
        """Close every owned read-only SQLite connection (never closes caller-owned RO stores)."""
        with self._lock:
            stores = list(self._opened.values())
            self._opened.clear()
        for store in stores:
            with suppress(Exception):
                store.close()


class _AppRuntime:
    """Unified read-only context resolver, store pool, and single-poller async SSE broadcaster."""

    def __init__(
        self,
        *,
        is_workspace_mode: bool,
        workspace_root: Path,
        single_context: WorkspaceContext | None = None,
        injected_stores: Mapping[str, RuntimeStore] | None = None,
        poll_interval_sec: float = DEFAULT_SSE_POLL_INTERVAL_SEC,
        heartbeat_sec: float = DEFAULT_SSE_HEARTBEAT_SEC,
        max_buffer: int = DEFAULT_SSE_MAX_BUFFER,
        max_clients: int = DEFAULT_SSE_MAX_CLIENTS,
        queue_maxsize: int = SSE_QUEUE_MAXSIZE,
    ) -> None:
        self.is_workspace_mode = is_workspace_mode
        self.workspace_root = workspace_root
        self.single_context = single_context
        self.epoch: str = secrets.token_hex(6)
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self.heartbeat_sec = max(0.05, float(heartbeat_sec))
        self.max_buffer = max(1, int(max_buffer))
        self.max_clients = max(1, int(max_clients))
        self.queue_maxsize = max(1, int(queue_maxsize))

        self.store_pool = _ReadOnlyStorePool(injected_stores)
        # Optional test hook invoked at the start of every background poll cycle.
        self.poll_hook: Callable[[], None] | None = None

        # Short-lived lock protecting ONLY in-memory ring buffer & subscriber registry
        # (never held during SQLite or Git I/O so HTTP routes never block behind the poller).
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._latest_id = 0
        self._evicted_up_to = 0
        self._events: deque[_BufferedEvent] = deque()
        self._clients: set[int] = set()
        self._client_subs: dict[int, _ClientSubscription] = {}
        self._next_client_token = 1
        self._initialized = False
        self._init_done = threading.Event()
        self._init_lock = threading.Lock()
        self._closed = False

        # Poller-thread-only state (serialized by _poll_exec_lock during initial seed vs poll).
        self._poll_exec_lock = threading.Lock()
        self._last_raw_id: dict[str, int] = {}
        self._polled_stores: dict[str, weakref.ReferenceType[RuntimeStore]] = {}
        self._handoff_fingerprints: dict[tuple[str, str], tuple[tuple[Any, ...], str | None]] = {}
        self._lifespan_active = False
        self._stop_event = threading.Event()
        self._poller_thread: threading.Thread | None = None

        self._finalizer = weakref.finalize(self, _AppRuntime._finalize_cleanup, self.store_pool)

    @staticmethod
    def _finalize_cleanup(pool: _ReadOnlyStorePool) -> None:
        pool.close_all()

    def project_key(self, ctx: WorkspaceContext) -> str:
        return ctx.project_id or ctx.config.project_name

    def reload_single_context(self) -> WorkspaceContext:
        assert self.single_context is not None
        ctx = self.single_context
        if ctx.mode == WorkspaceMode.MULTI_PROJECT and ctx.project_id:
            return load_workspace_project_context(
                ctx.workspace_root,
                ctx.project_id,
                repo_override=None if ctx.is_managed_checkout else ctx.target_repo,
            )
        refreshed_cfg = load_config(ctx.control_root)
        return WorkspaceContext(
            mode=ctx.mode,
            workspace_root=ctx.workspace_root,
            control_root=ctx.control_root,
            target_repo=ctx.target_repo,
            specs_root=ctx.specs_root,
            lessons_dir=ctx.lessons_dir,
            state_dir=ctx.state_dir,
            runtime_db=ctx.runtime_db,
            worktrees_dir=ctx.worktrees_dir,
            config=refreshed_cfg,
            project_id=ctx.project_id,
            workspace_config=ctx.workspace_config,
            is_managed_checkout=ctx.is_managed_checkout,
        )

    def resolve_contexts(
        self,
        project: str | None = None,
        *,
        raise_on_missing: bool = True,
    ) -> list[WorkspaceContext]:
        target_project = _normalize_filter(project)
        if not self.is_workspace_mode:
            ctx = self.reload_single_context()
            if target_project is not None:
                current_id = self.project_key(ctx)
                if target_project.lower() != current_id.lower():
                    if raise_on_missing:
                        raise HTTPException(
                            status_code=404,
                            detail=f"Project {target_project!r} not found",
                        )
                    return []
            return [ctx]

        proj_ids = list_workspace_projects(self.workspace_root)
        if target_project is not None:
            matched = next(
                (pid for pid in proj_ids if pid.lower() == target_project.lower()),
                None,
            )
            if matched is None:
                if raise_on_missing:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Project {target_project!r} not found in workspace",
                    )
                return []
            try:
                return [load_workspace_project_context(self.workspace_root, matched)]
            except ConfigError as exc:
                if raise_on_missing:
                    raise HTTPException(status_code=500, detail=redact_text(str(exc))) from exc
                return []

        contexts: list[WorkspaceContext] = []
        for pid in proj_ids:
            try:
                contexts.append(load_workspace_project_context(self.workspace_root, pid))
            except ConfigError as exc:
                logger.warning("Skipping invalid project %s in workspace: %s", pid, exc)
                continue
        return contexts

    def open_store_for_context(self, ctx: WorkspaceContext) -> ReadOnlyStoreResult:
        return self.store_pool.acquire(self.project_key(ctx), ctx.runtime_db)

    # ------------------------------------------------------------------
    # Single Background Poller & Bounded Async Fan-Out
    # ------------------------------------------------------------------

    @staticmethod
    def _deliver_on_loop(sub: _ClientSubscription, item: Any) -> None:
        if item is _SHUTDOWN_SENTINEL or item is _RESET_SENTINEL:
            while not sub.queue.empty():
                with suppress(asyncio.QueueEmpty):
                    sub.queue.get_nowait()
            with suppress(asyncio.QueueFull):
                sub.overflowed = item is _RESET_SENTINEL
                sub.queue.put_nowait(item)
            return
        if sub.overflowed:
            return
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            # Coalesce slow-client overflow into one explicit `reset` sentinel.
            while not sub.queue.empty():
                with suppress(asyncio.QueueEmpty):
                    sub.queue.get_nowait()
            sub.overflowed = True
            with suppress(asyncio.QueueFull):
                sub.queue.put_nowait(_RESET_SENTINEL)

    def _broadcast_locked(self, items: list[_BufferedEvent]) -> None:
        """Append events to bounded ring buffer and schedule thread-safe loop deliveries."""
        if not items:
            return
        subs_snapshot = list(self._client_subs.items())
        dead_tokens: list[int] = []

        for buffered in items:
            ev = buffered.event
            self._events.append(buffered)
            while len(self._events) > self.max_buffer:
                evicted = self._events.popleft()
                self._evicted_up_to = max(self._evicted_up_to, evicted.event.id)
            self._latest_id = max(self._latest_id, ev.id)

            for token, sub in subs_snapshot:
                if sub.loop.is_closed():
                    dead_tokens.append(token)
                    continue
                try:
                    sub.loop.call_soon_threadsafe(self._deliver_on_loop, sub, buffered)
                except RuntimeError:
                    dead_tokens.append(token)

        for token in dead_tokens:
            self._clients.discard(token)
            self._client_subs.pop(token, None)

    @staticmethod
    def _make_spec_owner_loader(
        specs_root: Path,
        control_root: Path,
    ) -> Callable[[], dict[str, str | None]]:
        """Build a single-tick lazy spec -> owner loader guarded by an explicit sentinel."""
        loaded = False
        owners: dict[str, str | None] = {}

        def _load() -> dict[str, str | None]:
            nonlocal loaded
            if not loaded:
                loaded = True
                try:
                    spec_store = FilesystemSpecStore(specs_root, repo_root=control_root)
                    for spec in spec_store.list_specs(include_archived=True):
                        owners[spec.id.upper()] = spec.owner
                except Exception:
                    pass
            return owners

        return _load

    def poll_once(self) -> list[RuntimeEvent]:
        """Execute ONE read-only SQLite + `fc/state` poll cycle across registered projects."""
        hook = self.poll_hook
        if hook is not None:
            hook()

        with self._poll_exec_lock:
            if self._closed:
                return []
            contexts = self.resolve_contexts(None, raise_on_missing=False)
            reset_clients = False
            pending_wal: list[tuple[str, str, int, RuntimeEvent, str | None]] = []
            pending_handoff: list[tuple[str, RuntimeEvent, str | None]] = []

            for ctx in contexts:
                proj_key = self.project_key(ctx)
                tag_project_id = (
                    ctx.project_id if (self.is_workspace_mode or ctx.project_id) else None
                )
                get_spec_owners = self._make_spec_owner_loader(ctx.specs_root, ctx.control_root)

                # 1. Read-only SQLite WAL poll (never creates or writes DB)
                store_res = self.open_store_for_context(ctx)
                if store_res.store is not None and store_res.status == "ok":
                    try:
                        previous = self._polled_stores.get(proj_key)
                        if previous is not None and previous() is not store_res.store:
                            self._last_raw_id.pop(proj_key, None)
                            reset_clients = True
                        self._polled_stores[proj_key] = weakref.ref(store_res.store)
                        last_id = self._last_raw_id.get(proj_key, 0)
                        tip = store_res.store.latest_event_id()
                        if tip < last_id:
                            # Same-handle/same-inode DB reset or truncation invalidated cursor.
                            last_id = 0
                            reset_clients = True
                        # Seed the replay window in one pass. Never enqueue historical
                        # pages to subscribers that joined after the initial snapshot.
                        if tip - last_id > self.max_buffer:
                            last_id = tip - self.max_buffer
                            reset_clients = True
                        batch = (
                            store_res.store.list_events(since_id=last_id, limit=self.max_buffer)
                            if tip > last_id
                            else []
                        )
                        extra_roots = (
                            ctx.workspace_root,
                            ctx.control_root,
                            ctx.target_repo,
                            ctx.state_dir,
                        )
                        for ev in batch:
                            if ev.id > last_id:
                                last_id = ev.id
                            tagged = (
                                ev.model_copy(update={"project_id": tag_project_id})
                                if tag_project_id is not None and ev.project_id is None
                                else ev
                            )
                            redacted = redact_runtime_event(tagged, extra_roots=extra_roots)
                            ev_owner = (
                                str(redacted.payload["owner"])
                                if isinstance(redacted.payload.get("owner"), str)
                                else (
                                    get_spec_owners().get(redacted.spec_id.upper())
                                    if redacted.spec_id
                                    else None
                                )
                            )
                            pending_wal.append(
                                (redacted.created_at, proj_key, ev.id, redacted, ev_owner)
                            )
                        self._last_raw_id[proj_key] = last_id
                    except Exception as exc:
                        logger.warning(
                            "Read-only SSE SQLite poll skipped for %s: %s", proj_key, exc
                        )

                # 2. Read-only pinned-OID `fc/state` snapshot diff
                snap = load_handoff_envelopes_readonly(ctx, ctx.config)
                if snap.freshness != "unavailable":
                    vanished = [
                        key
                        for key in self._handoff_fingerprints
                        if key[0] == proj_key and key[1] not in snap.envelopes
                    ]
                    for key in vanished:
                        _, ev_owner = self._handoff_fingerprints.pop(key)
                        # Keep the event name subscribed to by existing EventSource clients.
                        ev = RuntimeEvent(
                            id=0,
                            project_id=tag_project_id,
                            spec_id=key[1],
                            event_type="handoff.updated",
                            message="Remote handoff cleared",
                            payload={"cleared": True, "owner": ev_owner},
                        )
                        pending_handoff.append((proj_key, redact_runtime_event(ev), ev_owner))
                    for spec_id_upper, env in snap.envelopes.items():
                        key = (proj_key, spec_id_upper)
                        ev_owner = env.owner or get_spec_owners().get(spec_id_upper)
                        current = (_envelope_fingerprint(env), ev_owner)
                        prev = self._handoff_fingerprints.get(key)
                        self._handoff_fingerprints[key] = current
                        if self._initialized and prev != current:
                            ev = self._build_handoff_event(tag_project_id, env)
                            pending_handoff.append((proj_key, ev, ev_owner))

            pending_wal.sort(key=lambda item: (item[0], item[1], item[2]))
            preserve_raw_ids = not self.is_workspace_mode

            emitted: list[RuntimeEvent] = []
            buffered_batch: list[_BufferedEvent] = []
            with self._state_lock:
                if reset_clients:
                    self._events.clear()
                    self._evicted_up_to = self._latest_id
                    if self._initialized:
                        self.epoch = secrets.token_hex(6)
                        for sub in self._client_subs.values():
                            with suppress(RuntimeError):
                                sub.loop.call_soon_threadsafe(
                                    self._deliver_on_loop, sub, _RESET_SENTINEL
                                )
                    elif preserve_raw_ids and pending_wal:
                        self._evicted_up_to = max(0, pending_wal[0][2] - 1)
                for _ts, pk, raw_id, ev, ev_owner in pending_wal:
                    if preserve_raw_ids:
                        assigned_id = max(self._next_id, raw_id)
                        self._next_id = assigned_id + 1
                    else:
                        assigned_id = self._next_id
                        self._next_id += 1
                    assigned = ev.model_copy(update={"id": assigned_id})
                    buffered_batch.append(
                        _BufferedEvent(event=assigned, project_key=pk, owner=ev_owner)
                    )
                    emitted.append(assigned)

                for pk, ev, ev_owner in pending_handoff:
                    assigned_id = self._next_id
                    self._next_id += 1
                    assigned = ev.model_copy(update={"id": assigned_id})
                    buffered_batch.append(
                        _BufferedEvent(event=assigned, project_key=pk, owner=ev_owner)
                    )
                    emitted.append(assigned)

                self._initialized = True
                self._init_done.set()
                self._broadcast_locked(buffered_batch)

            return emitted

    @staticmethod
    def _build_handoff_event(
        project_id: str | None,
        env: HandoffEnvelope,
    ) -> RuntimeEvent:
        raw = RuntimeEvent(
            id=0,
            project_id=project_id,
            event_type="handoff.updated",
            spec_id=env.spec_id,
            message=(
                f"Remote {env.stage.value} ({env.state.value}) on {env.executor_host}"
                + (f": {env.reason}" if env.reason else "")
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
        return redact_runtime_event(raw)

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.warning("Background SSE poller cycle failed: %s", exc)
            self._stop_event.wait(self.poll_interval_sec)

    def start_poller(self, *, from_lifespan: bool = False) -> None:
        """Start the single background poller thread (idempotent)."""
        with self._state_lock:
            if self._closed:
                return
            if from_lifespan:
                self._lifespan_active = True
            if self._poller_thread is not None and self._poller_thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._poll_loop,
                name=f"fc-sse-poller-{self.epoch}",
                daemon=True,
            )
            self._poller_thread = thread
            thread.start()

    def stop_poller(self) -> None:
        """Stop the background poller thread and wake active clients cleanly."""
        self._stop_event.set()
        with self._state_lock:
            thread = self._poller_thread
            self._poller_thread = None
            subs = list(self._client_subs.values())
        for sub in subs:
            if not sub.loop.is_closed():
                with suppress(RuntimeError):
                    sub.loop.call_soon_threadsafe(self._deliver_on_loop, sub, _SHUTDOWN_SENTINEL)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def close(self) -> None:
        """Shutdown poller thread, notify SSE clients, and close all read-only DB handles."""
        with self._state_lock:
            self._closed = True
            self._lifespan_active = False
            self._init_done.set()
        self.stop_poller()
        self.store_pool.close_all()

    def ensure_initialized(self) -> None:
        """Ensure initial state is seeded without re-entering an already-alive poller thread."""
        with self._state_lock:
            if self._initialized or self._closed:
                return
            poller_alive = self._poller_thread is not None and self._poller_thread.is_alive()

        if poller_alive:
            while not self._init_done.wait(timeout=0.05):
                with self._state_lock:
                    if self._initialized or self._closed:
                        return
                    if self._poller_thread is None or not self._poller_thread.is_alive():
                        break
            with self._state_lock:
                if self._initialized or self._closed:
                    return

        with self._init_lock:
            with self._state_lock:
                if self._initialized or self._closed:
                    return
                if self._poller_thread is not None and self._poller_thread.is_alive():
                    poller_alive = True
                else:
                    poller_alive = False
            if poller_alive:
                while not self._init_done.wait(timeout=0.05):
                    with self._state_lock:
                        if self._initialized or self._closed:
                            return
                        if self._poller_thread is None or not self._poller_thread.is_alive():
                            break
                with self._state_lock:
                    if self._initialized or self._closed:
                        return
            self.poll_once()

    def watermark(self) -> tuple[int, str]:
        """Wait for the first snapshot only, then read the in-memory watermark."""
        if not self._initialized:
            # A blocked Git read must not block overview indefinitely. Cursor zero
            # replays the seeded buffer (or resets when history was evicted).
            if self._poller_thread is not None and self._poller_thread.is_alive():
                self._init_done.wait(timeout=min(self.poll_interval_sec, DEFAULT_SSE_INIT_WAIT_SEC))
            else:
                self.ensure_initialized()
            with self._state_lock:
                return self._latest_id, self.epoch
        with self._state_lock:
            if self._poller_thread is not None and self._poller_thread.is_alive():
                return self._latest_id, self.epoch
        # No active background poller (e.g. bare ASGITransport without lifespan): sync once.
        self.poll_once()
        with self._state_lock:
            return self._latest_id, self.epoch

    def register_client(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        client_epoch: str | None,
        cursor_seq: int,
        malformed_cursor: bool,
        initialize: bool = True,
    ) -> tuple[int, _ClientSubscription, list[_BufferedEvent], bool, str | None, int]:
        """Atomically register an SSE client queue and capture backlog/reset state."""
        if initialize:
            self.ensure_initialized()
        queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=self.queue_maxsize)
        sub = _ClientSubscription(loop=loop, queue=queue)

        with self._state_lock:
            if len(self._clients) >= self.max_clients:
                raise HTTPException(
                    status_code=503,
                    detail=f"SSE subscriber limit reached ({self.max_clients} active clients)",
                )
            token = self._next_client_token
            self._next_client_token += 1
            self._clients.add(token)
            self._client_subs[token] = sub

            tip_id = self._latest_id
            need_reset = False
            reset_reason: str | None = None
            backlog: list[_BufferedEvent] = []

            if malformed_cursor:
                need_reset = True
                reset_reason = "invalid_cursor"
            elif client_epoch is not None and client_epoch != self.epoch:
                need_reset = True
                reset_reason = "epoch_mismatch"
            elif cursor_seq > tip_id:
                need_reset = True
                reset_reason = "cursor_ahead_of_server"
            elif self._evicted_up_to > 0 and (
                (cursor_seq > 0 and cursor_seq < self._evicted_up_to)
                or (cursor_seq == 0 and client_epoch is not None)
            ):
                need_reset = True
                reset_reason = "history_evicted"

            if not need_reset:
                backlog = [item for item in self._events if item.event.id > cursor_seq]

        self.start_poller(from_lifespan=False)
        return token, sub, backlog, need_reset, reset_reason, tip_id

    def _detach_client_locked(self, token: int) -> threading.Thread | None:
        self._clients.discard(token)
        self._client_subs.pop(token, None)
        if not self._lifespan_active and not self._clients:
            self._stop_event.set()
            thread = self._poller_thread
            self._poller_thread = None
            return thread
        return None

    @staticmethod
    def _join_poller_thread(thread: threading.Thread | None) -> None:
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def unregister_client(self, token: int) -> None:
        with self._state_lock:
            thread = self._detach_client_locked(token)
        self._join_poller_thread(thread)

    async def unregister_client_async(self, token: int) -> None:
        """Unregister client without blocking the asyncio event loop on thread join."""
        with self._state_lock:
            thread = self._detach_client_locked(token)
        if thread is not None:
            await asyncio.to_thread(self._join_poller_thread, thread)

    def active_client_count(self) -> int:
        with self._state_lock:
            return len(self._clients)


class _EventStreamResponse(StreamingResponse):
    """Own the subscription even if sending headers fails before iteration."""

    def __init__(
        self, stream: AsyncIterator[str], runtime: _AppRuntime, token: int, **kwargs: Any
    ) -> None:
        super().__init__(stream, **kwargs)
        self.runtime = runtime
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.runtime.unregister_client_async(self.token)


def _matches_event_filters(
    item: _BufferedEvent,
    *,
    project_norm: str | None,
    owner_norm: str | None,
) -> bool:
    ev = item.event
    if project_norm is not None:
        candidate = (item.project_key or ev.project_id or "").strip().lower()
        if candidate != project_norm:
            return False
    if owner_norm is not None:
        if item.owner is not None and item.owner.strip().lower() == owner_norm:
            return True
        payload_owner = ev.payload.get("owner")
        return isinstance(payload_owner, str) and payload_owner.strip().lower() == owner_norm
    return True


def _build_unified_app(
    runtime: _AppRuntime,
    *,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    """Single unified read-only FastAPI factory parameterized by `_AppRuntime`."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        runtime.start_poller(from_lifespan=True)
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(
        title="ForgeCruise Engineering Console API",
        version=__version__,
        description="Read-only telemetry, Spec board, Run timeline, Harness advisor, and SSE.",
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.broadcaster = runtime
    app.state.close = runtime.close
    app.state.workspace_root = runtime.workspace_root
    if runtime.is_workspace_mode:
        app.state.workspace_mode = WorkspaceMode.MULTI_PROJECT.value
    else:
        assert runtime.single_context is not None
        app.state.repo_root = runtime.single_context.target_repo
        app.state.workspace_context = runtime.single_context
        app.state.workspace_mode = runtime.single_context.mode.value

    @app.get("/api/health", response_model=HealthResponse, operation_id="getHealth")
    def get_health() -> HealthResponse:
        if runtime.is_workspace_mode:
            project_name = runtime.workspace_root.name or "workspace"
        else:
            project_name = runtime.reload_single_context().config.project_name
        return HealthResponse(
            status="ok",
            version=__version__,
            project_name=project_name,
            event_epoch=runtime.epoch,
        )

    @app.get("/api/projects", response_model=list[ProjectSummary], operation_id="listProjects")
    def list_projects() -> list[ProjectSummary]:
        summaries: list[ProjectSummary] = []
        for ctx in runtime.resolve_contexts(None):
            proj_id = runtime.project_key(ctx)
            store_res = runtime.open_store_for_context(ctx)
            runtime_errors: list[str] = []
            views = query_project_spec_views(
                ctx,
                store=store_res.store,
                include_body=False,
                runtime_errors=runtime_errors,
                redact=True,
            )
            if runtime_errors:
                store_res = ReadOnlyStoreResult(store=None, status="error", error=runtime_errors[0])
            active_runs_count = 0
            if store_res.store is not None:
                try:
                    active_runs_count = sum(
                        1
                        for run in store_res.store.list_runs(phases=list(_TRANSIENT_PHASES))
                        if _is_active_run(run)
                    )
                except Exception as exc:
                    store_res = ReadOnlyStoreResult(store=None, status="error", error=str(exc))

            summaries.append(
                ProjectSummary(
                    project_id=proj_id,
                    project_name=ctx.config.project_name,
                    host=ctx.config.host.value,
                    runner=ctx.config.runner.value,
                    default_branch=ctx.config.default_branch,
                    specs_count=len(views),
                    needs_you_count=sum(1 for v in views if v.active_gate is not None),
                    active_runs_count=active_runs_count,
                    repo_url=redact_repo_url(ctx.config.repo_url),
                    runtime_status=store_res.status,
                    runtime_error=redact_text(store_res.error) if store_res.error else None,
                )
            )
        return summaries

    @app.get("/api/overview", response_model=OverviewResponse, operation_id="getOverview")
    def get_overview(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> OverviewResponse:
        # Read event watermark BEFORE computing snapshot so SSE handoff never misses events.
        watermark_id, event_epoch = runtime.watermark()
        target_owner = _normalize_filter(owner)
        contexts = runtime.resolve_contexts(project)

        counts_by_status: dict[str, int] = {status.value: 0 for status in SpecStatus}
        needs_you_count = 0
        active_runs_count = 0
        active_lessons_count = 0
        runtime_statuses: set[str] = set()
        runtime_warnings: list[str] = []
        handoff_snapshot_at: str | None = None
        handoff_freshness_seen: set[str] = set()

        for ctx in contexts:
            proj_id = runtime.project_key(ctx)
            lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
            store_res = runtime.open_store_for_context(ctx)

            handoff_snap: HandoffSnapshotResult = load_handoff_envelopes_readonly(ctx, ctx.config)
            handoff_freshness_seen.add(handoff_snap.freshness)
            handoff_snapshot_at = pick_newer_iso(handoff_snapshot_at, handoff_snap.snapshot_at)

            runtime_errors: list[str] = []
            views = query_project_spec_views(
                ctx,
                store=store_res.store,
                handoff_envelopes=handoff_snap.envelopes,
                include_body=False,
                runtime_errors=runtime_errors,
                owner=target_owner,
                redact=True,
            )
            if runtime_errors:
                store_res = ReadOnlyStoreResult(store=None, status="error", error=runtime_errors[0])
            runtime_statuses.add(store_res.status)
            if store_res.error:
                runtime_warnings.append(f"[{proj_id}] {redact_text(store_res.error)}")
            matching_spec_ids = {v.id for v in views}
            for view in views:
                counts_by_status[view.status.value] = counts_by_status.get(view.status.value, 0) + 1
            needs_you_count += sum(1 for view in views if view.active_gate is not None)
            if store_res.store is not None:
                try:
                    active_runs = [
                        run
                        for run in store_res.store.list_runs(phases=list(_TRANSIENT_PHASES))
                        if _is_active_run(run)
                        and (target_owner is None or run.spec_id in matching_spec_ids)
                    ]
                    active_runs_count += len(active_runs)
                except Exception as exc:
                    runtime_statuses.add("error")
                    runtime_warnings.append(f"[{proj_id}] {redact_text(str(exc))}")
            active_lessons_count += len(
                lesson_store.list_lessons(status=LessonStatus.ACTIVE, strict=False)
            )

        if "error" in runtime_statuses:
            overall_runtime_status = "degraded" if "ok" in runtime_statuses else "error"
        elif "migration_required" in runtime_statuses:
            overall_runtime_status = "migration_required"
        elif runtime_statuses == {"missing"}:
            overall_runtime_status = "missing"
        else:
            overall_runtime_status = "ok"

        if "unavailable" in handoff_freshness_seen:
            overall_handoff_freshness = "unavailable"
        elif "local_ref" in handoff_freshness_seen:
            overall_handoff_freshness = "local_ref"
        elif "empty" in handoff_freshness_seen:
            overall_handoff_freshness = "empty"
        else:
            overall_handoff_freshness = "disabled"

        if (not runtime.is_workspace_mode or project is not None) and contexts:
            ctx = contexts[0]
            cfg = ctx.config
            return OverviewResponse(
                project_name=cfg.project_name,
                workspace_mode=(
                    WorkspaceMode.MULTI_PROJECT.value
                    if runtime.is_workspace_mode
                    else ctx.mode.value
                ),
                repo_url=redact_repo_url(cfg.repo_url),
                default_branch=cfg.default_branch,
                protected_branches=cfg.protected_branches,
                protected_paths=cfg.protected_paths,
                runner=cfg.runner.value,
                host=cfg.host.value,
                worker_role=cfg.worker_role.value,
                handoff_mode=cfg.handoff_mode.value,
                pr_creation_mode=cfg.pr_creation_mode.value,
                default_dispatch_mode=cfg.default_dispatch_mode.value,
                max_concurrent_runs=cfg.max_concurrent_runs,
                max_autofix_rounds=cfg.max_autofix_rounds,
                counts_by_status=counts_by_status,
                needs_you_count=needs_you_count,
                active_runs_count=active_runs_count,
                active_lessons_count=active_lessons_count,
                latest_event_id=watermark_id,
                event_epoch=event_epoch,
                runtime_status=overall_runtime_status,
                runtime_warnings=runtime_warnings,
                handoff_snapshot_at=handoff_snapshot_at,
                handoff_freshness=overall_handoff_freshness,
                allowed_paths_mode=_summarize_allowed_paths_mode(
                    {cfg.boundary_policy.allowed_paths_mode},
                    cfg.boundary_policy.allowed_paths_mode,
                ),
                test_integrity_mode=_summarize_test_integrity_mode(
                    {cfg.boundary_policy.test_integrity_mode},
                    cfg.boundary_policy.test_integrity_mode,
                ),
            )

        ws_cfg = load_workspace_config(runtime.workspace_root)
        local_cfg = load_local_overrides(runtime.workspace_root)
        fallback_bp = _resolve_workspace_fallback_boundary_policy(
            ws_cfg.boundary_policy,
            local_cfg.overrides,
        )
        distinct_branches = {ctx.config.default_branch for ctx in contexts}
        distinct_hosts = {ctx.config.host.value for ctx in contexts}
        distinct_runners = {ctx.config.runner.value for ctx in contexts}
        distinct_allowed_modes = {ctx.config.boundary_policy.allowed_paths_mode for ctx in contexts}
        distinct_test_modes = {ctx.config.boundary_policy.test_integrity_mode for ctx in contexts}
        default_branch = next(iter(distinct_branches)) if len(distinct_branches) == 1 else "multi"
        host_label = (
            next(iter(distinct_hosts))
            if len(distinct_hosts) == 1
            else ("multi" if distinct_hosts else (local_cfg.host or ws_cfg.host).value)
        )
        runner_label = (
            next(iter(distinct_runners))
            if len(distinct_runners) == 1
            else ("multi" if distinct_runners else (local_cfg.runner or ws_cfg.runner).value)
        )
        effective_handoff = local_cfg.handoff_mode or ws_cfg.handoff_mode
        if any(ctx.config.handoff_mode == HandoffMode.GIT_STATE for ctx in contexts):
            effective_handoff = HandoffMode.GIT_STATE

        return OverviewResponse(
            project_name=runtime.workspace_root.name or "workspace",
            workspace_mode=WorkspaceMode.MULTI_PROJECT.value,
            repo_url=None,
            default_branch=default_branch,
            protected_branches=ws_cfg.protected_branches,
            protected_paths=ws_cfg.protected_paths,
            runner=runner_label,
            host=host_label,
            worker_role=(local_cfg.worker_role or ws_cfg.worker_role).value,
            handoff_mode=effective_handoff.value,
            pr_creation_mode=(local_cfg.pr_creation_mode or ws_cfg.pr_creation_mode).value,
            default_dispatch_mode=(
                local_cfg.default_dispatch_mode or ws_cfg.default_dispatch_mode
            ).value,
            max_concurrent_runs=ws_cfg.max_concurrent_runs,
            max_autofix_rounds=ws_cfg.max_autofix_rounds,
            counts_by_status=counts_by_status,
            needs_you_count=needs_you_count,
            active_runs_count=active_runs_count,
            active_lessons_count=active_lessons_count,
            latest_event_id=watermark_id,
            event_epoch=event_epoch,
            runtime_status=overall_runtime_status,
            runtime_warnings=runtime_warnings,
            handoff_snapshot_at=handoff_snapshot_at,
            handoff_freshness=overall_handoff_freshness,
            allowed_paths_mode=_summarize_allowed_paths_mode(
                distinct_allowed_modes,
                fallback_bp.allowed_paths_mode,
            ),
            test_integrity_mode=_summarize_test_integrity_mode(
                distinct_test_modes,
                fallback_bp.test_integrity_mode,
            ),
        )

    @app.get("/api/specs", response_model=list[SpecView], operation_id="listSpecs")
    def list_specs(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
        target_branch: str | None = Query(
            default=None,
            description="Optional target_branch or promote_from branch filter",
        ),
        include_body: bool = Query(
            default=True,
            description="Include full markdown body when true",
        ),
        include_archived: bool = Query(
            default=True,
            description="Include archived contracts when true",
        ),
    ) -> list[SpecView]:
        all_views: list[SpecView] = []
        for ctx in runtime.resolve_contexts(project):
            store_res = runtime.open_store_for_context(ctx)
            views = query_project_spec_views(
                ctx,
                store=store_res.store,
                include_body=include_body,
                include_archived=include_archived,
                owner=owner,
                target_branch=target_branch,
                redact=True,
            )
            all_views.extend(views)
        return all_views

    @app.get("/api/specs/{spec_id}", response_model=SpecView, operation_id="getSpec")
    def get_spec(
        spec_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> SpecView:
        target = spec_id.strip().upper()
        for ctx in runtime.resolve_contexts(project):
            store_res = runtime.open_store_for_context(ctx)
            views = query_project_spec_views(
                ctx,
                store=store_res.store,
                include_body=True,
                include_archived=True,
                redact=True,
            )
            for view in views:
                if view.id == target:
                    return view
        raise HTTPException(status_code=404, detail=f"Spec {target!r} not found")

    @app.get(
        "/api/specs/{spec_id}/research",
        response_model=ResearchDetailResponse,
        operation_id="getSpecResearch",
    )
    def get_spec_research(
        spec_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        run_id: str | None = Query(
            default=None,
            description="Optional Run ID pinning an exact historical research attempt",
        ),
        attempt_id: str | None = Query(
            default=None,
            description="Optional Research Attempt ID",
        ),
    ) -> ResearchDetailResponse:
        target = spec_id.strip().upper()
        norm_run_id = _normalize_filter(run_id)
        norm_attempt_id = _normalize_filter(attempt_id)
        for ctx in runtime.resolve_contexts(project):
            store_res = runtime.open_store_for_context(ctx)
            if store_res.store is None:
                continue
            try:
                detail = query_spec_research_detail(
                    ctx,
                    target,
                    store=store_res.store,
                    run_id=norm_run_id,
                    attempt_id=norm_attempt_id,
                    redact=True,
                )
            except Exception as exc:
                logger.warning(
                    "Isolated runtime DB read error for %s in get_spec_research: %s",
                    runtime.project_key(ctx),
                    exc,
                )
                continue
            if detail is not None:
                return detail
        raise HTTPException(
            status_code=404,
            detail=f"Research attempt for Spec {target!r} not found",
        )

    @app.get("/api/runs", response_model=list[RunRecord], operation_id="listRuns")
    def list_runs(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        spec_id: str | None = Query(default=None, description="Optional Spec ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
        phase: str | None = Query(
            default=None,
            description=(
                "Optional comma-separated RunPhase filter or 'live' alias for transient phases"
            ),
        ),
        limit: int | None = Query(
            default=None,
            ge=1,
            le=500,
            description="Optional max runs returned (newest first)",
        ),
    ) -> list[RunRecord]:
        parsed_phases = _parse_phase_filter(phase)
        target_owner = _normalize_filter(owner)
        target_spec = _normalize_filter(spec_id)
        collected: list[RunRecord] = []

        for ctx in runtime.resolve_contexts(project):
            store_res = runtime.open_store_for_context(ctx)
            if store_res.store is None:
                continue

            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            try:
                if target_spec is not None:
                    # Preserve historical SQLite runs even if `spec.md` was deleted,
                    # without misattributing unknown owners when `?owner=` is filtered.
                    if target_owner is not None:
                        try:
                            spec = spec_store.get_spec(target_spec)
                        except SpecNotFoundError:
                            continue
                        if not matches_owner_filter(spec.owner, target_owner):
                            continue
                    proj_runs = store_res.store.list_runs(
                        spec_id=target_spec,
                        phases=parsed_phases,
                        limit=limit,
                    )
                elif target_owner is not None:
                    specs = spec_store.list_specs(include_archived=True)
                    matching_ids = {
                        s.id for s in specs if matches_owner_filter(s.owner, target_owner)
                    }
                    if not matching_ids:
                        continue
                    proj_runs = [
                        r
                        for r in store_res.store.list_runs(phases=parsed_phases)
                        if r.spec_id in matching_ids
                    ]
                    if limit is not None:
                        proj_runs = proj_runs[:limit]
                else:
                    proj_runs = store_res.store.list_runs(phases=parsed_phases, limit=limit)
                research_ids = store_res.store.list_research_run_ids(spec_id=target_spec)
            except Exception as exc:
                logger.warning(
                    "Isolated runtime DB read error for %s in list_runs: %s",
                    runtime.project_key(ctx),
                    exc,
                )
                continue

            roots = (ctx.workspace_root, ctx.control_root, ctx.target_repo, ctx.state_dir)
            for run in proj_runs:
                tagged = (
                    run.model_copy(update={"project_id": ctx.project_id})
                    if ctx.project_id is not None
                    else run
                )
                collected.append(
                    redact_run_record(
                        tagged, research_roots=roots if run.id in research_ids else None
                    )
                )

        collected.sort(key=_run_sort_key, reverse=True)
        if limit is not None:
            collected = collected[:limit]
        return collected

    @app.get("/api/runs/{run_id}", response_model=RunDetail, operation_id="getRun")
    def get_run(
        run_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> RunDetail:
        for ctx in runtime.resolve_contexts(project):
            store_res = runtime.open_store_for_context(ctx)
            if store_res.store is None:
                continue
            try:
                detail = store_res.store.get_run_detail(run_id)
                if detail is None:
                    continue
                research_ids = store_res.store.list_research_run_ids(spec_id=detail.spec_id)
            except Exception as exc:
                logger.warning(
                    "Isolated runtime DB read error for %s in get_run: %s",
                    runtime.project_key(ctx),
                    exc,
                )
                continue
            tagged = (
                detail.model_copy(update={"project_id": ctx.project_id})
                if ctx.project_id is not None
                else detail
            )
            roots = (ctx.workspace_root, ctx.control_root, ctx.target_repo, ctx.state_dir)
            return redact_run_detail(
                tagged, research_roots=roots if run_id in research_ids else None
            )
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")

    @app.get("/api/harness", response_model=HarnessSnapshot, operation_id="getHarness")
    def get_harness(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> HarnessSnapshot:
        target_owner = _normalize_filter(owner)
        contexts = runtime.resolve_contexts(project)

        if len(contexts) == 1:
            ctx = contexts[0]
            store_res = runtime.open_store_for_context(ctx)
            return query_project_harness_snapshot(
                ctx,
                store=store_res.store,
                owner=target_owner,
                redact=True,
                runtime_status=store_res.status,
            )

        all_runs: list[RunRecord] = []
        all_findings: list[ReviewFinding] = []
        all_events: list[RuntimeEvent] = []
        all_research_run_keys: set[tuple[str, str]] = set()
        per_project_portfolios: list[ResearchPortfolioSummary | None] = []
        per_project_clusters: list[FailureCluster] = []
        merged_suggestions: list[Suggestion] = []
        all_lessons: list[Lesson] = []
        all_lesson_health: list[LessonHealthSummary] = []

        for ctx in contexts:
            proj_id = runtime.project_key(ctx)
            store_res = runtime.open_store_for_context(ctx)
            data = load_project_harness_data(
                ctx,
                store=store_res.store,
                owner=target_owner,
                project_id_override=proj_id,
                include_steps=True,
                include_lessons=True,
                runtime_status=store_res.status,
            )
            all_lessons.extend(data.lessons)
            all_runs.extend(data.runs)
            all_findings.extend(data.findings)
            all_events.extend(data.events)
            all_research_run_keys.update(data.research_run_keys)
            per_project_portfolios.append(data.research_portfolio)

            coding_identity = resolve_effective_runner_identity(ctx.config, "coding")
            review_identity = resolve_effective_runner_identity(ctx.config, "review")
            evidence_scope = resolve_lesson_evidence_scope(
                runtime_status=data.runtime_status,
                owner=target_owner,
            )

            snap = build_harness_snapshot(
                runs=data.runs,
                findings=data.findings,
                lessons=data.lessons,
                steps=data.failed_steps,
                all_steps=data.steps,
                events=data.events,
                specs_by_id=data.specs_by_id,
                lesson_policy=ctx.config.lesson_policy,
                coding_identity=coding_identity,
                review_identity=review_identity,
                cli_project_flag=ctx.cli_project_flag,
                resolved_spec_ids=data.resolved_spec_ids,
                merged_spec_ids=data.merged_spec_ids,
                project_id=proj_id,
                evidence_scope=evidence_scope,
                research_run_keys=data.research_run_keys,
                research_portfolio=data.research_portfolio,
            )
            hydrated_clusters = hydrate_cluster_evidence_excerpts(store_res.store, snap.clusters)
            per_project_clusters.extend(hydrated_clusters)
            all_lesson_health.extend(snap.lesson_health)

            for sug in snap.suggestions:
                idx = len(merged_suggestions) + 1
                merged_suggestions.append(
                    sug.model_copy(
                        update={
                            "id": f"SUG-{idx:03d}",
                            "title": f"[{proj_id}] {sug.title}",
                        }
                    )
                )

        telemetry = compute_telemetry(
            all_runs,
            all_findings,
            events=all_events,
            research_run_keys=all_research_run_keys,
        )
        clusters = merge_failure_clusters(per_project_clusters)
        merged_portfolio = merge_research_portfolios(per_project_portfolios)
        return redact_harness_snapshot(
            HarnessSnapshot(
                telemetry=telemetry,
                clusters=clusters,
                suggestions=merged_suggestions,
                lessons=all_lessons,
                lesson_health=all_lesson_health,
                research_portfolio=merged_portfolio,
            )
        )

    @app.get("/api/events", operation_id="streamEvents")
    async def stream_events(
        request: Request,
        since_id: int = Query(default=0, ge=0),
        epoch: str | None = Query(
            default=None,
            description="Optional server event epoch aligned with `overview.event_epoch`",
        ),
        max_events: int | None = Query(default=None, ge=1),
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> StreamingResponse:
        target_project = _normalize_filter(project)
        target_owner = _normalize_filter(owner)
        if target_project is not None:
            # Validate project exists eagerly off the event loop so invalid `?project=` returns 404.
            await asyncio.to_thread(runtime.resolve_contexts, target_project)

        project_norm = (
            target_project.lower() if (target_project and runtime.is_workspace_mode) else None
        )
        owner_norm = target_owner.lower() if target_owner else None

        client_epoch, cursor_seq, malformed = _parse_cursor(
            request.headers.get("last-event-id"),
            since_id,
            epoch,
        )
        # Never block the asyncio event loop on initial SQLite/Git polling or poller wait.
        await asyncio.to_thread(runtime.ensure_initialized)
        loop = asyncio.get_running_loop()
        token, sub, backlog, need_reset, reset_reason, tip_id = runtime.register_client(
            loop=loop,
            client_epoch=client_epoch,
            cursor_seq=cursor_seq,
            malformed_cursor=malformed,
            initialize=False,
        )

        async def _event_generator() -> AsyncIterator[str]:
            cursor = cursor_seq
            emitted_count = 0
            yield ": connected\n\n"
            if need_reset:
                cursor = tip_id
                yield _format_sse_reset(
                    runtime.epoch,
                    tip_id,
                    reset_reason or "cursor_reset",
                )
                emitted_count += 1
                if max_events is not None and emitted_count >= max_events:
                    return
            else:
                for item in backlog:
                    if item.event.id <= cursor:
                        continue
                    cursor = item.event.id
                    if not _matches_event_filters(
                        item,
                        project_norm=project_norm,
                        owner_norm=owner_norm,
                    ):
                        continue
                    yield _format_sse_event(runtime.epoch, item.event)
                    emitted_count += 1
                    if max_events is not None and emitted_count >= max_events:
                        return
            while True:
                if await request.is_disconnected():
                    return
                try:
                    live = await asyncio.wait_for(
                        sub.queue.get(),
                        timeout=runtime.heartbeat_sec,
                    )
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if live is _SHUTDOWN_SENTINEL:
                    return
                if live is _RESET_SENTINEL:
                    sub.overflowed = False
                    current_tip, current_epoch = await asyncio.to_thread(runtime.watermark)
                    cursor = max(cursor, current_tip)
                    yield _format_sse_reset(
                        current_epoch,
                        cursor,
                        "slow_client_overflow",
                    )
                    emitted_count += 1
                    if max_events is not None and emitted_count >= max_events:
                        return
                    continue
                assert isinstance(live, _BufferedEvent)
                if live.event.id <= cursor:
                    continue
                cursor = live.event.id
                if not _matches_event_filters(
                    live,
                    project_norm=project_norm,
                    owner_norm=owner_norm,
                ):
                    continue
                yield _format_sse_event(runtime.epoch, live.event)
                emitted_count += 1
                if max_events is not None and emitted_count >= max_events:
                    return

        return _EventStreamResponse(
            _event_generator(),
            runtime,
            token,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    _mount_static_spa(app, web_dist_dir)
    return app


def create_workspace_app(
    workspace_root: Path,
    *,
    stores: Mapping[str, RuntimeStore] | None = None,
    web_dist_dir: Path | None = None,
    poll_interval_sec: float = DEFAULT_SSE_POLL_INTERVAL_SEC,
    max_buffer: int = DEFAULT_SSE_MAX_BUFFER,
    max_clients: int = DEFAULT_SSE_MAX_CLIENTS,
    queue_maxsize: int = SSE_QUEUE_MAXSIZE,
) -> FastAPI:
    """Create a strictly read-only FastAPI app across all registered workspace projects."""
    ws_root = workspace_root.expanduser().resolve()
    load_workspace_config(ws_root)
    runtime = _AppRuntime(
        is_workspace_mode=True,
        workspace_root=ws_root,
        single_context=None,
        injected_stores=stores,
        poll_interval_sec=poll_interval_sec,
        max_buffer=max_buffer,
        max_clients=max_clients,
        queue_maxsize=queue_maxsize,
    )
    return _build_unified_app(runtime, web_dist_dir=web_dist_dir)


def create_app(
    repo_root: Path | WorkspaceContext,
    *,
    store: RuntimeStore | None = None,
    web_dist_dir: Path | None = None,
    poll_interval_sec: float = DEFAULT_SSE_POLL_INTERVAL_SEC,
    max_buffer: int = DEFAULT_SSE_MAX_BUFFER,
    max_clients: int = DEFAULT_SSE_MAX_CLIENTS,
    queue_maxsize: int = SSE_QUEUE_MAXSIZE,
) -> FastAPI:
    """Create the strictly read-only ForgeCruise FastAPI application."""
    if isinstance(repo_root, WorkspaceContext):
        ctx = repo_root
    else:
        try:
            ctx = resolve_workspace(repo_root, explicit_path=True)
        except ConfigError:
            ws_root = find_workspace_root(repo_root)
            if ws_root is not None and store is None:
                return create_workspace_app(
                    ws_root,
                    web_dist_dir=web_dist_dir,
                    poll_interval_sec=poll_interval_sec,
                    max_buffer=max_buffer,
                    max_clients=max_clients,
                    queue_maxsize=queue_maxsize,
                )
            raise

    proj_key = ctx.project_id or ctx.config.project_name
    injected = {proj_key: store} if store is not None else None
    runtime = _AppRuntime(
        is_workspace_mode=False,
        workspace_root=ctx.workspace_root,
        single_context=ctx,
        injected_stores=injected,
        poll_interval_sec=poll_interval_sec,
        max_buffer=max_buffer,
        max_clients=max_clients,
        queue_maxsize=queue_maxsize,
    )
    return _build_unified_app(runtime, web_dist_dir=web_dist_dir)
