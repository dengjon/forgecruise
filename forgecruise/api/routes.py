"""Single unified set of strictly read-only `/api/*` FastAPI routes and static SPA mount."""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from forgecruise import __version__
from forgecruise.api.workspace_loader import (
    TRANSIENT_PHASES,
    ReadOnlyDataProvider,
    ensure_run_detail_evidence,
    is_active_run,
    load_project_spec_views,
    matches_owner_text,
    normalize_filter,
    parse_phase_filter,
)
from forgecruise.harness.architecture import _read_head_sha, build_architecture_snapshot
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.models import (
    ArchitectureSnapshot,
    FailureCluster,
    HarnessSnapshot,
    Lesson,
    LessonStatus,
    OverviewResponse,
    ProjectSummary,
    ReviewFinding,
    RunDetail,
    RunRecord,
    SpecStatus,
    SpecView,
    Suggestion,
    utc_now_iso,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError

_ARCH_CACHE_LOCK = threading.Lock()
_ARCH_CACHE_MAX = 32
_ARCH_SNAPSHOT_CACHE: OrderedDict[tuple[str, str | None, str | None], ArchitectureSnapshot] = (
    OrderedDict()
)


def _cached_architecture_snapshot(
    repo_root: Path,
    *,
    project_id: str | None,
) -> ArchitectureSnapshot:
    resolved = repo_root.expanduser().resolve()
    if not resolved.is_dir():
        return ArchitectureSnapshot(generated_at=utc_now_iso(), project_id=project_id)
    head_sha = _read_head_sha(resolved)
    cache_key = (str(resolved), head_sha, project_id)
    if head_sha is not None:
        with _ARCH_CACHE_LOCK:
            cached = _ARCH_SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                _ARCH_SNAPSHOT_CACHE.move_to_end(cache_key)
                return cached
    snapshot = build_architecture_snapshot(resolved, project_id=project_id)
    if head_sha is not None:
        with _ARCH_CACHE_LOCK:
            _ARCH_SNAPSHOT_CACHE[cache_key] = snapshot
            _ARCH_SNAPSHOT_CACHE.move_to_end(cache_key)
            while len(_ARCH_SNAPSHOT_CACHE) > _ARCH_CACHE_MAX:
                _ARCH_SNAPSHOT_CACHE.popitem(last=False)
    return snapshot


class HealthResponse(BaseModel):
    """Health payload served by `GET /api/health`."""

    model_config = ConfigDict(extra="forbid")

    status: str
    version: str
    project_name: str


def _default_web_dist() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "dist"


def mount_static_spa(app: FastAPI, web_dist_dir: Path | None) -> None:
    """Mount built React SPA assets and client-side fallback if `web/dist` exists."""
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


def register_read_only_routes(app: FastAPI, provider: ReadOnlyDataProvider) -> None:
    """Register the single unified set of strictly read-only `GET`/SSE `/api/*` endpoints."""

    @app.get("/api/health", response_model=HealthResponse, operation_id="getHealth")
    def get_health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            project_name=provider.health_project_name(),
        )

    @app.get("/api/projects", response_model=list[ProjectSummary], operation_id="listProjects")
    def list_projects() -> list[ProjectSummary]:
        summaries: list[ProjectSummary] = []
        for ctx in provider.resolve_contexts(None):
            proj_id = ctx.project_id or ctx.config.project_name
            with provider.open_store(ctx) as store:
                views = load_project_spec_views(ctx, store, include_body=False)
                active_runs = [
                    run
                    for run in store.list_runs(phases=list(TRANSIENT_PHASES))
                    if is_active_run(run)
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
        target_owner = normalize_filter(owner)
        contexts = provider.resolve_contexts(project)

        counts_by_status: dict[str, int] = {status.value: 0 for status in SpecStatus}
        needs_you_count = 0
        active_runs_count = 0
        active_lessons_count = 0

        for ctx in contexts:
            lesson_store = FilesystemLessonStore(ctx.lessons_dir)
            with provider.open_store(ctx) as store:
                views = load_project_spec_views(ctx, store, include_body=False)
                if target_owner is not None:
                    views = [v for v in views if matches_owner_text(v.owner, target_owner)]
                matching_spec_ids = {v.id for v in views}
                for view in views:
                    counts_by_status[view.status.value] = (
                        counts_by_status.get(view.status.value, 0) + 1
                    )
                needs_you_count += sum(1 for view in views if view.active_gate is not None)
                active_runs = [
                    run
                    for run in store.list_runs(phases=list(TRANSIENT_PHASES))
                    if is_active_run(run)
                    and (target_owner is None or run.spec_id in matching_spec_ids)
                ]
                active_runs_count += len(active_runs)
            active_lessons_count += len(lesson_store.list_lessons(status=LessonStatus.ACTIVE))

        return provider.build_overview(
            project=project,
            contexts=contexts,
            counts_by_status=counts_by_status,
            needs_you_count=needs_you_count,
            active_runs_count=active_runs_count,
            active_lessons_count=active_lessons_count,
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
        target_owner = normalize_filter(owner)
        branch_name = normalize_filter(target_branch)
        all_views: list[SpecView] = []
        for ctx in provider.resolve_contexts(project):
            with provider.open_store(ctx) as store:
                views = load_project_spec_views(ctx, store, include_body=include_body)
            if not include_archived:
                views = [v for v in views if not v.archived]
            if target_owner is not None:
                views = [v for v in views if matches_owner_text(v.owner, target_owner)]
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
        for ctx in provider.resolve_contexts(project):
            with provider.open_store(ctx) as store:
                views = load_project_spec_views(ctx, store, include_body=True)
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
        contexts = provider.resolve_contexts(project)
        parsed_phases = parse_phase_filter(phase)
        target_owner = normalize_filter(owner)
        target_spec = normalize_filter(spec_id)
        collected: list[RunRecord] = []

        for ctx in contexts:
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            with provider.open_store(ctx) as store:
                if target_spec is not None:
                    try:
                        spec = spec_store.get_spec(target_spec)
                    except SpecNotFoundError:
                        continue
                    if not matches_owner_text(spec.owner, target_owner):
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
                        s.id for s in specs if matches_owner_text(s.owner, target_owner)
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

                if ctx.project_id is not None:
                    collected.extend(
                        r.model_copy(update={"project_id": ctx.project_id}) for r in proj_runs
                    )
                else:
                    collected.extend(proj_runs)

        if len(contexts) > 1:
            collected.sort(key=lambda r: (r.started_at, r.id), reverse=True)
            if limit is not None:
                collected = collected[:limit]
        return collected

    @app.get("/api/runs/{run_id}", response_model=RunDetail, operation_id="getRun")
    def get_run(
        run_id: str,
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> RunDetail:
        for ctx in provider.resolve_contexts(project):
            with provider.open_store(ctx) as store:
                detail = store.get_run_detail(run_id)
            if detail is not None:
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                enriched = ensure_run_detail_evidence(
                    detail,
                    spec_store=spec_store,
                    protected_paths=ctx.config.protected_paths,
                )
                if ctx.project_id is not None:
                    return enriched.model_copy(update={"project_id": ctx.project_id})
                return enriched
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")

    @app.get("/api/harness", response_model=HarnessSnapshot, operation_id="getHarness")
    def get_harness(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> HarnessSnapshot:
        target_owner = normalize_filter(owner)
        contexts = provider.resolve_contexts(project)

        if len(contexts) == 1:
            ctx = contexts[0]
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            lesson_store = FilesystemLessonStore(ctx.lessons_dir)
            specs = spec_store.list_specs(include_archived=True)
            resolved_spec_ids = {
                s.id for s in specs if s.status in {SpecStatus.MERGED, SpecStatus.CLOSED}
            }
            with provider.open_store(ctx) as store:
                runs = store.list_runs()
                if target_owner is not None:
                    matching_ids = {
                        s.id for s in specs if matches_owner_text(s.owner, target_owner)
                    }
                    runs = [r for r in runs if r.spec_id in matching_ids]
                run_ids = {r.id for r in runs}
                findings = [f for f in store.list_all_findings() if f.run_id in run_ids]
                structural_diffs = store.list_run_structural_diffs(run_ids)
            lessons = lesson_store.list_lessons()
            return build_harness_snapshot(
                runs=runs,
                findings=findings,
                lessons=lessons,
                cli_project_flag=ctx.cli_project_flag,
                resolved_spec_ids=resolved_spec_ids,
                structural_diffs_by_run=structural_diffs,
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
            with provider.open_store(ctx) as store:
                runs = store.list_runs()
                if target_owner is not None:
                    matching_ids = {
                        s.id for s in specs if matches_owner_text(s.owner, target_owner)
                    }
                    runs = [r for r in runs if r.spec_id in matching_ids]
                run_ids = {r.id for r in runs}
                findings = [f for f in store.list_all_findings() if f.run_id in run_ids]
                structural_diffs = store.list_run_structural_diffs(run_ids)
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
                structural_diffs_by_run=structural_diffs,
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

    @app.get(
        "/api/architecture",
        response_model=ArchitectureSnapshot,
        operation_id="getArchitecture",
    )
    def get_architecture(
        project: str | None = Query(default=None, description="Optional Project ID filter"),
    ) -> ArchitectureSnapshot:
        contexts = provider.resolve_contexts(project)
        if not contexts:
            return ArchitectureSnapshot(
                generated_at=utc_now_iso(),
                project_id=normalize_filter(project),
            )
        selected = next((ctx for ctx in contexts if ctx.target_repo.is_dir()), contexts[0])
        proj_id = selected.project_id or selected.config.project_name
        return _cached_architecture_snapshot(selected.target_repo, project_id=proj_id)

    @app.get("/api/events", operation_id="streamEvents")
    async def stream_events(
        request: Request,
        since_id: int = Query(default=0, ge=0),
        max_events: int | None = Query(default=None, ge=1),
        project: str | None = Query(default=None, description="Optional Project ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> StreamingResponse:
        return provider.stream_events(
            request=request,
            since_id=since_id,
            max_events=max_events,
            project=project,
            owner=owner,
        )
