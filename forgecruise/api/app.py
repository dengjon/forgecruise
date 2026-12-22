"""Read-only FastAPI `/api/*` endpoints, `/api/events` SSE stream, and optional SPA mount."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from forgecruise import __version__
from forgecruise.config import (
    HandoffMode,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
    load_config,
    load_workspace_project_context,
    resolve_workspace,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import GitStateChannel, HandoffError
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingSeverity,
    HandoffEnvelope,
    HarnessSnapshot,
    Lesson,
    LessonStatus,
    OverviewResponse,
    RunDetail,
    RunPhase,
    RunRecord,
    RuntimeEvent,
    SpecKind,
    SpecStatus,
    SpecView,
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


def _default_web_dist() -> Path:
    return Path(__file__).resolve().parents[2] / "web" / "dist"


def _format_sse(event: RuntimeEvent) -> str:
    data_json = event.model_dump_json()
    return f"id: {event.id}\nevent: {event.event_type}\ndata: {data_json}\n\n"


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
        ctx = resolve_workspace(repo_root, explicit_path=True)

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

    def _load_handoff_envelopes(cfg: ProjectConfig) -> dict[str, HandoffEnvelope]:
        """Read cached/local `fc/state` envelopes strictly read-only (zero Git mutations)."""
        if cfg.handoff_mode != HandoffMode.GIT_STATE:
            return {}
        channel = GitStateChannel(
            ctx.control_root,
            handoff_branch=cfg.handoff_branch,
            single_repo=False,
        )
        project_filter = ctx.project_id if ctx.mode == WorkspaceMode.MULTI_PROJECT else None
        try:
            envelopes = channel.list_envelopes(project_id=project_filter, pull_first=False)
        except HandoffError:
            return {}
        return {item.spec_id.upper(): item for item in envelopes}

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

    @app.get("/api/overview", response_model=OverviewResponse, operation_id="getOverview")
    def get_overview() -> OverviewResponse:
        cfg = _reload_config()
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
        )

        counts_by_status: dict[str, int] = {status.value: 0 for status in SpecStatus}
        for view in views:
            counts_by_status[view.status.value] = counts_by_status.get(view.status.value, 0) + 1

        needs_you_count = sum(1 for view in views if view.active_gate is not None)
        active_runs = runtime.list_runs(phases=[p for p in RunPhase if p.is_transient])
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
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
        target_branch: str | None = Query(
            default=None,
            description="Optional target_branch or promote_from branch filter",
        ),
    ) -> list[SpecView]:
        cfg = _reload_config()
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
        )
        if owner is not None and owner.strip():
            target_owner = owner.strip().lower()
            views = [
                view
                for view in views
                if view.owner is not None and view.owner.strip().lower() == target_owner
            ]
        if target_branch is not None and target_branch.strip():
            branch_name = target_branch.strip()
            views = [
                view
                for view in views
                if view.target_branch == branch_name or view.promote_from == branch_name
            ]
        return views

    @app.get("/api/specs/{spec_id}", response_model=SpecView, operation_id="getSpec")
    def get_spec(spec_id: str) -> SpecView:
        cfg = _reload_config()
        specs = spec_store.list_specs(include_archived=True)
        runtime.sync_specs(specs)
        views = runtime.build_spec_views(
            specs,
            cli_project_flag=cli_flag,
            default_branch=cfg.default_branch,
            handoff_envelopes=_load_handoff_envelopes(cfg),
        )
        target = spec_id.strip().upper()
        for view in views:
            if view.id == target:
                return view
        raise HTTPException(status_code=404, detail=f"Spec {target!r} not found")

    @app.get("/api/runs", response_model=list[RunRecord], operation_id="listRuns")
    def list_runs(
        spec_id: str | None = Query(default=None, description="Optional Spec ID filter"),
        owner: str | None = Query(default=None, description="Optional Spec owner filter"),
    ) -> list[RunRecord]:
        target_owner = owner.strip().lower() if owner is not None and owner.strip() else None
        if spec_id is not None:
            try:
                spec = spec_store.get_spec(spec_id)
            except SpecNotFoundError:
                return []
            if target_owner is not None and (
                spec.owner is None or spec.owner.strip().lower() != target_owner
            ):
                return []
            return runtime.list_runs(spec_id=spec_id)

        if target_owner is not None:
            specs = spec_store.list_specs(include_archived=True)
            runtime.sync_specs(specs)
            matching_spec_ids = {
                spec.id
                for spec in specs
                if spec.owner is not None and spec.owner.strip().lower() == target_owner
            }
            if not matching_spec_ids:
                return []
            return [run for run in runtime.list_runs() if run.spec_id in matching_spec_ids]

        return runtime.list_runs(spec_id=spec_id)

    @app.get("/api/runs/{run_id}", response_model=RunDetail, operation_id="getRun")
    def get_run(run_id: str) -> RunDetail:
        detail = runtime.get_run_detail(run_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")
        return detail

    @app.get("/api/harness", response_model=HarnessSnapshot, operation_id="getHarness")
    def get_harness() -> HarnessSnapshot:
        runs = runtime.list_runs()
        findings = runtime.list_all_findings()
        lessons = lesson_store.list_lessons()
        return build_harness_snapshot(
            runs=runs,
            findings=findings,
            lessons=lessons,
            cli_project_flag=cli_flag,
        )

    @app.get("/api/events", operation_id="streamEvents")
    async def stream_events(
        request: Request,
        since_id: int = Query(default=0, ge=0),
        max_events: int | None = Query(default=None, ge=1),
    ) -> StreamingResponse:
        header_last_id = request.headers.get("last-event-id", "").strip()
        cursor = int(header_last_id) if header_last_id.isdigit() else since_id

        async def _event_generator() -> AsyncIterator[str]:
            nonlocal cursor
            emitted_count = 0
            yield ": connected\n\n"

            async with runtime.subscribe() as queue:
                backlog = runtime.list_events(since_id=cursor, limit=200)
                for item in backlog:
                    cursor = max(cursor, item.id)
                    yield _format_sse(item)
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
                            yield _format_sse(live)
                            emitted_count += 1
                            if max_events is not None and emitted_count >= max_events:
                                return
                    except TimeoutError:
                        # Poll SQLite WAL for events written by external CLI processes
                        polled = runtime.list_events(since_id=cursor, limit=50)
                        if polled:
                            for item in polled:
                                cursor = max(cursor, item.id)
                                yield _format_sse(item)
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
