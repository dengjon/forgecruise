"""Project and multi-project workspace configuration loader for ForgeCruise."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from forgecruise.models import (
    DispatchMode,
    MergeStrategy,
    PocGateMode,
    PocInconclusivePolicy,
    ReviewScopePolicy,
)

ENV_RUNNER = "FORGECRUISE_RUNNER"
ENV_SANDBOX = "FORGECRUISE_SANDBOX"
ENV_REVIEW_RUNNER = "FORGECRUISE_REVIEW_RUNNER"
ENV_HOST = "FORGECRUISE_HOST"
ENV_ANTIGRAVITY_MODEL = "FORGECRUISE_ANTIGRAVITY_MODEL"
ENV_WORKSPACE = "FORGECRUISE_WORKSPACE"
ENV_PROJECT = "FORGECRUISE_PROJECT"
ENV_REPO_PATH = "FORGECRUISE_REPO_PATH"
ENV_OWNER = "FORGECRUISE_OWNER"
ENV_WORKER_ROLE = "FORGECRUISE_WORKER_ROLE"
ENV_HOST_ID = "FORGECRUISE_HOST_ID"
ENV_HANDOFF_MODE = "FORGECRUISE_HANDOFF_MODE"
ENV_CODING_TIMEOUT_SEC = "FORGECRUISE_CODING_TIMEOUT_SEC"
ENV_REVIEW_TIMEOUT_SEC = "FORGECRUISE_REVIEW_TIMEOUT_SEC"
ENV_MAX_CODING_CONTINUATIONS = "FORGECRUISE_MAX_CODING_CONTINUATIONS"
ENV_GITHUB_APP_PRIVATE_KEY = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY"
ENV_GITHUB_APP_PRIVATE_KEY_B64 = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64"
ENV_GITHUB_APP_PRIVATE_KEY_PATH = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH"

DEFAULT_USER_WORKSPACE_FILE = "~/.config/forgecruise/workspace"

PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_SHARED_WORKSPACE_FIELDS: frozenset[str] = frozenset(
    {
        "protected_branches",
        "protected_paths",
        "max_concurrent_runs",
        "max_concurrent_verify",
        "max_concurrent_agent_calls",
        "path_overlap_policy",
        "merge_freshness_policy",
        "shutdown_grace_sec",
        "max_autofix_rounds",
        "coding_timeout_sec",
        "review_timeout_sec",
        "max_coding_continuations",
        "sandbox",
        "runner",
        "review_runner",
        "review_antigravity_model",
        "orca",
        "host",
        "antigravity_model",
        "github_app",
        "worker_role",
        "handoff_mode",
        "handoff_branch",
        "pr_creation_mode",
        "default_dispatch_mode",
        "spec_id_strategy",
        "max_dispatch_autofix_rounds",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "converge_runner",
        "converge_antigravity_model",
        "owner_filter",
        "host_id",
        "host_auth",
        "default_merge_strategy",
        "default_promotion_merge_strategy",
        "promotion_autofix",
        "require_checks_on_unprotected",
        "review_policy",
    }
)

_LOCAL_GLOBAL_OVERRIDE_FIELDS: tuple[str, ...] = (
    "sandbox",
    "runner",
    "review_runner",
    "review_antigravity_model",
    "orca",
    "host",
    "antigravity_model",
    "github_app",
    "worker_role",
    "handoff_mode",
    "handoff_branch",
    "pr_creation_mode",
    "default_dispatch_mode",
    "spec_id_strategy",
    "max_dispatch_autofix_rounds",
    "dispatch_verify_cmd",
    "converge_verify_cmd",
    "converge_runner",
    "converge_antigravity_model",
    "owner_filter",
    "host_id",
    "host_auth",
    "review_policy",
    "coding_timeout_sec",
    "review_timeout_sec",
    "max_coding_continuations",
    "max_concurrent_runs",
    "max_concurrent_verify",
    "max_concurrent_agent_calls",
    "path_overlap_policy",
    "merge_freshness_policy",
    "shutdown_grace_sec",
)

_LOCAL_PROJECT_OVERRIDE_FIELDS: tuple[str, ...] = (
    "repo_path",
    "setup_cmd",
    "default_verify_cmd",
    "sandbox",
    "runner",
    "review_runner",
    "review_antigravity_model",
    "orca",
    "host",
    "antigravity_model",
    "worker_role",
    "handoff_mode",
    "handoff_branch",
    "pr_creation_mode",
    "default_dispatch_mode",
    "spec_id_strategy",
    "max_dispatch_autofix_rounds",
    "dispatch_verify_cmd",
    "converge_verify_cmd",
    "converge_runner",
    "converge_antigravity_model",
    "owner_filter",
    "host_id",
    "host_auth",
    "review_policy",
    "coding_timeout_sec",
    "review_timeout_sec",
    "max_coding_continuations",
    "max_concurrent_runs",
    "max_concurrent_verify",
    "max_concurrent_agent_calls",
    "path_overlap_policy",
    "merge_freshness_policy",
    "shutdown_grace_sec",
)


class ConfigError(RuntimeError):
    """Raised when ForgeCruise workspace or project configuration is missing or invalid."""


class SandboxKind(StrEnum):
    """Supported isolated worktree execution backends."""

    GIT = "git"
    ORCA = "orca"


class RunnerKind(StrEnum):
    """Supported coding and review execution backends."""

    MOCK = "mock"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"
    ORCA = "orca"


class HostKind(StrEnum):
    """Supported Git hosting adapters."""

    LOCAL = "local"
    GITHUB = "github"
    GITLAB = "gitlab"
    BITBUCKET = "bitbucket"


class WorkerRole(StrEnum):
    """Execution stage ownership for single-host or split-stage workers."""

    ALL = "all"
    DISPATCH = "dispatch"
    CONVERGE = "converge"


class HandoffMode(StrEnum):
    """Cross-machine handoff transport between dispatch and converge stages."""

    NONE = "none"
    GIT_STATE = "git_state"


class PrCreationMode(StrEnum):
    """Determines whether PRs are opened by the local bot or the shared converge bot."""

    LOCAL_BOT = "local_bot"
    SHARED_BOT = "shared_bot"


class SpecIdStrategy(StrEnum):
    """ID allocation strategy when generating new Spec identifiers."""

    SEQUENTIAL = "sequential"
    SCOPED = "scoped"


class WorkspaceMode(StrEnum):
    """Operating mode resolved for a ForgeCruise invocation."""

    SINGLE_REPO = "single_repo"
    MULTI_PROJECT = "multi_project"


class PathOverlapPolicy(StrEnum):
    """Conflict-avoidance policy for concurrent Specs targeting the same branch."""

    DEFER = "defer"
    ALLOW = "allow"


class MergeFreshnessPolicy(StrEnum):
    """Freshness verification policy when the target branch advances before merge."""

    TRIAL_MERGE_VERIFY = "trial_merge_verify"
    MERGE_IF_CLEAN = "merge_if_clean"


class ReviewPolicyConfig(BaseModel):
    """Control-plane policy governing review scoping, evidence, and convergence."""

    model_config = ConfigDict(extra="forbid")

    scope_policy: ReviewScopePolicy = Field(default=ReviewScopePolicy.FROZEN_DELTA)
    require_evidence_trace: bool = Field(default=False)
    enforce_monotonic_convergence: bool = Field(default=True)
    max_stagnant_rounds: int = Field(default=1, ge=1, le=5)
    skeptic_verifier_mode: Literal["auto", "off", "blocking_only", "all"] = Field(default="auto")
    skeptic_verifier_runner: RunnerKind | None = Field(default=None)
    skeptic_verifier_antigravity_model: str | None = Field(default=None)
    shard_large_diffs: bool = Field(default=True)
    shard_diff_threshold_bytes: int = Field(default=48 * 1024, ge=8192, le=512 * 1024)
    max_review_shards: int = Field(default=6, ge=1, le=16)
    max_parallel_shards: int = Field(default=3, ge=1, le=8)
    poc_gate_mode: PocGateMode = Field(default=PocGateMode.OFF)
    poc_path_globs: list[str] = Field(default_factory=lambda: ["**"])
    poc_categories: list[str] = Field(
        default_factory=lambda: ["correctness", "boundary", "security"]
    )
    poc_inconclusive_policy: PocInconclusivePolicy = Field(
        default=PocInconclusivePolicy.KEEP_BLOCKING
    )
    poc_timeout_sec: int = Field(default=120, ge=10, le=600)
    poc_max_findings_per_round: int = Field(default=5, ge=1, le=20)
    poc_test_cmd_template: str | None = Field(default=None)

    @field_validator("skeptic_verifier_antigravity_model", "poc_test_cmd_template")
    @classmethod
    def _strip_optional_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("poc_categories")
    @classmethod
    def _normalize_poc_categories(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("poc_path_globs")
    @classmethod
    def _normalize_poc_path_globs(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip().replace("\\", "/")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized


class OrcaConfig(BaseModel):
    """Optional Orca ADE integration configuration for worktrees and visible agent sessions."""

    model_config = ConfigDict(extra="forbid")

    cli_bin: str | None = None
    repo_selector: str | None = None
    coding_agent: str = Field(default="antigravity", min_length=1)
    coding_model: str | None = None
    coding_effort: str | None = None
    surface: Literal["chat", "terminal"] = Field(default="chat")
    review_agent: str | None = None
    review_model: str | None = None
    review_effort: str | None = None
    setup_policy: Literal["inherit", "run", "skip"] = Field(default="skip")
    environment: str | None = None
    turn_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    poll_interval_sec: float = Field(default=2.0, ge=0.2, le=30.0)
    keep_worktree_on_needs_human: bool = Field(default=True)
    auto_register_repo: bool = Field(default=True)

    @field_validator("coding_agent")
    @classmethod
    def _strip_coding_agent(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("coding_agent cannot be empty")
        return cleaned

    @field_validator(
        "cli_bin",
        "repo_selector",
        "coding_model",
        "coding_effort",
        "review_agent",
        "review_model",
        "review_effort",
        "environment",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class HostAuthConfig(BaseModel):
    """Platform-agnostic Git hosting auth and repository targeting configuration."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["github", "gitlab", "bitbucket"]
    flavor: Literal["cloud", "server"] | None = None
    api_base_url: str | None = None
    project_key: str | None = None
    repo_slug: str | None = None
    namespace: str | None = None
    bot_name: str | None = None
    bot_email: str | None = None
    token_env: str | None = None
    token_file: str | None = None
    human_token_env: str | None = None

    @field_validator(
        "api_base_url",
        "project_key",
        "repo_slug",
        "namespace",
        "bot_name",
        "bot_email",
        "token_env",
        "token_file",
        "human_token_env",
    )
    @classmethod
    def _strip_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def resolved_token_file(self) -> Path | None:
        """Expand user home directory on `token_file`, or return None when unset."""
        if not self.token_file:
            return None
        return Path(self.token_file).expanduser()

    def resolve_bot_token(self, env: Mapping[str, str] | None = None) -> str | None:
        """Resolve the Bot access token from `token_env` or `token_file`, or return None."""
        source = os.environ if env is None else env
        if self.token_env:
            raw_env = source.get(self.token_env, "").strip()
            if raw_env:
                return raw_env
        token_path = self.resolved_token_file()
        if token_path is not None and token_path.is_file():
            try:
                raw_file = token_path.read_text(encoding="utf-8").strip()
            except OSError:
                return None
            if raw_file:
                return raw_file
        return None

    def resolve_human_token(self, env: Mapping[str, str] | None = None) -> str | None:
        """Resolve the human approval token strictly from `human_token_env` (never Bot token)."""
        if not self.human_token_env:
            return None
        source = os.environ if env is None else env
        raw_env = source.get(self.human_token_env, "").strip()
        return raw_env or None

    def token_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` for the Bot token without exposing secret text."""
        source = os.environ if env is None else env
        if self.token_env and source.get(self.token_env, "").strip():
            return True, f"env:{self.token_env}"
        token_path = self.resolved_token_file()
        if token_path is not None:
            if token_path.is_file():
                try:
                    has_content = bool(token_path.read_text(encoding="utf-8").strip())
                except OSError:
                    has_content = False
                if has_content:
                    return True, f"file:{token_path}"
            if self.token_env:
                return False, f"env:{self.token_env} / file:{token_path}"
            return False, f"file:{token_path}"
        if self.token_env:
            return False, f"env:{self.token_env}"
        return False, "unconfigured"

    def human_token_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` for `human_token_env` without exposing secrets."""
        if not self.human_token_env:
            return False, "unconfigured"
        source = os.environ if env is None else env
        available = bool(source.get(self.human_token_env, "").strip())
        return available, f"env:{self.human_token_env}"


class GitHubAppConfig(BaseModel):
    """Optional GitHub App settings for auto-refreshing Bot PR credentials."""

    model_config = ConfigDict(extra="forbid")

    app_id: int = Field(ge=1)
    installation_id: int = Field(ge=1)
    private_key_path: str = Field(default="~/.config/forgecruise/bot.pem", min_length=1)
    bot_name: str = Field(default="forgecruise-bot[bot]", min_length=1)
    bot_email: str | None = None
    api_base_url: str = Field(default="https://api.github.com", min_length=1)

    def resolved_private_key_path(self, env: Mapping[str, str] | None = None) -> Path:
        """Expand user home directory on `private_key_path` (with optional env override)."""
        source = os.environ if env is None else env
        override = source.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "").strip()
        raw_path = override or self.private_key_path
        return Path(raw_path).expanduser()

    def key_source_status(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return `(is_available, source_label)` describing where the Bot PEM key is sourced."""
        source = os.environ if env is None else env
        if source.get(ENV_GITHUB_APP_PRIVATE_KEY, "").strip():
            return True, f"env:{ENV_GITHUB_APP_PRIVATE_KEY}"
        if source.get(ENV_GITHUB_APP_PRIVATE_KEY_B64, "").strip():
            return True, f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
        override = source.get(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "").strip()
        if override:
            path = Path(override).expanduser()
            return path.is_file(), f"env:{ENV_GITHUB_APP_PRIVATE_KEY_PATH}:{path}"
        path = Path(self.private_key_path).expanduser()
        return path.is_file(), f"file:{path}"


