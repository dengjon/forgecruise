"""Multi-project workspace daemon orchestrating all registered projects with isolated state."""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from forgecruise.config import (
    ENV_OWNER,
    ENV_WORKER_ROLE,
    HandoffMode,
    HostKind,
    LocalOverridesConfig,
    ProjectConfig,
    RunnerKind,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    list_workspace_projects,
    load_local_overrides,
    load_workspace_config,
    load_workspace_project_context,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import GitHostError, GitHubAppTokenProvider, GitHubCLIAdapter
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import RunPhase, RunRecord, RunStage
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.repos import RepoManager
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox

EngineFactory = Callable[
    [WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore, RuntimeStore],
    WorkflowEngine,
]

_MERGE_ONLY_ACTIONS: frozenset[str] = frozenset({"record_external_merge", "complete_merge"})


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
    projects: list[ProjectTickOutcome] = Field(default_factory=list)
    recovered_runs: list[RunRecord] = Field(default_factory=list)
    executed_runs: list[RunRecord] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


def _build_default_sandbox(ctx: WorkspaceContext) -> WorkspaceSandbox:
    cfg = ctx.config
    resolved_author_name = (
        (cfg.github_app.bot_name if cfg.github_app else None)
        or (cfg.host_auth.bot_name if cfg.host_auth and cfg.host_auth.bot_name else None)
        or "ForgeCruise Agent"
    )
    resolved_author_email = (
        (cfg.github_app.bot_email if cfg.github_app else None)
        or (cfg.host_auth.bot_email if cfg.host_auth and cfg.host_auth.bot_email else None)
        or "agent@forgecruise.local"
    )
    return GitWorktreeSandbox(
        ctx.target_repo,
        protected_paths=cfg.protected_paths,
        worktrees_root=ctx.worktrees_dir,
        state_dir=ctx.state_dir,
        project_id=ctx.project_id,
        include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
        author_name=resolved_author_name,
        author_email=resolved_author_email,
    )


def _build_default_runner(
    runner_kind: RunnerKind,
    *,
    antigravity_model: str | None = None,
    coding_timeout_sec: int | None = None,
    review_timeout_sec: int | None = None,
) -> AgentRunner:
    if runner_kind == RunnerKind.ANTIGRAVITY:
        return AntigravityRunner(
            model=antigravity_model,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
        )
    if runner_kind == RunnerKind.CODEX:
        return CodexRunner(
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
        )
    return MockRunner()


def _build_github_token_provider(cfg: ProjectConfig) -> GitHubAppTokenProvider | None:
    if cfg.host == HostKind.GITHUB and cfg.github_app:
        return GitHubAppTokenProvider(cfg.github_app)
    return None


def _build_default_host(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    token_provider: GitHubAppTokenProvider | None = None,
) -> GitHostAdapter:
    cfg = ctx.config
    if cfg.host == HostKind.GITHUB:
        resolved_provider = (
            token_provider if token_provider is not None else _build_github_token_provider(cfg)
        )
        return GitHubCLIAdapter(ctx.target_repo, token_provider=resolved_provider)
    if cfg.host == HostKind.GITLAB:
        return GitLabAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
        )
    if cfg.host == HostKind.BITBUCKET:
        return BitbucketAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
        )
    if cfg.host == HostKind.LOCAL:
        return LocalGitAdapter(ctx.target_repo, store)
    raise GitHostError(
        f"Host adapter for {cfg.host.value!r} is not yet implemented in this engine version."
    )


