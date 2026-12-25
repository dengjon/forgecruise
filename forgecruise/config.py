"""Project and multi-project workspace configuration loader for ForgeCruise."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import urllib.parse
import warnings
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from forgecruise._yaml import safe_load_yaml
from forgecruise.models import (
    AllowedPathsMode,
    DispatchMode,
    MergeStrategy,
    ReasoningEffort,
    ReviewScopePolicy,
    TestIntegrityMode,
    validate_git_branch_name,
)

ENV_RUNNER = "FORGECRUISE_RUNNER"
ENV_SANDBOX = "FORGECRUISE_SANDBOX"
ENV_REVIEW_RUNNER = "FORGECRUISE_REVIEW_RUNNER"
ENV_HOST = "FORGECRUISE_HOST"
ENV_CODING_MODEL = "FORGECRUISE_CODING_MODEL"
ENV_CODING_EFFORT = "FORGECRUISE_CODING_EFFORT"
ENV_REVIEW_MODEL = "FORGECRUISE_REVIEW_MODEL"
ENV_REVIEW_EFFORT = "FORGECRUISE_REVIEW_EFFORT"
ENV_CONVERGE_MODEL = "FORGECRUISE_CONVERGE_MODEL"
ENV_CONVERGE_EFFORT = "FORGECRUISE_CONVERGE_EFFORT"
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

_LEGACY_ENV_ANTIGRAVITY_MODEL = "FORGECRUISE_ANTIGRAVITY_MODEL"

DEFAULT_USER_WORKSPACE_FILE = "~/.config/forgecruise/workspace"

PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_NESTED_MAPPING_FIELDS: frozenset[str] = frozenset(
    {"orca", "host_auth", "github_app", "review_policy", "pr_report", "boundary_policy"}
)

_PROJECT_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "project_name",
        "repo_url",
        "repo_path",
        "default_branch",
        "setup_cmd",
        "default_verify_cmd",
        "prepend_worktree_pythonpath",
        "spec_dir",
    }
)

_LOCAL_ONLY_FIELDS: frozenset[str] = frozenset({"verify_proxy_url", "verify_cache_dir"})

VERIFY_ENV_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "npm_config_cache",
        "npm_config_prefer_offline",
    }
)

VERIFY_PROXY_ENV_KEYS: frozenset[str] = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"}
)
VERIFY_NO_PROXY_ENV_KEYS: frozenset[str] = frozenset({"NO_PROXY", "no_proxy"})
VERIFY_ENV_CASE_PAIRS: tuple[tuple[str, str], ...] = (
    ("HTTP_PROXY", "http_proxy"),
    ("HTTPS_PROXY", "https_proxy"),
    ("NO_PROXY", "no_proxy"),
)
_NO_PROXY_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:*\[\]/-]+$")
_NON_DEDICATED_CACHE_ROOTS: frozenset[str] = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/tmp",
        "/usr",
        "/var",
    }
)

_LEGACY_MODEL_KEY_REPLACEMENTS: dict[str, str] = {
    "antigravity_model": "coding_model",
    "review_antigravity_model": "review_model",
    "converge_antigravity_model": "converge_model",
}

_LEGACY_ORCA_REVIEW_KEYS: frozenset[str] = frozenset(
    {"review_agent", "review_model", "review_effort"}
)

_LEGACY_ORCA_CODING_KEYS: dict[str, str] = {
    "coding_model": "coding_model",
    "coding_effort": "coding_effort",
}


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


DEPRECATED_REVIEW_POLICY_SHARDING_KEYS: frozenset[str] = frozenset(
    {
        "max_inline_diff_bytes",
        "shard_large_diffs",
        "shard_diff_threshold_bytes",
        "max_review_shards",
        "max_parallel_shards",
        "max_coverage_recovery_shards",
        "fail_closed_on_tier1_truncation",
    }
)


def _strip_deprecated_review_policy_keys(
    data: dict[str, Any], *, source: str = "review_policy"
) -> dict[str, Any]:
    """Warn and drop deprecated byte-sharding / Tier-1 coverage keys for backward compatibility."""
    found = sorted(k for k in data if k in DEPRECATED_REVIEW_POLICY_SHARDING_KEYS)
    if found:
        joined = ", ".join(found)
        msg = (
            f"Deprecated review_policy key(s) in {source} ignored: {joined}. "
            "Pinned-ref repository inspection replaced diff-byte sharding and Tier-1 coverage "
            "gating; remove these keys from your configuration."
        )
        warnings.warn(msg, DeprecationWarning, stacklevel=3)
        logging.getLogger(__name__).warning("%s", msg)
        for key in found:
            data.pop(key, None)
    return data


def _reject_legacy_poc_keys(data: Any, *, source: str = "review_policy") -> None:
    """Raise an actionable `ConfigError` when removed `poc_*` configuration keys are present."""
    if not isinstance(data, Mapping):
        return
    legacy_keys = sorted(str(key) for key in data if str(key).startswith("poc_"))
    if legacy_keys:
        joined = ", ".join(legacy_keys)
        raise ConfigError(
            f"Unsupported legacy host PoC gate key(s) in {source}: {joined}. "
            "The unsandboxed host PoC execution gate was removed; delete all `poc_*` "
            "keys from your configuration."
        )


def _reject_legacy_model_keys(data: Any, *, source: str = "config") -> None:
    """Raise an actionable `ConfigError` when removed `*_antigravity_model` keys are present."""
    if not isinstance(data, Mapping):
        return
    for old_key, new_key in _LEGACY_MODEL_KEY_REPLACEMENTS.items():
        if old_key in data:
            raise ConfigError(
                f"Unsupported legacy key `{old_key}` in {source}. "
                f"Use the unified runner-agnostic field `{new_key}` "
                "(and optional `*_effort`) instead."
            )
    if "skeptic_verifier_antigravity_model" in data:
        raise ConfigError(
            f"Unsupported legacy key `skeptic_verifier_antigravity_model` in {source}. "
            "Use `review_policy.skeptic_verifier_model` "
            "(and optional `review_policy.skeptic_verifier_effort`) instead."
        )


def _reject_legacy_orca_keys(data: Any, *, source: str = "orca") -> None:
    """Raise an actionable `ConfigError` when removed `orca.review_*` or `orca.coding_*` exist."""
    if not isinstance(data, Mapping):
        return
    bad_review = sorted(_LEGACY_ORCA_REVIEW_KEYS.intersection(str(k) for k in data))
    if bad_review:
        joined = ", ".join(f"orca.{k}" for k in bad_review)
        raise ConfigError(
            f"Unsupported legacy Orca review key(s) in {source}: {joined}. "
            "Independent Review always runs headless; configure `review_runner`, "
            "`review_model`, and `review_effort` instead."
        )
    bad_coding = sorted(k for k in _LEGACY_ORCA_CODING_KEYS if k in data)
    if bad_coding:
        joined = ", ".join(f"orca.{k}" for k in bad_coding)
        replacements = ", ".join(f"`{_LEGACY_ORCA_CODING_KEYS[k]}`" for k in bad_coding)
        raise ConfigError(
            f"Unsupported duplicate Orca key(s) in {source}: {joined}. "
            f"Configure top-level {replacements} (or per-Spec frontmatter) instead."
        )


_reject_legacy_orca_review_keys = _reject_legacy_orca_keys


def _reject_orca_review_runner(value: Any, *, source: str = "config") -> None:
    """Reject `review_runner: orca` with a clear `ConfigError`."""
    if value is None:
        return
    normalized = value.value if isinstance(value, RunnerKind) else str(value).strip().lower()
    if normalized == RunnerKind.ORCA.value:
        raise ConfigError(
            f"Invalid `review_runner: orca` in {source}: Independent Review always runs "
            "headless. Set `review_runner` to `antigravity`, `codex`, or `mock`."
        )


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _safe_key_label(raw: Any, fallback: str) -> str:
    if (
        isinstance(raw, str)
        and raw
        and len(raw) <= 64
        and "=" not in raw
        and "://" not in raw
        and "@" not in raw
        and not _has_control_chars(raw)
        and not any(ch.isspace() for ch in raw)
    ):
        return raw
    return fallback


def validate_verify_env_allowlist(
    values: Any,
    *,
    err_cls: type[Exception] = ConfigError,
) -> list[str]:
    """Validate `verify_env_allowlist` strictly against the exact 8 non-sensitive keys."""
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise err_cls("Invalid verify_env_allowlist: expected a list of allowed key names.")
    seen: list[str] = []
    for item in values:
        if not isinstance(item, str) or item not in VERIFY_ENV_ALLOWED_KEYS:
            label = _safe_key_label(item, "<invalid>")
            raise err_cls(f"Unsupported key in verify_env_allowlist: {label}")
        if item not in seen:
            seen.append(item)
    return seen


def validate_verify_proxy_url(
    value: Any,
    *,
    key_name: str = "verify_proxy_url",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a verify proxy URL as http(s)://host:port without credentials or query strings."""
    invalid_msg = (
        f"Invalid proxy URL for {key_name!r}: must be http(s)://host:port without "
        "credentials or query strings."
    )
    if not isinstance(value, str) or not value:
        raise err_cls(invalid_msg)
    if (
        _has_control_chars(value)
        or any(ch.isspace() for ch in value)
        or "@" in value
        or "?" in value
        or "#" in value
    ):
        raise err_cls(invalid_msg)
    if not value.lower().startswith(("http://", "https://")):
        raise err_cls(invalid_msg)
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        raise err_cls(invalid_msg) from None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise err_cls(invalid_msg)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise err_cls(invalid_msg)
    hostname = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    if (
        not hostname
        or port is None
        or not (1 <= port <= 65535)
        or any(ch in hostname for ch in ("\\", "/", ",", ";", "'", '"'))
    ):
        raise err_cls(invalid_msg)
    return value


