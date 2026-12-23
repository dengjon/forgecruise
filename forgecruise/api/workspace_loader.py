"""Unified read-only single-project and multi-project data providers for the FastAPI console."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Protocol

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from forgecruise.api.events import (
    _WorkspaceEventHub,
    build_single_project_sse_response,
    build_workspace_sse_response,
    load_handoff_envelopes_for_context,
)
from forgecruise.config import (
    ConfigError,
    HandoffMode,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
    list_workspace_projects,
    load_config,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
)
from forgecruise.harness.evidence import (
    build_evidence_brief,
    classify_path_layer,
    enrich_diff_stats,
)
from forgecruise.models import (
    FileDiffStat,
    OverviewResponse,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecView,
)
from forgecruise.specs import FilesystemSpecStore, SpecNotFoundError
from forgecruise.store import RuntimeStore

TRANSIENT_PHASES: tuple[RunPhase, ...] = tuple(p for p in RunPhase if p.is_transient)
VALID_PHASE_NAMES: str = ", ".join(["live", *(p.value for p in RunPhase)])


def normalize_filter(value: str | None) -> str | None:
    """Normalize optional query filter strings by trimming whitespace."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def matches_owner_text(spec_owner: str | None, target_owner: str | None) -> bool:
    """Case-insensitive Spec owner match helper."""
    if target_owner is None:
        return True
    return spec_owner is not None and spec_owner.strip().lower() == target_owner.lower()


def is_active_run(run: RunRecord) -> bool:
    """Return True if a run is actively executing (excluding finished Stage-1 Dispatch rows)."""
    if not run.phase.is_transient:
        return False
    return not (run.stage == RunStage.DISPATCH and run.finished_at is not None)


def parse_phase_filter(phase: str | None) -> list[RunPhase] | None:
    """Parse comma-separated `RunPhase` query filter (supporting the `'live'` alias)."""
    cleaned = normalize_filter(phase)
    if cleaned is None:
        return None
    parsed: list[RunPhase] = []
    seen: set[RunPhase] = set()
    for raw_token in cleaned.split(","):
        token = raw_token.strip().lower()
        if not token:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid run phase filter {phase!r}. Valid values: {VALID_PHASE_NAMES}",
            )
        if token == "live":
            for item in TRANSIENT_PHASES:
                if item not in seen:
                    seen.add(item)
                    parsed.append(item)
            continue
        try:
            resolved = RunPhase(token)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown run phase {token!r}. Valid values: {VALID_PHASE_NAMES}",
            ) from exc
        if resolved not in seen:
            seen.add(resolved)
            parsed.append(resolved)
    return parsed


def ensure_run_detail_evidence(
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
            structural_diff=detail.structural_diff,
        )

    return detail.model_copy(update={"diff_stats": diff_stats, "evidence_brief": brief})


def load_project_spec_views(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    include_body: bool = True,
) -> list[SpecView]:
    """Read Spec files, sync `specs_index`, and construct enriched `SpecView` models."""
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    specs = spec_store.list_specs(include_archived=True)
    store.sync_specs(specs)
    views = store.build_spec_views(
        specs,
        cli_project_flag=ctx.cli_project_flag,
        default_branch=ctx.config.default_branch,
        handoff_envelopes=load_handoff_envelopes_for_context(ctx, ctx.config),
        include_body=include_body,
    )
    if ctx.project_id is not None:
        return [view.model_copy(update={"project_id": ctx.project_id}) for view in views]
    return views


class ReadOnlyDataProvider(Protocol):
    """Unified read-only backend protocol abstracting single-project and multi-project apps."""

    def health_project_name(self) -> str: ...

    def resolve_contexts(self, project: str | None = None) -> list[WorkspaceContext]: ...

    def open_store(self, ctx: WorkspaceContext) -> AbstractContextManager[RuntimeStore]: ...

    def build_overview(
        self,
        *,
        project: str | None,
        contexts: list[WorkspaceContext],
        counts_by_status: dict[str, int],
        needs_you_count: int,
        active_runs_count: int,
        active_lessons_count: int,
    ) -> OverviewResponse: ...

    def stream_events(
        self,
        *,
        request: Request,
        since_id: int,
        max_events: int | None,
        project: str | None,
        owner: str | None,
    ) -> StreamingResponse: ...