def build_project_engine(
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    store: RuntimeStore,
    *,
    ensure_repo: bool = False,
) -> WorkflowEngine:
    """Default engine factory constructing a per-project `WorkflowEngine`."""
    cfg = ctx.config
    token_provider = _build_github_token_provider(cfg)

    if ensure_repo and ctx.is_managed_checkout:
        RepoManager(token_provider=token_provider, host_auth=cfg.host_auth).ensure_ready(
            ctx,
            fetch=True,
            run_setup=False,
            run_setup_on_clone=True,
        )

    sandbox = _build_default_sandbox(ctx)
    runner = _build_default_runner(
        cfg.runner,
        antigravity_model=cfg.antigravity_model,
        coding_timeout_sec=cfg.coding_timeout_sec,
        review_timeout_sec=cfg.review_timeout_sec,
    )

    converge_runner: AgentRunner | None = None
    if cfg.converge_runner is not None:
        converge_runner = _build_default_runner(
            cfg.converge_runner,
            antigravity_model=cfg.converge_antigravity_model or cfg.antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )
    elif (
        cfg.converge_antigravity_model
        and cfg.converge_antigravity_model != cfg.antigravity_model
        and cfg.runner == RunnerKind.ANTIGRAVITY
    ):
        converge_runner = _build_default_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=cfg.converge_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    skeptic_verifier_runner: AgentRunner | None = None
    review_policy = cfg.review_policy
    if review_policy.skeptic_verifier_runner is not None:
        skeptic_verifier_runner = _build_default_runner(
            review_policy.skeptic_verifier_runner,
            antigravity_model=(
                review_policy.skeptic_verifier_antigravity_model or cfg.antigravity_model
            ),
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )
    elif review_policy.skeptic_verifier_antigravity_model and cfg.runner == RunnerKind.ANTIGRAVITY:
        skeptic_verifier_runner = _build_default_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=review_policy.skeptic_verifier_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    handoff_channel: GitStateChannel | None = None
    control_plane_syncer: ControlPlaneSyncer | None = None
    if cfg.handoff_mode == HandoffMode.GIT_STATE:
        handoff_channel = GitStateChannel(
            ctx.workspace_root,
            handoff_branch=cfg.handoff_branch,
            single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        )
        control_plane_syncer = ControlPlaneSyncer(
            ctx.workspace_root,
            specs_root=ctx.specs_root,
        )

    host = _build_default_host(ctx, store, token_provider=token_provider)
    injector = LessonInjector(lesson_store)
    return WorkflowEngine(
        repo_root=ctx.target_repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=injector.select_for_coding,
        cli_project_flag=ctx.cli_project_flag,
        skeptic_verifier_runner=skeptic_verifier_runner,
        converge_runner=converge_runner,
        handoff_channel=handoff_channel,
        control_plane_syncer=control_plane_syncer,
        project_id=ctx.project_id or cfg.project_name,
    )


def _count_active_runs(store: RuntimeStore) -> int:
    transient = [phase for phase in RunPhase if phase.is_transient]
    return len(
        [
            run
            for run in store.list_runs(phases=transient)
            if not (run.stage == RunStage.DISPATCH and run.finished_at is not None)
        ]
    )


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


