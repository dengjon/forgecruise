"""Project, workspace, local override models and canonical path helpers."""

from __future__ import annotations

import fnmatch
import socket
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from forgecruise.config.types import (
    GitHubAppConfig,
    HandoffMode,
    HostAuthConfig,
    HostKind,
    MergeFreshnessPolicy,
    OrcaConfig,
    PathOverlapPolicy,
    PrCreationMode,
    ReviewPolicyConfig,
    RunnerKind,
    SandboxKind,
    SpecIdStrategy,
    WorkerRole,
    WorkspaceMode,
    _normalize_rel_prefix,
    validate_project_id,
)
from forgecruise.models import DispatchMode, MergeStrategy


class ProjectConfig(BaseModel):
    """Canonical project-level configuration (single-repo or per-project in a workspace)."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="forgecruise", min_length=1)
    repo_url: str | None = None
    repo_path: str | None = None
    default_branch: str = Field(default="main", min_length=1)
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])
    protected_paths: list[str] = Field(
        default_factory=lambda: ["tests/", ".github/", ".forgecruise/"]
    )
    setup_cmd: str | None = None
    default_verify_cmd: str = Field(default="pytest -q", min_length=1)
    prepend_worktree_pythonpath: bool = Field(default=False)
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy = Field(default=PathOverlapPolicy.DEFER)
    merge_freshness_policy: MergeFreshnessPolicy = Field(
        default=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    )
    shutdown_grace_sec: int = Field(default=60, ge=0, le=3600)
    max_autofix_rounds: int = Field(default=2, ge=0, le=10)
    coding_timeout_sec: int = Field(default=1800, ge=30, le=7200)
    review_timeout_sec: int = Field(default=900, ge=30, le=7200)
    max_coding_continuations: int = Field(default=2, ge=0, le=5)
    spec_dir: str = Field(default="specs", min_length=1)
    sandbox: SandboxKind = Field(default=SandboxKind.GIT)
    runner: RunnerKind = Field(default=RunnerKind.MOCK)
    review_runner: RunnerKind | None = None
    review_antigravity_model: str | None = None
    orca: OrcaConfig | None = None
    host: HostKind = Field(default=HostKind.LOCAL)
    antigravity_model: str | None = None
    github_app: GitHubAppConfig | None = None
    worker_role: WorkerRole = Field(default=WorkerRole.ALL)
    handoff_mode: HandoffMode = Field(default=HandoffMode.NONE)
    handoff_branch: str = Field(default="fc/state", min_length=1)
    pr_creation_mode: PrCreationMode = Field(default=PrCreationMode.LOCAL_BOT)
    default_dispatch_mode: DispatchMode = Field(default=DispatchMode.ANY)
    spec_id_strategy: SpecIdStrategy = Field(default=SpecIdStrategy.SEQUENTIAL)
    max_dispatch_autofix_rounds: int = Field(default=2, ge=0, le=10)
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    converge_runner: RunnerKind | None = None
    converge_antigravity_model: str | None = None
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    default_merge_strategy: MergeStrategy = Field(default=MergeStrategy.SQUASH)
    default_promotion_merge_strategy: MergeStrategy = Field(default=MergeStrategy.MERGE)
    promotion_autofix: bool = Field(default=True)
    require_checks_on_unprotected: bool = Field(default=False)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)

    @field_validator("protected_paths")
    @classmethod
    def _validate_protected_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]

    @field_validator("spec_dir")
    @classmethod
    def _validate_spec_dir(cls, value: str) -> str:
        return _normalize_rel_prefix(value).rstrip("/")

    @field_validator("handoff_branch")
    @classmethod
    def _strip_handoff_branch(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("handoff_branch cannot be empty")
        return cleaned

    @field_validator(
        "repo_url",
        "repo_path",
        "setup_cmd",
        "antigravity_model",
        "review_antigravity_model",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "converge_antigravity_model",
        "owner_filter",
        "host_id",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def is_protected_branch(self, branch: str) -> bool:
        """Return True if `branch` matches any configured protected branch pattern."""
        return any(fnmatch.fnmatchcase(branch, pattern) for pattern in self.protected_branches)

    def resolved_host_id(self) -> str:
        """Return explicit `host_id`, falling back to the local machine hostname."""
        return self.host_id or socket.gethostname()


class WorkspaceConfig(BaseModel):
    """Top-level shared configuration stored at `.forgecruise/workspace.yaml`."""

    model_config = ConfigDict(extra="forbid")

    projects_dir: str = Field(default="projects", min_length=1)
    min_engine_version: str | None = None
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])
    protected_paths: list[str] = Field(
        default_factory=lambda: ["tests/", ".github/", ".forgecruise/"]
    )
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy = Field(default=PathOverlapPolicy.DEFER)
    merge_freshness_policy: MergeFreshnessPolicy = Field(
        default=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    )
    shutdown_grace_sec: int = Field(default=60, ge=0, le=3600)
    max_autofix_rounds: int = Field(default=2, ge=0, le=10)
    coding_timeout_sec: int = Field(default=1800, ge=30, le=7200)
    review_timeout_sec: int = Field(default=900, ge=30, le=7200)
    max_coding_continuations: int = Field(default=2, ge=0, le=5)
    sandbox: SandboxKind = Field(default=SandboxKind.GIT)
    runner: RunnerKind = Field(default=RunnerKind.MOCK)
    review_runner: RunnerKind | None = None
    review_antigravity_model: str | None = None
    orca: OrcaConfig | None = None
    host: HostKind = Field(default=HostKind.LOCAL)
    antigravity_model: str | None = None
    github_app: GitHubAppConfig | None = None
    worker_role: WorkerRole = Field(default=WorkerRole.ALL)
    handoff_mode: HandoffMode = Field(default=HandoffMode.NONE)
    handoff_branch: str = Field(default="fc/state", min_length=1)
    pr_creation_mode: PrCreationMode = Field(default=PrCreationMode.LOCAL_BOT)
    default_dispatch_mode: DispatchMode = Field(default=DispatchMode.ANY)
    spec_id_strategy: SpecIdStrategy = Field(default=SpecIdStrategy.SEQUENTIAL)
    max_dispatch_autofix_rounds: int = Field(default=2, ge=0, le=10)
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    converge_runner: RunnerKind | None = None
    converge_antigravity_model: str | None = None
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    default_merge_strategy: MergeStrategy = Field(default=MergeStrategy.SQUASH)
    default_promotion_merge_strategy: MergeStrategy = Field(default=MergeStrategy.MERGE)
    promotion_autofix: bool = Field(default=True)
    require_checks_on_unprotected: bool = Field(default=False)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)

    @field_validator("projects_dir")
    @classmethod
    def _validate_projects_dir(cls, value: str) -> str:
        return _normalize_rel_prefix(value).rstrip("/")

    @field_validator("protected_paths")
    @classmethod
    def _validate_protected_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]

    @field_validator("handoff_branch")
    @classmethod
    def _strip_handoff_branch(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("handoff_branch cannot be empty")
        return cleaned

    @field_validator(
        "min_engine_version",
        "antigravity_model",
        "review_antigravity_model",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "converge_antigravity_model",
        "owner_filter",
        "host_id",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class LocalProjectOverride(BaseModel):
    """Machine-local per-project override entry in `.forgecruise/local.yaml`."""

    model_config = ConfigDict(extra="forbid")

    repo_path: str | None = None
    setup_cmd: str | None = None
    default_verify_cmd: str | None = None
    sandbox: SandboxKind | None = None
    runner: RunnerKind | None = None
    review_runner: RunnerKind | None = None
    review_antigravity_model: str | None = None
    orca: OrcaConfig | None = None
    host: HostKind | None = None
    antigravity_model: str | None = None
    worker_role: WorkerRole | None = None
    handoff_mode: HandoffMode | None = None
    handoff_branch: str | None = None
    pr_creation_mode: PrCreationMode | None = None
    default_dispatch_mode: DispatchMode | None = None
    spec_id_strategy: SpecIdStrategy | None = None
    max_dispatch_autofix_rounds: int | None = Field(default=None, ge=0, le=10)
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    converge_runner: RunnerKind | None = None
    converge_antigravity_model: str | None = None
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    review_policy: ReviewPolicyConfig | None = None
    coding_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    review_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    max_coding_continuations: int | None = Field(default=None, ge=0, le=5)
    max_concurrent_runs: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy | None = None
    merge_freshness_policy: MergeFreshnessPolicy | None = None
    shutdown_grace_sec: int | None = Field(default=None, ge=0, le=3600)

    @field_validator(
        "repo_path",
        "setup_cmd",
        "default_verify_cmd",
        "antigravity_model",
        "review_antigravity_model",
        "handoff_branch",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "converge_antigravity_model",
        "owner_filter",
        "host_id",
    )
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class LocalOverridesConfig(BaseModel):
    """Gitignored per-machine override file stored at `.forgecruise/local.yaml`."""

    model_config = ConfigDict(extra="forbid")

    sandbox: SandboxKind | None = None
    runner: RunnerKind | None = None
    review_runner: RunnerKind | None = None
    review_antigravity_model: str | None = None
    orca: OrcaConfig | None = None
    host: HostKind | None = None
    antigravity_model: str | None = None
    github_app: GitHubAppConfig | None = None
    worker_role: WorkerRole | None = None
    handoff_mode: HandoffMode | None = None
    handoff_branch: str | None = None
    pr_creation_mode: PrCreationMode | None = None
    default_dispatch_mode: DispatchMode | None = None
    spec_id_strategy: SpecIdStrategy | None = None
    max_dispatch_autofix_rounds: int | None = Field(default=None, ge=0, le=10)
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    converge_runner: RunnerKind | None = None
    converge_antigravity_model: str | None = None
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    review_policy: ReviewPolicyConfig | None = None
    coding_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    review_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    max_coding_continuations: int | None = Field(default=None, ge=0, le=5)
    max_concurrent_runs: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy | None = None
    merge_freshness_policy: MergeFreshnessPolicy | None = None
    shutdown_grace_sec: int | None = Field(default=None, ge=0, le=3600)
    projects: dict[str, LocalProjectOverride] = Field(default_factory=dict)

    @field_validator(
        "antigravity_model",
        "review_antigravity_model",
        "handoff_branch",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "converge_antigravity_model",
        "owner_filter",
        "host_id",
    )
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WorkspaceContext(BaseModel):
    """Fully resolved runtime paths and effective config for a single- or multi-project run."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    mode: WorkspaceMode
    workspace_root: Path
    control_root: Path
    project_id: str | None = None
    config: ProjectConfig
    workspace_config: WorkspaceConfig | None = None
    specs_root: Path
    lessons_dir: Path
    state_dir: Path
    runtime_db: Path
    worktrees_dir: Path
    managed_repo_dir: Path | None = None
    target_repo: Path
    is_managed_checkout: bool = False

    @property
    def cli_project_flag(self) -> str:
        """Return `' --project <id>'` in multi-project mode, or empty string in single-repo."""
        if self.mode == WorkspaceMode.MULTI_PROJECT and self.project_id:
            return f" --project {self.project_id}"
        return ""


