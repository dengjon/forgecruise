"""Read-only FastAPI `/api/*` endpoints, `/api/events` SSE stream, and optional SPA mount."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from forgecruise import __version__
from forgecruise.config import (
    ConfigError,
    HandoffMode,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
    find_workspace_root,
    list_workspace_projects,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    resolve_workspace,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import GitStateChannel, HandoffError
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.evidence import (
    build_evidence_brief,
    classify_path_layer,
    enrich_diff_stats,
)
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FailureCluster,
    FileDiffStat,
    FindingSeverity,
    HandoffEnvelope,
    HarnessSnapshot,
    Lesson,
    LessonStatus,
    OverviewResponse,
    ProjectSummary,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    RuntimeEvent,
    SpecContract,
    SpecKind,
    SpecStatus,
    SpecView,
    Suggestion,
    utc_now_iso,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


class HealthResponse(BaseModel):
    """Health payload served by `GET /api/health`."""

    model_config = ConfigDict(extra="forbid")

    status: str
    version: str
    project_name: str


def _ensure_run_detail_evidence(
    detail: RunDetail,
    *,
    spec_store: FilesystemSpecStore,
    protected_paths: list[str],
) -> RunDetail:
    """Deterministically backfill `diff_stats` and `evidence_brief` for legacy Run rows."""
    if detail.evidence_brief is not None and (detail.diff_stats or not detail.changed_files):
        return detail

    spec: SpecContract | None = None
    try:
        spec = spec_store.get_spec(detail.spec_id)
    except SpecNotFoundError:
        spec = None

    diff_stats = list(detail.diff_stats)
    if not diff_stats and detail.changed_files:
        diff_stats = enrich_diff_stats(
            [FileDiffStat(path=p, layer=classify_path_layer(p)) for p in detail.changed_files],
            protected_paths=protected_paths,
            allowed_paths=spec.allowed_paths if spec is not None else None,
            authorized_protected_paths=(
                spec.authorized_protected_paths if spec is not None else None
            ),
        )

    brief = detail.evidence_brief
    if brief is None:
        brief = build_evidence_brief(
            spec=spec,
            run=detail,
            steps=detail.steps,
            findings=detail.findings,
            diff_stats=diff_stats,
            protected_paths=protected_paths,
        )

    return detail.model_copy(update={"diff_stats": diff_stats, "evidence_brief": brief})


def _default_web_dist() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "dist"


def _format_sse(event: RuntimeEvent) -> str:
    data_json = event.model_dump_json()
    return f"id: {event.id}\nevent: {event.event_type}\ndata: {data_json}\n\n"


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
            if spa_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API endpoint not found")
            candidate = (dist_dir / spa_path).resolve()
            if candidate.is_relative_to(dist_dir.resolve()) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_html)


def _normalize_filter(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _matches_owner_text(spec_owner: str | None, target_owner: str | None) -> bool:
    if target_owner is None:
        return True
    return spec_owner is not None and spec_owner.strip().lower() == target_owner.lower()


def _is_active_run(run: RunRecord) -> bool:
    if not run.phase.is_transient:
        return False
    return not (run.stage == RunStage.DISPATCH and run.finished_at is not None)


_TRANSIENT_PHASES: tuple[RunPhase, ...] = tuple(p for p in RunPhase if p.is_transient)
_VALID_PHASE_NAMES: str = ", ".join(["live", *(p.value for p in RunPhase)])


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


def _load_handoff_envelopes_for_context(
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

                # 1. Poll SQLite WAL events for this project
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

                # 2. Poll read-only `fc/state` envelopes for this project
                envelopes = _load_handoff_envelopes_for_context(ctx, ctx.config)
                for spec_id, env in envelopes.items():
                    key = (proj_id, spec_id)
                    fp = _envelope_fingerprint(env)
                    prev = self._handoff_fingerprints.get(key)
                    if prev is None:
                        self._handoff_fingerprints[key] = fp
                        if self._initialized:
                            pending_handoff.append(
                                RuntimeEvent(
                                    id=0,
                                    project_id=proj_id,
                                    event_type="handoff.updated",
                                    spec_id=env.spec_id,
                                    message=(
                                        f"Remote {env.stage.value} ({env.state.value}) "
                                        f"on {env.executor_host}"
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
                            )
                    elif prev != fp:
                        self._handoff_fingerprints[key] = fp
                        pending_handoff.append(
                            RuntimeEvent(
                                id=0,
                                project_id=proj_id,
                                event_type="handoff.updated",
                                spec_id=env.spec_id,
                                message=(
                                    f"Remote {env.stage.value} ({env.state.value}) "
                                    f"on {env.executor_host}"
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
                        )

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


def create_workspace_app(
    workspace_root: Path,
    *,
    stores: Mapping[str, RuntimeStore] | None = None,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    """Create a workspace-level strictly read-only FastAPI app across all registered projects."""
    ws_root = workspace_root.expanduser().resolve()
    load_workspace_config(ws_root)
    injected_stores = dict(stores) if stores is not None else {}
    event_hub = _WorkspaceEventHub(ws_root, stores=injected_stores)

    @contextmanager
    def _open_project_store(ctx: WorkspaceContext) -> Iterator[RuntimeStore]:
        proj_id = ctx.project_id or ctx.config.project_name
        injected = injected_stores.get(proj_id)
        if injected is not None:
            yield injected
            return
        with RuntimeStore(ctx.runtime_db) as store:
            yield store

    def _resolve_project_contexts(project: str | None = None) -> list[WorkspaceContext]:
        proj_ids = list_workspace_projects(ws_root)
        target_project = _normalize_filter(project)
        if target_project is not None:
            matched = next(
                (pid for pid in proj_ids if pid.lower() == target_project.lower()),
                None,
            )
            if matched is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Project {target_project!r} not found in workspace",
                )
            return [load_workspace_project_context(ws_root, matched)]

        contexts: list[WorkspaceContext] = []
        for pid in proj_ids:
            try:
                contexts.append(load_workspace_project_context(ws_root, pid))
            except ConfigError:
                continue
        return contexts

    def _load_project_views(
        ctx: WorkspaceContext,
        store: RuntimeStore,
        *,
        include_body: bool = True,
    ) -> list[SpecView]:
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
        specs = spec_store.list_specs(include_archived=True)
        store.sync_specs(specs)
        views = store.build_spec_views(
            specs,
            cli_project_flag=ctx.cli_project_flag,
            default_branch=ctx.config.default_branch,
            handoff_envelopes=_load_handoff_envelopes_for_context(ctx, ctx.config),
            include_body=include_body,
        )
        return [view.model_copy(update={"project_id": ctx.project_id}) for view in views]

    def _owner_spec_keys(project: str | None, owner: str | None) -> set[tuple[str, str]] | None:
        target_owner = _normalize_filter(owner)
        if target_owner is None:
            return None
        keys: set[tuple[str, str]] = set()
        for ctx in _resolve_project_contexts(project):
            proj_id = ctx.project_id or ctx.config.project_name
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            for spec in spec_store.list_specs(include_archived=True):
                if _matches_owner_text(spec.owner, target_owner):
                    keys.add((proj_id, spec.id.upper()))
        return keys

    app = FastAPI(
        title="ForgeCruise Engineering Console API",
        version=__version__,
        description="Read-only telemetry, Spec board, Run timeline, Harness advisor, and SSE.",
    )
    app.state.workspace_root = ws_root
    app.state.workspace_mode = WorkspaceMode.MULTI_PROJECT.value

    @app.get("/api/health", response_model=HealthResponse, operation_id="getHealth")
    def get_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            project_name=ws_root.name or "workspace",
        )

    @app.get("/api/projects", response_model=list[ProjectSummary], operation_id="listProjects")
    def list_projects() -> list[ProjectSummary]:
        summaries: list[ProjectSummary] = []
        for ctx in _resolve_project_contexts(None):
            proj_id = ctx.project_id or ctx.config.project_name
            with _open_project_store(ctx) as store:
                views = _load_project_views(ctx, store, include_body=False)
                active_runs = [
                    run
                    for run in store.list_runs(phases=list(_TRANSIENT_PHASES))
                    if _is_active_run(run)
                ]
            summaries.append(
                ProjectSummary(
                    project_id=proj_id,
                    project_name=ctx.config.project_name,
                    host=ctx.config.host.value,
                    runner=ctx.config.runner.value,
                    default_branch=ctx.config.default_branch,
                    specs_count=len(views),
                    needs_you_count=sum(1 for v in views if v.active_gate is not None),
                    active_runs_count=len(active_runs),
                    repo_url=ctx.config.repo_url,
                )
            )
        return summaries

    @app.get("/api/overview", response_model=OverviewResponse, operation_id="getOverview")
    def get_overview(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> OverviewResponse:
        target_owner = _normalize_filter(owner)
        contexts = _resolve_project_contexts(project)
        ws_cfg = load_workspace_config(ws_root)
        local_cfg = load_local_overrides(ws_root)

        counts_by_status: dict[str, int] = {status.value: 0 for status in SpecStatus}
        needs_you_count = 0
        active_runs_count = 0
        active_lessons_count = 0

        for ctx in contexts:
            lesson_store = FilesystemLessonStore(ctx.lessons_dir)
            with _open_project_store(ctx) as store:
                views = _load_project_views(ctx, store, include_body=False)
                if target_owner is not None:
                    views = [v for v in views if _matches_owner_text(v.owner, target_owner)]
                matching_spec_ids = {v.id for v in views}
                for view in views:
                    counts_by_status[view.status.value] = (
                        counts_by_status.get(view.status.value, 0) + 1
                    )
                needs_you_count += sum(1 for view in views if view.active_gate is not None)
                active_runs = [
                    run
                    for run in store.list_runs(phases=list(_TRANSIENT_PHASES))
                    if _is_active_run(run)
                    and (target_owner is None or run.spec_id in matching_spec_ids)
                ]
                active_runs_count += len(active_runs)
            active_lessons_count += len(lesson_store.list_lessons(status=LessonStatus.ACTIVE))

        if project is not None and contexts:
            cfg = contexts[0].config
            return OverviewResponse(
                project_name=cfg.project_name,
                workspace_mode=WorkspaceMode.MULTI_PROJECT.value,
                repo_url=cfg.repo_url,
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
                latest_event_id=event_hub.latest_event_id(),
            )

        distinct_branches = {ctx.config.default_branch for ctx in contexts}
        distinct_hosts = {ctx.config.host.value for ctx in contexts}
        distinct_runners = {ctx.config.runner.value for ctx in contexts}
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
            project_name=ws_root.name or "workspace",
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
            latest_event_id=event_hub.latest_event_id(),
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
        target_owner = _normalize_filter(owner)
        branch_name = _normalize_filter(target_branch)
        all_views: list[SpecView] = []
        for ctx in _resolve_project_contexts(project):
            with _open_project_store(ctx) as store:
                views = _load_project_views(ctx, store, include_body=include_body)
            if not include_archived:
                views = [v for v in views if not v.archived]
            if target_owner is not None:
                views = [v for v in views if _matches_owner_text(v.owner, target_owner)]
            if branch_name is not None:
                views = [
                    v
                    for v in views
                    if v.target_branch == branch_name or v.promote_from == branch_name
                ]
            all_views.extend(views)
        return all_views

    @app.get("/api/specs/{spec_id}", response_model=SpecView, operation_id="getSpec")
    def get_spec(
        spec_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> SpecView:
        target = spec_id.strip().upper()
        for ctx in _resolve_project_contexts(project):
            with _open_project_store(ctx) as store:
                views = _load_project_views(ctx, store, include_body=True)
            for view in views:
                if view.id == target:
                    return view
        raise HTTPException(status_code=404, detail=f"Spec {target!r} not found")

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

        for ctx in _resolve_project_contexts(project):
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            with _open_project_store(ctx) as store:
                if target_spec is not None:
                    try:
                        spec = spec_store.get_spec(target_spec)
                    except SpecNotFoundError:
                        continue
                    if not _matches_owner_text(spec.owner, target_owner):
                        continue
                    proj_runs = store.list_runs(
                        spec_id=target_spec,
                        phases=parsed_phases,
                        limit=limit,
                    )
                elif target_owner is not None:
                    specs = spec_store.list_specs(include_archived=True)
                    store.sync_specs(specs)
                    matching_ids = {
                        s.id for s in specs if _matches_owner_text(s.owner, target_owner)
                    }
                    if not matching_ids:
                        continue
                    proj_runs = [
                        r
                        for r in store.list_runs(phases=parsed_phases)
                        if r.spec_id in matching_ids
                    ]
                    if limit is not None:
                        proj_runs = proj_runs[:limit]
                else:
                    proj_runs = store.list_runs(phases=parsed_phases, limit=limit)

                collected.extend(
                    r.model_copy(update={"project_id": ctx.project_id}) for r in proj_runs
                )

        collected.sort(key=lambda r: (r.started_at, r.id), reverse=True)
        if limit is not None:
            collected = collected[:limit]
        return collected

    @app.get("/api/runs/{run_id}", response_model=RunDetail, operation_id="getRun")
    def get_run(
        run_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> RunDetail:
        for ctx in _resolve_project_contexts(project):
            with _open_project_store(ctx) as store:
                detail = store.get_run_detail(run_id)
            if detail is not None:
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                enriched = _ensure_run_detail_evidence(
                    detail,
                    spec_store=spec_store,
                    protected_paths=ctx.config.protected_paths,
                )
                return enriched.model_copy(update={"project_id": ctx.project_id})
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")

    @app.get("/api/harness", response_model=HarnessSnapshot, operation_id="getHarness")
    def get_harness(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> HarnessSnapshot:
        target_owner = _normalize_filter(owner)
        contexts = _resolve_project_contexts(project)

        if len(contexts) == 1:
            ctx = contexts[0]
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            lesson_store = FilesystemLessonStore(ctx.lessons_dir)
            specs = spec_store.list_specs(include_archived=True)
            resolved_spec_ids = {
                s.id for s in specs if s.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
            }
            with _open_project_store(ctx) as store:
                runs = store.list_runs()
                if target_owner is not None:
                    matching_ids = {
                        s.id for s in specs if _matches_owner_text(s.owner, target_owner)
                    }
                    runs = [r for r in runs if r.spec_id in matching_ids]
                run_ids = {r.id for r in runs}
                findings = [f for f in store.list_all_findings() if f.run_id in run_ids]
            lessons = lesson_store.list_lessons()
            return build_harness_snapshot(
                runs=runs,
                findings=findings,
                lessons=lessons,
                cli_project_flag=ctx.cli_project_flag,
                resolved_spec_ids=resolved_spec_ids,
            )

        namespaced_runs: list[RunRecord] = []
        namespaced_findings: list[ReviewFinding] = []
        merged_clusters: dict[str, dict[str, Any]] = {}
        merged_suggestions: list[Suggestion] = []
        all_lessons: list[Lesson] = []

        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            lesson_store = FilesystemLessonStore(ctx.lessons_dir)
            specs = spec_store.list_specs(include_archived=True)
            resolved_spec_ids = {
                s.id for s in specs if s.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
            }
            with _open_project_store(ctx) as store:
                runs = store.list_runs()
                if target_owner is not None:
                    matching_ids = {
                        s.id for s in specs if _matches_owner_text(s.owner, target_owner)
                    }
                    runs = [r for r in runs if r.spec_id in matching_ids]
                run_ids = {r.id for r in runs}
                findings = [f for f in store.list_all_findings() if f.run_id in run_ids]
            lessons = lesson_store.list_lessons()
            all_lessons.extend(lessons)

            for run in runs:
                namespaced_runs.append(run.model_copy(update={"id": f"{proj_id}:{run.id}"}))
            for finding in findings:
                namespaced_findings.append(
                    finding.model_copy(update={"run_id": f"{proj_id}:{finding.run_id}"})
                )

            snap = build_harness_snapshot(
                runs=runs,
                findings=findings,
                lessons=lessons,
                cli_project_flag=ctx.cli_project_flag,
                resolved_spec_ids=resolved_spec_ids,
            )
            for cluster in snap.clusters:
                entry = merged_clusters.setdefault(
                    cluster.cluster_key,
                    {
                        "category": cluster.category,
                        "count": 0,
                        "affected_specs": set(),
                        "sample_title": cluster.sample_title,
                        "sample_reason": cluster.sample_reason,
                    },
                )
                entry["count"] += cluster.count
                entry["affected_specs"].update(cluster.affected_specs)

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

        telemetry = compute_telemetry(namespaced_runs, namespaced_findings)
        clusters = sorted(
            [
                FailureCluster(
                    cluster_key=key,
                    category=str(data["category"]),
                    count=int(data["count"]),
                    affected_specs=sorted(data["affected_specs"]),
                    sample_title=str(data["sample_title"]),
                    sample_reason=str(data["sample_reason"]),
                )
                for key, data in merged_clusters.items()
            ],
            key=lambda item: (-item.count, item.cluster_key),
        )
        return HarnessSnapshot(
            telemetry=telemetry,
            clusters=clusters,
            suggestions=merged_suggestions,
            lessons=all_lessons,
        )

    @app.get("/api/events", operation_id="streamEvents")
    async def stream_events(
        request: Request,
        since_id: int = Query(default=0, ge=0),
        max_events: int | None = Query(default=None, ge=1),
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> StreamingResponse:
        target_project = _normalize_filter(project)
        target_owner = _normalize_filter(owner)
        if target_project is not None:
            # Validate project exists eagerly so invalid ?project= returns 404
            _resolve_project_contexts(target_project)

        header_last_id = request.headers.get("last-event-id", "").strip()
        cursor = int(header_last_id) if header_last_id.isdigit() else since_id

        async def _event_generator() -> AsyncIterator[str]:
            nonlocal cursor
            emitted_count = 0
            idle_ticks = 0
            yield ": connected\n\n"

            while True:
                if await request.is_disconnected():
                    return
                owner_specs = _owner_spec_keys(target_project, target_owner)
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
                        yield _format_sse(item)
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
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    _mount_static_spa(app, web_dist_dir)
    return app


def create_app(
    repo_root: Path | WorkspaceContext,
    *,
    store: RuntimeStore | None = None,
    web_dist_dir: Path | None = None,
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
                return create_workspace_app(ws_root, web_dist_dir=web_dist_dir)
            raise

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    owns_store = store is None
    runtime = store if store is not None else RuntimeStore(ctx.runtime_db)
    cli_flag = ctx.cli_project_flag

    def _reload_config() -> ProjectConfig:
        if ctx.mode == WorkspaceMode.MULTI_PROJECT and ctx.project_id:
            return load_workspace_project_context(
                ctx.workspace_root,
                ctx.project_id,
                repo_override=None if ctx.is_managed_checkout else ctx.target_repo,
            ).config
        return load_config(ctx.control_root)

    def _check_project_filter(project: str | None, cfg: ProjectConfig) -> None:
        target = _normalize_filter(project)
        if target is None:
            return
        current_id = ctx.project_id or cfg.project_name
        if target.lower() != current_id.lower():
            raise HTTPException(status_code=404, detail=f"Project {target!r} not found")

    def _load_handoff_envelopes(cfg: ProjectConfig) -> dict[str, HandoffEnvelope]:
        return _load_handoff_envelopes_for_context(ctx, cfg)

    app = FastAPI(
        title="ForgeCruise Engineering Console API",
        version=__version__,
        description="Read-only telemetry, Spec board, Run timeline, Harness advisor, and SSE.",
    )
    app.state.repo_root = ctx.target_repo
    app.state.workspace_context = ctx
    app.state.runtime_store = runtime
    app.state.owns_store = owns_store

    @app.get("/api/health", response_model=HealthResponse, operation_id="getHealth")
    def get_health() -> HealthResponse:
        cfg = _reload_config()
        return HealthResponse(
            status="ok",
            version=__version__,
            project_name=cfg.project_name,
        )

    @app.get("/api/projects", response_model=list[ProjectSummary], operation_id="listProjects")
    def list_projects() -> list[ProjectSummary]:
        cfg = _reload_config()
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
            include_body=False,
        )
        active_runs = [
            run for run in runtime.list_runs(phases=list(_TRANSIENT_PHASES)) if _is_active_run(run)
        ]
        return [
            ProjectSummary(
                project_id=ctx.project_id or cfg.project_name,
                project_name=cfg.project_name,
                host=cfg.host.value,
                runner=cfg.runner.value,
                default_branch=cfg.default_branch,
                specs_count=len(views),
                needs_you_count=sum(1 for view in views if view.active_gate is not None),
                active_runs_count=len(active_runs),
                repo_url=cfg.repo_url,
            )
        ]

    @app.get("/api/overview", response_model=OverviewResponse, operation_id="getOverview")
    def get_overview(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> OverviewResponse:
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        target_owner = _normalize_filter(owner)

        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
            include_body=False,
        )
        if target_owner is not None:
            views = [view for view in views if _matches_owner_text(view.owner, target_owner)]
        matching_spec_ids = {view.id for view in views}

        counts_by_status: dict[str, int] = {status.value: 0 for status in SpecStatus}
        for view in views:
            counts_by_status[view.status.value] = counts_by_status.get(view.status.value, 0) + 1

        needs_you_count = sum(1 for view in views if view.active_gate is not None)
        active_runs = [
            run
            for run in runtime.list_runs(phases=list(_TRANSIENT_PHASES))
            if _is_active_run(run) and (target_owner is None or run.spec_id in matching_spec_ids)
        ]
        active_lessons = lesson_store.list_lessons(status=LessonStatus.ACTIVE)

        return OverviewResponse(
            project_name=cfg.project_name,
            workspace_mode=ctx.mode.value,
            repo_url=cfg.repo_url,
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
            active_runs_count=len(active_runs),
            active_lessons_count=len(active_lessons),
            latest_event_id=runtime.latest_event_id(),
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
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
            include_body=include_body,
        )
        if not include_archived:
            views = [view for view in views if not view.archived]
        if ctx.project_id is not None:
            views = [view.model_copy(update={"project_id": ctx.project_id}) for view in views]
        target_owner = _normalize_filter(owner)
        if target_owner is not None:
            views = [view for view in views if _matches_owner_text(view.owner, target_owner)]
        branch_name = _normalize_filter(target_branch)
        if branch_name is not None:
            views = [
                view
                for view in views
                if view.target_branch == branch_name or view.promote_from == branch_name
            ]
        return views

    @app.get("/api/specs/{spec_id}", response_model=SpecView, operation_id="getSpec")
    def get_spec(
        spec_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> SpecView:
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
            include_body=True,
        )
        target = spec_id.strip().upper()
        for view in views:
            if view.id == target:
                if ctx.project_id is not None:
                    return view.model_copy(update={"project_id": ctx.project_id})
                return view
        raise HTTPException(status_code=404, detail=f"Spec {target!r} not found")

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
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        parsed_phases = _parse_phase_filter(phase)
        target_owner = _normalize_filter(owner)
        if spec_id is not None:
            try:
                spec = spec_store.get_spec(spec_id)
            except SpecNotFoundError:
                return []
            if not _matches_owner_text(spec.owner, target_owner):
                return []
            runs = runtime.list_runs(spec_id=spec_id, phases=parsed_phases, limit=limit)
        elif target_owner is not None:
            specs = spec_store.list_specs(include_archived=True)
            runtime.sync_specs(specs)
            matching_spec_ids = {
                spec.id for spec in specs if _matches_owner_text(spec.owner, target_owner)
            }
            if not matching_spec_ids:
                return []
            runs = [
                run
                for run in runtime.list_runs(phases=parsed_phases)
                if run.spec_id in matching_spec_ids
            ]
            if limit is not None:
                runs = runs[:limit]
        else:
            runs = runtime.list_runs(spec_id=spec_id, phases=parsed_phases, limit=limit)

        if ctx.project_id is not None:
            return [run.model_copy(update={"project_id": ctx.project_id}) for run in runs]
        return runs

    @app.get("/api/runs/{run_id}", response_model=RunDetail, operation_id="getRun")
    def get_run(
        run_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> RunDetail:
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        detail = runtime.get_run_detail(run_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")
        enriched = _ensure_run_detail_evidence(
            detail,
            spec_store=spec_store,
            protected_paths=cfg.protected_paths,
        )
        if ctx.project_id is not None:
            return enriched.model_copy(update={"project_id": ctx.project_id})
        return enriched

    @app.get("/api/harness", response_model=HarnessSnapshot, operation_id="getHarness")
    def get_harness(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> HarnessSnapshot:
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        target_owner = _normalize_filter(owner)
        specs = spec_store.list_specs(include_archived=True)
        resolved_spec_ids = {
            spec.id for spec in specs if spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
        }
        runs = runtime.list_runs()
        if target_owner is not None:
            matching_spec_ids = {
                spec.id for spec in specs if _matches_owner_text(spec.owner, target_owner)
            }
            runs = [run for run in runs if run.spec_id in matching_spec_ids]
        run_ids = {run.id for run in runs}
        findings = [f for f in runtime.list_all_findings() if f.run_id in run_ids]
        lessons = lesson_store.list_lessons()
        return build_harness_snapshot(
            runs=runs,
            findings=findings,
            lessons=lessons,
            cli_project_flag=cli_flag,
            resolved_spec_ids=resolved_spec_ids,
        )

    @app.get("/api/events", operation_id="streamEvents")
    async def stream_events(
        request: Request,
        since_id: int = Query(default=0, ge=0),
        max_events: int | None = Query(default=None, ge=1),
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> StreamingResponse:
        cfg = _reload_config()
        _check_project_filter(project, cfg)
        target_owner = _normalize_filter(owner)

        header_last_id = request.headers.get("last-event-id", "").strip()
        cursor = int(header_last_id) if header_last_id.isdigit() else since_id

        def _matches_event(item: RuntimeEvent) -> bool:
            if target_owner is None:
                return True
            payload_owner = item.payload.get("owner")
            if isinstance(payload_owner, str) and _matches_owner_text(payload_owner, target_owner):
                return True
            if item.spec_id is None:
                return False
            try:
                spec = spec_store.get_spec(item.spec_id)
            except SpecNotFoundError:
                return False
            return _matches_owner_text(spec.owner, target_owner)

        def _tag_event(item: RuntimeEvent) -> RuntimeEvent:
            if ctx.project_id is not None and item.project_id is None:
                return item.model_copy(update={"project_id": ctx.project_id})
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
                    yield _format_sse(_tag_event(item))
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
                            yield _format_sse(_tag_event(live))
                            emitted_count += 1
                            if max_events is not None and emitted_count >= max_events:
                                return
                    except TimeoutError:
                        # Poll SQLite WAL for events written by external CLI processes
                        polled = runtime.list_events(since_id=cursor, limit=50)
                        if polled:
                            for item in polled:
                                cursor = max(cursor, item.id)
                                if not _matches_event(item):
                                    continue
                                yield _format_sse(_tag_event(item))
                                emitted_count += 1
                                if max_events is not None and emitted_count >= max_events:
                                    return
                        else:
                            yield ": heartbeat\n\n"

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    _mount_static_spa(app, web_dist_dir)
    return app


def create_demo_workspace(workspace_dir: Path) -> Path:
    """Populate a realistic temporary Git repository across all Spec states, runs, and lessons."""
    repo = workspace_dir / "forgecruise-demo"
    repo.mkdir(parents=True, exist_ok=True)
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_cmd, "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git_cmd, "config", "user.name", "ForgeCruise Demo"], cwd=repo, check=True)
    subprocess.run(
        [*git_cmd, "config", "user.email", "demo@forgecruise.local"], cwd=repo, check=True
    )

    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n', encoding="utf-8"
    )
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "core.py").write_text(
        "def status_label() -> str:\n    return 'operational'\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_core.py").write_text(
        "from app.core import status_label\n\n\n"
        "def test_status_label() -> None:\n"
        "    assert status_label() == 'operational'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")
    subprocess.run([*git_cmd, "add", "."], cwd=repo, check=True)
    subprocess.run(
        [*git_cmd, "commit", "-m", "chore: initialize demo repository"],
        cwd=repo,
        check=True,
    )
    subprocess.run([*git_cmd, "branch", "feat/telemetry-bus"], cwd=repo, check=True)

    cfg = ProjectConfig(
        project_name="forgecruise-demo",
        default_branch="main",
        default_verify_cmd="pytest -q",
    )
    save_config(repo, cfg)
    specs_root = specs_root_path(repo, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=repo)
    spec_store.ensure_dirs()
    lesson_store = FilesystemLessonStore(specs_root / "lessons")

    active_lesson = Lesson(
        id="LES-001",
        title="Keep FastAPI endpoints strictly read-only and sync OpenAPI types",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FEAT, SpecKind.FIX, SpecKind.REFACTOR, SpecKind.PERF],
        path_globs=["app/**"],
        cue="Adding or modifying HTTP endpoints or response schemas",
        guidance="Expose GET/SSE routes only and keep generated TypeScript schemas synchronized.",
        counterexample="Adding mutation POST endpoints introduces dual-write state drift.",
        source_run_id=None,
        created_at=utc_now_iso(),
    )
    lesson_store.save_lesson(active_lesson)

    # 1. Zero-touch merged spec on feat/telemetry-bus (with 1-round Blocker -> Auto-Fix)
    s_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="normalize-event-cursor",
        title="Normalize SSE event cursor pagination",
        target_branch="feat/telemetry-bus",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_merged.id)

    # 2. Protected-branch spec pausing at awaiting_pr_approval
    s_pr_gate = spec_store.create_spec(
        kind=SpecKind.REFACTOR,
        slug="streamline-wal-queries",
        title="Streamline SQLite WAL timeline queries",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_pr_gate.id)

    # 3. Path boundary violation spec
    s_boundary = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="guard-protected-tests",
        title="Fix edge-case assertion helper",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_boundary.id)

    # 4. Feature spec awaiting upfront spec_review_required
    s_review_req = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="latency-percentile-cards",
        title="Surface P50 and P95 stage latency cards",
        target_branch="main",
        depends_on=[s_pr_gate.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_review_req.id)

    # 5. Ready spec queued on upstream dependency + Draft spec
    s_queued = spec_store.create_spec(
        kind=SpecKind.PERF,
        slug="batch-finding-inserts",
        title="Batch review finding SQLite inserts",
        target_branch="main",
        depends_on=[s_pr_gate.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s_queued.id)

    spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="custom-host-webhooks",
        title="Explore read-only status badge export",
        target_branch="main",
        allowed_paths=["app/"],
    )

    runner = MockRunner(
        {
            s_merged.id: MockScenario(
                initial_files={
                    "app/cursor.py": "def parse_cursor(raw: str) -> int:\n    return int(raw)\n"
                },
                autofix_files_by_round={
                    1: {
                        "app/cursor.py": (
                            "def parse_cursor(raw: str) -> int:\n"
                            "    return int(raw) if raw.isdigit() else 0\n"
                        )
                    }
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            file_path="app/cursor.py",
                            line=2,
                            title="Unchecked non-numeric cursor raises ValueError",
                            detail="Guard raw.isdigit() before int() conversion.",
                        )
                    ],
                    1: [],
                },
            ),
            s_boundary.id: MockScenario(
                initial_files={
                    "app/helper.py": "OK = True\n",
                    "tests/test_core.py": "def test_tampered() -> None:\n    assert True\n",
                }
            ),
        }
    )

    with RuntimeStore(runtime_db_path(repo)) as store:
        injector = LessonInjector(lesson_store)
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths),
            runner=runner,
            host=LocalGitAdapter(repo, store),
            lesson_provider=injector.select_for_coding,
        )
        engine.tick(spec_id=s_merged.id)
        engine.tick(spec_id=s_pr_gate.id)
        engine.tick(spec_id=s_boundary.id)

        run1 = store.get_run_detail("run-001")
        if run1 is not None:
            lesson_store.distill_from_run(run1, spec_store.get_spec(s_merged.id))

    return repo