def _normalize_rel_prefix(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise ValueError("Path entry cannot be empty")
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise ValueError(f"Path entry must be repository-relative without '..': {raw!r}")
    return cleaned


def validate_project_id(raw: str) -> str:
    """Validate and normalize a multi-project workspace identifier (`forgecruise`, `api-core`)."""
    cleaned = raw.strip().lower()
    if not cleaned or not PROJECT_ID_PATTERN.match(cleaned):
        raise ConfigError(
            f"Invalid project ID {raw!r}; expected lowercase letters, digits, '-' or '_'"
        )
    return cleaned


def normalize_git_url(raw: str) -> str:
    """Normalize HTTPS/SSH Git remote URLs to a canonical `<host>/<owner>/<repo>` key."""
    cleaned = raw.strip()
    if not cleaned:
        return ""

    # SCP-like syntax: git@github.com:org/repo.git
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host, path_part = scp_match.group(1), scp_match.group(2)
        norm_path = path_part.strip("/").removesuffix(".git")
        return f"{host.lower()}/{norm_path.lower()}"

    # Standard URL syntax: https://..., ssh://git@..., file:///...
    scheme_match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^@/\s]+@)?([^/\s]+)/(.+)$", cleaned)
    if scheme_match:
        host, path_part = scheme_match.group(1), scheme_match.group(2)
        norm_path = path_part.strip("/").removesuffix(".git")
        return f"{host.lower()}/{norm_path.lower()}"

    # Local filesystem path fallback
    try:
        resolved = Path(cleaned).expanduser().resolve().as_posix().rstrip("/")
    except OSError:
        resolved = cleaned.rstrip("/")
    return resolved.removesuffix(".git").lower()


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    parts = [int(seg) for seg in re.findall(r"\d+", raw)]
    return tuple(parts) if parts else (0,)


