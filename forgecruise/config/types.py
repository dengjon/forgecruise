"""Configuration constants, enums, and nested policy schemas for ForgeCruise."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from forgecruise.models import (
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
