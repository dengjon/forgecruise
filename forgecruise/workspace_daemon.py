"""Multi-project workspace daemon delegating scheduling to the unified `ConcurrentScheduler`."""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from forgecruise.config import (
    ENV_HANDOFF_MODE,
    ENV_OWNER,
    ENV_WORKER_ROLE,
    HandoffMode,
    LocalOverridesConfig,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    list_workspace_projects,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
    state_dir_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.factory import (
    build_engine,
    build_event_notifier,
    build_github_token_provider,
    build_webhook_wakeup_server,
)
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import RunRecord
from forgecruise.ports import EventNotifier, NotificationEvent
from forgecruise.repos import RepoManager
from forgecruise.scheduler import (
    ConcurrentScheduler,
    ProcessFileLock,
    ProcessFileLockSet,
    ScheduledProject,
    SchedulerSummary,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore

logger = logging.getLogger(__name__)

EngineFactory = Callable[
    [WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore, RuntimeStore],
    WorkflowEngine,
]

# Backward-compatible alias backed directly by the single DI composition root `factory.py`
build_project_engine = build_engine


class ProjectTickOutcome(BaseModel):
    """Per-project orchestration result produced during one workspace daemon cycle."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    recovered_runs: list[RunRecord] = Field(default_factory=list)
    executed_runs: list[RunRecord] = Field(default_factory=list)
    error: str | None = None


class WorkspaceTickResult(BaseModel):
    """Aggregated orchestration result across all projects in one workspace daemon cycle."""

    model_config = ConfigDict(extra="forbid")

    workspace_root: str
    role: str
    owner: str | None = None
    control_plane_synced: bool = False
    control_plane_error: str | None = None
    skipped: bool = False
    skipped_scope: str | None = None
    skip_reason: str = ""
    projects: list[ProjectTickOutcome] = Field(default_factory=list)
    recovered_runs: list[RunRecord] = Field(default_factory=list)
    executed_runs: list[RunRecord] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


def _normalize_role(
    worker_role: WorkerRole | str | None,
    fallback: WorkerRole,
) -> WorkerRole:
    if worker_role is None:
        return fallback
    if isinstance(worker_role, WorkerRole):
        return worker_role
    return WorkerRole(worker_role.strip().lower())


def _invoke_engine_factory(
    factory: Any,
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    store: RuntimeStore,
    *,
    ensure_repo: bool,
) -> WorkflowEngine:
    try:
        sig = inspect.signature(factory)
        accepts_ensure = "ensure_repo" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_ensure = False

    if accepts_ensure:
        return factory(ctx, spec_store, lesson_store, store, ensure_repo=ensure_repo)  # type: ignore[no-any-return]
    return factory(ctx, spec_store, lesson_store, store)  # type: ignore[no-any-return]


class _WorkspaceNotifier:
    """Route each event once, respecting explicit per-project disables."""

    def __init__(self, default: EventNotifier | None) -> None:
        self.default = default
        self.overrides: dict[str, EventNotifier | None] = {}

    def notify(self, event: NotificationEvent) -> None:
        notifier = self.overrides.get(event.project_id, self.default)
        if notifier is not None:
            notifier.notify(event)

    def close(self, timeout_sec: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_sec
        for notifier in (self.default, *self.overrides.values()):
            if notifier is not None:
                with contextlib.suppress(Exception):
                    notifier.close(timeout_sec=max(0.0, deadline - time.monotonic()))


class WorkspaceDaemon:
    """Thin multi-project coordinator over workspace discovery and `ConcurrentScheduler`."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        engine_factory: Any | None = None,
        ensure_repos: bool = True,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.workspace_root = workspace_root.expanduser().resolve()
        load_workspace_config(self.workspace_root)
        self._engine_factory = engine_factory if engine_factory is not None else build_engine
        self._ensure_repos = ensure_repos
        self._env = env
        self.last_inspect_errors: dict[str, str] = {}

    def _load_workspace_defaults(self) -> WorkspaceConfig:
        return load_workspace_config(self.workspace_root)

    def _effective_global_cap(
        self,
        ws_cfg: WorkspaceConfig,
        local_cfg: LocalOverridesConfig,
    ) -> int:
        raw_local = local_cfg.overrides.get("max_concurrent_runs")
        if raw_local is not None:
            return max(1, int(raw_local))
        return max(1, int(ws_cfg.max_concurrent_runs))

    def _discover_project_contexts(
        self,
    ) -> tuple[list[WorkspaceContext], dict[str, str]]:
        contexts: list[WorkspaceContext] = []
        errors: dict[str, str] = {}
        for proj_id in sorted(list_workspace_projects(self.workspace_root)):
            try:
                ctx = load_workspace_project_context(
                    self.workspace_root,
                    proj_id,
                    env=self._env,
                )
                contexts.append(ctx)
            except Exception as exc:
                errors[proj_id] = str(exc)
        # Include credentials from tracked project configs in every verification sandbox.
        credentials = {
            key for ctx in contexts for key in ctx.config.configured_credential_env_keys()
        }
        for ctx in contexts:
            ctx.workspace_secret_env_keys = tuple(
                sorted(credentials.union(ctx.workspace_secret_env_keys))
            )
        return contexts, errors

    def _build_lock_set(
        self,
        contexts: list[WorkspaceContext],
        *,
        mode: str,
        skip_if_locked: bool = False,
        daemon_nonce: str | None = None,
    ) -> ProcessFileLockSet:
        ws_lock_path = state_dir_path(self.workspace_root) / "scheduler.lock"
        project_locks = [
            (
                ctx.project_id or ctx.config.project_name,
                ctx.state_dir / "orchestrator.lock",
            )
            for ctx in contexts
        ]
        return ProcessFileLockSet(
            workspace_lock_path=ws_lock_path,
            project_lock_paths=project_locks,
            mode=mode,
            skip_if_locked=skip_if_locked,
            daemon_nonce=daemon_nonce,
        )

    def sync_control_plane(
        self,
        contexts: list[WorkspaceContext] | None = None,
    ) -> bool:
        """Sync control-plane specs branch and `fc/state` once per cycle if `git_state` active."""
        ws_cfg = self._load_workspace_defaults()
        local_cfg = load_local_overrides(self.workspace_root)
        handoff_branches: list[str] = []

        source = os.environ if self._env is None else self._env
        mode = source.get(ENV_HANDOFF_MODE, "").strip().lower()
        effective_ws_mode = (
            HandoffMode(mode) if mode else local_cfg.handoff_mode or ws_cfg.handoff_mode
        )
        if mode and effective_ws_mode == HandoffMode.NONE:
            return False
        if effective_ws_mode == HandoffMode.GIT_STATE:
            handoff_branches.append(local_cfg.handoff_branch or ws_cfg.handoff_branch)

        if contexts is not None:
            for ctx in contexts:
                if (
                    ctx.config.handoff_mode == HandoffMode.GIT_STATE
                    and ctx.config.handoff_branch not in handoff_branches
                ):
                    handoff_branches.append(ctx.config.handoff_branch)

        if not handoff_branches:
            return False

        ControlPlaneSyncer(self.workspace_root).sync_specs_branch()
        for branch in handoff_branches:
            GitStateChannel(
                self.workspace_root,
                handoff_branch=branch,
                single_repo=False,
            ).pull()
        return True

    def inspect_pending_work_with_errors(
        self,
        *,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Side-effect-free aggregation returning `(pending_items, per_project_errors)`."""
        contexts, errors = self._discover_project_contexts()
        aggregated: list[dict[str, Any]] = []
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            try:
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
                with RuntimeStore.for_inspection(ctx.runtime_db) as store:
                    engine = _invoke_engine_factory(
                        self._engine_factory,
                        ctx,
                        spec_store,
                        lesson_store,
                        store,
                        ensure_repo=False,
                    )
                    effective_role = _normalize_role(worker_role, ctx.config.worker_role)
                    effective_owner = (
                        owner_filter.strip() or None
                        if owner_filter is not None
                        else ctx.config.owner_filter
                    )
                    items = engine.inspect_pending_work(
                        worker_role=effective_role,
                        owner_filter=effective_owner,
                    )
                    for item in items:
                        enriched = dict(item)
                        enriched["project_id"] = proj_id
                        aggregated.append(enriched)
            except Exception as exc:
                err_msg = str(exc)
                errors[proj_id] = err_msg
                logger.warning(
                    "Failed inspecting pending work for project %s: %s", proj_id, err_msg
                )
        self.last_inspect_errors = dict(errors)
        return aggregated, errors

    def inspect_pending_work(
        self,
        *,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Side-effect-free pending-work aggregation, surfacing errors via `last_inspect_errors`."""
        items, errors = self.inspect_pending_work_with_errors(
            worker_role=worker_role,
            owner_filter=owner_filter,
        )
        if strict and errors:
            joined = "; ".join(f"{pid}: {msg}" for pid, msg in sorted(errors.items()))
            raise RuntimeError(f"Failed to inspect pending work for project(s): {joined}")
        return items

    def reconcile_interrupted_runs(self) -> tuple[list[RunRecord], dict[str, str]]:
        """Reconcile interrupted runs across all projects with per-project error isolation."""
        contexts, errors = self._discover_project_contexts()
        recovered_all: list[RunRecord] = []
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            try:
                lock = ProcessFileLock(
                    ctx.state_dir / "orchestrator.lock",
                    mode="reconcile",
                    skip_if_locked=True,
                    scope=f"project:{proj_id}",
                )
                with lock:
                    if lock.skipped:
                        detail_suffix = f" ({lock.holder_details})" if lock.holder_details else ""
                        errors[proj_id] = (
                            f"Another ForgeCruise orchestrator is already running for "
                            f"project:{proj_id} (lock: {lock.lock_path}{detail_suffix})."
                        )
                        continue
                    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
                    with RuntimeStore(ctx.runtime_db) as store:
                        engine = _invoke_engine_factory(
                            self._engine_factory,
                            ctx,
                            spec_store,
                            lesson_store,
                            store,
                            ensure_repo=False,
                        )
                        recovered = engine.reconcile_interrupted_runs()
                        for run in recovered:
                            recovered_all.append(run.model_copy(update={"project_id": proj_id}))
            except Exception as exc:
                errors[proj_id] = str(exc)
        return recovered_all, errors

    def _resolve_workspace_default_role(
        self,
        ws_cfg: WorkspaceConfig,
        local_cfg: LocalOverridesConfig,
        worker_role: WorkerRole | str | None,
    ) -> WorkerRole:
        if worker_role is not None:
            return _normalize_role(worker_role, ws_cfg.worker_role)
        source_env = os.environ if self._env is None else self._env
        raw_env = source_env.get(ENV_WORKER_ROLE, "").strip().lower()
        if raw_env:
            try:
                return WorkerRole(raw_env)
            except ValueError:
                pass
        if local_cfg.worker_role is not None:
            return local_cfg.worker_role
        return ws_cfg.worker_role

    def _open_scheduled_projects(
        self,
        contexts: list[WorkspaceContext],
        *,
        worker_role: WorkerRole | str | None,
        owner_filter: str | None,
        errors: dict[str, str],
    ) -> tuple[list[ScheduledProject], list[RuntimeStore]]:
        scheduled: list[ScheduledProject] = []
        opened_stores: list[RuntimeStore] = []
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            if proj_id in errors:
                continue
            store: RuntimeStore | None = None
            try:
                if self._ensure_repos and ctx.is_managed_checkout:
                    token_provider = build_github_token_provider(ctx.config)
                    RepoManager(
                        token_provider=token_provider,
                        host_auth=ctx.config.host_auth,
                    ).ensure_ready(
                        ctx,
                        fetch=True,
                        run_setup=False,
                        run_setup_on_clone=True,
                    )
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
                store = RuntimeStore(ctx.runtime_db)
                engine = _invoke_engine_factory(
                    self._engine_factory,
                    ctx,
                    spec_store,
                    lesson_store,
                    store,
                    ensure_repo=False,
                )
                proj_role = _normalize_role(worker_role, ctx.config.worker_role)
                proj_owner = (
                    owner_filter.strip() or None
                    if owner_filter is not None
                    else ctx.config.owner_filter
                )
                opened_stores.append(store)
                scheduled.append(
                    ScheduledProject(
                        project_id=proj_id,
                        engine=engine,
                        worker_role=proj_role,
                        owner_filter=proj_owner,
                        max_concurrent_runs=ctx.config.max_concurrent_runs,
                    )
                )
            except Exception as exc:
                err_msg = str(exc)
                errors[proj_id] = err_msg
                if store is not None:
                    with contextlib.suppress(Exception):
                        store.append_event(
                            "daemon.error",
                            f"Workspace daemon error for project {proj_id}: {err_msg}",
                        )
                    with contextlib.suppress(Exception):
                        store.close()
                else:
                    with (
                        contextlib.suppress(Exception),
                        RuntimeStore(ctx.runtime_db) as err_store,
                    ):
                        err_store.append_event(
                            "daemon.error",
                            f"Workspace daemon error for project {proj_id}: {err_msg}",
                        )
        return scheduled, opened_stores

    def tick(
        self,
        *,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
        reconcile: bool = False,
        start_index: int = 0,
        skip_if_locked: bool = False,
    ) -> WorkspaceTickResult:
        """Execute one unified `ConcurrentScheduler` cycle across all workspace projects."""
        ws_cfg = self._load_workspace_defaults()
        local_cfg = load_local_overrides(self.workspace_root)
        contexts, errors = self._discover_project_contexts()

        effective_ws_role = self._resolve_workspace_default_role(ws_cfg, local_cfg, worker_role)
        source_env = os.environ if self._env is None else self._env
        normalized_owner = (
            owner_filter.strip() or None
            if owner_filter is not None
            else (
                source_env.get(ENV_OWNER, "").strip()
                or local_cfg.owner_filter
                or ws_cfg.owner_filter
            )
        )
        global_cap = self._effective_global_cap(ws_cfg, local_cfg)

        lock_set = self._build_lock_set(
            contexts, mode="workspace_tick", skip_if_locked=skip_if_locked
        )
        lock_set.acquire()
        if lock_set.skipped:
            return WorkspaceTickResult(
                workspace_root=str(self.workspace_root),
                role=effective_ws_role.value,
                owner=normalized_owner,
                skipped=True,
                skipped_scope=lock_set.blocked_scope,
                skip_reason=(
                    f"Skipped workspace tick because {lock_set.blocked_scope} is locked"
                    + (f" ({lock_set.holder_details})" if lock_set.holder_details else "")
                ),
            )

        opened_stores: list[RuntimeStore] = []
        control_plane_synced = False
        control_plane_error: str | None = None
        recovered_by_project: dict[str, list[RunRecord]] = {}
        all_recovered: list[RunRecord] = []
        executed_by_project: dict[str, list[RunRecord]] = {}
        all_executed: list[RunRecord] = []

        try:
            try:
                control_plane_synced = self.sync_control_plane(contexts)
            except Exception as exc:
                control_plane_error = str(exc)

            scheduled, opened_stores = self._open_scheduled_projects(
                contexts,
                worker_role=worker_role,
                owner_filter=owner_filter,
                errors=errors,
            )

            if reconcile:
                for proj in scheduled:
                    try:
                        recovered = proj.engine.reconcile_interrupted_runs()
                        for run in recovered:
                            tagged = run.model_copy(update={"project_id": proj.project_id})
                            all_recovered.append(tagged)
                            recovered_by_project.setdefault(proj.project_id, []).append(tagged)
                    except Exception as exc:
                        errors.setdefault(proj.project_id, str(exc))

            if scheduled:
                scheduler = ConcurrentScheduler(
                    projects=scheduled,
                    global_max_concurrent_runs=global_cap,
                    interval=0.05,
                    start_index=start_index,
                )
                summary = scheduler.run_forever(
                    max_cycles=1,
                    drain=False,
                    wait_in_flight_on_max_cycles=True,
                )
                for proj_id, err_msg in summary.project_errors.items():
                    errors.setdefault(proj_id, err_msg)
                for run in scheduler.completed_runs:
                    all_executed.append(run)
                    if run.project_id:
                        executed_by_project.setdefault(run.project_id, []).append(run)
        finally:
            # Strict teardown: workers already joined -> close all SQLite stores -> release locks
            for store in opened_stores:
                with contextlib.suppress(Exception):
                    store.close()
            lock_set.release()

        outcomes: list[ProjectTickOutcome] = []
        seen_ids: set[str] = set()
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            seen_ids.add(proj_id)
            outcomes.append(
                ProjectTickOutcome(
                    project_id=proj_id,
                    recovered_runs=recovered_by_project.get(proj_id, []),
                    executed_runs=executed_by_project.get(proj_id, []),
                    error=errors.get(proj_id),
                )
            )
        for failed_id, err_msg in errors.items():
            if failed_id not in seen_ids:
                outcomes.append(
                    ProjectTickOutcome(
                        project_id=failed_id,
                        recovered_runs=recovered_by_project.get(failed_id, []),
                        error=err_msg,
                    )
                )

        return WorkspaceTickResult(
            workspace_root=str(self.workspace_root),
            role=effective_ws_role.value,
            owner=normalized_owner,
            control_plane_synced=control_plane_synced,
            control_plane_error=control_plane_error,
            projects=outcomes,
            recovered_runs=all_recovered,
            executed_runs=all_executed,
            errors=errors,
        )

    def run_forever(
        self,
        *,
        interval: float = 5.0,
        max_cycles: int | None = None,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
        reconcile: bool = True,
        skip_if_locked: bool = False,
        on_run_complete: Callable[[RunRecord], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_project_error: Callable[[str, str], None] | None = None,
        on_draining: Callable[[int, float], None] | None = None,
        on_scheduler_ready: Callable[[ConcurrentScheduler], None] | None = None,
        stop_event: threading.Event | None = None,
        force_stop_event: threading.Event | None = None,
        webhook_listen: str | None = None,
        notifier: EventNotifier | None = None,
    ) -> tuple[SchedulerSummary, bool, str]:
        """Run persistent multi-project orchestration on ONE unified `ConcurrentScheduler`.

        Returns `(summary, skipped, skip_reason)`.
        """
        ws_cfg = self._load_workspace_defaults()
        local_cfg = load_local_overrides(self.workspace_root)
        contexts, errors = self._discover_project_contexts()
        expected = os.environ.get("FORGECRUISE_EXPECTED_PROJECTS")
        if expected is not None and (
            errors
            or sorted(ctx.project_id for ctx in contexts if ctx.project_id) != json.loads(expected)
        ):
            raise RuntimeError("Daemon project inventory differs from the upgrade fence")
        global_cap = self._effective_global_cap(ws_cfg, local_cfg)

        daemon_nonce = secrets.token_hex(16)
        ws_state_dir = state_dir_path(self.workspace_root)
        ws_state_dir.mkdir(parents=True, exist_ok=True)

        # Validate webhook_trigger config & runtime secret fail-closed BEFORE acquiring locks.
        webhook_server = build_webhook_wakeup_server(
            local_cfg.resolve_webhook_trigger(),
            listen_override=webhook_listen,
            env=self._env,
        )

        secret_env_keys: list[str] = list(local_cfg.configured_secret_env_keys())
        for ctx in contexts:
            for key in ctx.config.configured_credential_env_keys():
                if key not in secret_env_keys:
                    secret_env_keys.append(key)

        resolved_notifier = notifier
        if resolved_notifier is None:
            default = build_event_notifier(
                local_cfg.notifications,
                cwd=ws_state_dir,
                orca_config=local_cfg.resolve_orca(ws_cfg.defaults.orca),
                extra_forbidden_env_keys=secret_env_keys,
                env=self._env,
            )

            router = _WorkspaceNotifier(default)
            try:
                for ctx in contexts:
                    pid = ctx.project_id or ctx.config.project_name
                    if "notifications" in (local_cfg.project_override(pid) or {}):
                        router.overrides[pid] = build_event_notifier(
                            ctx.config.notifications,
                            cwd=ctx.state_dir,
                            orca_config=ctx.config.orca,
                            extra_forbidden_env_keys=secret_env_keys,
                            env=self._env,
                        )
            except BaseException:
                router.close()
                raise
            if default is not None or any(router.overrides.values()):
                resolved_notifier = router

        lock_set = self._build_lock_set(
            contexts,
            mode="workspace_daemon",
            skip_if_locked=skip_if_locked,
            daemon_nonce=daemon_nonce,
        )
        try:
            lock_set.acquire()
        except BaseException:
            if resolved_notifier is not None and notifier is None:
                with contextlib.suppress(Exception):
                    resolved_notifier.close(timeout_sec=5.0)
            raise
        if lock_set.skipped:
            if resolved_notifier is not None and notifier is None:
                with contextlib.suppress(Exception):
                    resolved_notifier.close(timeout_sec=5.0)
            reason = f"Skipped workspace daemon because {lock_set.blocked_scope} is locked" + (
                f" ({lock_set.holder_details})" if lock_set.holder_details else ""
            )
            return SchedulerSummary(), True, reason

        opened_stores: list[RuntimeStore] = []
        scheduler_started = False
        try:
            scheduled, opened_stores = self._open_scheduled_projects(
                contexts,
                worker_role=worker_role,
                owner_filter=owner_filter,
                errors=errors,
            )
            for proj_id, err_msg in errors.items():
                if on_project_error is not None:
                    with contextlib.suppress(Exception):
                        on_project_error(proj_id, err_msg)

            if reconcile:
                with contextlib.suppress(Exception):
                    self.sync_control_plane(contexts)
                for proj in scheduled:
                    try:
                        proj.engine.reconcile_interrupted_runs()
                    except Exception as exc:
                        errors.setdefault(proj.project_id, str(exc))
                        if on_project_error is not None:
                            with contextlib.suppress(Exception):
                                on_project_error(proj.project_id, str(exc))

            ctx_by_project_id = {
                (ctx.project_id or ctx.config.project_name): ctx for ctx in contexts
            }

            def _fetch_all(project_ids: frozenset[str] | None = None) -> None:
                target_contexts = (
                    contexts
                    if project_ids is None
                    else [
                        ctx
                        for ctx in contexts
                        if (ctx.project_id or ctx.config.project_name) in project_ids
                    ]
                )
                try:
                    self.sync_control_plane(target_contexts)
                except Exception as exc:
                    logger.warning("Control plane sync failed: %s", exc)
                    if on_error is not None:
                        with contextlib.suppress(Exception):
                            on_error(str(exc))
                if project_ids is None:
                    active = {project.project_id for project in scheduled}
                    for key, missing in ctx_by_project_id.items():
                        if key in active:
                            continue
                        retry_errors: dict[str, str] = {}
                        recovered, stores = self._open_scheduled_projects(
                            [missing],
                            worker_role=worker_role,
                            owner_filter=owner_filter,
                            errors=retry_errors,
                        )
                        if not recovered:
                            errors.update(retry_errors)
                            continue
                        project = recovered[0]
                        try:
                            if reconcile:
                                project.engine.reconcile_interrupted_runs()
                        except Exception as exc:
                            stores[0].close()
                            errors[key] = str(exc)
                            continue
                        scheduler.register_recovered_project(project)
                        scheduled.append(project)
                        opened_stores.extend(stores)
                        errors.pop(key, None)
                target_projects = (
                    scheduled
                    if project_ids is None
                    else [proj for proj in scheduled if proj.project_id in project_ids]
                )
                for proj in target_projects:
                    ctx = ctx_by_project_id.get(proj.project_id)
                    if self._ensure_repos and ctx is not None and ctx.is_managed_checkout:
                        try:
                            token_provider = build_github_token_provider(ctx.config)
                            RepoManager(
                                token_provider=token_provider,
                                host_auth=ctx.config.host_auth,
                                repo_locks=proj.engine.repo_locks,
                            ).ensure_ready(ctx, fetch=True, run_setup=False)
                        except Exception as exc:
                            err_msg = (
                                f"Failed fetching managed checkout for {proj.project_id}: {exc}"
                            )
                            logger.warning(err_msg)
                            with contextlib.suppress(Exception):
                                proj.engine.store.append_event("daemon.error", err_msg)
                            if on_project_error is not None:
                                with contextlib.suppress(Exception):
                                    on_project_error(proj.project_id, err_msg)
                            continue
                    elif proj.engine.runtime.handoff_enabled():
                        with contextlib.suppress(Exception):
                            proj.engine._fetch_target_origin()

            scheduler = ConcurrentScheduler(
                projects=scheduled,
                global_max_concurrent_runs=global_cap,
                interval=interval,
                fetch_fn=_fetch_all,
                fetch_projects_fn=_fetch_all,
                on_run_complete=on_run_complete,
                on_error=on_error,
                on_project_error=on_project_error,
                on_draining=on_draining,
                stop_event=stop_event,
                force_stop_event=force_stop_event,
                managed_stores=opened_stores,
                managed_lock=lock_set,
                daemon_nonce=daemon_nonce,
                daemon_mode="workspace_daemon",
                state_path=ws_state_dir / "daemon_state.json",
                receipt_path=ws_state_dir / "daemon_receipt.json",
                state_dir=ws_state_dir,
                notifier=resolved_notifier,
                webhook_server=webhook_server,
            )
            if on_scheduler_ready is not None:
                on_scheduler_ready(scheduler)
            scheduler_started = True
            summary = scheduler.run_forever(
                max_cycles=max_cycles,
                drain=False,
                wait_in_flight_on_max_cycles=True,
            )
            for proj_id, err_msg in errors.items():
                summary.project_errors.setdefault(proj_id, err_msg)
            return summary, False, ""
        except BaseException:
            if not scheduler_started and resolved_notifier is not None and notifier is None:
                with contextlib.suppress(Exception):
                    resolved_notifier.close(timeout_sec=5.0)
            for store in opened_stores:
                with contextlib.suppress(Exception):
                    store.close()
            lock_set.release()
            raise