def is_engine_version_compatible(current: str, minimum: str) -> bool:
    """Return True when `current` engine version is >= `minimum`."""
    cur_t = _parse_version_tuple(current)
    min_t = _parse_version_tuple(minimum)
    width = max(len(cur_t), len(min_t))
    padded_cur = cur_t + (0,) * (width - len(cur_t))
    padded_min = min_t + (0,) * (width - len(min_t))
    return padded_cur >= padded_min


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


# ----------------------------------------------------------------------
# YAML Reading / Writing Helpers
# ----------------------------------------------------------------------


def _read_yaml_mapping(file_path: Path, *, required: bool = True) -> dict[str, Any]:
    if not file_path.is_file():
        if required:
            raise ConfigError(f"Configuration file not found at {file_path}.")
        return {}
    try:
        raw_data: Any = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {file_path}: {exc}") from exc

    if raw_data is None:
        return {}
    if not isinstance(raw_data, dict):
        raise ConfigError(f"Expected YAML mapping in {file_path}, got {type(raw_data).__name__}")
    return dict(raw_data)


def _merge_host_auth(base: Any, override: Any) -> Any:
    """Merge layered `host_auth` mappings when targeting the same provider; replace otherwise."""
    if override is None:
        return base
    if base is None:
        return override
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python") if isinstance(override, BaseModel) else dict(override)
    )
    over_provider = over_dict.get("provider")
    base_provider = base_dict.get("provider")
    if over_provider and base_provider and str(over_provider) != str(base_provider):
        return over_dict
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def _merge_review_policy(base: Any, override: Any) -> Any:
    """Merge layered `review_policy` mappings, preserving unset fields from lower layers."""
    if override is None:
        return base
    if base is None:
        if isinstance(override, BaseModel):
            return override.model_dump(mode="python")
        return dict(override)
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python", exclude_unset=True)
        if isinstance(override, BaseModel)
        else dict(override)
    )
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def _merge_orca_config(base: Any, override: Any) -> Any:
    """Merge layered `orca` mappings, preserving unset fields from lower layers."""
    if override is None:
        return base
    if base is None:
        if isinstance(override, BaseModel):
            return override.model_dump(mode="python")
        return dict(override)
    base_dict = base.model_dump(mode="python") if isinstance(base, BaseModel) else dict(base)
    over_dict = (
        override.model_dump(mode="python", exclude_unset=True)
        if isinstance(override, BaseModel)
        else dict(override)
    )
    merged = dict(base_dict)
    for key, val in over_dict.items():
        if val is not None:
            merged[key] = val
    return merged