def validate_verify_cache_dir(
    value: Any,
    *,
    key_name: str = "verify_cache_dir",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a local dedicated absolute directory path without traversal or control chars."""
    if not isinstance(value, str) or not value:
        raise err_cls(
            f"Invalid cache directory for {key_name!r}: must be an absolute local dedicated "
            "directory path without relative traversal or control characters."
        )
    if _has_control_chars(value) or value != value.strip() or "\\" in value:
        raise err_cls(
            f"Invalid cache directory for {key_name!r}: must be an absolute local dedicated "
            "directory path without relative traversal or control characters."
        )
    if not value.startswith("/") or value.startswith("//"):
        raise err_cls(
            f"Invalid cache directory for {key_name!r}: must be an absolute local dedicated "
            "directory path without relative traversal or control characters."
        )
    raw_segments = value.split("/")
    if any(seg in {".", ".."} for seg in raw_segments):
        raise err_cls(
            f"Invalid cache directory for {key_name!r}: must be an absolute local dedicated "
            "directory path without relative traversal or control characters."
        )
    normalized = "/" + "/".join(seg for seg in raw_segments if seg)
    if normalized in _NON_DEDICATED_CACHE_ROOTS:
        raise err_cls(
            f"Invalid cache directory for {key_name!r}: must be an absolute local dedicated "
            "directory path without relative traversal or control characters."
        )
    return value


def validate_verify_no_proxy(
    value: Any,
    *,
    key_name: str = "NO_PROXY",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a NO_PROXY/no_proxy host/domain/CIDR exclusion list without control chars."""
    if not isinstance(value, str) or not value:
        raise err_cls(f"Invalid value for {key_name!r}.")
    if _has_control_chars(value) or "@" in value or "?" in value or "#" in value or "://" in value:
        raise err_cls(f"Invalid value for {key_name!r}.")
    tokens = [part.strip() for part in value.split(",")]
    if not tokens or any(not tok or not _NO_PROXY_TOKEN_RE.match(tok) for tok in tokens):
        raise err_cls(f"Invalid value for {key_name!r}.")
    return value


def validate_verify_prefer_offline(
    value: Any,
    *,
    key_name: str = "npm_config_prefer_offline",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate `npm_config_prefer_offline` boolean string."""
    if not isinstance(value, str) or _has_control_chars(value) or value != value.strip():
        raise err_cls(f"Invalid value for {key_name!r}.")
    if value.lower() not in {"true", "false", "1", "0"}:
        raise err_cls(f"Invalid value for {key_name!r}.")
    return value


def validate_verify_env_value(
    key: str,
    value: Any,
    *,
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate an allowlisted verify environment variable value, reporting only key name."""
    if key in VERIFY_PROXY_ENV_KEYS:
        return validate_verify_proxy_url(value, key_name=key, err_cls=err_cls)
    if key in VERIFY_NO_PROXY_ENV_KEYS:
        return validate_verify_no_proxy(value, key_name=key, err_cls=err_cls)
    if key == "npm_config_cache":
        return validate_verify_cache_dir(value, key_name=key, err_cls=err_cls)
    if key == "npm_config_prefer_offline":
        return validate_verify_prefer_offline(value, key_name=key, err_cls=err_cls)
    label = _safe_key_label(key, "<invalid>")
    raise err_cls(f"Unsupported verify environment key: {label}")


def _reject_local_only_keys(data: Any, *, source: str) -> None:
    """Reject machine-specific local-only verify keys from shared config files."""
    if not isinstance(data, Mapping):
        return
    bad = sorted(_LOCAL_ONLY_FIELDS.intersection(str(k) for k in data))
    if bad:
        joined = ", ".join(bad)
        raise ConfigError(
            f"Local-only configuration key(s) not allowed in {source}: {joined}. "
            "Configure machine-specific proxy/cache overrides in gitignored "
            "`.forgecruise/local.yaml` instead."
        )


def _normalize_optional_effort(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        return cleaned or None
    return value


def _validate_nested_mapping_types(data: Mapping[str, Any], *, source: str) -> None:
    """Ensure nested section keys hold mappings (or `None`), never scalars like `orca: true`."""
    for field_name in _NESTED_MAPPING_FIELDS:
        if field_name not in data:
            continue
        val = data[field_name]
        if val is None or isinstance(val, (Mapping, BaseModel)):
            continue
        raise ConfigError(
            f"Invalid configuration in {source}: `{field_name}` must be a YAML mapping "
            f"or null, got {type(val).__name__}."
        )


def _validate_layer_constraints(data: Mapping[str, Any], *, source: str) -> None:
    """Run legacy-key, nested-type, and review_runner checks on a single config mapping."""
    _reject_legacy_poc_keys(data, source=source)
    _reject_legacy_model_keys(data, source=source)
    _validate_nested_mapping_types(data, source=source)
    if "review_runner" in data:
        _reject_orca_review_runner(data["review_runner"], source=source)
    rp = data.get("review_policy")
    if isinstance(rp, Mapping):
        _reject_legacy_poc_keys(rp, source=f"{source} (review_policy)")
        _reject_legacy_model_keys(rp, source=f"{source} (review_policy)")
        if "council" in rp:
            council_val = rp["council"]
            if council_val is not None and not isinstance(council_val, (Mapping, BaseModel)):
                raise ConfigError(
                    f"Invalid configuration in {source} (review_policy): `council` must be "
                    f"a YAML mapping or null, got {type(council_val).__name__}."
                )
    orca = data.get("orca")
    if isinstance(orca, Mapping):
        _reject_legacy_orca_review_keys(orca, source=f"{source} (orca)")


class PrReportConfig(BaseModel):
    """Control-plane policy for autonomous Pull Request report rendering and refresh."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["structured", "minimal"] = "structured"
    include_diff_summary: bool = True
    max_changed_files_listed: int = Field(default=30, ge=5, le=200)
    max_body_bytes: int = Field(default=48 * 1024, ge=4 * 1024, le=60 * 1024)
    refresh_after_convergence: bool = True
    enable_coding_notes: bool = True


class BoundaryPolicyConfig(BaseModel):
    """Declarative boundary governance policy for paths, test integrity, and diff budgets."""

    model_config = ConfigDict(extra="forbid")

    allowed_paths_mode: AllowedPathsMode = Field(default=AllowedPathsMode.HARD)
    test_integrity_mode: TestIntegrityMode = Field(default=TestIntegrityMode.AUDIT)
    test_paths: list[str] = Field(
        default_factory=lambda: ["tests/", "web/src/**/*.test.*", "**/*.spec.*"]
    )
    verification_control_paths: list[str] = Field(
        default_factory=lambda: [
            "**/conftest.py",
            "conftest.py",
            "pytest.ini",
            "pyproject.toml",
            "setup.cfg",
            "tox.ini",
            "vite.config.*",
            "vitest.config.*",
            "web/vite.config.*",
            "web/vitest.config.*",
            "**/testSetup.*",
            "**/setupTests.*",
        ]
    )
    max_files_warning: int = Field(default=25, ge=1, le=500)
    max_lines_warning: int = Field(default=1200, ge=50, le=50000)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator("test_paths", "verification_control_paths")
    @classmethod
    def _validate_policy_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]


def compute_boundary_policy_digest(
    protected_paths: Sequence[str],
    boundary_policy: BoundaryPolicyConfig,
) -> str:
    """Return a deterministic SHA-256 hex digest over effective boundary policy settings."""
    payload = {
        "protected_paths": sorted({_normalize_rel_prefix(item) for item in protected_paths}),
        "allowed_paths_mode": boundary_policy.allowed_paths_mode.value,
        "test_integrity_mode": boundary_policy.test_integrity_mode.value,
        "test_paths": sorted({_normalize_rel_prefix(item) for item in boundary_policy.test_paths}),
        "verification_control_paths": sorted(
            {_normalize_rel_prefix(item) for item in boundary_policy.verification_control_paths}
        ),
        "max_files_warning": boundary_policy.max_files_warning,
        "max_lines_warning": boundary_policy.max_lines_warning,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CouncilMemberConfig(BaseModel):
    """Single heterogeneous Council seat runner/model/effort specification."""

    model_config = ConfigDict(extra="forbid")

    runner: Literal[RunnerKind.ANTIGRAVITY, RunnerKind.CODEX]
    model: str | None = Field(default=None)
    effort: ReasoningEffort | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _normalize_member_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        if "runner" in copied and isinstance(copied["runner"], str):
            raw_runner = copied["runner"].strip().lower()
            try:
                copied["runner"] = RunnerKind(raw_runner)
            except ValueError:
                copied["runner"] = raw_runner
        if "effort" in copied:
            copied["effort"] = _normalize_optional_effort(copied["effort"])
        return copied

    @field_validator("model")
    @classmethod
    def _validate_member_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("Council member model cannot contain ASCII control characters")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Council member model cannot be empty or whitespace-only")
        return cleaned


class CouncilPolicyConfig(BaseModel):
    """Multi-seat blind Council review policy for protected branches and Promotion PRs."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "blocking", "advisory", "off"] = Field(default="auto")
    seats: int = Field(default=3, ge=1, le=5)
    max_parallel_seats: int = Field(default=3, ge=1, le=5)
    on_protected_branches: bool = Field(default=True)
    on_promotion: bool = Field(default=True)
    auto_detect_peer_runner: bool = Field(default=True)
    unavailable_seat_policy: Literal["peer_runner", "fail_closed"] = Field(default="peer_runner")
    members: list[CouncilMemberConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_council_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        if "mode" in copied and isinstance(copied["mode"], str):
            copied["mode"] = copied["mode"].strip().lower()
        if "unavailable_seat_policy" in copied and isinstance(
            copied["unavailable_seat_policy"], str
        ):
            copied["unavailable_seat_policy"] = copied["unavailable_seat_policy"].strip().lower()
        return copied

    @model_validator(mode="after")
    def _validate_member_count(self) -> CouncilPolicyConfig:
        if len(self.members) > self.seats:
            raise ValueError(
                f"review_policy.council.members has {len(self.members)} entries, "
                f"exceeding seats={self.seats}"
            )
        return self


class ReviewPolicyConfig(BaseModel):
    """Control-plane policy governing review scoping, evidence, and convergence."""

    model_config = ConfigDict(extra="forbid")

    scope_policy: ReviewScopePolicy = Field(default=ReviewScopePolicy.FROZEN_DELTA)
    require_evidence_trace: bool = Field(default=False)
    enforce_monotonic_convergence: bool = Field(default=True)
    max_stagnant_rounds: int = Field(default=1, ge=1, le=5)
    skeptic_verifier_mode: Literal["auto", "off", "blocking_only", "all"] = Field(default="auto")
    skeptic_verifier_runner: RunnerKind | None = Field(default=None)
    skeptic_verifier_model: str | None = Field(default=None)
    skeptic_verifier_effort: ReasoningEffort | None = Field(default=None)
    promotion_final_audit: bool = Field(default=True)
    final_audit_on_truncation: bool = Field(default=True)
    final_audit_max_subcalls: int = Field(default=4, ge=1, le=12)
    council: CouncilPolicyConfig = Field(default_factory=CouncilPolicyConfig)

    @model_validator(mode="before")
    @classmethod
    def _check_legacy_keys(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            _reject_legacy_poc_keys(data, source="review_policy")
            _reject_legacy_model_keys(data, source="review_policy")
            copied = _strip_deprecated_review_policy_keys(dict(data), source="review_policy")
            if "skeptic_verifier_effort" in copied:
                copied["skeptic_verifier_effort"] = _normalize_optional_effort(
                    copied["skeptic_verifier_effort"]
                )
            if "council" in copied:
                raw_council = copied["council"]
                if raw_council is None:
                    copied.pop("council")
                elif not isinstance(raw_council, (Mapping, BaseModel)):
                    raise ConfigError(
                        "Invalid configuration in review_policy: `council` must be a YAML "
                        f"mapping or null, got {type(raw_council).__name__}."
                    )
            return copied
        return data

    @field_validator("skeptic_verifier_runner")
    @classmethod
    def _validate_skeptic_runner(cls, value: RunnerKind | None) -> RunnerKind | None:
        if value == RunnerKind.ORCA:
            raise ConfigError("Invalid skeptic_verifier_runner: orca. Choose a headless runner.")
        return value

    @field_validator("skeptic_verifier_model")
    @classmethod
    def _strip_optional_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class OrcaConfig(BaseModel):
    """Optional Orca ADE integration configuration for worktrees and visible coding sessions."""

    model_config = ConfigDict(extra="forbid")

    cli_bin: str | None = None
    repo_selector: str | None = None
    coding_agent: str = Field(default="antigravity", min_length=1)
    surface: Literal["chat", "terminal"] = Field(default="chat")
    setup_policy: Literal["inherit", "run", "skip"] = Field(default="skip")
    environment: str | None = None
    turn_timeout_sec: int | None = Field(default=None, ge=30, le=7200)
    poll_interval_sec: float = Field(default=2.0, ge=0.2, le=30.0)
    keep_worktree_on_needs_human: bool = Field(default=True)
    auto_register_repo: bool = Field(default=True)

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_orca_fields(cls, data: Any) -> Any:
        _reject_legacy_orca_keys(data, source="orca")
        return data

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


def _strip_default_port(host: str, scheme: str) -> str:
    """Strip standard default ports (`:443` for https, `:80` for http, `:22` for ssh)."""
    lower_host = host.lower()
    default_ports = {"https": ":443", "http": ":80", "ssh": ":22"}
    suffix = default_ports.get(scheme.lower())
    if suffix and lower_host.endswith(suffix):
        return lower_host[: -len(suffix)]
    return lower_host


def normalize_git_url(raw: str) -> str:
    """Normalize HTTPS/SSH/file Git remote URLs to a canonical `<host>/<owner>/<repo>` key."""
    cleaned = raw.strip()
    if not cleaned:
        return ""

    # file:// URL syntax: file:///path/to/repo.git or file://localhost/path/to/repo.git
    if cleaned.lower().startswith("file://"):
        file_rest = cleaned[7:]
        if file_rest.lower().startswith("localhost/"):
            file_rest = file_rest[len("localhost") :]
        try:
            resolved = Path(file_rest).expanduser().resolve().as_posix().rstrip("/")
        except OSError:
            resolved = file_rest.rstrip("/")
        return resolved.lower().removesuffix(".git").rstrip("/")

    # Standard URL syntax: https://..., http://..., ssh://git@...
    scheme_match = re.match(
        r"^([a-zA-Z][a-zA-Z0-9+.-]*)://(?:[^@/\s]+@)?([^/\s]+)/(.+)$",
        cleaned,
    )
    if scheme_match:
        scheme = scheme_match.group(1)
        host = scheme_match.group(2)
        path_part = scheme_match.group(3)
        norm_host = _strip_default_port(host, scheme)
        norm_path = path_part.strip("/").lower().removesuffix(".git").rstrip("/")
        return f"{norm_host}/{norm_path}"

    # SCP-like syntax: git@github.com:org/repo.git
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if scp_match and "://" not in cleaned:
        host, path_part = scp_match.group(1), scp_match.group(2)
        norm_host = _strip_default_port(host, "ssh")
        norm_path = path_part.strip("/").lower().removesuffix(".git").rstrip("/")
        return f"{norm_host}/{norm_path}"

    # Local filesystem path fallback
    try:
        resolved = Path(cleaned).expanduser().resolve().as_posix().rstrip("/")
    except OSError:
        resolved = cleaned.rstrip("/")
    return resolved.lower().removesuffix(".git").rstrip("/")


_SEMVER_RE = re.compile(
    r"^\s*v?(?P<core>\d+(?:\.\d+)*)"
    r"(?:(?P<sep>[-.]?)(?P<pre>[A-Za-z][0-9A-Za-z.-]*)|-(?P<dash_pre>[0-9A-Za-z.-]+))?"
    r"(?:\+.*)?\s*$"
)

_PRERELEASE_STAGE_ORDER: dict[str, int] = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "c": 3,
    "pre": 3,
    "preview": 3,
    "rc": 3,
}


def _parse_prerelease_tokens(raw_pre: str) -> tuple[int, tuple[tuple[int, int, str], ...]]:
    """Parse pre-release / post-release tags into a totally ordered comparison key.

    Returns `(release_rank, tokens)` where `release_rank` is:
    - `0` for pre-releases (`dev`, `alpha`, `beta`, `rc`, `-...`)
    - `1` for final releases (no pre-release suffix)
    - `2` for post-releases (`post1`, `.post2`)
    """
    parts = [seg for seg in re.split(r"[.-]", raw_pre) if seg]
    expanded: list[str] = []
    for part in parts:
        # Split PEP-440 combined tokens like `rc1`, `a2`, `beta10`, `post1`
        split_match = re.match(r"^([A-Za-z]+)(\d+)$", part)
        if split_match:
            expanded.append(split_match.group(1))
            expanded.append(split_match.group(2))
        else:
            expanded.append(part)

    if expanded and expanded[0].lower() == "post":
        post_tokens: list[tuple[int, int, str]] = []
        for tok in expanded[1:]:
            if tok.isdigit():
                post_tokens.append((0, int(tok), ""))
            else:
                post_tokens.append((1, 0, tok.lower()))
        return 2, tuple(post_tokens)

    tokens: list[tuple[int, int, str]] = []
    for tok in expanded:
        if tok.isdigit():
            tokens.append((0, int(tok), ""))
        else:
            lower = tok.lower()
            stage_rank = _PRERELEASE_STAGE_ORDER.get(lower, 10)
            canonical = {
                "a": "alpha",
                "b": "beta",
                "c": "rc",
                "pre": "rc",
                "preview": "rc",
            }.get(lower, lower)
            tokens.append((1, stage_rank, canonical))
    return 0, tuple(tokens)


def _parse_semver_key(
    raw: str,
) -> tuple[tuple[int, int, int, tuple[int, ...]], int, tuple[tuple[int, int, str], ...]]:
    """Parse a SemVer / PEP-440 version string into a strictly comparable tuple."""
    match = _SEMVER_RE.match(raw)
    if not match:
        nums = [int(seg) for seg in re.findall(r"\d+", raw)]
        major = nums[0] if len(nums) > 0 else 0
        minor = nums[1] if len(nums) > 1 else 0
        patch = nums[2] if len(nums) > 2 else 0
        extra = tuple(nums[3:])
        return ((major, minor, patch, extra), 1, ())

    core_nums = [int(seg) for seg in match.group("core").split(".")]
    major = core_nums[0] if len(core_nums) > 0 else 0
    minor = core_nums[1] if len(core_nums) > 1 else 0
    patch = core_nums[2] if len(core_nums) > 2 else 0
    extra = tuple(core_nums[3:])
    raw_pre = match.group("pre") or match.group("dash_pre")
    if raw_pre:
        rank, tokens = _parse_prerelease_tokens(raw_pre)
    else:
        rank, tokens = 1, ()
    return ((major, minor, patch, extra), rank, tokens)


def is_engine_version_compatible(current: str, minimum: str) -> bool:
    """Return True when `current` engine version is >= `minimum` under SemVer/PEP-440 order."""
    return _parse_semver_key(current) >= _parse_semver_key(minimum)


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
    verify_env_allowlist: list[str] = Field(default_factory=list)
    verify_transient_retries: int = Field(default=0, ge=0, le=3)
    verify_total_budget_sec: int | None = Field(default=None, ge=1, le=7200)
    verify_proxy_url: str | None = None
    verify_cache_dir: str | None = None
    max_concurrent_runs: int = Field(default=2, ge=1, le=32)
    max_concurrent_verify: int | None = Field(default=None, ge=1, le=32)
    max_concurrent_agent_calls: int | None = Field(default=None, ge=1, le=64)
    path_overlap_policy: PathOverlapPolicy = Field(default=PathOverlapPolicy.DEFER)
    merge_freshness_policy: MergeFreshnessPolicy = Field(
        default=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
    )
    shutdown_grace_sec: int = Field(default=60, ge=0, le=3600)
    max_autofix_rounds: int = Field(default=2, ge=0, le=10)
    auto_resolve_conflicts: bool = Field(default=True)
    max_conflict_resolve_rounds: int = Field(default=2, ge=0, le=3)
    coding_timeout_sec: int = Field(default=1800, ge=30, le=7200)
    review_timeout_sec: int = Field(default=900, ge=30, le=7200)
    max_coding_continuations: int = Field(default=2, ge=0, le=5)
    spec_dir: str = Field(default="specs", min_length=1)
    sandbox: SandboxKind = Field(default=SandboxKind.GIT)
    runner: RunnerKind = Field(default=RunnerKind.MOCK)
    review_runner: RunnerKind | None = None
    coding_model: str | None = None
    coding_effort: ReasoningEffort | None = None
    review_model: str | None = None
    review_effort: ReasoningEffort | None = None
    converge_model: str | None = None
    converge_effort: ReasoningEffort | None = None
    orca: OrcaConfig | None = None
    host: HostKind = Field(default=HostKind.LOCAL)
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
    owner_filter: str | None = None
    host_id: str | None = None
    host_auth: HostAuthConfig | None = None
    default_merge_strategy: MergeStrategy = Field(default=MergeStrategy.SQUASH)
    default_promotion_merge_strategy: MergeStrategy = Field(default=MergeStrategy.MERGE)
    promotion_autofix: bool = Field(default=True)
    require_checks_on_unprotected: bool = Field(default=False)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)
    pr_report: PrReportConfig = Field(default_factory=PrReportConfig)
    boundary_policy: BoundaryPolicyConfig = Field(default_factory=BoundaryPolicyConfig)

    @model_validator(mode="before")
    @classmethod
    def _validate_raw_project_config(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        _validate_layer_constraints(data, source="project config")
        copied = dict(data)
        if "review_policy" in copied and copied["review_policy"] is None:
            copied.pop("review_policy")
        if "pr_report" in copied and copied["pr_report"] is None:
            copied.pop("pr_report")
        if "boundary_policy" in copied and copied["boundary_policy"] is None:
            copied.pop("boundary_policy")
        if "verify_env_allowlist" in copied and copied["verify_env_allowlist"] is None:
            copied.pop("verify_env_allowlist")
        for effort_key in ("coding_effort", "review_effort", "converge_effort"):
            if effort_key in copied:
                copied[effort_key] = _normalize_optional_effort(copied[effort_key])
        return copied

    @field_validator("verify_env_allowlist", mode="before")
    @classmethod
    def _validate_verify_env_allowlist(cls, value: Any) -> list[str]:
        return validate_verify_env_allowlist(value, err_cls=ConfigError)

    @field_validator("verify_proxy_url", mode="before")
    @classmethod
    def _validate_verify_proxy_url(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_verify_proxy_url(value, key_name="verify_proxy_url", err_cls=ConfigError)

    @field_validator("verify_cache_dir", mode="before")
    @classmethod
    def _validate_verify_cache_dir(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_verify_cache_dir(value, key_name="verify_cache_dir", err_cls=ConfigError)

    @field_validator("verify_transient_retries", mode="before")
    @classmethod
    def _reject_bool_verify_retries(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("verify_transient_retries must be an integer between 0 and 3")
        return value

    @field_validator("verify_total_budget_sec", mode="before")
    @classmethod
    def _reject_bool_verify_budget(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("verify_total_budget_sec must be a positive integer")
        return value

    @field_validator("max_conflict_resolve_rounds", mode="before")
    @classmethod
    def _reject_bool_conflict_resolve_rounds(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("max_conflict_resolve_rounds must be an integer between 0 and 3")
        return value

    @field_validator("review_runner")
    @classmethod
    def _validate_review_runner(cls, value: RunnerKind | None) -> RunnerKind | None:
        _reject_orca_review_runner(value, source="project config")
        return value

    @field_validator("protected_paths")
    @classmethod
    def _validate_protected_paths(cls, values: list[str]) -> list[str]:
        return [_normalize_rel_prefix(item) for item in values]

    @field_validator("spec_dir")
    @classmethod
    def _validate_spec_dir(cls, value: str) -> str:
        directory = _normalize_rel_prefix(value).rstrip("/")
        if directory in {"", "."}:
            raise ValueError("spec_dir must name a subdirectory")
        return directory

    @field_validator("handoff_branch", "default_branch")
    @classmethod
    def _validate_branch(cls, value: str) -> str:
        return validate_git_branch_name(value)

    @field_validator(
        "repo_url",
        "repo_path",
        "setup_cmd",
        "coding_model",
        "review_model",
        "converge_model",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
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


_ALL_PROJECT_FIELDS: frozenset[str] = frozenset(ProjectConfig.model_fields)
_WORKSPACE_DEFAULT_FIELDS: frozenset[str] = (
    _ALL_PROJECT_FIELDS - _PROJECT_ONLY_FIELDS - _LOCAL_ONLY_FIELDS
)
_LOCAL_OVERRIDE_ALLOWED_FIELDS: frozenset[str] = _ALL_PROJECT_FIELDS - {"project_name"}


def deep_merge_config_dicts(
    base: Mapping[str, Any],
    override: Mapping[str, Any],
    *,
    source: str = "override",
) -> dict[str, Any]:
    """Recursively overlay `override` onto `base`, supporting explicit `None` clearing.

    - Absent key in `override`: inherited value in `base` is preserved.
    - Explicit `None` in `override`: clears the inherited scalar or nested mapping to `None`.
    - Non-mapping value for a nested config section (`orca`, `host_auth`, `github_app`,
      `review_policy`): raises `ConfigError` cleanly instead of `TypeError`.
    - `host_auth` with a different `provider`: replaces the lower-layer `host_auth` dict cleanly.
    """
    _validate_layer_constraints(override, source=source)
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if val is None:
            merged[key] = None
            continue

        if isinstance(val, BaseModel):
            val = val.model_dump(mode="python", exclude_unset=True)

        if key in _NESTED_MAPPING_FIELDS:
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `{key}` must be a YAML mapping "
                    f"or null, got {type(val).__name__}."
                )
            base_val = merged.get(key)
            if isinstance(base_val, BaseModel):
                base_val = base_val.model_dump(mode="python")
            if isinstance(base_val, Mapping):
                if key == "host_auth":
                    over_provider = val.get("provider")
                    base_provider = base_val.get("provider")
                    if over_provider and base_provider and str(over_provider) != str(base_provider):
                        merged[key] = dict(val)
                        continue
                merged[key] = deep_merge_config_dicts(base_val, val, source=f"{source}.{key}")
            else:
                merged[key] = dict(val)
        elif isinstance(val, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge_config_dicts(merged[key], val, source=f"{source}.{key}")
        else:
            merged[key] = val
    return merged


def _extract_workspace_defaults_dict(raw_ws: Mapping[str, Any], *, source: str) -> dict[str, Any]:
    """Extract layered default keys from raw `workspace.yaml` (flat and/or `defaults:` block)."""
    _validate_layer_constraints(raw_ws, source=source)
    defaults_block = raw_ws.get("defaults")
    base: dict[str, Any] = {}
    if defaults_block is not None:
        if isinstance(defaults_block, BaseModel):
            base = defaults_block.model_dump(mode="python", exclude_unset=True)
        elif isinstance(defaults_block, Mapping):
            _validate_layer_constraints(defaults_block, source=f"{source} (defaults)")
            base = dict(defaults_block)
        else:
            raise ConfigError(
                f"Invalid configuration in {source}: `defaults` must be a YAML mapping "
                f"or null, got {type(defaults_block).__name__}."
            )

    flat_overrides = {key: val for key, val in raw_ws.items() if key in _WORKSPACE_DEFAULT_FIELDS}
    if not flat_overrides:
        return base
    return deep_merge_config_dicts(base, flat_overrides, source=source)


class WorkspaceConfig(BaseModel):
    """Thin workspace wrapper at `.forgecruise/workspace.yaml` delegating to `ProjectConfig`."""

    model_config = ConfigDict(extra="forbid")

    projects_dir: str = Field(default="projects", min_length=1)
    min_engine_version: str | None = None
    defaults: ProjectConfig = Field(default_factory=ProjectConfig)

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

    @model_validator(mode="before")
    @classmethod
    def _fold_workspace_defaults(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        _validate_layer_constraints(data, source="workspace.yaml")
        _reject_local_only_keys(data, source="workspace.yaml")
        wrapper: dict[str, Any] = {}
        raw_defaults: dict[str, Any] = {}

        if "defaults" in data and data["defaults"] is not None:
            raw_block = data["defaults"]
            if isinstance(raw_block, ProjectConfig):
                raw_defaults = raw_block.model_dump(mode="python")
                _reject_local_only_keys(
                    {k: v for k, v in raw_defaults.items() if v is not None},
                    source="workspace.yaml (defaults)",
                )
            elif isinstance(raw_block, Mapping):
                _validate_layer_constraints(raw_block, source="workspace.yaml (defaults)")
                _reject_local_only_keys(raw_block, source="workspace.yaml (defaults)")
                unknown_in_defaults = sorted(set(raw_block.keys()) - _WORKSPACE_DEFAULT_FIELDS)
                if unknown_in_defaults:
                    raise ConfigError(
                        "Invalid workspace default key(s) in workspace.yaml (defaults): "
                        f"{', '.join(unknown_in_defaults)}"
                    )
                raw_defaults = dict(raw_block)
            else:
                raise ConfigError(
                    "Invalid configuration in workspace.yaml: `defaults` must be a YAML "
                    f"mapping or null, got {type(raw_block).__name__}."
                )

        flat_defaults: dict[str, Any] = {}
        for key, val in data.items():
            if key in {"projects_dir", "min_engine_version"}:
                wrapper[key] = val
            elif key == "defaults":
                continue
            elif key in _WORKSPACE_DEFAULT_FIELDS:
                flat_defaults[key] = val
            else:
                # Preserve unknown / project-only keys so extra="forbid" rejects them cleanly
                wrapper[key] = val

        if flat_defaults:
            raw_defaults = deep_merge_config_dicts(
                raw_defaults, flat_defaults, source="workspace.yaml"
            )
        if raw_defaults:
            wrapper["defaults"] = raw_defaults
        return wrapper

    @field_validator("projects_dir")
    @classmethod
    def _validate_projects_dir(cls, value: str) -> str:
        return _normalize_rel_prefix(value).rstrip("/")

    @field_validator("min_engine_version")
    @classmethod
    def _strip_optional_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> WorkspaceConfig:
        """Copy `WorkspaceConfig`, routing shared default field updates into `self.defaults`."""
        if not update:
            return super().model_copy(deep=deep)
        wrapper_updates: dict[str, Any] = {}
        default_updates: dict[str, Any] = {}
        for key, val in update.items():
            if key in {"projects_dir", "min_engine_version", "defaults"}:
                wrapper_updates[key] = val
            elif key in _WORKSPACE_DEFAULT_FIELDS:
                default_updates[key] = val
            else:
                wrapper_updates[key] = val
        if default_updates:
            base_defaults = wrapper_updates.get("defaults", self.defaults)
            if isinstance(base_defaults, ProjectConfig):
                wrapper_updates["defaults"] = base_defaults.model_copy(
                    update=default_updates, deep=deep
                )
        return super().model_copy(update=wrapper_updates, deep=deep)

    # Typed read-only forwarders for callers accessing shared workspace defaults directly.
    @property
    def protected_branches(self) -> list[str]:
        return self.defaults.protected_branches

    @property
    def protected_paths(self) -> list[str]:
        return self.defaults.protected_paths

    @property
    def max_concurrent_runs(self) -> int:
        return self.defaults.max_concurrent_runs

    @property
    def max_autofix_rounds(self) -> int:
        return self.defaults.max_autofix_rounds

    @property
    def auto_resolve_conflicts(self) -> bool:
        return self.defaults.auto_resolve_conflicts

    @property
    def max_conflict_resolve_rounds(self) -> int:
        return self.defaults.max_conflict_resolve_rounds

    @property
    def runner(self) -> RunnerKind:
        return self.defaults.runner

    @property
    def host(self) -> HostKind:
        return self.defaults.host

    @property
    def github_app(self) -> GitHubAppConfig | None:
        return self.defaults.github_app

    @property
    def worker_role(self) -> WorkerRole:
        return self.defaults.worker_role

    @property
    def handoff_mode(self) -> HandoffMode:
        return self.defaults.handoff_mode

    @property
    def handoff_branch(self) -> str:
        return self.defaults.handoff_branch

    @property
    def pr_creation_mode(self) -> PrCreationMode:
        return self.defaults.pr_creation_mode

    @property
    def default_dispatch_mode(self) -> DispatchMode:
        return self.defaults.default_dispatch_mode

    @property
    def owner_filter(self) -> str | None:
        return self.defaults.owner_filter

    @property
    def pr_report(self) -> PrReportConfig:
        return self.defaults.pr_report

    @property
    def boundary_policy(self) -> BoundaryPolicyConfig:
        return self.defaults.boundary_policy

    def __getattr__(self, name: str) -> Any:
        if name in _WORKSPACE_DEFAULT_FIELDS:
            return getattr(self.defaults, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def to_flat_dict(self) -> dict[str, Any]:
        """Serialize workspace config as flat YAML-compatible dict (omitting `None` defaults)."""
        payload: dict[str, Any] = {"projects_dir": self.projects_dir}
        if self.min_engine_version is not None:
            payload["min_engine_version"] = self.min_engine_version
        dumped_defaults = self.defaults.model_dump(mode="json", exclude_none=True)
        for key, val in dumped_defaults.items():
            if key in _WORKSPACE_DEFAULT_FIELDS:
                payload[key] = val
        return payload


def _validate_overlay_mapping(
    raw: Mapping[str, Any],
    *,
    allowed_keys: frozenset[str],
    source: str,
) -> dict[str, Any]:
    """Validate a raw partial override dict (preserving explicit `None` keys for clearing)."""
    _validate_layer_constraints(raw, source=source)

    unknown = sorted(set(raw.keys()) - allowed_keys)
    if unknown:
        raise ConfigError(f"Unknown configuration key(s) in {source}: {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    probe_top: dict[str, Any] = {}

    for key, val in raw.items():
        if val is None:
            cleaned[key] = None
            continue

        if isinstance(val, BaseModel):
            val = val.model_dump(mode="python", exclude_unset=True)

        if key == "orca":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(set(val.keys()) - set(OrcaConfig.model_fields))
            if sub_unknown:
                raise ConfigError(f"Unknown key(s) in {source} (orca): {', '.join(sub_unknown)}")
            non_null = {k: v for k, v in val.items() if v is not None}
            try:
                OrcaConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `orca` override in {source}: {exc}") from exc
            cleaned[key] = dict(val)
        elif key == "review_policy":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(
                set(val.keys())
                - set(ReviewPolicyConfig.model_fields)
                - DEPRECATED_REVIEW_POLICY_SHARDING_KEYS
            )
            if sub_unknown:
                raise ConfigError(
                    f"Unknown key(s) in {source} (review_policy): {', '.join(sub_unknown)}"
                )
            stripped_val = _strip_deprecated_review_policy_keys(
                dict(val), source=f"{source} (review_policy)"
            )
            non_null = {k: v for k, v in stripped_val.items() if v is not None}
            raw_council = non_null.get("council")
            if isinstance(raw_council, BaseModel):
                raw_council = raw_council.model_dump(mode="python", exclude_unset=True)
            if isinstance(raw_council, Mapping):
                council_unknown = sorted(
                    set(raw_council.keys()) - set(CouncilPolicyConfig.model_fields)
                )
                if council_unknown:
                    raise ConfigError(
                        f"Unknown key(s) in {source} (review_policy.council): "
                        f"{', '.join(council_unknown)}"
                    )
                council_probe = {k: v for k, v in raw_council.items() if v is not None}
                if (
                    "seats" not in council_probe
                    and isinstance(council_probe.get("members"), list)
                    and len(council_probe["members"]) > 3
                ):
                    council_probe["seats"] = min(5, len(council_probe["members"]))
                non_null["council"] = council_probe
            try:
                ReviewPolicyConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `review_policy` override in {source}: {exc}") from exc
            cleaned[key] = stripped_val
        elif key == "pr_report":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(set(val.keys()) - set(PrReportConfig.model_fields))
            if sub_unknown:
                raise ConfigError(
                    f"Unknown key(s) in {source} (pr_report): {', '.join(sub_unknown)}"
                )
            non_null = {k: v for k, v in val.items() if v is not None}
            try:
                PrReportConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `pr_report` override in {source}: {exc}") from exc
            cleaned[key] = dict(val)
        elif key == "boundary_policy":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(set(val.keys()) - set(BoundaryPolicyConfig.model_fields))
            if sub_unknown:
                raise ConfigError(
                    f"Unknown key(s) in {source} (boundary_policy): {', '.join(sub_unknown)}"
                )
            non_null = {k: v for k, v in val.items() if v is not None}
            try:
                BoundaryPolicyConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `boundary_policy` override in {source}: {exc}") from exc
            cleaned[key] = dict(val)
        elif key == "host_auth":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(set(val.keys()) - set(HostAuthConfig.model_fields))
            if sub_unknown:
                raise ConfigError(
                    f"Unknown key(s) in {source} (host_auth): {', '.join(sub_unknown)}"
                )
            non_null = {k: v for k, v in val.items() if v is not None}
            if "provider" not in non_null:
                non_null["provider"] = "github"
            try:
                HostAuthConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `host_auth` override in {source}: {exc}") from exc
            cleaned[key] = dict(val)
        elif key == "github_app":
            assert isinstance(val, Mapping)
            sub_unknown = sorted(set(val.keys()) - set(GitHubAppConfig.model_fields))
            if sub_unknown:
                raise ConfigError(
                    f"Unknown key(s) in {source} (github_app): {', '.join(sub_unknown)}"
                )
            non_null = {k: v for k, v in val.items() if v is not None}
            non_null.setdefault("app_id", 1)
            non_null.setdefault("installation_id", 1)
            try:
                GitHubAppConfig.model_validate(non_null)
            except ValidationError as exc:
                raise ConfigError(f"Invalid `github_app` override in {source}: {exc}") from exc
            cleaned[key] = dict(val)
        else:
            cleaned[key] = val
            probe_top[key] = val

    if probe_top:
        try:
            ProjectConfig.model_validate(probe_top)
        except ValidationError as exc:
            raise ConfigError(f"Invalid override value in {source}: {exc}") from exc

    return cleaned


class LocalOverridesConfig(BaseModel):
    """Thin validated wrapper around gitignored `.forgecruise/local.yaml` overlay dicts."""

    model_config = ConfigDict(extra="forbid")

    overrides: dict[str, Any] = Field(default_factory=dict)
    projects: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)

    @model_validator(mode="before")
    @classmethod
    def _parse_raw_local_overrides(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data

        raw_projects_val = data.get("projects")
        normalized_projects: dict[str, dict[str, Any]] = {}
        if raw_projects_val is not None:
            if not isinstance(raw_projects_val, Mapping):
                raise ConfigError(
                    "Invalid configuration in local.yaml: `projects` must be a YAML mapping, "
                    f"got {type(raw_projects_val).__name__}."
                )
            for raw_pid, raw_proj in raw_projects_val.items():
                norm_pid = validate_project_id(str(raw_pid))
                if norm_pid in normalized_projects:
                    raise ConfigError(
                        f"Duplicate case-insensitive project key {raw_pid!r} in local.yaml"
                    )
                if raw_proj is None:
                    normalized_projects[norm_pid] = {}
                    continue
                if not isinstance(raw_proj, Mapping):
                    raise ConfigError(
                        f"Invalid configuration in local.yaml (projects.{raw_pid}): "
                        f"expected YAML mapping, got {type(raw_proj).__name__}."
                    )
                normalized_projects[norm_pid] = _validate_overlay_mapping(
                    raw_proj,
                    allowed_keys=_LOCAL_OVERRIDE_ALLOWED_FIELDS,
                    source=f"local.yaml (projects.{raw_pid})",
                )

        if "overrides" in data and len(data) <= 2 and set(data).issubset({"overrides", "projects"}):
            raw_global = data.get("overrides") or {}
            if not isinstance(raw_global, Mapping):
                raise ConfigError("Invalid `overrides` block in local.yaml: expected mapping")
        else:
            raw_global = {k: v for k, v in data.items() if k != "projects"}

        validated_global = _validate_overlay_mapping(
            raw_global,
            allowed_keys=_LOCAL_OVERRIDE_ALLOWED_FIELDS,
            source="local.yaml",
        )
        return {"overrides": validated_global, "projects": normalized_projects}

    def project_override(self, project_id: str) -> dict[str, Any] | None:
        """Return raw override mapping for `project_id` (case-insensitive), or None."""
        return self.projects.get(project_id.strip().lower())

    # Typed read-only accessors for CLI, API, and WorkspaceDaemon callers.
    @property
    def max_concurrent_runs(self) -> int | None:
        val = self.overrides.get("max_concurrent_runs")
        return int(val) if val is not None else None

    @property
    def host(self) -> HostKind | None:
        val = self.overrides.get("host")
        return HostKind(val) if val is not None else None

    @property
    def runner(self) -> RunnerKind | None:
        val = self.overrides.get("runner")
        return RunnerKind(val) if val is not None else None

    @property
    def handoff_mode(self) -> HandoffMode | None:
        val = self.overrides.get("handoff_mode")
        return HandoffMode(val) if val is not None else None

    @property
    def handoff_branch(self) -> str | None:
        val = self.overrides.get("handoff_branch")
        if val is None:
            return None
        cleaned = str(val).strip()
        return cleaned or None

    @property
    def worker_role(self) -> WorkerRole | None:
        val = self.overrides.get("worker_role")
        return WorkerRole(val) if val is not None else None

    @property
    def pr_creation_mode(self) -> PrCreationMode | None:
        val = self.overrides.get("pr_creation_mode")
        return PrCreationMode(val) if val is not None else None

    @property
    def default_dispatch_mode(self) -> DispatchMode | None:
        val = self.overrides.get("default_dispatch_mode")
        return DispatchMode(val) if val is not None else None

    @property
    def owner_filter(self) -> str | None:
        val = self.overrides.get("owner_filter")
        if val is None:
            return None
        cleaned = str(val).strip()
        return cleaned or None

    @property
    def github_app(self) -> GitHubAppConfig | None:
        val = self.overrides.get("github_app")
        if val is None:
            return None
        if isinstance(val, GitHubAppConfig):
            return val
        if not isinstance(val, Mapping):
            return None
        try:
            return GitHubAppConfig.model_validate(val)
        except ValidationError:
            return None

    def resolve_github_app(self, base: GitHubAppConfig | None = None) -> GitHubAppConfig | None:
        """Overlay `local.yaml` `github_app` onto `base`, supporting partial & null layers."""
        if "github_app" not in self.overrides:
            return base
        val = self.overrides["github_app"]
        if val is None:
            return None
        if isinstance(val, GitHubAppConfig):
            return val
        base_dict: dict[str, Any] = base.model_dump(mode="python") if base is not None else {}
        merged = deep_merge_config_dicts(base_dict, val, source="local.yaml.github_app")
        try:
            return GitHubAppConfig.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(f"Invalid effective `github_app` configuration: {exc}") from exc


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
        raw_data: Any = safe_load_yaml(file_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {file_path}: {exc}") from exc

    if raw_data is None:
        return {}
    if not isinstance(raw_data, dict):
        raise ConfigError(f"Expected YAML mapping in {file_path}, got {type(raw_data).__name__}")
    _validate_layer_constraints(raw_data, source=str(file_path))
    raw_projects = raw_data.get("projects")
    if isinstance(raw_projects, Mapping):
        for proj_key, proj_val in raw_projects.items():
            if isinstance(proj_val, Mapping):
                _validate_layer_constraints(proj_val, source=f"{file_path} (projects.{proj_key})")
    return dict(raw_data)


def apply_env_overrides(
    config: ProjectConfig,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Apply transient per-machine environment overrides without mutating YAML on disk."""
    source = os.environ if env is None else env
    updates: dict[str, Any] = {}

    if source.get(_LEGACY_ENV_ANTIGRAVITY_MODEL, "").strip():
        raise ConfigError(
            f"Unsupported legacy environment variable `{_LEGACY_ENV_ANTIGRAVITY_MODEL}`. "
            f"Use `{ENV_CODING_MODEL}` (and optional `{ENV_CODING_EFFORT}`) instead."
        )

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
            parsed_rr = RunnerKind(raw_review_runner)
        except ValueError as exc:
            valid = ", ".join(item.value for item in RunnerKind if item != RunnerKind.ORCA)
            raise ConfigError(
                f"Invalid {ENV_REVIEW_RUNNER}={raw_review_runner!r}; expected one of: {valid}"
            ) from exc
        _reject_orca_review_runner(parsed_rr, source=ENV_REVIEW_RUNNER)
        updates["review_runner"] = parsed_rr

    raw_host = source.get(ENV_HOST, "").strip().lower()
    if raw_host:
        try:
            updates["host"] = HostKind(raw_host)
        except ValueError as exc:
            valid = ", ".join(item.value for item in HostKind)
            raise ConfigError(f"Invalid {ENV_HOST}={raw_host!r}; expected one of: {valid}") from exc

    for env_key, field_name in (
        (ENV_CODING_MODEL, "coding_model"),
        (ENV_REVIEW_MODEL, "review_model"),
        (ENV_CONVERGE_MODEL, "converge_model"),
    ):
        raw_val = source.get(env_key, "").strip()
        if raw_val:
            updates[field_name] = raw_val

    for env_key, field_name in (
        (ENV_CODING_EFFORT, "coding_effort"),
        (ENV_REVIEW_EFFORT, "review_effort"),
        (ENV_CONVERGE_EFFORT, "converge_effort"),
    ):
        raw_effort = source.get(env_key, "").strip().lower()
        if raw_effort:
            try:
                updates[field_name] = ReasoningEffort(raw_effort)
            except ValueError as exc:
                valid = ", ".join(item.value for item in ReasoningEffort)
                raise ConfigError(
                    f"Invalid {env_key}={raw_effort!r}; expected one of: {valid}"
                ) from exc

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
    merged = _read_yaml_mapping(cfg_path, required=True)
    _reject_local_only_keys(merged, source=str(cfg_path))
    if apply_overrides:
        local_cfg = load_local_overrides(repo_root)
        if local_cfg.overrides:
            merged = deep_merge_config_dicts(
                merged,
                local_cfg.overrides,
                source=str(local_overrides_path(repo_root)),
            )
    try:
        loaded = ProjectConfig.model_validate(merged)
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
    _reject_local_only_keys(raw_data, source=str(ws_path))
    if isinstance(raw_data.get("defaults"), Mapping):
        _reject_local_only_keys(raw_data["defaults"], source=f"{ws_path} (defaults)")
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
    rendered = yaml.safe_dump(config.to_flat_dict(), sort_keys=False, allow_unicode=True)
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
    """Return sorted valid project IDs registered under `workspace_root / projects_dir`."""
    ws_cfg = load_workspace_config(workspace_root)
    projects_root = workspace_root / ws_cfg.projects_dir
    if not projects_root.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(projects_root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
            and PROJECT_ID_PATTERN.match(entry.name)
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


def detect_git_origin_url(start_path: Path) -> str | None:
    """Return `origin` remote URL for the Git repo containing `start_path`, or None."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd = start_path.expanduser().resolve()
    if cwd.is_file():
        cwd = cwd.parent
    if not cwd.is_dir():
        return None
    proc = subprocess.run(
        [
            git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "config",
            "--get",
            "remote.origin.url",
        ],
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
    if (
        PROJECT_ID_PATTERN.match(candidate)
        and project_config_path(projects_root / candidate).is_file()
    ):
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
    ws_path = workspace_config_path(ws_root)
    raw_ws = _read_yaml_mapping(ws_path, required=True)
    _reject_local_only_keys(raw_ws, source=str(ws_path))
    if isinstance(raw_ws.get("defaults"), Mapping):
        _reject_local_only_keys(raw_ws["defaults"], source=f"{ws_path} (defaults)")
    try:
        ws_cfg = WorkspaceConfig.model_validate(raw_ws)
    except ValidationError as exc:
        raise ConfigError(f"Invalid workspace configuration in {ws_path}: {exc}") from exc

    clean_id = validate_project_id(project_id)
    proj_dir = project_dir_path(ws_root, ws_cfg, clean_id)
    proj_cfg_file = project_config_path(proj_dir)
    if not proj_cfg_file.is_file():
        available = list_workspace_projects(ws_root)
        hint = f" Available projects: {', '.join(available)}." if available else ""
        raise ConfigError(f"Project {clean_id!r} not found at {proj_cfg_file}.{hint}")

    # Layer 1: raw workspace.yaml shared defaults
    merged: dict[str, Any] = _extract_workspace_defaults_dict(raw_ws, source=str(ws_path))
    merged["project_name"] = clean_id

    # Layer 2: per-project config.yaml
    proj_raw = _read_yaml_mapping(proj_cfg_file, required=True)
    _reject_local_only_keys(proj_raw, source=str(proj_cfg_file))
    merged = deep_merge_config_dicts(merged, proj_raw, source=str(proj_cfg_file))
    repo_path_anchor = proj_dir

    # Layer 3: optional gitignored .forgecruise/local.yaml (global -> project[case-insensitive])
    if apply_overrides:
        local_cfg = load_local_overrides(ws_root)
        local_path_str = str(local_overrides_path(ws_root))
        if local_cfg.overrides:
            merged = deep_merge_config_dicts(merged, local_cfg.overrides, source=local_path_str)
            if "repo_path" in local_cfg.overrides and local_cfg.overrides["repo_path"] is not None:
                repo_path_anchor = ws_root
        proj_local = local_cfg.project_override(clean_id)
        if proj_local:
            merged = deep_merge_config_dicts(
                merged,
                proj_local,
                source=f"{local_path_str} (projects.{clean_id})",
            )
            if "repo_path" in proj_local and proj_local["repo_path"] is not None:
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


def _build_single_repo_context(
    single_root: Path,
    *,
    repo_override: Path | None,
    apply_overrides: bool,
    source_env: Mapping[str, str],
) -> WorkspaceContext:
    cfg = load_config(single_root, apply_overrides=apply_overrides, env=source_env)
    specs_root = specs_root_path(single_root, cfg)
    s_dir = state_dir_path(single_root)
    target_repo = repo_override.expanduser().resolve() if repo_override else single_root
    if not repo_override:
        env_repo = source_env.get(ENV_REPO_PATH, "").strip() if apply_overrides else ""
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

    # 1. Discover nearest multi-project workspace.yaml vs single-repo config.yaml
    ws_root = find_workspace_root(start)
    single_root = find_single_repo_root(start)

    # Prefer whichever root is strictly closer (deeper) to `start`; ties prefer workspace.yaml
    prefer_single = (
        single_root is not None
        and (ws_root is None or len(single_root.parts) > len(ws_root.parts))
        and not (project and project.strip() and ws_root is not None)
    )

    if prefer_single and single_root is not None:
        return _build_single_repo_context(
            single_root,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            source_env=source_env,
        )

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

    if single_root is not None:
        return _build_single_repo_context(
            single_root,
            repo_override=repo_override,
            apply_overrides=apply_overrides,
            source_env=source_env,
        )

    # 2. Fallback to machine-local default workspace hint (ONLY when --path was NOT explicit)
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
