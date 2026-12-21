"""Project configuration schema and filesystem loader for `.forgecruise/config.yaml`."""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

ENV_RUNNER = "FORGECRUISE_RUNNER"
ENV_HOST = "FORGECRUISE_HOST"
ENV_ANTIGRAVITY_MODEL = "FORGECRUISE_ANTIGRAVITY_MODEL"
ENV_GITHUB_APP_PRIVATE_KEY = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY"
ENV_GITHUB_APP_PRIVATE_KEY_B64 = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64"
ENV_GITHUB_APP_PRIVATE_KEY_PATH = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH"


class ConfigError(RuntimeError):
    """Raised when `.forgecruise/config.yaml` is missing or invalid."""


class RunnerKind(StrEnum):
    """Supported coding and review execution backends."""

    MOCK = "mock"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


class HostKind(StrEnum):
    """Supported Git hosting adapters."""

    LOCAL = "local"
    GITHUB = "github"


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


class ProjectConfig(BaseModel):
    """Canonical project-level configuration stored at `.forgecruise/config.yaml`."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="forgecruise", min_length=1)
    default_branch: str = Field(default="main", min_length=1)
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])
    protected_paths: list[str] = Field(
        default_factory=lambda: ["tests/", ".github/", ".forgecruise/"]
    )
    default_verify_cmd: str = Field(default="pytest -q", min_length=1)
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    max_autofix_rounds: int = Field(default=2, ge=0, le=10)
    spec_dir: str = Field(default="specs", min_length=1)
    runner: RunnerKind = Field(default=RunnerKind.MOCK)
    host: HostKind = Field(default=HostKind.LOCAL)
    antigravity_model: str | None = None
    github_app: GitHubAppConfig | None = None

    @field_validator("protected_paths")
    @classmethod
    def _validate_protected_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]

    @field_validator("spec_dir")
    @classmethod
    def _validate_spec_dir(cls, value: str) -> str:
        return _normalize_rel_prefix(value).rstrip("/")

    def is_protected_branch(self, branch: str) -> bool:
        """Return True if `branch` matches any configured protected branch pattern."""
        return any(fnmatch.fnmatchcase(branch, pattern) for pattern in self.protected_branches)


def config_file_path(repo_root: Path) -> Path:
    """Return `.forgecruise/config.yaml` under `repo_root`."""
    return repo_root / ".forgecruise" / "config.yaml"


def state_dir_path(repo_root: Path) -> Path:
    """Return gitignored runtime state directory `.forgecruise/state`."""
    return repo_root / ".forgecruise" / "state"


def runtime_db_path(repo_root: Path) -> Path:
    """Return SQLite WAL runtime database file path."""
    return state_dir_path(repo_root) / "runtime.db"


def worktrees_dir_path(repo_root: Path) -> Path:
    """Return directory containing isolated per-run Git worktrees."""
    return state_dir_path(repo_root) / "worktrees"


def specs_root_path(repo_root: Path, config: ProjectConfig) -> Path:
    """Return root directory containing `active/`, `archive/`, and `lessons/`."""
    return repo_root / config.spec_dir


def apply_env_overrides(
    config: ProjectConfig,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Apply transient per-machine environment overrides without mutating YAML on disk."""
    source = os.environ if env is None else env
    updates: dict[str, Any] = {}

    raw_runner = source.get(ENV_RUNNER, "").strip().lower()
    if raw_runner:
        try:
            updates["runner"] = RunnerKind(raw_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind)
            raise ConfigError(
                f"Invalid {ENV_RUNNER}={raw_runner!r}; expected one of: {valid}"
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

    if not updates:
        return config
    return config.model_copy(update=updates)


def load_config(
    repo_root: Path,
    *,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Load and validate `.forgecruise/config.yaml` from `repo_root`."""
    cfg_path = config_file_path(repo_root)
    if not cfg_path.is_file():
        raise ConfigError(
            f"Configuration file not found at {cfg_path}. Run `forgecruise init` first."
        )
    try:
        raw_data: Any = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {cfg_path}: {exc}") from exc

    if raw_data is None:
        raw_data = {}
    if not isinstance(raw_data, dict):
        raise ConfigError(f"Expected YAML mapping in {cfg_path}, got {type(raw_data).__name__}")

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