def apply_env_overrides(
    config: ProjectConfig,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Apply transient per-machine environment overrides without mutating YAML on disk."""
    source = os.environ if env is None else env
    updates: dict[str, Any] = {}

    raw_sandbox = source.get(ENV_SANDBOX, "").strip().lower()
    if raw_sandbox:
        try:
            updates["sandbox"] = SandboxKind(raw_sandbox)
        except ValueError as exc:
            valid = ", ".join(item.value for item in SandboxKind)
            raise ConfigError(
                f"Invalid {ENV_SANDBOX}={raw_sandbox!r}; expected one of: {valid}"
            ) from exc

    raw_runner = source.get(ENV_RUNNER, "").strip().lower()
    if raw_runner:
        try:
            updates["runner"] = RunnerKind(raw_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind)
            raise ConfigError(
                f"Invalid {ENV_RUNNER}={raw_runner!r}; expected one of: {valid}"
            ) from exc

    raw_review_runner = source.get(ENV_REVIEW_RUNNER, "").strip().lower()
    if raw_review_runner:
        try:
            updates["review_runner"] = RunnerKind(raw_review_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind)
            raise ConfigError(
                f"Invalid {ENV_REVIEW_RUNNER}={raw_review_runner!r}; expected one of: {valid}"
            ) from exc

    raw_host = source.get(ENV_HOST, "").strip().lower()
    if raw_host:
        try:
            updates["host"] = HostKind(raw_host)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HostKind)
            raise ConfigError(f"Invalid {ENV_HOST}={raw_host!r}; expected one of: {valid}") from exc

    raw_model = source.get(ENV_ANTIGRAVITY_MODEL, "").strip()
    if raw_model:
        updates["antigravity_model"] = raw_model

    raw_repo_path = source.get(ENV_REPO_PATH, "").strip()
    if raw_repo_path:
        updates["repo_path"] = raw_repo_path

    raw_owner = source.get(ENV_OWNER, "").strip()
    if raw_owner:
        updates["owner_filter"] = raw_owner

    raw_worker_role = source.get(ENV_WORKER_ROLE, "").strip().lower()
    if raw_worker_role:
        try:
            updates["worker_role"] = WorkerRole(raw_worker_role)
        except ValueError as exc:
            valid = ", ".join(item.value for item in WorkerRole)
            raise ConfigError(
                f"Invalid {ENV_WORKER_ROLE}={raw_worker_role!r}; expected one of: {valid}"
            ) from exc

    raw_host_id = source.get(ENV_HOST_ID, "").strip()
    if raw_host_id:
        updates["host_id"] = raw_host_id

    raw_handoff_mode = source.get(ENV_HANDOFF_MODE, "").strip().lower()
    if raw_handoff_mode:
        try:
            updates["handoff_mode"] = HandoffMode(raw_handoff_mode)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HandoffMode)
            raise ConfigError(
                f"Invalid {ENV_HANDOFF_MODE}={raw_handoff_mode!r}; expected one of: {valid}"
            ) from exc

    for env_key, field_name, min_val, max_val in (
        (ENV_CODING_TIMEOUT_SEC, "coding_timeout_sec", 30, 7200),
        (ENV_REVIEW_TIMEOUT_SEC, "review_timeout_sec", 30, 7200),
        (ENV_MAX_CODING_CONTINUATIONS, "max_coding_continuations", 0, 5),
    ):
        raw_int = source.get(env_key, "").strip()
        if raw_int:
            try:
                parsed_int = int(raw_int)
            except ValueError as exc:
                raise ConfigError(
                    f"Invalid {env_key}={raw_int!r}; expected an integer "
                    f"between {min_val} and {max_val}"
                ) from exc
            if not (min_val <= parsed_int <= max_val):
                raise ConfigError(
                    f"Invalid {env_key}={raw_int!r}; expected an integer "
                    f"between {min_val} and {max_val}"
                )
            updates[field_name] = parsed_int

    if not updates:
        return config
    return config.model_copy(update=updates)


def load_config(
    repo_root: Path,
    *,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Load and validate `.forgecruise/config.yaml` from `repo_root` (single-repo mode)."""
    cfg_path = config_file_path(repo_root)
    if not cfg_path.is_file():
        raise ConfigError(
            f"Configuration file not found at {cfg_path}. Run `forgecruise init` first."
        )
    raw_data = _read_yaml_mapping(cfg_path, required=True)
    if apply_overrides:
        local_cfg = load_local_overrides(repo_root)
        for global_key in _LOCAL_GLOBAL_OVERRIDE_FIELDS:
            val = getattr(local_cfg, global_key)
            if val is not None:
                if global_key == "host_auth":
                    raw_data[global_key] = _merge_host_auth(raw_data.get(global_key), val)
                elif global_key == "review_policy":
                    raw_data[global_key] = _merge_review_policy(raw_data.get(global_key), val)
                elif global_key == "orca":
                    raw_data[global_key] = _merge_orca_config(raw_data.get(global_key), val)
                else:
                    raw_data[global_key] = val
    try:
        loaded = ProjectConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {cfg_path}: {exc}") from exc

    return apply_env_overrides(loaded, env=env) if apply_overrides else loaded


def save_config(repo_root: Path, config: ProjectConfig) -> Path:
    """Write `config` to `.forgecruise/config.yaml` and ensure `.forgecruise/state` exists."""
    cfg_path = config_file_path(repo_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(repo_root).mkdir(parents=True, exist_ok=True)
    payload = config.model_dump(mode="json", exclude_none=True)
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    cfg_path.write_text(rendered, encoding="utf-8")
    return cfg_path


def load_workspace_config(workspace_root: Path) -> WorkspaceConfig:
    """Load and validate `.forgecruise/workspace.yaml` from `workspace_root`."""
    ws_path = workspace_config_path(workspace_root)
    if not ws_path.is_file():
        raise ConfigError(
            f"Workspace configuration not found at {ws_path}. "
            "Run `forgecruise workspace init` first."
        )
    raw_data = _read_yaml_mapping(ws_path, required=True)
    try:
        return WorkspaceConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid workspace configuration in {ws_path}: {exc}") from exc


def save_workspace_config(workspace_root: Path, config: WorkspaceConfig) -> Path:
    """Write `config` to `.forgecruise/workspace.yaml` and ensure state/projects dirs exist."""
    ws_path = workspace_config_path(workspace_root)
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(workspace_root).mkdir(parents=True, exist_ok=True)
    (workspace_root / config.projects_dir).mkdir(parents=True, exist_ok=True)
    payload = config.model_dump(mode="json", exclude_none=True)
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    ws_path.write_text(rendered, encoding="utf-8")
    return ws_path


def load_local_overrides(workspace_root: Path) -> LocalOverridesConfig:
    """Load optional gitignored `.forgecruise/local.yaml` overrides."""
    local_path = local_overrides_path(workspace_root)
    if not local_path.is_file():
        return LocalOverridesConfig()
    raw_data = _read_yaml_mapping(local_path, required=False)
    try:
        return LocalOverridesConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid local override file in {local_path}: {exc}") from exc


def save_project_config(project_dir: Path, config: ProjectConfig) -> Path:
    """Write a project's `config.yaml` inside `project_dir` (omitting `None` fields)."""
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = project_config_path(project_dir)
    payload = config.model_dump(mode="json", exclude_none=True)
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    cfg_path.write_text(rendered, encoding="utf-8")
    return cfg_path


def list_workspace_projects(workspace_root: Path) -> list[str]:
    """Return sorted project IDs registered under `workspace_root / projects_dir`."""
    ws_cfg = load_workspace_config(workspace_root)
    projects_root = workspace_root / ws_cfg.projects_dir
    if not projects_root.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
            and project_config_path(entry).is_file()
        ):
            found.append(entry.name)
    return found


# ----------------------------------------------------------------------
# Workspace Discovery & Multi-Layer Resolution
# ----------------------------------------------------------------------


def find_workspace_root(start_path: Path) -> Path | None:
    """Walk `start_path` and its parents to find `.forgecruise/workspace.yaml`."""
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if workspace_config_path(candidate).is_file():
            return candidate
    return None


def find_single_repo_root(start_path: Path) -> Path | None:
    """Walk `start_path` and its parents to find `.forgecruise/config.yaml`."""
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        if config_file_path(candidate).is_file():
            return candidate
    return None


def read_default_workspace_hint(
    *,
    env: Mapping[str, str] | None = None,
    user_file: Path | None = None,
) -> Path | None:
    """Read machine-local default workspace path from env or user config file."""
    source = os.environ if env is None else env
    raw_env = source.get(ENV_WORKSPACE, "").strip()
    if raw_env:
        return Path(raw_env).expanduser().resolve()

    hint_file = (
        user_file if user_file is not None else Path(DEFAULT_USER_WORKSPACE_FILE).expanduser()
    )
    if hint_file.is_file():
        for line in hint_file.read_text(encoding="utf-8").splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                return Path(cleaned).expanduser().resolve()
    return None


def _read_origin_from_git_config(start_path: Path) -> str | None:
    current = start_path.resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        git_entry = candidate / ".git"
        git_cfg: Path | None = None
        if git_entry.is_dir():
            git_cfg = git_entry / "config"
        elif git_entry.is_file():
            text = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (candidate / gitdir).resolve()
                # Worktree gitdir points to .git/worktrees/<name>; common dir has config
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    common = Path(commondir_file.read_text(encoding="utf-8").strip())
                    if not common.is_absolute():
                        common = (gitdir / common).resolve()
                    git_cfg = common / "config"
                else:
                    git_cfg = gitdir / "config"
        if git_cfg is not None and git_cfg.is_file():
            in_origin = False
            for raw_line in git_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if line.startswith("[") and line.endswith("]"):
                    in_origin = line.lower() == '[remote "origin"]'
                    continue
                if in_origin and line.lower().startswith("url"):
                    _, _, value = line.partition("=")
                    url = value.strip()
                    if url:
                        return url
            return None
    return None


def detect_git_origin_url(start_path: Path) -> str | None:
    """Return `origin` remote URL for the Git repo containing `start_path`, or None."""
    # Try parsing .git/config directly first (zero subprocess overhead & sandbox-safe)
    from_file = _read_origin_from_git_config(start_path)
    if from_file:
        return from_file

    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd = start_path.resolve()
    if cwd.is_file():
        cwd = cwd.parent
    if not cwd.is_dir():
        return None
    proc = subprocess.run(
        [git_bin, "-c", "core.hooksPath=/dev/null", "remote", "get-url", "origin"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _infer_project_from_subdir(
    start_path: Path, workspace_root: Path, workspace_cfg: WorkspaceConfig
) -> str | None:
    projects_root = (workspace_root / workspace_cfg.projects_dir).resolve()
    resolved_start = start_path.resolve()
    if resolved_start.is_file():
        resolved_start = resolved_start.parent
    try:
        rel = resolved_start.relative_to(projects_root)
    except ValueError:
        return None
    if not rel.parts:
        return None
    candidate = rel.parts[0]
    if project_config_path(projects_root / candidate).is_file():
        return candidate
    return None


def _match_project_by_origin(workspace_root: Path, origin_url: str) -> str | None:
    target_key = normalize_git_url(origin_url)
    if not target_key:
        return None
    ws_cfg = load_workspace_config(workspace_root)
    matches: list[str] = []
    for proj_id in list_workspace_projects(workspace_root):
        proj_dir = project_dir_path(workspace_root, ws_cfg, proj_id)
        raw = _read_yaml_mapping(project_config_path(proj_dir), required=False)
        raw_url = raw.get("repo_url")
        if isinstance(raw_url, str) and normalize_git_url(raw_url) == target_key:
            matches.append(proj_id)
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_path_entry(raw_path: str, *, anchor: Path) -> Path:
    expanded = Path(raw_path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (anchor / expanded).resolve()


def load_workspace_project_context(
    workspace_root: Path,
    project_id: str,
    *,
    repo_override: Path | None = None,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> WorkspaceContext:
    """Resolve merged config and runtime paths for `project_id` inside `workspace_root`."""
    ws_root = workspace_root.resolve()
    ws_cfg = load_workspace_config(ws_root)
    clean_id = validate_project_id(project_id)
    proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
    proj_cfg_file = project_config_path(proj_dir)
    if not proj_cfg_file.is_file():
        available = list_workspace_projects(ws_root)
        hint = f" Available projects: {', '.join(available)}." if available else ""
        raise ConfigError(f"Project {clean_id!r} not found at {proj_cfg_file}.{hint}")

    # Layer 1: workspace shared defaults
    merged: dict[str, Any] = {
        key: value
        for key, value in ws_cfg.model_dump(mode="python").items()
        if key in _SHARED_WORKSPACE_FIELDS
    }
    merged["project_name"] = clean_id

    # Layer 2: per-project config.yaml
    proj_raw = _read_yaml_mapping(proj_cfg_file, required=True)
    for key, val in proj_raw.items():
        if key == "host_auth":
            merged[key] = _merge_host_auth(merged.get(key), val)
        elif key == "review_policy":
            merged[key] = _merge_review_policy(merged.get(key), val)
        elif key == "orca":
            merged[key] = _merge_orca_config(merged.get(key), val)
        else:
            merged[key] = val
    repo_path_anchor = proj_dir

    # Layer 3: optional gitignored .forgecruise/local.yaml
    if apply_overrides:
        local_cfg = load_local_overrides(ws_root)
        for global_key in _LOCAL_GLOBAL_OVERRIDE_FIELDS:
            val = getattr(local_cfg, global_key)
            if val is not None:
                if global_key == "host_auth":
                    merged[global_key] = _merge_host_auth(merged.get(global_key), val)
                elif global_key == "review_policy":
                    merged[global_key] = _merge_review_policy(merged.get(global_key), val)
                elif global_key == "orca":
                    merged[global_key] = _merge_orca_config(merged.get(global_key), val)
                else:
                    merged[global_key] = val
        proj_local = local_cfg.projects.get(clean_id)
        if proj_local is not None:
            for field_name in _LOCAL_PROJECT_OVERRIDE_FIELDS:
                val = getattr(proj_local, field_name)
                if val is not None:
                    if field_name == "host_auth":
                        merged[field_name] = _merge_host_auth(merged.get(field_name), val)
                    elif field_name == "review_policy":
                        merged[field_name] = _merge_review_policy(merged.get(field_name), val)
                    elif field_name == "orca":
                        merged[field_name] = _merge_orca_config(merged.get(field_name), val)
                    else:
                        merged[field_name] = val
                    if field_name == "repo_path":
                        repo_path_anchor = ws_root

    try:
        effective = ProjectConfig.model_validate(merged)
    except ValidationError as exc:
        raise ConfigError(
            f"Invalid merged configuration for project {clean_id!r} ({proj_cfg_file}): {exc}"
        ) from exc

    # Layer 4: environment variable overrides
    source_env = os.environ if env is None else env
    env_repo_raw = source_env.get(ENV_REPO_PATH, "").strip() if apply_overrides else ""
    if apply_overrides:
        effective = apply_env_overrides(effective, env=source_env)

    # Resolve target_repo and managed checkout mode
    m_repo_dir = managed_repo_path(ws_root, clean_id) if effective.repo_url else None
    if repo_override is not None:
        target_repo = repo_override.expanduser().resolve()
        is_managed = False
    elif env_repo_raw:
        target_repo = Path(env_repo_raw).expanduser().resolve()
        is_managed = False
    elif effective.repo_path:
        target_repo = _resolve_path_entry(effective.repo_path, anchor=repo_path_anchor)
        is_managed = False
    elif m_repo_dir is not None:
        target_repo = m_repo_dir
        is_managed = True
    else:
        raise ConfigError(
            f"Project {clean_id!r} in {proj_cfg_file} must set `repo_url` or `repo_path`."
        )

    specs_root = specs_root_path(proj_dir, effective)
    p_state = project_state_dir(ws_root, clean_id)
    return WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=ws_root,
        control_root=proj_dir,
        project_id=clean_id,
        config=effective,
        workspace_config=ws_cfg,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=p_state,
        runtime_db=p_state / "runtime.db",
        worktrees_dir=p_state / "worktrees",
        managed_repo_dir=m_repo_dir,
        target_repo=target_repo,
        is_managed_checkout=is_managed,
    )


def resolve_workspace(
    path: Path = Path("."),
    *,
    project: str | None = None,
    repo_override: Path | None = None,
    explicit_path: bool = False,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
    user_workspace_file: Path | None = None,
) -> WorkspaceContext:
    """Resolve either a multi-project workspace or a standalone single-repo context."""
    source_env = os.environ if env is None else env
    start = path.expanduser().resolve()

    # 1. Check multi-project workspace at/above `start`
    ws_root = find_workspace_root(start)
    if ws_root is not None:
        ws_cfg = load_workspace_config(ws_root)
        selected = (
            project.strip()
            if project and project.strip()
            else _infer_project_from_subdir(start, ws_root, ws_cfg)
            or source_env.get(ENV_PROJECT, "").strip()
            or None
        )
        if not selected:
            available = list_workspace_projects(ws_root)
            avail_text = ", ".join(available) if available else "(none registered yet)"
            raise ConfigError(
                f"Multi-project workspace detected at {ws_root}, but no project was selected. "
                f"Pass `--project <name>` or set {ENV_PROJECT}. Available projects: {avail_text}."
            )
        return load_workspace_project_context(
            ws_root,
            selected,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            env=source_env,
        )

    # 2. Check standalone single-repo mode at/above `start`
    single_root = find_single_repo_root(start)
    if single_root is not None:
        cfg = load_config(single_root, apply_overrides=apply_overrides, env=source_env)
        specs_root = specs_root_path(single_root, cfg)
        s_dir = state_dir_path(single_root)
        target_repo = repo_override.expanduser().resolve() if repo_override else single_root
        if not repo_override and apply_overrides:
            env_repo = source_env.get(ENV_REPO_PATH, "").strip()
            if env_repo:
                target_repo = Path(env_repo).expanduser().resolve()
            elif cfg.repo_path:
                target_repo = _resolve_path_entry(cfg.repo_path, anchor=single_root)
        return WorkspaceContext(
            mode=WorkspaceMode.SINGLE_REPO,
            workspace_root=single_root,
            control_root=single_root,
            project_id=None,
            config=cfg,
            workspace_config=None,
            specs_root=specs_root,
            lessons_dir=specs_root / "lessons",
            state_dir=s_dir,
            runtime_db=runtime_db_path(single_root),
            worktrees_dir=worktrees_dir_path(single_root),
            managed_repo_dir=None,
            target_repo=target_repo,
            is_managed_checkout=False,
        )

    # 3. Fallback to machine-local default workspace hint (ONLY when --path was NOT explicit)
    if not explicit_path:
        hint_ws = read_default_workspace_hint(env=source_env, user_file=user_workspace_file)
        if hint_ws is not None and workspace_config_path(hint_ws).is_file():
            selected = (
                project.strip()
                if project and project.strip()
                else source_env.get(ENV_PROJECT, "").strip() or None
            )
            if not selected:
                origin = detect_git_origin_url(start)
                if origin:
                    selected = _match_project_by_origin(hint_ws, origin)
            if not selected:
                available = list_workspace_projects(hint_ws)
                avail_text = ", ".join(available) if available else "(none)"
                raise ConfigError(
                    f"Using default workspace {hint_ws}, could not auto-match current repo to "
                    f"a project. Pass `--project <name>` or set {ENV_PROJECT}. "
                    f"Available projects: {avail_text}."
                )
            return load_workspace_project_context(
                hint_ws,
                selected,
                repo_override=repo_override,
                apply_overrides=apply_overrides,
                env=source_env,
            )

    raise ConfigError(
        f"No ForgeCruise configuration found at {start}. "
        f"Run `forgecruise init` (single repo), `forgecruise workspace init` (multi-project), "
        f"or set `{ENV_WORKSPACE}`."
    )
