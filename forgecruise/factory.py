"""Single DI composition root (`EngineFactory`) for CLI, Scheduler, Daemon, and API."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from forgecruise.ade.orca import (
    OrcaAgentRunner,
    OrcaCLIClient,
    OrcaWorktreeObserver,
    OrcaWorktreeSandbox,
)
from forgecruise.config import (
    NOTIFICATION_EVENT_TYPES,
    CommandSinkConfig,
    ConfigError,
    HandoffMode,
    HostKind,
    NotificationConfig,
    OrcaBotSinkConfig,
    OrcaConfig,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    VerifyExecutorMode,
    WebhookSinkConfig,
    WebhookTriggerConfig,
    WorkspaceContext,
    WorkspaceMode,
    resolve_research_docs_paths,
    validate_orca_surface_compatibility,
)
from forgecruise.detect import RunnerCapabilities
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._helpers import (
    default_headless_review_kind,
    resolve_stage_runner_config,
)
from forgecruise.engine.research_lane import ResearchPathsContext
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import GitHostError, GitHubAppTokenProvider, GitHubCLIAdapter
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import ReasoningEffort, SpecContract
from forgecruise.notifications import (
    CommandSink,
    CompositeEventNotifier,
    NotificationSink,
    OrcaBotSink,
    SinkRegistration,
    WebhookSink,
)
from forgecruise.ports import (
    AgentRunner,
    GitHostAdapter,
    ResearchBackend,
    WorkspaceSandbox,
    WorktreeObserver,
)
from forgecruise.repos import RepoManager
from forgecruise.research.adapters import (
    REGISTERED_ADAPTER_KINDS,
    create_registered_research_adapter,
)
from forgecruise.research.audit import ReplayEvaluationPlan
from forgecruise.research.exchange import (
    DEFAULT_MAX_JSON_BYTES,
    ExchangeError,
    _open_regular_file_nofollow_bounded,
    parse_untrusted_json_bytes,
)
from forgecruise.research.models import DiscoveryTask
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.verify_executors import (
    DockerExecVerifyExecutor,
    DockerRunVerifyExecutor,
    HostVerifyExecutor,
    VerifyExecutor,
)
from forgecruise.webhook import WebhookWakeupHint, WebhookWakeupServer, parse_webhook_listen
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox


def build_github_token_provider(cfg: ProjectConfig) -> GitHubAppTokenProvider | None:
    """Construct a `GitHubAppTokenProvider` when GitHub App credentials are configured."""
    if cfg.host == HostKind.GITHUB and cfg.github_app is not None:
        return GitHubAppTokenProvider(cfg.github_app)
    return None


def build_verify_executor(ctx: WorkspaceContext) -> VerifyExecutor:
    """Construct the configured `VerifyExecutor`, failing closed on unimplemented modes."""
    exec_cfg = ctx.config.verify_executor
    if exec_cfg.mode == VerifyExecutorMode.HOST:
        return HostVerifyExecutor(exec_cfg)
    if exec_cfg.mode == VerifyExecutorMode.DOCKER_RUN:
        return DockerRunVerifyExecutor(
            exec_cfg,
            state_dir=ctx.state_dir,
            verify_cache_dir=ctx.config.verify_cache_dir,
            prepend_worktree_pythonpath=ctx.config.prepend_worktree_pythonpath,
        )
    if exec_cfg.mode == VerifyExecutorMode.DOCKER_EXEC:
        return DockerExecVerifyExecutor(
            exec_cfg,
            prepend_worktree_pythonpath=ctx.config.prepend_worktree_pythonpath,
        )
    raise ConfigError(f"Unsupported verify_executor.mode: {exec_cfg.mode!r}")


def build_sandbox(
    ctx: WorkspaceContext,
    *,
    author_name: str | None = None,
    author_email: str | None = None,
    repo_locks: GitRepoLocks | None = None,
    verify_semaphore: threading.Semaphore | None = None,
) -> WorkspaceSandbox:
    """Construct configured `WorkspaceSandbox` (`git` or `orca`) with locks & semaphores."""
    cfg = ctx.config
    verify_executor = build_verify_executor(ctx)
    verify_scratch_root = ctx.resolved_verify_scratch_root
    verify_forbidden_keys = tuple(
        dict.fromkeys((*cfg.configured_credential_env_keys(), *ctx.workspace_secret_env_keys))
    )
    resolved_author_name = (
        author_name
        or (cfg.github_app.bot_name if cfg.github_app else None)
        or (cfg.host_auth.bot_name if cfg.host_auth and cfg.host_auth.bot_name else None)
        or "ForgeCruise Agent"
    )
    resolved_author_email = (
        author_email
        or (cfg.github_app.bot_email if cfg.github_app else None)
        or (cfg.host_auth.bot_email if cfg.host_auth and cfg.host_auth.bot_email else None)
        or "agent@forgecruise.local"
    )
    if cfg.sandbox == SandboxKind.ORCA:
        orca_sandbox = OrcaWorktreeSandbox(
            ctx.target_repo,
            protected_paths=cfg.protected_paths,
            boundary_policy=cfg.boundary_policy,
            orca_config=cfg.orca,
            worktrees_root=ctx.worktrees_dir,
            state_dir=ctx.state_dir,
            verify_scratch_root=verify_scratch_root,
            verify_executor=verify_executor,
            project_id=ctx.project_id,
            include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
            prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
            verify_timeout_sec=cfg.verify_timeout_sec,
            verify_idle_timeout_sec=cfg.verify_idle_timeout_sec,
            verify_env_allowlist=cfg.verify_env_allowlist,
            verify_env_passthrough=cfg.verify_env_passthrough,
            verify_env_forbidden_keys=verify_forbidden_keys,
            verify_proxy_url=cfg.verify_proxy_url,
            verify_cache_dir=cfg.verify_cache_dir,
            verify_transient_retries=cfg.verify_transient_retries,
            verify_total_budget_sec=cfg.verify_total_budget_sec,
            submodules=cfg.submodules,
            submodule_mirrors=cfg.submodule_mirrors,
            author_name=resolved_author_name,
            author_email=resolved_author_email,
        )
        if repo_locks is not None:
            orca_sandbox.repo_locks = repo_locks
        if verify_semaphore is not None:
            orca_sandbox.verify_semaphore = verify_semaphore
        return orca_sandbox

    return GitWorktreeSandbox(
        ctx.target_repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
        worktrees_root=ctx.worktrees_dir,
        state_dir=ctx.state_dir,
        verify_scratch_root=verify_scratch_root,
        verify_executor=verify_executor,
        project_id=ctx.project_id,
        include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
        verify_timeout_sec=cfg.verify_timeout_sec,
        verify_idle_timeout_sec=cfg.verify_idle_timeout_sec,
        verify_env_allowlist=cfg.verify_env_allowlist,
        verify_env_passthrough=cfg.verify_env_passthrough,
        verify_env_forbidden_keys=verify_forbidden_keys,
        verify_proxy_url=cfg.verify_proxy_url,
        verify_cache_dir=cfg.verify_cache_dir,
        verify_transient_retries=cfg.verify_transient_retries,
        verify_total_budget_sec=cfg.verify_total_budget_sec,
        submodules=cfg.submodules,
        submodule_mirrors=cfg.submodule_mirrors,
        author_name=resolved_author_name,
        author_email=resolved_author_email,
        repo_locks=repo_locks,
        verify_semaphore=verify_semaphore,
    )


def _default_headless_review_kind(cfg: ProjectConfig) -> RunnerKind:
    """Resolve a headless `RunnerKind` paired with `coding_runner: orca` (never `orca`)."""
    return default_headless_review_kind(cfg)


def build_worktree_observer(sandbox: WorkspaceSandbox) -> WorktreeObserver | None:
    """Construct the optional `WorktreeObserver` matching `sandbox`."""
    if isinstance(sandbox, OrcaWorktreeSandbox):
        return OrcaWorktreeObserver(sandbox, client=sandbox.client)
    return None


def build_runner(
    runner_kind: RunnerKind,
    *,
    model: str | None = None,
    effort: ReasoningEffort | None = None,
    coding_timeout_sec: int | None = None,
    review_timeout_sec: int | None = None,
    agent_idle_timeout_sec: int | None = None,
    orca_config: OrcaConfig | None = None,
    sandbox: WorkspaceSandbox | None = None,
    capabilities: RunnerCapabilities | None = None,
    explicit_consent: bool = True,
    allow_shell_inspection: bool = True,
) -> AgentRunner:
    """Construct an `AgentRunner` wired with unified runner-agnostic `(model, effort)`.

    Never falls back implicitly to `MockRunner` or switches providers silently, and
    gates auto-approving providers (`antigravity`) behind `explicit_consent`.
    """
    requested_kind = (
        runner_kind.value if isinstance(runner_kind, RunnerKind) else str(runner_kind).strip()
    )
    if capabilities is not None:
        cap_runner = capabilities.runner.strip().lower()
        if cap_runner == "agy":
            cap_runner = RunnerKind.ANTIGRAVITY.value
        if cap_runner != requested_kind.lower():
            raise ConfigError(
                f"Runner capability mismatch: requested {requested_kind!r} "
                f"but capabilities belong to {capabilities.runner!r}"
            )

    if runner_kind == RunnerKind.ORCA:
        resolved_orca = orca_config or OrcaConfig()
        if resolved_orca.surface == "terminal":
            raise ConfigError(
                "Invalid runner configuration: `runner: orca` / `converge_runner: orca` cannot "
                "be combined with `orca.surface: terminal`. OrcaAgentRunner requires "
                "`orca.surface: chat` (or use `sandbox: orca` with a headless coding runner "
                "such as `antigravity` or `codex`)."
            )
        return OrcaAgentRunner(
            orca_config=resolved_orca,
            model=model,
            effort=effort,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
            sandbox=sandbox if isinstance(sandbox, OrcaWorktreeSandbox) else None,
        )
    if runner_kind == RunnerKind.ANTIGRAVITY:
        if not explicit_consent:
            raise ConfigError(
                "Runner 'antigravity' requires explicit user consent because it uses "
                "non-interactive auto-approval (`--dangerously-skip-permissions`)."
            )
        return AntigravityRunner(
            model=model,
            effort=effort,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
            agent_idle_timeout_sec=agent_idle_timeout_sec,
            capabilities=capabilities,
            allow_shell_inspection=allow_shell_inspection,
        )
    if runner_kind == RunnerKind.CODEX:
        if (
            capabilities is not None
            and capabilities.requires_explicit_consent
            and not explicit_consent
        ):
            raise ConfigError(f"Runner {requested_kind!r} requires explicit user consent.")
        return CodexRunner(
            model=model,
            effort=effort,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
            agent_idle_timeout_sec=agent_idle_timeout_sec,
            capabilities=capabilities,
            allow_shell_inspection=allow_shell_inspection,
        )
    if runner_kind == RunnerKind.MOCK:
        return MockRunner()
    raise ConfigError(
        f"Unsupported runner kind {runner_kind!r}; refusing implicit fallback to mock "
        "or another provider."
    )


def _configured_bot_identities(cfg: ProjectConfig) -> tuple[str, ...]:
    """Collect configured bot names from `host_auth` and `github_app`."""
    names: list[str] = []
    if cfg.host_auth and cfg.host_auth.bot_name:
        names.append(cfg.host_auth.bot_name)
    if cfg.github_app and cfg.github_app.bot_name:
        names.append(cfg.github_app.bot_name)
    return tuple(names)


def build_host(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    token_provider: GitHubAppTokenProvider | None = None,
    repo_locks: GitRepoLocks | None = None,
) -> GitHostAdapter:
    """Construct the configured `GitHostAdapter` (`local`, `github`, `gitlab`, `bitbucket`)."""
    cfg = ctx.config
    bot_identities = _configured_bot_identities(cfg)
    ignored_pending_status_contexts: tuple[str, ...] = (
        (cfg.commit_status_context,) if cfg.publish_commit_status else ()
    )
    if cfg.host == HostKind.GITHUB:
        resolved_provider = (
            token_provider if token_provider is not None else build_github_token_provider(cfg)
        )
        return GitHubCLIAdapter(
            ctx.target_repo,
            token_provider=resolved_provider,
            repo_locks=repo_locks,
            approval_policy=cfg.approval_policy,
            bot_identities=bot_identities,
            ignored_pending_status_contexts=ignored_pending_status_contexts,
        )
    if cfg.host == HostKind.GITLAB:
        return GitLabAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
            repo_locks=repo_locks,
            approval_policy=cfg.approval_policy,
            bot_identities=bot_identities,
            ignored_pending_status_contexts=ignored_pending_status_contexts,
        )
    if cfg.host == HostKind.BITBUCKET:
        return BitbucketAdapter(
            ctx.target_repo,
            host_auth=cfg.host_auth,
            repo_url=cfg.repo_url,
            repo_locks=repo_locks,
            approval_policy=cfg.approval_policy,
            bot_identities=bot_identities,
            ignored_pending_status_contexts=ignored_pending_status_contexts,
        )
    if cfg.host == HostKind.LOCAL:
        return LocalGitAdapter(
            ctx.target_repo,
            store,
            repo_locks=repo_locks,
            ignored_pending_status_contexts=ignored_pending_status_contexts,
        )
    raise GitHostError(
        f"Host adapter for {cfg.host.value!r} is not yet implemented in this engine version."
    )


def _build_stage_runner(
    *,
    stage_kind: RunnerKind | None,
    base_kind: RunnerKind,
    stage_model: str | None,
    stage_effort: ReasoningEffort | None,
    base_model: str | None,
    base_effort: ReasoningEffort | None,
    cfg: ProjectConfig,
    sandbox: WorkspaceSandbox,
    allow_orca_fallback: bool,
) -> AgentRunner | None:
    if stage_kind == RunnerKind.ORCA and not allow_orca_fallback:
        raise ConfigError("Orca cannot perform independent review")
    if stage_kind is not None:
        same_kind = stage_kind == base_kind
        return build_runner(
            stage_kind,
            model=stage_model or (base_model if same_kind else None),
            effort=stage_effort or (base_effort if same_kind else None),
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    model_differs = bool(stage_model and stage_model != base_model)
    effort_differs = stage_effort is not None and stage_effort != base_effort
    if (model_differs or effort_differs) and (allow_orca_fallback or base_kind != RunnerKind.ORCA):
        return build_runner(
            base_kind,
            model=stage_model or base_model,
            effort=stage_effort if stage_effort is not None else base_effort,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    return None


def build_council_member_runners(cfg: ProjectConfig) -> list[AgentRunner] | None:
    """Build independent runner instances per configured `review_policy.council.members` entry."""
    members = cfg.review_policy.council.members
    if not members:
        return None
    runners: list[AgentRunner] = []
    for member in members:
        if member.runner not in (RunnerKind.ANTIGRAVITY, RunnerKind.CODEX):
            raise ConfigError(
                f"Invalid Council member runner {member.runner.value!r}: "
                "Council requires headless `antigravity` or `codex`."
            )
        runners.append(
            build_runner(
                member.runner,
                model=member.model,
                effort=member.effort,
                review_timeout_sec=cfg.review_timeout_sec,
                agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            )
        )
    return runners


def build_research_paths(ctx: WorkspaceContext) -> ResearchPathsContext | None:
    """Resolve `ResearchPathsContext` from `WorkspaceContext` (zero `cwd` fallback)."""
    try:
        docs = resolve_research_docs_paths(ctx)
    except ConfigError:
        if ctx.config.research_policy.enabled:
            raise
        return None
    return ResearchPathsContext(
        specs_root=ctx.specs_root,
        state_dir=ctx.state_dir,
        experiments_docs_dir=docs.experiments_dir,
        adr_docs_dir=docs.adr_dir,
        lessons_dir=ctx.lessons_dir,
    )


REGISTERED_RESEARCH_BACKENDS: tuple[str, ...] = REGISTERED_ADAPTER_KINDS


def load_research_plan(state_dir: Path, spec: SpecContract) -> ReplayEvaluationPlan | None:
    """Resolve only controller-owned, content-addressed plans, never a worker path."""
    if spec.research is None or isinstance(spec.research.task, DiscoveryTask):
        return None
    digest = spec.research.task.evaluation_plan_sha
    path = state_dir / "research" / "plans" / f"{digest}.json"
    try:
        raw = _open_regular_file_nofollow_bounded(path, max_bytes=DEFAULT_MAX_JSON_BYTES)
        parse_untrusted_json_bytes(raw)
        plan = TypeAdapter(ReplayEvaluationPlan).validate_json(raw, strict=True)
        if plan.scenarios and plan.compute_seal_sha() == digest:
            return plan
    except (OSError, ExchangeError, ValueError):
        pass
    return None


def build_research_backend_factory(
    ctx: WorkspaceContext,
    *,
    store: RuntimeStore | None = None,
    verify_executor: VerifyExecutor | None = None,
    expected_policy_shas: Mapping[str, str] | None = None,
) -> Callable[[str], ResearchBackend]:
    """Resolve registered research adapters from `local.yaml` bindings with paired isolation.

    Supports `local_process`, `container`, `autoresearch`, `openevolve`, `shinkaevolve`,
    and `discovery`, validating `allowed_backends`, `backend_bindings`, optional
    `expected_policy_shas`, and paired search + replay isolation before dispatch.
    """
    policy = ctx.config.research_policy
    state_root = ctx.state_dir / "research" / "adapters"
    resolved_verify_executor = (
        verify_executor if verify_executor is not None else build_verify_executor(ctx)
    )

    def _create(backend_name: str) -> ResearchBackend:
        expected_sha = (
            expected_policy_shas.get(backend_name) if expected_policy_shas is not None else None
        )
        return create_registered_research_adapter(
            backend_name=backend_name,
            policy=policy,
            state_root=state_root,
            forbidden_host_roots=(
                ctx.control_root,
                ctx.workspace_root,
                ctx.target_repo,
                ctx.state_dir,
                ctx.worktrees_dir,
            ),
            store=store,
            verify_executor=resolved_verify_executor,
            docker_bin=ctx.config.verify_executor.docker_bin,
            expected_policy_sha=expected_sha,
        )

    return _create


def build_engine(
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore | None = None,
    lesson_store: FilesystemLessonStore | None = None,
    store: RuntimeStore | None = None,
    *,
    ensure_repo: bool = False,
    repo_locks: GitRepoLocks | None = None,
    verify_semaphore: threading.Semaphore | None = None,
    agent_call_semaphore: threading.Semaphore | None = None,
) -> WorkflowEngine:
    """Single composition root wiring locks, semaphores, runners, host, and `WorkflowEngine`."""
    if store is None:
        raise ValueError("RuntimeStore `store` is required to construct WorkflowEngine")
    cfg = ctx.config
    validate_orca_surface_compatibility(cfg, source="effective project configuration")
    resolved_spec_store = spec_store or FilesystemSpecStore(
        ctx.specs_root, repo_root=ctx.control_root
    )
    resolved_lesson_store = lesson_store or FilesystemLessonStore(
        ctx.lessons_dir, tx_dir=ctx.state_dir
    )
    token_provider = build_github_token_provider(cfg)
    resolved_locks = repo_locks if repo_locks is not None else GitRepoLocks()
    resolved_verify_sem = (
        verify_semaphore
        if verify_semaphore is not None
        else (
            threading.Semaphore(cfg.max_concurrent_verify)
            if cfg.max_concurrent_verify is not None
            else None
        )
    )
    resolved_agent_sem = (
        agent_call_semaphore
        if agent_call_semaphore is not None
        else (
            threading.Semaphore(cfg.max_concurrent_agent_calls)
            if cfg.max_concurrent_agent_calls is not None
            else None
        )
    )

    if ensure_repo and ctx.is_managed_checkout:
        RepoManager(
            token_provider=token_provider,
            host_auth=cfg.host_auth,
            repo_locks=resolved_locks,
        ).ensure_ready(ctx, fetch=True, run_setup=False, run_setup_on_clone=True)

    sandbox = build_sandbox(ctx, repo_locks=resolved_locks, verify_semaphore=resolved_verify_sem)
    worktree_observer = build_worktree_observer(sandbox)
    coding_kind, coding_model, coding_effort, _ = resolve_stage_runner_config(
        cfg, "coding", execution_stage="dispatch"
    )
    runner = build_runner(
        coding_kind,
        model=coding_model,
        effort=coding_effort,
        coding_timeout_sec=cfg.coding_timeout_sec,
        review_timeout_sec=cfg.review_timeout_sec,
        agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
        orca_config=cfg.orca,
        sandbox=sandbox,
    )
    rev_kind, rev_model, rev_effort, _ = resolve_stage_runner_config(
        cfg, "review", execution_stage="dispatch"
    )
    review_runner: AgentRunner | None = None
    if rev_kind == RunnerKind.ORCA:
        raise ConfigError("Orca cannot perform independent review")
    if (
        cfg.review_runner is not None
        or cfg.runner == RunnerKind.ORCA
        or rev_kind != coding_kind
        or rev_model != coding_model
        or rev_effort != coding_effort
    ):
        review_runner = build_runner(
            rev_kind,
            model=rev_model,
            effort=rev_effort,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )

    conv_kind, conv_model, conv_effort, _ = resolve_stage_runner_config(
        cfg, "converge", execution_stage="converge"
    )
    converge_runner: AgentRunner | None = None
    if (
        cfg.converge_runner is not None
        or conv_kind != coding_kind
        or conv_model != coding_model
        or conv_effort != coding_effort
    ):
        converge_runner = build_runner(
            conv_kind,
            model=conv_model,
            effort=conv_effort,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    if isinstance(converge_runner, OrcaAgentRunner) and review_runner is None:
        review_runner = runner

    review_policy = cfg.review_policy
    ver_kind, ver_model, ver_effort, _ = resolve_stage_runner_config(
        cfg, "skeptic_verifier", execution_stage="dispatch"
    )
    if ver_kind == RunnerKind.ORCA:
        raise ConfigError("Orca cannot perform skeptic verification")
    skeptic_verifier_runner: AgentRunner | None = None
    if (
        review_policy.skeptic_verifier_runner is not None
        or ver_kind != rev_kind
        or ver_model != rev_model
        or ver_effort != rev_effort
    ):
        skeptic_verifier_runner = build_runner(
            ver_kind,
            model=ver_model,
            effort=ver_effort,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            agent_idle_timeout_sec=cfg.agent_idle_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )

    council_member_runners = build_council_member_runners(cfg)

    handoff_channel: GitStateChannel | None = None
    control_plane_syncer: ControlPlaneSyncer | None = None
    if cfg.handoff_mode == HandoffMode.GIT_STATE:
        handoff_channel = GitStateChannel(
            ctx.workspace_root,
            handoff_branch=cfg.handoff_branch,
            single_repo=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        )
        control_plane_syncer = ControlPlaneSyncer(ctx.workspace_root, specs_root=ctx.specs_root)

    host = build_host(ctx, store, token_provider=token_provider, repo_locks=resolved_locks)
    injector = LessonInjector(resolved_lesson_store, policy=cfg.lesson_policy)
    research_paths = build_research_paths(ctx)
    research_backend_factory = build_research_backend_factory(
        ctx,
        store=store,
        verify_executor=getattr(sandbox, "verify_executor", None),
    )
    return WorkflowEngine(
        repo_root=ctx.target_repo,
        config=cfg,
        spec_store=resolved_spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=injector.select_for_coding,
        cli_project_flag=ctx.cli_project_flag,
        skeptic_verifier_runner=skeptic_verifier_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        council_member_runners=council_member_runners,
        handoff_channel=handoff_channel,
        control_plane_syncer=control_plane_syncer,
        project_id=ctx.project_id or cfg.project_name,
        repo_locks=resolved_locks,
        agent_call_semaphore=resolved_agent_sem,
        worktree_observer=worktree_observer,
        research_paths=research_paths,
        backend_factory=research_backend_factory,
        evaluation_plan_resolver=lambda spec: load_research_plan(ctx.state_dir, spec),
    )


def build_event_notifier(
    config: NotificationConfig | None,
    *,
    cwd: Path,
    orca_config: OrcaConfig | None = None,
    extra_forbidden_env_keys: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> CompositeEventNotifier | None:
    """Construct a daemon-owned `CompositeEventNotifier` from machine-local `NotificationConfig`."""
    if config is None or not config.enabled or not config.sinks:
        return None

    source_env = os.environ if env is None else env
    forbidden_keys: list[str] = [
        k.strip() for k in extra_forbidden_env_keys if isinstance(k, str) and k.strip()
    ]
    for sink_cfg in config.sinks:
        if (
            isinstance(sink_cfg, WebhookSinkConfig)
            and sink_cfg.secret_env
            and sink_cfg.secret_env not in forbidden_keys
        ):
            forbidden_keys.append(sink_cfg.secret_env)

    secret_values: list[str] = []
    for key in forbidden_keys:
        raw_val = source_env.get(key, "").strip()
        if raw_val and raw_val not in secret_values:
            secret_values.append(raw_val)

    default_events = (
        frozenset(config.events) if config.events is not None else NOTIFICATION_EVENT_TYPES
    )
    registrations: list[SinkRegistration] = []
    for sink_cfg in config.sinks:
        allowed = frozenset(sink_cfg.events) if sink_cfg.events is not None else default_events
        dedupe_window = (
            int(sink_cfg.dedupe_window_sec)
            if sink_cfg.dedupe_window_sec is not None
            else int(config.dedupe_window_sec)
        )
        sink: NotificationSink
        if isinstance(sink_cfg, WebhookSinkConfig):
            sink = WebhookSink(sink_cfg, env=env)
        elif isinstance(sink_cfg, CommandSinkConfig):
            sink = CommandSink(
                sink_cfg,
                cwd=cwd,
                extra_forbidden_env_keys=forbidden_keys,
                base_env=env,
            )
        elif isinstance(sink_cfg, OrcaBotSinkConfig):
            resolved_cli_bin = sink_cfg.cli_bin or (orca_config.cli_bin if orca_config else None)
            resolved_env = sink_cfg.environment or (
                orca_config.environment if orca_config else None
            )
            client = OrcaCLIClient(
                cli_bin=resolved_cli_bin,
                environment=resolved_env,
                base_env=env,
                command_timeout_sec=max(5, int(sink_cfg.timeout_sec)),
            )
            sink = OrcaBotSink(sink_cfg, client=client)
        else:  # pragma: no cover - exhaustive discriminated union
            raise ConfigError(f"Unsupported notification sink config: {type(sink_cfg).__name__}")
        registrations.append(
            SinkRegistration(
                sink=sink,
                allowed_events=allowed,
                dedupe_window_sec=dedupe_window,
            )
        )

    return CompositeEventNotifier(registrations, secret_values=secret_values)


def build_webhook_wakeup_server(
    config: WebhookTriggerConfig | None,
    *,
    on_wakeup: Callable[[], None] | None = None,
    on_wakeup_hints: Callable[[frozenset[WebhookWakeupHint] | None], None] | None = None,
    listen_override: str | None = None,
    env: Mapping[str, str] | None = None,
) -> WebhookWakeupServer | None:
    """Validate runtime secret fail-closed and construct an unstarted `WebhookWakeupServer`."""
    effective: WebhookTriggerConfig | None = config
    if listen_override is not None:
        host, port = parse_webhook_listen(listen_override)
        if config is None:
            raise ConfigError(
                "`--webhook-listen` requires `webhook_trigger` (`provider` and `secret_env`) "
                "configured in `.forgecruise/local.yaml`."
            )
        merged = {
            **config.model_dump(mode="python"),
            "enabled": True,
            "bind_host": host,
            "bind_port": port,
        }
        try:
            effective = WebhookTriggerConfig.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(f"Invalid `webhook_trigger` configuration: {exc}") from exc

    if effective is None or not effective.enabled:
        return None
    secret = effective.resolve_secret(env=env)
    return WebhookWakeupServer(
        effective,
        secret=secret,
        on_wakeup=on_wakeup,
        on_wakeup_hints=on_wakeup_hints,
    )


class EngineFactory:
    """Namespace facade exposing ForgeCruise DI builder functions."""

    build_github_token_provider = staticmethod(build_github_token_provider)
    build_verify_executor = staticmethod(build_verify_executor)
    build_sandbox = staticmethod(build_sandbox)
    build_worktree_observer = staticmethod(build_worktree_observer)
    build_runner = staticmethod(build_runner)
    build_council_member_runners = staticmethod(build_council_member_runners)
    build_host = staticmethod(build_host)
    build_research_paths = staticmethod(build_research_paths)
    build_research_backend_factory = staticmethod(build_research_backend_factory)
    build_engine = staticmethod(build_engine)
    build_event_notifier = staticmethod(build_event_notifier)
    build_webhook_wakeup_server = staticmethod(build_webhook_wakeup_server)
