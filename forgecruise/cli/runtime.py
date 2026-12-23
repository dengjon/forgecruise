"""Shared CLI runtime factories, context resolution, output helpers, and monkeypatch resolvers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, cast

import typer
import uvicorn
from pydantic import ValidationError
from rich.console import Console

from forgecruise.ade.orca import (
    OrcaAgentRunner,
    OrcaCLIClient,
    OrcaWorktreeSandbox,
)
from forgecruise.config import (
    ENV_OWNER,
    ENV_WORKER_ROLE,
    ConfigError,
    GitHubAppConfig,
    HandoffMode,
    HostKind,
    LocalOverridesConfig,
    OrcaConfig,
    ProjectConfig,
    RunnerKind,
    SandboxKind,
    WorkerRole,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    find_workspace_root,
    load_local_overrides,
    load_workspace_config,
    read_default_workspace_hint,
    resolve_workspace,
    workspace_config_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import GitHostError, GitHubAppTokenProvider, GitHubCLIAdapter
from forgecruise.hosts.gitlab import GitLabAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.ports import AgentRunner, GitHostAdapter, WorkspaceSandbox
from forgecruise.repos import RepoManager
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner
from forgecruise.runners.mock import MockRunner
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox

console = Console()
err_console = Console(stderr=True)

RepoPathOpt = Annotated[
    Path | None,
    typer.Option("--path", help="Target repository or multi-project workspace directory."),
]
ProjectOpt = Annotated[
    str | None,
    typer.Option("--project", "-p", help="Project ID inside a multi-project workspace."),
]
TargetRepoOpt = Annotated[
    Path | None,
    typer.Option("--repo", help="Override target Git repository path for this invocation."),
]
JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Emit deterministic machine-readable JSON output."),
]


def _resolve_main_attr[T](name: str, default: T) -> T:
    """Resolve monkeypatch-hooked attributes from `forgecruise.cli.main` if loaded."""
    main_mod = sys.modules.get("forgecruise.cli.main")
    if main_mod is not None and hasattr(main_mod, name):
        return cast(T, getattr(main_mod, name))
    return default


def resolve_build_engine() -> Callable[..., WorkflowEngine]:
    """Return active `_build_engine` factory (honoring tests patching `forgecruise.cli.main`)."""
    return _resolve_main_attr("_build_engine", _build_engine)


def resolve_github_token_provider_cls() -> type[GitHubAppTokenProvider]:
    """Return active `GitHubAppTokenProvider` class (honoring test monkeypatches)."""
    return _resolve_main_attr("GitHubAppTokenProvider", GitHubAppTokenProvider)


def resolve_orca_cli_client_cls() -> type[OrcaCLIClient]:
    """Return active `OrcaCLIClient` class (honoring test monkeypatches)."""
    return _resolve_main_attr("OrcaCLIClient", OrcaCLIClient)


def resolve_uvicorn() -> Any:
    """Return active `uvicorn` module (honoring test monkeypatches)."""
    return _resolve_main_attr("uvicorn", uvicorn)


def _emit_json(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _fail(message: str, *, json_mode: bool, exit_code: int = 1) -> None:
    if json_mode:
        _emit_json({"ok": False, "error": message, "exit_code": exit_code})
    else:
        err_console.print(f"[bold red]Error:[/bold red] {message}")
    raise typer.Exit(code=exit_code)


def _resolve_workspace_root_for_hub(path: Path | None, *, json_mode: bool) -> Path:
    explicit = path is not None
    start = (path or Path(".")).expanduser().resolve()
    ws_root = find_workspace_root(start)
    if ws_root is None and not explicit:
        hint = read_default_workspace_hint()
        if hint is not None and workspace_config_path(hint).is_file():
            ws_root = hint
    if ws_root is None:
        _fail(
            f"No multi-project workspace found at {start}. Run `forgecruise workspace init` first.",
            json_mode=json_mode,
            exit_code=2,
        )
        raise AssertionError("unreachable")
    return ws_root


def _load_workspace(
    repo_path: Path | None,
    *,
    project: str | None = None,
    repo_override: Path | None = None,
    json_mode: bool,
) -> tuple[WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore]:
    try:
        ctx = resolve_workspace(
            repo_path or Path("."),
            project=project,
            repo_override=repo_override,
            explicit_path=(repo_path is not None),
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    return ctx, spec_store, lesson_store


class VerifyStage(StrEnum):
    """Execution stage selector for `forgecruise verify`."""

    DISPATCH = "dispatch"
    CONVERGE = "converge"


def _build_sandbox(
    ctx: WorkspaceContext,
    *,
    author_name: str | None = None,
    author_email: str | None = None,
    repo_locks: GitRepoLocks | None = None,
    verify_semaphore: threading.Semaphore | None = None,
) -> WorkspaceSandbox:
    cfg = ctx.config
    resolved_author_name = (
        author_name
        or (cfg.github_app.bot_name if cfg.github_app else None)
        or (cfg.host_auth.bot_name if cfg.host_auth and cfg.host_auth.bot_name else None)
        or "ForgeCruise Agent"
    )
    resolved_author_email = (
        author_email
        or (cfg.github_app.bot_email if cfg.github_app and cfg.github_app.bot_email else None)
        or (cfg.host_auth.bot_email if cfg.host_auth and cfg.host_auth.bot_email else None)
        or "agent@forgecruise.local"
    )
    if cfg.sandbox == SandboxKind.ORCA:
        orca_sandbox = OrcaWorktreeSandbox(
            ctx.target_repo,
            protected_paths=cfg.protected_paths,
            orca_config=cfg.orca,
            worktrees_root=ctx.worktrees_dir,
            state_dir=ctx.state_dir,
            project_id=ctx.project_id,
            include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
            prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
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
        worktrees_root=ctx.worktrees_dir,
        state_dir=ctx.state_dir,
        project_id=ctx.project_id,
        include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
        prepend_worktree_pythonpath=cfg.prepend_worktree_pythonpath,
        author_name=resolved_author_name,
        author_email=resolved_author_email,
        repo_locks=repo_locks,
        verify_semaphore=verify_semaphore,
    )


def _build_runner(
    runner_kind: RunnerKind,
    *,
    antigravity_model: str | None = None,
    coding_timeout_sec: int | None = None,
    review_timeout_sec: int | None = None,
    orca_config: OrcaConfig | None = None,
    sandbox: WorkspaceSandbox | None = None,
) -> AgentRunner:
    if runner_kind == RunnerKind.ORCA:
        return OrcaAgentRunner(
            orca_config=orca_config,
            coding_timeout_sec=coding_timeout_sec,
            review_timeout_sec=review_timeout_sec,
            sandbox=sandbox if isinstance(sandbox, OrcaWorktreeSandbox) else None,
        )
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
        return resolve_github_token_provider_cls()(cfg.github_app)
    return None


def _build_host(
    ctx: WorkspaceContext,
    store: RuntimeStore,
    *,
    token_provider: GitHubAppTokenProvider | None = None,
    repo_locks: GitRepoLocks | None = None,
) -> GitHostAdapter:
    cfg = ctx.config
    if cfg.host == HostKind.GITHUB:
        resolved_provider = (
            token_provider if token_provider is not None else _build_github_token_provider(cfg)
        )
        return GitHubCLIAdapter(
            ctx.target_repo,
            token_provider=resolved_provider,
            repo_locks=repo_locks,
        )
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
        return LocalGitAdapter(ctx.target_repo, store, repo_locks=repo_locks)
    raise GitHostError(
        f"Host adapter for {cfg.host.value!r} is not yet implemented in this engine version."
    )


def _build_engine(
    ctx: WorkspaceContext,
    spec_store: FilesystemSpecStore,
    lesson_store: FilesystemLessonStore,
    store: RuntimeStore,
    *,
    ensure_repo: bool = False,
) -> WorkflowEngine:
    cfg = ctx.config
    token_provider = _build_github_token_provider(cfg)
    repo_locks = GitRepoLocks()
    verify_semaphore = (
        threading.Semaphore(cfg.max_concurrent_verify)
        if cfg.max_concurrent_verify is not None
        else None
    )
    agent_call_semaphore = (
        threading.Semaphore(cfg.max_concurrent_agent_calls)
        if cfg.max_concurrent_agent_calls is not None
        else None
    )

    if ensure_repo and ctx.is_managed_checkout:
        RepoManager(
            token_provider=token_provider,
            host_auth=cfg.host_auth,
            repo_locks=repo_locks,
        ).ensure_ready(
            ctx,
            fetch=True,
            run_setup=False,
            run_setup_on_clone=True,
        )

    sandbox = _build_sandbox(
        ctx,
        repo_locks=repo_locks,
        verify_semaphore=verify_semaphore,
    )
    runner = _build_runner(
        cfg.runner,
        antigravity_model=cfg.antigravity_model,
        coding_timeout_sec=cfg.coding_timeout_sec,
        review_timeout_sec=cfg.review_timeout_sec,
        orca_config=cfg.orca,
        sandbox=sandbox,
    )

    review_runner: AgentRunner | None = None
    if cfg.review_runner is not None:
        review_runner = _build_runner(
            cfg.review_runner,
            antigravity_model=cfg.review_antigravity_model or cfg.antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif (
        cfg.review_antigravity_model
        and cfg.review_antigravity_model != cfg.antigravity_model
        and cfg.runner == RunnerKind.ANTIGRAVITY
    ):
        review_runner = _build_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=cfg.review_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    converge_runner: AgentRunner | None = None
    if cfg.converge_runner is not None:
        converge_runner = _build_runner(
            cfg.converge_runner,
            antigravity_model=cfg.converge_antigravity_model or cfg.antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif (
        cfg.converge_antigravity_model
        and cfg.converge_antigravity_model != cfg.antigravity_model
        and cfg.runner == RunnerKind.ANTIGRAVITY
    ):
        converge_runner = _build_runner(
            RunnerKind.ANTIGRAVITY,
            antigravity_model=cfg.converge_antigravity_model,
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
        )

    skeptic_verifier_runner: AgentRunner | None = None
    review_policy = cfg.review_policy
    if review_policy.skeptic_verifier_runner is not None:
        skeptic_verifier_runner = _build_runner(
            review_policy.skeptic_verifier_runner,
            antigravity_model=(
                review_policy.skeptic_verifier_antigravity_model or cfg.antigravity_model
            ),
            coding_timeout_sec=cfg.coding_timeout_sec,
            review_timeout_sec=cfg.review_timeout_sec,
            orca_config=cfg.orca,
            sandbox=sandbox,
        )
    elif review_policy.skeptic_verifier_antigravity_model and cfg.runner == RunnerKind.ANTIGRAVITY:
        skeptic_verifier_runner = _build_runner(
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

    host = _build_host(ctx, store, token_provider=token_provider, repo_locks=repo_locks)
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
        review_runner=review_runner,
        converge_runner=converge_runner,
        handoff_channel=handoff_channel,
        control_plane_syncer=control_plane_syncer,
        project_id=ctx.project_id or cfg.project_name,
        repo_locks=repo_locks,
        agent_call_semaphore=agent_call_semaphore,
    )


def _ensure_gitignore_lines(repo_root: Path, required_lines: list[str]) -> None:
    gitignore = repo_root / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.is_file() else []
    existing_set = {line.strip() for line in existing}
    additions = [line for line in required_lines if line not in existing_set]
    if not additions:
        return
    if existing and existing[-1].strip():
        existing.append("")
    existing.extend(additions)
    gitignore.write_text("\n".join(existing).rstrip() + "\n", encoding="utf-8")


def _format_key_path_for_config(raw_path: Path, resolved_path: Path) -> str:
    raw_text = str(raw_path)
    if raw_text.startswith("~"):
        return raw_text
    return str(resolved_path)


def _merge_github_app_config(
    existing: GitHubAppConfig | None,
    *,
    app_id: int | None,
    installation_id: int | None,
    bot_name: str | None,
    bot_email: str | None,
    private_key_path: str | None,
    json_mode: bool,
) -> GitHubAppConfig | None:
    has_any = any(
        val is not None for val in (app_id, installation_id, bot_name, bot_email, private_key_path)
    )
    if not has_any:
        return existing

    if existing is None:
        if app_id is None or installation_id is None:
            _fail(
                "Provide both `--app-id` and `--installation-id` when configuring "
                "`github_app` for the first time.",
                json_mode=json_mode,
                exit_code=1,
            )
            raise AssertionError("unreachable")
        payload: dict[str, Any] = {
            "app_id": app_id,
            "installation_id": installation_id,
        }
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()
    else:
        payload = existing.model_dump(mode="python")
        if app_id is not None:
            payload["app_id"] = app_id
        if installation_id is not None:
            payload["installation_id"] = installation_id
        if bot_name is not None:
            payload["bot_name"] = bot_name.strip()
        if bot_email is not None:
            payload["bot_email"] = bot_email.strip() or None
        if private_key_path is not None:
            payload["private_key_path"] = private_key_path.strip()

    try:
        return GitHubAppConfig.model_validate(payload)
    except ValidationError as exc:
        _fail(f"Invalid `github_app` configuration: {exc}", json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc


def _git_config_user_name(search_dirs: list[Path]) -> str | None:
    """Read `git config --get user.name` without running Git hooks."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd: Path | None = None
    for candidate in search_dirs:
        if candidate.is_dir():
            cwd = candidate
            break
    proc = subprocess.run(
        [git_bin, "-c", "core.hooksPath=/dev/null", "config", "--get", "user.name"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _resolve_current_owner(ctx: WorkspaceContext) -> str | None:
    """Resolve current engineer handle from `FORGECRUISE_OWNER`, config, or `git user.name`."""
    env_owner = os.environ.get(ENV_OWNER, "").strip()
    if env_owner:
        return env_owner
    if ctx.config.owner_filter:
        return ctx.config.owner_filter
    return _git_config_user_name([ctx.target_repo, ctx.workspace_root, Path.cwd()])


def _resolve_owner_option(
    ctx: WorkspaceContext,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            resolved = _resolve_current_owner(ctx)
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return ctx.config.owner_filter


def _resolve_workspace_banner_role(
    ws_cfg: WorkspaceConfig,
    local_cfg: LocalOverridesConfig,
    cli_role: WorkerRole | None,
) -> WorkerRole:
    """Resolve effective workspace default role for startup banner display."""
    if cli_role is not None:
        return cli_role
    raw_env = os.environ.get(ENV_WORKER_ROLE, "").strip().lower()
    if raw_env:
        try:
            return WorkerRole(raw_env)
        except ValueError as exc:
            valid = ", ".join(item.value for item in WorkerRole)
            raise ConfigError(
                f"Invalid {ENV_WORKER_ROLE}={raw_env!r}; expected one of: {valid}"
            ) from exc
    if local_cfg.worker_role is not None:
        return local_cfg.worker_role
    return ws_cfg.worker_role


def _resolve_workspace_owner_option(
    ws_root: Path,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            env_owner = os.environ.get(ENV_OWNER, "").strip()
            if env_owner:
                return env_owner
            ws_cfg = load_workspace_config(ws_root)
            local_cfg = load_local_overrides(ws_root)
            configured = local_cfg.owner_filter or ws_cfg.owner_filter
            if configured:
                return configured
            resolved = _git_config_user_name([ws_root, Path.cwd()])
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return None