class WorkspaceDaemon:
    """Multi-project coordinator ticking all projects in `.forgecruise/workspace.yaml`."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        engine_factory: Any | None = None,
        ensure_repos: bool = True,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.workspace_root = workspace_root.expanduser().resolve()
        # Validate workspace config early so misconfigured roots fail fast
        load_workspace_config(self.workspace_root)
        self._engine_factory = (
            engine_factory if engine_factory is not None else build_project_engine
        )
        self._ensure_repos = ensure_repos
        self._env = env

    def _load_workspace_defaults(self) -> WorkspaceConfig:
        return load_workspace_config(self.workspace_root)

    def _discover_project_contexts(
        self,
    ) -> tuple[list[WorkspaceContext], dict[str, str]]:
        contexts: list[WorkspaceContext] = []
        errors: dict[str, str] = {}
        for proj_id in list_workspace_projects(self.workspace_root):
            try:
                ctx = load_workspace_project_context(
                    self.workspace_root,
                    proj_id,
                    env=self._env,
                )
                contexts.append(ctx)
            except Exception as exc:
                errors[proj_id] = str(exc)
        return contexts, errors

    def sync_control_plane(
        self,
        contexts: list[WorkspaceContext] | None = None,
    ) -> bool:
        """Sync control-plane `main` and `fc/state` once per cycle when `git_state` is enabled."""
        ws_cfg = self._load_workspace_defaults()
        local_cfg = load_local_overrides(self.workspace_root)
        handoff_branches: list[str] = []

        effective_ws_mode = local_cfg.handoff_mode or ws_cfg.handoff_mode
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

    def inspect_pending_work(
        self,
        *,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
    ) -> list[dict[str, Any]]:
        """Side-effect-free aggregation of `inspect_pending_work()` across all projects."""
        contexts, _errors = self._discover_project_contexts()
        aggregated: list[dict[str, Any]] = []
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            try:
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                lesson_store = FilesystemLessonStore(ctx.lessons_dir)
                with RuntimeStore(ctx.runtime_db) as store:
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
            except Exception:
                continue
        return aggregated

    def reconcile_interrupted_runs(self) -> tuple[list[RunRecord], dict[str, str]]:
        """Reconcile interrupted runs across all projects with per-project error isolation."""
        contexts, errors = self._discover_project_contexts()
        recovered_all: list[RunRecord] = []
        for ctx in contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            try:
                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                lesson_store = FilesystemLessonStore(ctx.lessons_dir)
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

    def tick(
        self,
        *,
        worker_role: WorkerRole | str | None = None,
        owner_filter: str | None = None,
        reconcile: bool = False,
        start_index: int = 0,
    ) -> WorkspaceTickResult:
        """Execute one isolated multi-project cycle respecting global and per-project caps."""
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

        # 1. Sync Spec control-plane `main` and `fc/state` once per cycle
        control_plane_synced = False
        control_plane_error: str | None = None
        try:
            control_plane_synced = self.sync_control_plane(contexts)
        except Exception as exc:
            control_plane_error = str(exc)

        # Rotate start order for multi-cycle fairness while keeping cycle 0 deterministic
        if contexts and start_index > 0:
            offset = start_index % len(contexts)
            ordered_contexts = [*contexts[offset:], *contexts[:offset]]
        else:
            ordered_contexts = list(contexts)

        # 1.5 Optional startup reconciliation before measuring active concurrency slots
        recovered_by_project: dict[str, list[RunRecord]] = {}
        all_recovered: list[RunRecord] = []
        if reconcile:
            recovered_list, rec_errors = self.reconcile_interrupted_runs()
            for run in recovered_list:
                all_recovered.append(run)
                if run.project_id:
                    recovered_by_project.setdefault(run.project_id, []).append(run)
            for proj_id, err_msg in rec_errors.items():
                errors.setdefault(proj_id, err_msg)

        # 2. Measure current active runs across all projects for global concurrency cap
        active_by_project: dict[str, int] = {}
        total_active = 0
        for ctx in ordered_contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            if proj_id in errors:
                active_by_project[proj_id] = 0
                continue
            try:
                with RuntimeStore(ctx.runtime_db) as store:
                    active_cnt = _count_active_runs(store)
                    active_by_project[proj_id] = active_cnt
                    total_active += active_cnt
            except Exception as exc:
                errors[proj_id] = str(exc)
                active_by_project[proj_id] = 0

        remaining_global_slots = max(0, ws_cfg.max_concurrent_runs - total_active)

        outcomes: list[ProjectTickOutcome] = []
        all_executed: list[RunRecord] = []

        # Record any projects that failed during config discovery
        for failed_id, err_msg in list(errors.items()):
            if all((c.project_id or c.config.project_name) != failed_id for c in ordered_contexts):
                outcomes.append(
                    ProjectTickOutcome(
                        project_id=failed_id,
                        recovered_runs=recovered_by_project.get(failed_id, []),
                        error=err_msg,
                    )
                )

        for ctx in ordered_contexts:
            proj_id = ctx.project_id or ctx.config.project_name
            proj_recovered = list(recovered_by_project.get(proj_id, []))
            if proj_id in errors:
                outcomes.append(
                    ProjectTickOutcome(
                        project_id=proj_id,
                        recovered_runs=proj_recovered,
                        error=errors[proj_id],
                    )
                )
                continue

            proj_executed: list[RunRecord] = []
            proj_error: str | None = None

            try:
                if self._ensure_repos and ctx.is_managed_checkout:
                    token_provider = _build_github_token_provider(ctx.config)
                    RepoManager(
                        token_provider=token_provider,
                        host_auth=ctx.config.host_auth,
                    ).ensure_ready(
                        ctx,
                        fetch=True,
                        run_setup=False,
                        run_setup_on_clone=True,
                    )

                proj_active = active_by_project.get(proj_id, 0)
                proj_available = max(0, ctx.config.max_concurrent_runs - proj_active)
                allowed_new_runs = min(proj_available, remaining_global_slots)

                spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
                lesson_store = FilesystemLessonStore(ctx.lessons_dir)

                with RuntimeStore(ctx.runtime_db) as store:
                    pre_existing_run_ids = {run.id for run in store.list_runs()}

                    # Clamp per-project concurrency budget to remaining global workspace budget
                    effective_ctx = ctx
                    if allowed_new_runs > 0 or proj_active > 0:
                        capped_limit = max(1, proj_active + allowed_new_runs)
                        if capped_limit != ctx.config.max_concurrent_runs:
                            effective_ctx = ctx.model_copy(
                                update={
                                    "config": ctx.config.model_copy(
                                        update={"max_concurrent_runs": capped_limit}
                                    )
                                }
                            )

                    engine = _invoke_engine_factory(
                        self._engine_factory,
                        effective_ctx,
                        spec_store,
                        lesson_store,
                        store,
                        ensure_repo=False,
                    )

                    proj_role = _normalize_role(worker_role, effective_ctx.config.worker_role)
                    proj_owner = (
                        owner_filter.strip() or None
                        if owner_filter is not None
                        else effective_ctx.config.owner_filter
                    )

                    # Suppress duplicate per-project control-plane pulls when already synced
                    restored_sync = None
                    if control_plane_synced and type(engine) is WorkflowEngine:
                        restored_sync = engine.sync_control_plane
                        engine.sync_control_plane = lambda: None  # type: ignore[method-assign]

                    try:
                        if allowed_new_runs > 0:
                            executed = engine.tick(
                                worker_role=proj_role,
                                owner_filter=proj_owner,
                            )
                        else:
                            # Global/project budget exhausted: allow merge completions only
                            executed = []
                            pending_items = engine.inspect_pending_work(
                                worker_role=proj_role,
                                owner_filter=proj_owner,
                            )
                            for item in pending_items:
                                if item.get("action") in _MERGE_ONLY_ACTIONS:
                                    executed.extend(
                                        engine.tick(
                                            spec_id=str(item["spec_id"]),
                                            worker_role=proj_role,
                                            owner_filter=proj_owner,
                                        )
                                    )
                    finally:
                        if restored_sync is not None:
                            engine.sync_control_plane = restored_sync  # type: ignore[method-assign]

                    slot_consuming = 0
                    for run in executed:
                        tagged = run.model_copy(update={"project_id": proj_id})
                        proj_executed.append(tagged)
                        all_executed.append(tagged)
                        if run.id not in pre_existing_run_ids:
                            slot_consuming += 1

                    remaining_global_slots = max(0, remaining_global_slots - slot_consuming)
            except Exception as exc:
                proj_error = str(exc)
                errors[proj_id] = proj_error
                try:
                    with RuntimeStore(ctx.runtime_db) as err_store:
                        err_store.append_event(
                            "daemon.error",
                            f"Workspace daemon error for project {proj_id}: {proj_error}",
                        )
                except Exception:
                    pass

            outcomes.append(
                ProjectTickOutcome(
                    project_id=proj_id,
                    recovered_runs=proj_recovered,
                    executed_runs=proj_executed,
                    error=proj_error,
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