# ----------------------------------------------------------------------
# Canonical Filesystem Path Helpers
# ----------------------------------------------------------------------


def config_file_path(repo_root: Path) -> Path:
    """Return `.forgecruise/config.yaml` under `repo_root` (single-repo mode)."""
    return repo_root / ".forgecruise" / "config.yaml"


def workspace_config_path(workspace_root: Path) -> Path:
    """Return `.forgecruise/workspace.yaml` under `workspace_root` (multi-project mode)."""
    return workspace_root / ".forgecruise" / "workspace.yaml"


def local_overrides_path(workspace_root: Path) -> Path:
    """Return gitignored `.forgecruise/local.yaml` under `workspace_root`."""
    return workspace_root / ".forgecruise" / "local.yaml"


def state_dir_path(repo_root: Path) -> Path:
    """Return gitignored runtime state directory `.forgecruise/state`."""
    return repo_root / ".forgecruise" / "state"


def runtime_db_path(repo_root: Path) -> Path:
    """Return SQLite WAL runtime database file path for single-repo mode."""
    return state_dir_path(repo_root) / "runtime.db"


def worktrees_dir_path(repo_root: Path) -> Path:
    """Return directory containing isolated per-run Git worktrees (single-repo mode)."""
    return state_dir_path(repo_root) / "worktrees"


def specs_root_path(repo_root: Path, config: ProjectConfig) -> Path:
    """Return root directory containing `active/`, `archive/`, and `lessons/`."""
    return repo_root / config.spec_dir


def project_dir_path(workspace_root: Path, workspace_cfg: WorkspaceConfig, project_id: str) -> Path:
    """Return `projects/<project_id>` directory inside a multi-project workspace."""
    clean_id = validate_project_id(project_id)
    return workspace_root / workspace_cfg.projects_dir / clean_id


def project_config_path(project_dir: Path) -> Path:
    """Return `config.yaml` inside a workspace project directory."""
    return project_dir / "config.yaml"


def project_state_dir(workspace_root: Path, project_id: str) -> Path:
    """Return gitignored runtime state directory for one project in a multi-project workspace."""
    clean_id = validate_project_id(project_id)
    return state_dir_path(workspace_root) / "projects" / clean_id


def managed_repo_path(workspace_root: Path, project_id: str) -> Path:
    """Return gitignored managed Git clone directory for one project."""
    clean_id = validate_project_id(project_id)
    return state_dir_path(workspace_root) / "repos" / clean_id