class SingleProjectProvider:
    """Read-only provider backed by one `WorkspaceContext` and `RuntimeStore`."""

    def __init__(self, ctx: WorkspaceContext, runtime: RuntimeStore) -> None:
        self._ctx = ctx
        self._runtime = runtime
        self._spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)

    def _reload_config(self) -> ProjectConfig:
        if self._ctx.mode == WorkspaceMode.MULTI_PROJECT and self._ctx.project_id:
            return load_workspace_project_context(
                self._ctx.workspace_root,
                self._ctx.project_id,
                repo_override=None if self._ctx.is_managed_checkout else self._ctx.target_repo,
            ).config
        return load_config(self._ctx.control_root)

    def _fresh_context(self) -> WorkspaceContext:
        return self._ctx.model_copy(update={"config": self._reload_config()})

    def health_project_name(self) -> str:
        return self._reload_config().project_name

    def resolve_contexts(self, project: str | None = None) -> list[WorkspaceContext]:
        fresh = self._fresh_context()
        target = normalize_filter(project)
        if target is not None:
            current_id = fresh.project_id or fresh.config.project_name
            if target.lower() != current_id.lower():
                raise HTTPException(status_code=404, detail=f"Project {target!r} not found")
        return [fresh]

    @contextmanager
    def open_store(self, ctx: WorkspaceContext) -> Iterator[RuntimeStore]:
        _ = ctx
        yield self._runtime

    def build_overview(
        self,
        *,
        project: str | None,
        contexts: list[WorkspaceContext],
        counts_by_status: dict[str, int],
        needs_you_count: int,
        active_runs_count: int,
        active_lessons_count: int,
    ) -> OverviewResponse:
        _ = project
        ctx = contexts[0]
        cfg = ctx.config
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
            active_runs_count=active_runs_count,
            active_lessons_count=active_lessons_count,
            latest_event_id=self._runtime.latest_event_id(),
        )

    def stream_events(
        self,
        *,
        request: Request,
        since_id: int,
        max_events: int | None,
        project: str | None,
        owner: str | None,
    ) -> StreamingResponse:
        self.resolve_contexts(project)
        header_last_id = request.headers.get("last-event-id", "").strip()
        cursor = int(header_last_id) if header_last_id.isdigit() else since_id
        return build_single_project_sse_response(
            request=request,
            runtime=self._runtime,
            spec_store=self._spec_store,
            project_id=self._ctx.project_id,
            cursor=cursor,
            max_events=max_events,
            target_owner=normalize_filter(owner),
            matches_owner_fn=matches_owner_text,
        )


class MultiProjectProvider:
    """Read-only provider aggregating all projects in a multi-project workspace."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        stores: Mapping[str, RuntimeStore] | None = None,
    ) -> None:
        self._ws_root = workspace_root
        self._injected_stores = dict(stores) if stores is not None else {}
        self._event_hub = _WorkspaceEventHub(workspace_root, stores=self._injected_stores)

    def health_project_name(self) -> str:
        return self._ws_root.name or "workspace"

    def resolve_contexts(self, project: str | None = None) -> list[WorkspaceContext]:
        proj_ids = list_workspace_projects(self._ws_root)
        target_project = normalize_filter(project)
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
            return [load_workspace_project_context(self._ws_root, matched)]

        contexts: list[WorkspaceContext] = []
        for pid in proj_ids:
            try:
                contexts.append(load_workspace_project_context(self._ws_root, pid))
            except ConfigError:
                continue
        return contexts

    @contextmanager
    def open_store(self, ctx: WorkspaceContext) -> Iterator[RuntimeStore]:
        proj_id = ctx.project_id or ctx.config.project_name
        injected = self._injected_stores.get(proj_id)
        if injected is not None:
            yield injected
            return
        with RuntimeStore(ctx.runtime_db) as store:
            yield store

    def _owner_spec_keys(
        self,
        project: str | None,
        owner: str | None,
    ) -> set[tuple[str, str]] | None:
        target_owner = normalize_filter(owner)
        if target_owner is None:
            return None
        keys: set[tuple[str, str]] = set()
        for ctx in self.resolve_contexts(project):
            proj_id = ctx.project_id or ctx.config.project_name
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            for spec in spec_store.list_specs(include_archived=True):
                if matches_owner_text(spec.owner, target_owner):
                    keys.add((proj_id, spec.id.upper()))
        return keys

    def build_overview(
        self,
        *,
        project: str | None,
        contexts: list[WorkspaceContext],
        counts_by_status: dict[str, int],
        needs_you_count: int,
        active_runs_count: int,
        active_lessons_count: int,
    ) -> OverviewResponse:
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
                latest_event_id=self._event_hub.latest_event_id(),
            )

        ws_cfg = load_workspace_config(self._ws_root)
        local_cfg = load_local_overrides(self._ws_root)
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
            project_name=self._ws_root.name or "workspace",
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
            latest_event_id=self._event_hub.latest_event_id(),
        )

    def stream_events(
        self,
        *,
        request: Request,
        since_id: int,
        max_events: int | None,
        project: str | None,
        owner: str | None,
    ) -> StreamingResponse:
        target_project = normalize_filter(project)
        target_owner = normalize_filter(owner)
        if target_project is not None:
            self.resolve_contexts(target_project)

        header_last_id = request.headers.get("last-event-id", "").strip()
        cursor = int(header_last_id) if header_last_id.isdigit() else since_id
        return build_workspace_sse_response(
            request=request,
            event_hub=self._event_hub,
            cursor=cursor,
            max_events=max_events,
            target_project=target_project,
            target_owner=target_owner,
            owner_spec_keys_fn=self._owner_spec_keys,
        )
