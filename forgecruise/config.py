"""Project and multi-project workspace configuration loader for ForgeCruise."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import os
import posixpath
import re
import shutil
import socket
import subprocess
import urllib.parse
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictInt,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from forgecruise._yaml import safe_load_yaml
from forgecruise.models import (
    AllowedPathsMode,
    ControlIntentKind,
    DispatchMode,
    MergeStrategy,
    ReasoningEffort,
    ReviewScopePolicy,
    SpecContract,
    SpecKind,
    TestIntegrityMode,
    validate_git_branch_name,
)
from forgecruise.research.models import KEY_RE, ResearchBudget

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
ENV_SPEC_SCOPE = "FORGECRUISE_SPEC_SCOPE"
ENV_WORKER_ROLE = "FORGECRUISE_WORKER_ROLE"
ENV_HOST_ID = "FORGECRUISE_HOST_ID"
ENV_HANDOFF_MODE = "FORGECRUISE_HANDOFF_MODE"
ENV_CODING_TIMEOUT_SEC = "FORGECRUISE_CODING_TIMEOUT_SEC"
ENV_REVIEW_TIMEOUT_SEC = "FORGECRUISE_REVIEW_TIMEOUT_SEC"
ENV_VERIFY_TIMEOUT_SEC = "FORGECRUISE_VERIFY_TIMEOUT_SEC"
ENV_MAX_CODING_CONTINUATIONS = "FORGECRUISE_MAX_CODING_CONTINUATIONS"

DEFAULT_CODING_TIMEOUT_SEC = 14400
DEFAULT_REVIEW_TIMEOUT_SEC = 7200
DEFAULT_VERIFY_TIMEOUT_SEC = 7200
DEFAULT_AGENT_IDLE_TIMEOUT_SEC = 1200
DEFAULT_VERIFY_IDLE_TIMEOUT_SEC = 1800
ENV_GITHUB_APP_PRIVATE_KEY = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY"
ENV_GITHUB_APP_PRIVATE_KEY_B64 = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64"
ENV_GITHUB_APP_PRIVATE_KEY_PATH = "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH"

_LEGACY_ENV_ANTIGRAVITY_MODEL = "FORGECRUISE_ANTIGRAVITY_MODEL"

DEFAULT_USER_WORKSPACE_FILE = "~/.config/forgecruise/workspace"

PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_NESTED_MAPPING_FIELDS: frozenset[str] = frozenset(
    {
        "orca",
        "host_auth",
        "github_app",
        "review_policy",
        "pr_report",
        "boundary_policy",
        "approval_policy",
        "control_policy",
        "lesson_policy",
        "research_policy",
        "notifications",
        "webhook_trigger",
        "verify_executor",
    }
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

_LOCAL_ONLY_FIELDS: frozenset[str] = frozenset(
    {
        "verify_proxy_url",
        "verify_cache_dir",
        "verify_env_passthrough",
        "worktree_root",
        "submodule_mirrors",
        "spec_id_scope",
        "notifications",
        "webhook_trigger",
    }
)
_LOCAL_ONLY_KEYS: frozenset[str] = _LOCAL_ONLY_FIELDS

_VERIFY_EXECUTOR_LOCAL_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "container",
        "mount_mappings",
        "extra_ro_mounts",
        "docker_bin",
        "user",
    }
)

_ORCA_LOCAL_ONLY_KEYS: frozenset[str] = frozenset({"cli_bin"})

_RESEARCH_POLICY_LOCAL_ONLY_KEYS: frozenset[str] = frozenset(
    {"backend_bindings", "experiments_docs_root"}
)

_GIT_ENV_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_SYSTEM",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_WORK_TREE",
    }
)

_FORBIDDEN_CONTAINER_SYSTEM_PREFIXES: tuple[str, ...] = (
    "/bin/",
    "/boot/",
    "/dev/",
    "/etc/",
    "/lib/",
    "/lib64/",
    "/proc/",
    "/run/",
    "/sbin/",
    "/sys/",
)

_VERIFY_CACHE_MOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_CONTAINER_USER_RE = re.compile(r"^([0-9]{1,10}):([0-9]{1,10})$")
_OCI_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_OCI_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_OCI_REGISTRY_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
_OCI_REPO_COMP_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$")
_POSIX_SHELL_PATH_RE = re.compile(r"^/[A-Za-z0-9._/+:-]+$")
_DOCKER_BIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_COMMIT_STATUS_CONTEXT_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
SPEC_SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9]{2,8}$", re.ASCII)

SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH",
        "GH_ENTERPRISE_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GIT_ASKPASS",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_SSH_COMMAND",
        "GIT_WORK_TREE",
        "OPENAI_API_KEY",
        "SSH_AGENT_PID",
        "SSH_AUTH_SOCK",
    }
)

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

_VERIFY_ENV_PASSTHROUGH_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

_VERIFY_ENV_PASSTHROUGH_FORBIDDEN_EXACT: frozenset[str] = frozenset(
    {
        # Engine-owned and isolated keys
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "TEMP",
        "TMP",
        "TMPDIR",
        "TERM",
        "LANG",
        "SYSTEMROOT",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "GOCACHE",
        "GOMODCACHE",
        "CARGO_HOME",
        # Shell execution controls
        "BASH_ENV",
        "BASHOPTS",
        "ENV",
        "IFS",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        # Standalone secret/auth names
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "CREDENTIAL",
        "CREDENTIALS",
        "AUTH",
        *(key.upper() for key in VERIFY_ENV_ALLOWED_KEYS),
        *(key.upper() for key in SENSITIVE_ENV_KEYS),
    }
)

_VERIFY_ENV_PASSTHROUGH_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    # Engine-owned / isolated prefixes
    "LC_*",
    "FORGECRUISE_*",
    # Secret / auth / provider patterns
    "*_TOKEN",
    "*_TOKEN_*",
    "*_KEY",
    "*_SECRET",
    "*_SECRET_*",
    "*_PASSWORD",
    "*_PASSWORD_*",
    "*_PASSWD",
    "*_PASSWD_*",
    "*_CREDENTIAL*",
    "CREDENTIAL*",
    "*_AUTH*",
    "AUTH_*",
    "AWS_*",
    "GH_*",
    "GITHUB_*",
    "GITLAB_*",
    "BITBUCKET_*",
    "OPENAI_*",
    "ANTHROPIC_*",
    "GEMINI_*",
    # Execution / loader / shell / git / ssh injection controls
    "GIT_*",
    "LD_*",
    "DYLD_*",
    "PYTHON*",
    "NODE_*",
    "SSH_*",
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


class VerifyExecutorMode(StrEnum):
    """Supported verification execution backends (`host`, `docker_run`, `docker_exec`)."""

    HOST = "host"
    DOCKER_RUN = "docker_run"
    DOCKER_EXEC = "docker_exec"


class VerifyCacheMountScope(StrEnum):
    """Concurrency isolation scope for controller-managed `docker_run` cache mounts."""

    SHARED = "shared"
    PER_SLOT = "per_slot"


class MergeFreshnessPolicy(StrEnum):
    """Freshness verification policy when the target branch advances before merge."""

    TRIAL_MERGE_VERIFY = "trial_merge_verify"
    MERGE_IF_CLEAN = "merge_if_clean"


class SubmoduleMode(StrEnum):
    """Read-only gitlink-pinned Git submodule assembly modes."""

    NONE = "none"
    INIT = "init"
    RECURSIVE = "recursive"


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

DEPRECATED_REVIEW_POLICY_LEGACY_KEYS: frozenset[str] = frozenset(
    {
        "promotion_final_audit",
        "final_audit_on_truncation",
        "final_audit_max_subcalls",
        "enforce_monotonic_convergence",
        "max_stagnant_rounds",
        "require_evidence_trace",
    }
)

DEPRECATED_REVIEW_POLICY_KEYS: frozenset[str] = (
    DEPRECATED_REVIEW_POLICY_SHARDING_KEYS | DEPRECATED_REVIEW_POLICY_LEGACY_KEYS
)


def _strip_deprecated_review_policy_keys(
    data: dict[str, Any], *, source: str = "review_policy"
) -> dict[str, Any]:
    """Warn and drop deprecated review_policy keys for backward compatibility."""
    found = sorted(k for k in data if k in DEPRECATED_REVIEW_POLICY_KEYS)
    if found:
        joined = ", ".join(found)
        msg = (
            f"Deprecated review_policy key(s) in {source} ignored: {joined}. "
            "Unified discovery review retired diff-byte sharding, FINAL_BLOCKER_AUDIT, "
            "and legacy convergence/evidence knobs; remove these keys from your configuration."
        )
        warnings.warn(msg, DeprecationWarning, stacklevel=3)
        logging.getLogger(__name__).warning("%s", msg)
        for key in found:
            data.pop(key, None)
    return data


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


def validate_verify_env_passthrough(
    values: Any,
    *,
    extra_forbidden_keys: Sequence[str] | None = None,
    err_cls: type[Exception] = ConfigError,
) -> list[str]:
    """Validate machine-local `verify_env_passthrough` keys fail-closed."""
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise err_cls("Invalid verify_env_passthrough: expected a list of environment key names.")
    extra_forbidden_upper = {
        key.strip().upper()
        for key in (extra_forbidden_keys or ())
        if isinstance(key, str) and key.strip()
    }
    seen: list[str] = []
    for item in values:
        label = _safe_key_label(item, "<invalid>")
        if not isinstance(item, str):
            raise err_cls(f"Invalid key in verify_env_passthrough: {label}")
        upper = item.upper()
        if (
            upper in _VERIFY_ENV_PASSTHROUGH_FORBIDDEN_EXACT
            or upper in extra_forbidden_upper
            or any(
                fnmatch.fnmatchcase(upper, pattern)
                for pattern in _VERIFY_ENV_PASSTHROUGH_FORBIDDEN_PATTERNS
            )
        ):
            raise err_cls(f"Forbidden key in verify_env_passthrough: {label}")
        if not _VERIFY_ENV_PASSTHROUGH_KEY_RE.fullmatch(item):
            raise err_cls(
                f"Invalid key in verify_env_passthrough: {label} "
                "(must match ^[A-Z][A-Z0-9_]{0,63}$)."
            )
        if item not in seen:
            seen.append(item)
    return seen


def validate_verify_env_passthrough_value(
    key: str,
    value: Any,
    *,
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a runtime `verify_env_passthrough` value (rejecting NUL and control chars)."""
    label = _safe_key_label(key, "<invalid>")
    if not isinstance(value, str) or _has_control_chars(value):
        raise err_cls(f"Invalid control character in verify_env_passthrough value for {label!r}.")
    return value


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


def _posix_paths_overlap(path_a: str, path_b: str) -> bool:
    """Return True if canonical POSIX absolute paths `path_a` and `path_b` equal or nest."""
    return path_a == path_b or path_a.startswith(f"{path_b}/") or path_b.startswith(f"{path_a}/")


def _validate_canonical_posix_abs_path(
    value: Any,
    *,
    key_name: str,
    forbid_system_roots: bool = True,
    forbid_work_prefix: bool = False,
    forbid_docker_sock: bool = True,
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate a canonical POSIX absolute path without traversal, control chars, or sockets."""
    if not isinstance(value, str) or not value:
        raise err_cls(f"Invalid {key_name!r}: must be a canonical absolute POSIX path.")
    if _has_control_chars(value) or value != value.strip() or "\\" in value:
        raise err_cls(
            f"Invalid {key_name!r}: must be a canonical absolute POSIX path without "
            "control characters, backslashes, or surrounding whitespace."
        )
    if not value.startswith("/") or value.startswith("//") or value == "/":
        raise err_cls(f"Invalid {key_name!r}: must be a canonical absolute POSIX path.")
    if value.endswith("/"):
        raise err_cls(f"Invalid {key_name!r}: trailing slash is not allowed in canonical path.")
    raw_segments = value.split("/")
    if any(seg in {".", ".."} for seg in raw_segments) or posixpath.normpath(value) != value:
        raise err_cls(
            f"Invalid {key_name!r}: path must be canonical without '.', '..', or '//' segments."
        )
    lowered = value.lower()
    if forbid_docker_sock and (
        "docker.sock" in lowered
        or value in {"/var/run", "/run"}
        or lowered.startswith(("/var/run/docker", "/run/docker"))
    ):
        raise err_cls(f"Invalid {key_name!r}: Docker socket or runtime root paths are forbidden.")
    if forbid_system_roots and (
        value in _NON_DEDICATED_CACHE_ROOTS
        or any(value.startswith(prefix) for prefix in _FORBIDDEN_CONTAINER_SYSTEM_PREFIXES)
    ):
        raise err_cls(f"Invalid {key_name!r}: system root paths are forbidden.")
    if forbid_work_prefix and (value == "/work" or value.startswith("/work/")):
        raise err_cls(f"Invalid {key_name!r}: path must be outside '/work'.")
    return value


def validate_oci_image_ref(
    value: Any,
    *,
    key_name: str = "image",
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate a strict OCI image reference (`[registry[:port]/]repo[:tag][@sha256:<64hex>]`)."""
    invalid_msg = (
        f"Invalid OCI image reference for {key_name!r}: must be a valid image reference "
        "without whitespace, control characters, or leading '-'."
    )
    if not isinstance(value, str) or not value or len(value) > 512:
        raise err_cls(invalid_msg)
    if (
        _has_control_chars(value)
        or any(ch.isspace() for ch in value)
        or value.startswith("-")
        or ".." in value
        or "//" in value
    ):
        raise err_cls(invalid_msg)
    name_part = value
    if "@" in value:
        parts = value.split("@")
        if len(parts) != 2 or not parts[0] or not _OCI_DIGEST_RE.fullmatch(parts[1]):
            raise err_cls(invalid_msg)
        name_part = parts[0]

    last_slash = name_part.rfind("/")
    colon_idx = name_part.rfind(":")
    repo_part = name_part
    if colon_idx > last_slash:
        repo_part = name_part[:colon_idx]
        tag = name_part[colon_idx + 1 :]
        if not _OCI_TAG_RE.fullmatch(tag):
            raise err_cls(invalid_msg)

    if not repo_part or repo_part.startswith("/") or repo_part.endswith("/"):
        raise err_cls(invalid_msg)
    comps = repo_part.split("/")
    if any(not comp for comp in comps):
        raise err_cls(invalid_msg)

    if len(comps) >= 2 and ("." in comps[0] or ":" in comps[0] or comps[0] == "localhost"):
        reg = comps[0]
        if not _OCI_REGISTRY_RE.fullmatch(reg):
            raise err_cls(invalid_msg)
        if ":" in reg:
            port_str = reg.rsplit(":", 1)[1]
            port = int(port_str)
            if not (1 <= port <= 65535):
                raise err_cls(invalid_msg)
        path_comps = comps[1:]
    else:
        path_comps = comps

    if not path_comps:
        raise err_cls(invalid_msg)
    for comp in path_comps:
        if not _OCI_REPO_COMP_RE.fullmatch(comp):
            raise err_cls(invalid_msg)
    return value


def validate_worktree_root(
    value: Any,
    *,
    key_name: str = "worktree_root",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate machine-local `worktree_root` rejecting relative, traversal, symlinks, and roots."""
    if not isinstance(value, str) or not value:
        raise err_cls(
            f"Invalid {key_name!r}: must be an absolute local dedicated directory path "
            "without relative traversal, symlinks, or control characters."
        )
    if _has_control_chars(value) or value != value.strip() or "\\" in value:
        raise err_cls(
            f"Invalid {key_name!r}: must be an absolute local dedicated directory path "
            "without relative traversal, symlinks, or control characters."
        )
    if not value.startswith("/") or value.startswith("//"):
        raise err_cls(
            f"Invalid {key_name!r}: must be an absolute local dedicated directory path "
            "without relative traversal, symlinks, or control characters."
        )
    raw_segments = value.split("/")
    if any(seg in {".", ".."} for seg in raw_segments):
        raise err_cls(
            f"Invalid {key_name!r}: must be an absolute local dedicated directory path "
            "without relative traversal, symlinks, or control characters."
        )
    normalized = "/" + "/".join(seg for seg in raw_segments if seg)
    lowered = normalized.lower()
    if (
        normalized in _NON_DEDICATED_CACHE_ROOTS
        or any(normalized.startswith(prefix) for prefix in _FORBIDDEN_CONTAINER_SYSTEM_PREFIXES)
        or "docker.sock" in lowered
        or normalized in {"/var/run", "/run"}
    ):
        raise err_cls(f"Invalid {key_name!r}: system root paths are forbidden ({normalized}).")

    candidate = Path(normalized)
    cur = Path("/")
    for part in candidate.parts[1:]:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise err_cls(
                    f"Invalid {key_name!r}: symlinked path component is forbidden ({cur})."
                )
        except OSError as exc:
            raise err_cls(f"Invalid {key_name!r}: unable to inspect path {cur}: {exc}") from exc
    if candidate.exists() and not candidate.is_dir():
        raise err_cls(f"Invalid {key_name!r}: path exists and is not a directory ({candidate}).")
    return normalized


def validate_submodule_rel_path(
    value: Any,
    *,
    key_name: str = "submodule_mirrors",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a canonical relative POSIX submodule path (preserving dotfiles/dotdirs)."""
    if not isinstance(value, str) or not value:
        raise err_cls(
            f"Invalid submodule path key in {key_name!r}: must be a canonical relative POSIX "
            "path without leading/trailing '/', '.', '..', backslashes, or control characters."
        )
    if _has_control_chars(value) or value != value.strip() or "\\" in value:
        raise err_cls(
            f"Invalid submodule path key {value!r} in {key_name!r}: must not contain control "
            "characters, backslashes, or surrounding whitespace."
        )
    if value.startswith("/") or value.endswith("/"):
        raise err_cls(
            f"Invalid submodule path key {value!r} in {key_name!r}: must be a canonical "
            "relative path without leading or trailing '/'."
        )
    segments = value.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise err_cls(
            f"Invalid submodule path key {value!r} in {key_name!r}: empty, '.', and '..' "
            "path segments are forbidden."
        )
    if any(seg.casefold() == ".git" for seg in segments):
        raise err_cls(
            f"Invalid submodule path key {value!r} in {key_name!r}: '.git' path segment "
            "is forbidden."
        )
    return value


def validate_submodule_mirror_path(
    value: Any,
    *,
    key_name: str = "submodule_mirrors",
    err_cls: type[Exception] = ConfigError,
) -> str:
    """Validate a machine-local absolute Git mirror directory path fail-closed."""
    if not isinstance(value, str) or not value:
        raise err_cls(
            f"Invalid mirror path for {key_name!r}: must be an absolute local Git directory "
            "path without relative traversal, symlinks, or control characters."
        )
    if _has_control_chars(value) or value != value.strip() or "\\" in value:
        raise err_cls(
            f"Invalid mirror path for {key_name!r}: must be an absolute local Git directory "
            "path without relative traversal, symlinks, or control characters."
        )
    if not value.startswith("/") or value.startswith("//") or value == "/":
        raise err_cls(
            f"Invalid mirror path for {key_name!r}: must be an absolute local Git directory "
            "path without relative traversal, symlinks, or control characters."
        )
    raw_segments = value.split("/")
    if any(seg in {".", ".."} for seg in raw_segments):
        raise err_cls(
            f"Invalid mirror path for {key_name!r}: must be an absolute local Git directory "
            "path without relative traversal, symlinks, or control characters."
        )
    normalized = "/" + "/".join(seg for seg in raw_segments if seg)
    lowered = normalized.lower()
    if (
        normalized in _NON_DEDICATED_CACHE_ROOTS
        or any(normalized.startswith(prefix) for prefix in _FORBIDDEN_CONTAINER_SYSTEM_PREFIXES)
        or "docker.sock" in lowered
        or normalized in {"/var/run", "/run"}
    ):
        raise err_cls(f"Invalid mirror path for {key_name!r}: system root paths are forbidden.")

    candidate = Path(normalized)
    cur = Path("/")
    for part in candidate.parts[1:]:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise err_cls(
                    f"Invalid mirror path for {key_name!r}: symlinked path component is "
                    f"forbidden ({cur})."
                )
        except OSError as exc:
            raise err_cls(
                f"Invalid mirror path for {key_name!r}: unable to inspect path {cur}: {exc}"
            ) from exc
    if candidate.exists() and not candidate.is_dir():
        raise err_cls(
            f"Invalid mirror path for {key_name!r}: path exists and is not a directory "
            f"({candidate})."
        )
    return normalized


def validate_submodule_mirrors(
    values: Any,
    *,
    err_cls: type[Exception] = ConfigError,
) -> dict[str, str]:
    """Validate machine-local `submodule_mirrors` mapping canonical rel paths to local dirs."""
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise err_cls(
            "Invalid 'submodule_mirrors': expected a mapping of canonical relative submodule "
            "paths to absolute local Git directories."
        )
    validated: dict[str, str] = {}
    for raw_rel, raw_mirror in values.items():
        rel_path = validate_submodule_rel_path(
            raw_rel, key_name="submodule_mirrors", err_cls=err_cls
        )
        mirror_path = validate_submodule_mirror_path(
            raw_mirror, key_name=f"submodule_mirrors[{rel_path!r}]", err_cls=err_cls
        )
        validated[rel_path] = mirror_path
    return validated


def _clean_git_env() -> dict[str, str]:
    """Return process environment stripped of ambient `GIT_*` overrides."""
    cleaned = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP_KEYS}
    cleaned["GIT_CONFIG_GLOBAL"] = "/dev/null"
    cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
    return cleaned


def _git_metadata_key(repo: Path, *, include_index: bool) -> tuple[object, ...]:
    """Invalidate Git probes on repository, linked-worktree or index changes."""

    def stamp(path: Path) -> tuple[object, ...] | None:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return path, st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size

    try:
        for root in (repo, *repo.parents):
            entry = root / ".git"
            entry_stamp = stamp(entry)
            if entry_stamp is None:
                continue
            # Git walks past empty .git directories to find the enclosing repository.
            if entry.is_dir():
                with os.scandir(entry) as contents:
                    if next(contents, None) is None:
                        continue
            gitdir = entry
            if entry.is_file():
                with entry.open("rb") as pointer:
                    raw = pointer.readline(65536)
                gitdir = root / os.fsdecode(raw.removeprefix(b"gitdir: ").rstrip(b"\r\n"))
            return (
                entry_stamp,
                stamp(gitdir / "commondir"),
                stamp(gitdir / "index") if include_index else None,
            )
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot inspect Git metadata for {repo}") from exc
    return ()


def _resolve_git_common_dir(target_repo: Path) -> Path:
    target_repo = target_repo.expanduser().resolve()
    return _probe_common_dir(target_repo, _git_metadata_key(target_repo, include_index=False))


@lru_cache(maxsize=256)
def _probe_common_dir(target_repo: Path, metadata: tuple[object, ...]) -> Path:
    """Resolve `git --git-common-dir` with hooks/fsmonitor disabled and clean `GIT_*` env."""
    git_bin = shutil.which("git")
    if git_bin and target_repo.is_dir():
        proc = subprocess.run(
            [
                git_bin,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            cwd=target_repo,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    return (target_repo / ".git").resolve()


def _is_git_tracked_file(repo_dir: Path, rel_path: str) -> bool:
    repo_dir = repo_dir.expanduser().resolve()
    return _probe_tracked_file(repo_dir, rel_path, _git_metadata_key(repo_dir, include_index=True))


@lru_cache(maxsize=256)
def _probe_tracked_file(repo_dir: Path, rel_path: str, metadata: tuple[object, ...]) -> bool:
    """Return True iff `rel_path` is tracked in Git under `repo_dir` (clean env, no hooks)."""
    git_bin = shutil.which("git")
    if not git_bin or not repo_dir.is_dir():
        return False
    try:
        proc = subprocess.run(
            [
                git_bin,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "--error-unmatch",
                "--",
                rel_path,
            ],
            cwd=repo_dir,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError("Cannot check machine-local file tracking") from exc
    if metadata and proc.returncode not in (0, 1):
        raise ConfigError("Cannot check machine-local file tracking")
    return proc.returncode == 0


def _validate_worktree_root_overlap(
    raw_worktree_root: str,
    *,
    resolved_base: Path,
    target_repo: Path,
    specs_root: Path,
) -> None:
    """Reject symlinks, system roots, non-dirs, and overlaps across root, base, and subdirs."""
    normalized_root = validate_worktree_root(raw_worktree_root, err_cls=ConfigError)
    normalized_base = validate_worktree_root(str(resolved_base), err_cls=ConfigError)
    normalized_worktrees = validate_worktree_root(
        str(Path(normalized_base) / "worktrees"),
        key_name="worktree_root.worktrees",
        err_cls=ConfigError,
    )
    normalized_scratch = validate_worktree_root(
        str(Path(normalized_base) / "trial-merge-scratch"),
        key_name="worktree_root.trial-merge-scratch",
        err_cls=ConfigError,
    )
    root_resolved = Path(normalized_root).resolve()
    base_resolved = Path(normalized_base).resolve()
    worktrees_resolved = Path(normalized_worktrees).resolve()
    scratch_resolved = Path(normalized_scratch).resolve()
    git_common = _resolve_git_common_dir(target_repo)
    forbidden_targets = (
        (target_repo.resolve(), "target_repo"),
        (git_common, "git_common_dir"),
        (specs_root.resolve(), "specs_root"),
    )
    for candidate in (root_resolved, base_resolved, worktrees_resolved, scratch_resolved):
        for forbidden, label in forbidden_targets:
            if (
                candidate == forbidden
                or candidate.is_relative_to(forbidden)
                or forbidden.is_relative_to(candidate)
            ):
                raise ConfigError(
                    f"Invalid 'worktree_root': {candidate} overlaps or contains "
                    f"{label} ({forbidden}). Choose a dedicated directory outside "
                    "target_repo, git_common_dir, and specs_root."
                )


def _collect_local_only_violations(data: Any, *, prefix: str = "") -> list[str]:
    """Recursively collect machine-local keys/values disallowed in tracked config files."""
    violations: list[str] = []
    if not isinstance(data, Mapping):
        return violations

    for key in sorted(_LOCAL_ONLY_FIELDS.intersection(str(k) for k in data)):
        violations.append(f"{prefix}{key}")

    ve = data.get("verify_executor")
    if ve is not None:
        ve_prefix = f"{prefix}verify_executor."
        if isinstance(ve, Mapping):
            raw_mode = ve.get("mode")
            if isinstance(raw_mode, VerifyExecutorMode):
                mode_str = raw_mode.value
            elif isinstance(raw_mode, str):
                mode_str = raw_mode.strip().lower()
            else:
                mode_str = ""
            if mode_str == VerifyExecutorMode.DOCKER_EXEC.value:
                violations.append(f"{ve_prefix}mode=docker_exec")
            for nested_key in sorted(
                _VERIFY_EXECUTOR_LOCAL_ONLY_KEYS.intersection(str(k) for k in ve)
            ):
                violations.append(f"{ve_prefix}{nested_key}")
        elif isinstance(ve, VerifyExecutorConfig):
            if ve.mode == VerifyExecutorMode.DOCKER_EXEC:
                violations.append(f"{ve_prefix}mode=docker_exec")
            for nested_key in sorted(_VERIFY_EXECUTOR_LOCAL_ONLY_KEYS):
                val = getattr(ve, nested_key, None)
                if val is not None and val != []:
                    violations.append(f"{ve_prefix}{nested_key}")

    orca = data.get("orca")
    if orca is not None:
        orca_prefix = f"{prefix}orca."
        if isinstance(orca, Mapping):
            for nested_key in sorted(_ORCA_LOCAL_ONLY_KEYS.intersection(str(k) for k in orca)):
                violations.append(f"{orca_prefix}{nested_key}")
        elif isinstance(orca, OrcaConfig):
            for nested_key in sorted(_ORCA_LOCAL_ONLY_KEYS):
                val = getattr(orca, nested_key, None)
                if val is not None or nested_key in orca.model_fields_set:
                    violations.append(f"{orca_prefix}{nested_key}")

    rp = data.get("research_policy")
    if rp is not None:
        rp_prefix = f"{prefix}research_policy."
        if isinstance(rp, Mapping):
            for nested_key in sorted(
                _RESEARCH_POLICY_LOCAL_ONLY_KEYS.intersection(str(k) for k in rp)
            ):
                violations.append(f"{rp_prefix}{nested_key}")
        elif isinstance(rp, ResearchPolicyConfig):
            if rp.backend_bindings:
                violations.append(f"{rp_prefix}backend_bindings")
            if rp.experiments_docs_root is not None:
                violations.append(f"{rp_prefix}experiments_docs_root")

    defaults_block = data.get("defaults")
    if isinstance(defaults_block, Mapping):
        violations.extend(
            _collect_local_only_violations(defaults_block, prefix=f"{prefix}defaults.")
        )
    elif isinstance(defaults_block, ProjectConfig):
        dumped = defaults_block.model_dump(mode="python")
        local_subset: dict[str, Any] = {
            k: v
            for k, v in dumped.items()
            if k in _LOCAL_ONLY_FIELDS
            and (bool(v) or (k in defaults_block.model_fields_set and v is not None))
        }
        if "verify_executor" in defaults_block.model_fields_set:
            local_subset["verify_executor"] = defaults_block.verify_executor
        if "orca" in defaults_block.model_fields_set or defaults_block.orca is not None:
            local_subset["orca"] = defaults_block.orca
        if (
            "research_policy" in defaults_block.model_fields_set
            or defaults_block.research_policy.backend_bindings
            or defaults_block.research_policy.experiments_docs_root is not None
        ):
            local_subset["research_policy"] = defaults_block.research_policy
        violations.extend(_collect_local_only_violations(local_subset, prefix=f"{prefix}defaults."))

    return sorted(dict.fromkeys(violations))


def _reject_local_only_keys(data: Any, *, source: str) -> None:
    """Reject machine-local keys and nested verify_executor/orca settings from tracked configs."""
    bad = _collect_local_only_violations(data)
    if bad:
        joined = ", ".join(bad)
        raise ConfigError(
            f"Local-only configuration key(s) not allowed in {source}: {joined}. "
            "Configure machine-specific proxy/cache/env/worktree_root/submodule_mirrors/"
            "spec_id_scope/verify_executor/orca.cli_bin overrides in gitignored "
            "`.forgecruise/local.yaml` instead."
        )


def _strip_local_only_tracked_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove top-level and nested `verify_executor`/`orca` local-only keys before writing YAML."""
    cleaned = dict(payload)
    for key in _LOCAL_ONLY_FIELDS:
        cleaned.pop(key, None)
    ve = cleaned.get("verify_executor")
    if isinstance(ve, dict):
        if str(ve.get("mode", "")).strip().lower() == VerifyExecutorMode.DOCKER_EXEC.value:
            cleaned.pop("verify_executor", None)
        else:
            ve_copy = {k: v for k, v in ve.items() if k not in _VERIFY_EXECUTOR_LOCAL_ONLY_KEYS}
            cleaned["verify_executor"] = ve_copy
    orca = cleaned.get("orca")
    if isinstance(orca, dict):
        orca_copy = {k: v for k, v in orca.items() if k not in _ORCA_LOCAL_ONLY_KEYS}
        if orca_copy:
            cleaned["orca"] = orca_copy
        else:
            cleaned.pop("orca", None)
    rp = cleaned.get("research_policy")
    if isinstance(rp, dict):
        rp_copy = {k: v for k, v in rp.items() if k not in _RESEARCH_POLICY_LOCAL_ONLY_KEYS}
        if rp_copy:
            cleaned["research_policy"] = rp_copy
        else:
            cleaned.pop("research_policy", None)
    return cleaned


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
        if isinstance(val, Mapping) and any(not isinstance(key, str) for key in val):
            raise ConfigError(
                f"Invalid configuration in {source}: `{field_name}` keys must be strings."
            )
        if val is None or isinstance(val, (Mapping, BaseModel)):
            continue
        raise ConfigError(
            f"Invalid configuration in {source}: `{field_name}` must be a YAML mapping "
            f"or null, got {type(val).__name__}."
        )


def _validate_layer_constraints(data: Mapping[str, Any], *, source: str) -> None:
    """Run nested-type and `review_runner` checks on a single config mapping."""
    _validate_nested_mapping_types(data, source=source)
    if "submodule_mirrors" in data:
        sm_val = data["submodule_mirrors"]
        if sm_val is not None:
            if not isinstance(sm_val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `submodule_mirrors` must be a YAML "
                    f"mapping or null, got {type(sm_val).__name__}."
                )
            if any(not isinstance(k, str) for k in sm_val):
                raise ConfigError(
                    f"Invalid configuration in {source}: `submodule_mirrors` keys must be strings."
                )
    if "review_runner" in data:
        _reject_orca_review_runner(data["review_runner"], source=source)
    rp = data.get("review_policy")
    if isinstance(rp, Mapping) and "council" in rp:
        council_val = rp["council"]
        if council_val is not None and not isinstance(council_val, (Mapping, BaseModel)):
            raise ConfigError(
                f"Invalid configuration in {source} (review_policy): `council` must be "
                f"a YAML mapping or null, got {type(council_val).__name__}."
            )


class PrReportConfig(BaseModel):
    """Control-plane policy for autonomous Pull Request report rendering and refresh."""

    model_config = ConfigDict(extra="forbid")

    format: Literal["structured", "minimal"] = "structured"
    include_diff_summary: bool = True
    max_changed_files_listed: int = Field(default=30, ge=5, le=200)
    max_body_bytes: int = Field(default=48 * 1024, ge=4 * 1024, le=60 * 1024)
    refresh_after_convergence: bool = True
    enable_coding_notes: bool = True


class ApprovalPolicyConfig(BaseModel):
    """Declarative host-agnostic PR approval identity and bot-exclusion policy."""

    model_config = ConfigDict(extra="forbid")

    authorized_approvers: list[str] = Field(default_factory=list)
    ignore_bot_approvers: bool = Field(default=True)
    bot_accounts: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator("authorized_approvers", "bot_accounts")
    @classmethod
    def _validate_actor_identifiers(cls, values: list[str], info: Any) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                raise ValueError(f"{info.field_name} entries cannot be empty or whitespace-only")
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        return normalized


class ControlPolicyConfig(BaseModel):
    """Per-action owner-host control authorization policy decoupled from PR approval."""

    model_config = ConfigDict(extra="forbid")

    boundary_approvers: list[str] = Field(default_factory=list)
    hold_operators: list[str] = Field(default_factory=list)
    profile_escalators: list[str] = Field(default_factory=list)
    research_deciders: list[str] = Field(default_factory=list)
    research_operators: list[str] = Field(default_factory=list)
    require_actor: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data

    @field_validator(
        "boundary_approvers",
        "hold_operators",
        "profile_escalators",
        "research_deciders",
        "research_operators",
    )
    @classmethod
    def _validate_control_actors(cls, values: list[str], info: Any) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                raise ValueError(f"{info.field_name} entries cannot be empty or whitespace-only")
            if _has_control_chars(cleaned):
                raise ValueError(f"{info.field_name} entries cannot contain control characters")
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        return normalized


def _expand_bot_account_forms(bot_names: Sequence[str]) -> frozenset[str]:
    """Expand bot account identifiers into lowercase bare, `<slug>[bot]`, and `app/<slug>` forms."""
    expanded: set[str] = set()
    for raw in bot_names:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        expanded.add(cleaned)
        if cleaned.startswith("app/") and len(cleaned) > 4:
            slug = cleaned[4:]
            expanded.add(slug)
            if not slug.endswith("[bot]"):
                expanded.add(f"{slug}[bot]")
        elif cleaned.endswith("[bot]") and len(cleaned) > 5:
            slug = cleaned[:-5]
            expanded.add(slug)
            expanded.add(f"app/{slug}")
        else:
            expanded.add(f"{cleaned}[bot]")
    return frozenset(expanded)


def authorize_control_actor(
    config: ProjectConfig,
    action: str | ControlIntentKind,
    actor: str | None,
) -> str | None:
    """Enforce per-action `ControlPolicyConfig` decoupled from `ApprovalPolicyConfig`.

    Rules:
    - Always rejects any actor matching `config.approval_policy.bot_accounts` (in bare,
      `<slug>[bot]`, or `app/<slug>` form), even if listed in a control allowlist.
    - Never reuses `config.approval_policy.authorized_approvers`.
    - When the action's allowlist is non-empty, `actor` is required and must match
      case-insensitively.
    - When the action's allowlist is empty and `require_actor=True`, fails closed.
    - When the action's allowlist is empty and `require_actor=False`, permits local operator
      execution and returns the optional normalized non-bot `actor`.
    """
    raw_action = action.value if isinstance(action, ControlIntentKind) else str(action)
    norm_action = raw_action.strip().lower().replace("-", "_")
    cp = config.control_policy
    if norm_action in {"approve_boundary", "boundary_approval", "boundary"}:
        canonical_action = "approve_boundary"
        allowlist_field = "boundary_approvers"
        allowlist = cp.boundary_approvers
    elif norm_action in {"hold", "unhold"}:
        canonical_action = norm_action
        allowlist_field = "hold_operators"
        allowlist = cp.hold_operators
    elif norm_action in {
        "set_verify_profile",
        "escalate_profile",
        "profile_escalation",
        "verify_profile",
    }:
        canonical_action = "escalate_profile"
        allowlist_field = "profile_escalators"
        allowlist = cp.profile_escalators
    elif norm_action in {"research_decide"}:
        canonical_action = "research_decide"
        allowlist_field = "research_deciders"
        allowlist = cp.research_deciders
    elif norm_action in {"research_cancel"}:
        canonical_action = "research_cancel"
        allowlist_field = "research_operators"
        allowlist = cp.research_operators
    else:
        raise ValueError(f"Unsupported control action: {action!r}")

    cleaned_actor: str | None = None
    if actor is not None:
        if not isinstance(actor, str):
            raise ValueError("Control --actor must be a string.")
        cleaned_actor = actor.strip()
        if not cleaned_actor:
            raise ValueError("Control --actor cannot be empty or whitespace-only.")
        if _has_control_chars(cleaned_actor):
            raise ValueError("Control --actor cannot contain control characters.")
        bot_forms = _expand_bot_account_forms(config.approval_policy.bot_accounts)
        actor_forms = _expand_bot_account_forms((cleaned_actor,))
        if bot_forms and (actor_forms & bot_forms):
            raise ValueError(
                f"Control actor {cleaned_actor!r} is rejected because it matches a configured "
                "approval_policy.bot_accounts entry."
            )

    normalized_allowlist = {item.strip().lower() for item in allowlist if item.strip()}
    if normalized_allowlist:
        if cleaned_actor is None:
            raise ValueError(
                f"Control action {canonical_action!r} requires --actor matching "
                f"control_policy.{allowlist_field}."
            )
        if cleaned_actor.lower() not in normalized_allowlist:
            raise ValueError(
                f"Control actor {cleaned_actor!r} is not authorized for {canonical_action!r} "
                f"(not listed in control_policy.{allowlist_field})."
            )
        return cleaned_actor

    if cp.require_actor:
        raise ValueError(
            f"Control action {canonical_action!r} denied: control_policy.require_actor is true "
            f"and control_policy.{allowlist_field} is empty."
        )
    return cleaned_actor


class ResearchIsolationMode(StrEnum):
    """Declared host/container isolation boundary for a local research backend binding."""

    TRUSTED_LOCAL = "trusted_local"
    ISOLATED_CONTAINER = "isolated_container"


def _validate_research_docs_subdir(raw: str, *, field_name: str) -> str:
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValueError(f"{field_name} must be a relative path string without control characters")
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        raise ValueError(f"{field_name} must name a non-empty relative subdirectory")
    if cleaned.startswith(("/", "~")) or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"{field_name} must be a relative subdirectory path: {raw!r}")
    parts = Path(cleaned).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(f"{field_name} cannot contain '.' or '..' traversal segments: {raw!r}")
    if parts[0] in {".git", ".forgecruise"}:
        raise ValueError(
            f"{field_name} cannot target reserved metadata directory {parts[0]!r}: {raw!r}"
        )
    return cleaned


def _validate_research_ro_mount(raw: Any) -> str:
    """Validate a read-only mount entry as `<abs_host>`, `<abs_host>:<abs_dest>`, or `...:ro`."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        raise ValueError("read_only_mounts entries must be strings without control characters")
    stripped = raw.strip()
    if not stripped:
        raise ValueError("read_only_mounts entries cannot be empty")
    parts = stripped.split(":")
    if len(parts) > 3:
        raise ValueError(
            f"read_only_mounts entry must be '<host>' or '<host>:<container>[:ro]': {raw!r}"
        )
    host_path = _validate_canonical_posix_abs_path(
        parts[0],
        key_name="read_only_mounts.host_path",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=ValueError,
    )
    if len(parts) == 1:
        return host_path
    container_path = _validate_canonical_posix_abs_path(
        parts[1],
        key_name="read_only_mounts.container_path",
        forbid_system_roots=True,
        forbid_work_prefix=True,
        forbid_docker_sock=True,
        err_cls=ValueError,
    )
    if len(parts) == 2:
        return f"{host_path}:{container_path}"
    mode = parts[2].strip().lower()
    if mode != "ro":
        raise ValueError(
            f"read_only_mounts entry must be read-only (only ':ro' is permitted): {raw!r}"
        )
    return f"{host_path}:{container_path}:ro"


class ResearchBackendBinding(BaseModel):
    """Strictly machine-local (`local.yaml`-only) execution binding for one research backend."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    isolation_mode: ResearchIsolationMode = Field(default=ResearchIsolationMode.ISOLATED_CONTAINER)
    executable: str | None = None
    image_digest: str | None = None
    fixed_argv: list[str] = Field(default_factory=list)
    read_only_mounts: list[str] = Field(default_factory=list)
    resource_limits: dict[str, int | float | str] = Field(default_factory=dict)
    env_allowlist: list[str] = Field(default_factory=list)

    @field_validator("executable")
    @classmethod
    def _validate_executable(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned):
            raise ValueError("executable cannot contain control characters")
        path = Path(cleaned)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(
                f"executable must be an absolute path without '..' segments: {value!r}"
            )
        return cleaned

    @field_validator("image_digest")
    @classmethod
    def _validate_image_digest(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid image_digest: {value!r}")
        if _OCI_DIGEST_RE.fullmatch(cleaned):
            return cleaned
        if "@" not in cleaned:
            raise ValueError(
                f"image_digest must be pinned by '@sha256:<64-hex>' or 'sha256:<64-hex>': {value!r}"
            )
        name_part, digest_part = cleaned.split("@", 1)
        if not name_part or not _OCI_DIGEST_RE.fullmatch(digest_part):
            raise ValueError(
                f"image_digest must contain a valid '@sha256:<64-hex>' digest: {value!r}"
            )
        if ".." in name_part or "//" in name_part or name_part.startswith("-"):
            raise ValueError(f"Invalid image reference in image_digest: {value!r}")
        return cleaned

    @field_validator("fixed_argv")
    @classmethod
    def _validate_fixed_argv(cls, values: list[str]) -> list[str]:
        cleaned_items: list[str] = []
        for item in values:
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError("fixed_argv entries cannot contain control characters")
            cleaned_items.append(item)
        return cleaned_items

    @field_validator("read_only_mounts")
    @classmethod
    def _validate_read_only_mounts(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            entry = _validate_research_ro_mount(item)
            if entry not in seen:
                seen.add(entry)
                normalized.append(entry)
        return normalized

    @field_validator("env_allowlist", mode="before")
    @classmethod
    def _validate_env_allowlist(cls, values: Any) -> list[str]:
        if values is None:
            return []
        return validate_verify_env_passthrough(values, err_cls=ValueError)

    @field_validator("resource_limits", mode="before")
    @classmethod
    def _validate_resource_limits(cls, value: Any) -> dict[str, int | float | str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("resource_limits must be a mapping")
        cleaned: dict[str, int | float | str] = {}
        for k, v in value.items():
            if not isinstance(k, str) or _has_control_chars(k) or not k.strip():
                raise ValueError(f"Invalid resource_limits key: {k!r}")
            key = k.strip()
            if isinstance(v, bool):
                raise ValueError(f"resource_limits[{key!r}] cannot be a boolean")
            if isinstance(v, float):
                if not math.isfinite(v):
                    raise ValueError(f"resource_limits[{key!r}] must be finite (no NaN/Inf)")
                cleaned[key] = v
            elif isinstance(v, int):
                cleaned[key] = v
            elif isinstance(v, str):
                if _has_control_chars(v):
                    raise ValueError(f"resource_limits[{key!r}] cannot contain control characters")
                cleaned[key] = v
            else:
                raise ValueError(
                    f"Unsupported resource_limits[{key!r}] value type: {type(v).__name__}"
                )
        return cleaned

    @model_validator(mode="after")
    def _validate_binding_completeness(self) -> ResearchBackendBinding:
        if self.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
            if not self.image_digest:
                raise ValueError(
                    "ResearchBackendBinding with isolation_mode='isolated_container' "
                    "requires a pinned image_digest"
                )
        elif not self.executable and not self.image_digest:
            raise ValueError(
                "ResearchBackendBinding requires at least one of 'executable' or 'image_digest'"
            )
        return self


class ResearchPolicyConfig(BaseModel):
    """Trust-split research governance policy (tracked rules + machine-local bindings/root)."""

    model_config = ConfigDict(extra="forbid")

    # Tracked policy fields
    enabled: bool = Field(default=False)
    allowed_backends: list[str] = Field(default_factory=list)
    max_budget: ResearchBudget | None = Field(default=None)
    require_isolated_for_untrusted: bool = Field(default=True)
    experiments_docs_subdir: str = Field(default="docs/experiments", min_length=1)
    adr_docs_subdir: str = Field(default="docs/adr", min_length=1)

    # Strictly machine-local (`local.yaml`-only) fields
    backend_bindings: dict[str, ResearchBackendBinding] = Field(default_factory=dict)
    experiments_docs_root: str | None = Field(default=None)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            optional_nullable = {"max_budget", "experiments_docs_root"}
            return {
                k: v
                for k, v in data.items()
                if not (v is None and k in cls.model_fields and k not in optional_nullable)
            }
        return data

    @field_validator("allowed_backends")
    @classmethod
    def _validate_allowed_backends(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            cleaned = raw.strip()
            if not cleaned or not KEY_RE.match(cleaned):
                raise ValueError(f"Invalid backend name in allowed_backends: {raw!r}")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("experiments_docs_subdir", "adr_docs_subdir")
    @classmethod
    def _validate_docs_subdir(cls, value: str, info: ValidationInfo) -> str:
        return _validate_research_docs_subdir(value, field_name=info.field_name or "subdir")

    @field_validator("experiments_docs_root")
    @classmethod
    def _validate_experiments_docs_root(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if _has_control_chars(cleaned):
            raise ValueError("experiments_docs_root cannot contain control characters")
        expanded = Path(cleaned).expanduser()
        if not expanded.is_absolute():
            raise ValueError(f"experiments_docs_root must be an absolute path: {value!r}")
        if ".." in expanded.parts:
            raise ValueError(
                f"experiments_docs_root cannot contain '..' traversal segments: {value!r}"
            )
        return str(expanded)

    @field_validator("backend_bindings")
    @classmethod
    def _validate_backend_binding_keys(
        cls, value: dict[str, ResearchBackendBinding]
    ) -> dict[str, ResearchBackendBinding]:
        cleaned: dict[str, ResearchBackendBinding] = {}
        for k, binding in value.items():
            key = k.strip()
            if not key or not KEY_RE.match(key):
                raise ValueError(f"Invalid backend name in backend_bindings: {k!r}")
            cleaned[key] = binding
        return cleaned


@dataclass(frozen=True)
class ResearchDocsPaths:
    """Validated external filesystem paths for append-only research experiment/ADR docs."""

    root: Path
    experiments_dir: Path
    adr_dir: Path


def _looks_like_forgecruise_source_checkout(directory: Path) -> bool:
    if not (
        (directory / "forgecruise" / "models.py").is_file()
        and (directory / "pyproject.toml").is_file()
    ):
        return False
    try:
        pyproject_text = (directory / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return bool(re.search(r'(?m)^name\s*=\s*["\']forgecruise["\']\s*$', pyproject_text))


def _is_forgecruise_tool_checkout(candidate: Path, *, tool_repo_root: Path | None) -> bool:
    resolved_cand = candidate.resolve(strict=False)
    if tool_repo_root is not None:
        resolved_tool = tool_repo_root.resolve(strict=False)
        if (
            resolved_cand == resolved_tool
            or resolved_cand.is_relative_to(resolved_tool)
            or resolved_tool.is_relative_to(resolved_cand)
        ):
            return True
    # Detect secondary clones, git worktrees, and any subdirectory inside a ForgeCruise checkout.
    return any(
        _looks_like_forgecruise_source_checkout(ancestor)
        for ancestor in (resolved_cand, *resolved_cand.parents)
    )


def _reject_ancestor_symlinks(path: Path, *, label: str) -> None:
    cur = Path(path.anchor or "/")
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise ConfigError(f"Refusing symlinked path component in {label}: {cur}")
        except OSError as exc:
            raise ConfigError(f"Unable to inspect path component {cur} in {label}: {exc}") from exc


def _validate_no_symlink_escape(root: Path, rel_subdir: str, *, label: str) -> Path:
    resolved_root = root.resolve(strict=False)
    current = root
    for part in Path(rel_subdir).parts:
        current = current / part
        if current.is_symlink():
            raise ConfigError(
                f"Invalid research docs {label}: symlink component rejected at {current}"
            )
    resolved_target = current.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_root):
        raise ConfigError(
            f"Invalid research docs {label}: {current} escapes docs root {resolved_root}"
        )
    return resolved_target


def resolve_research_docs_paths(
    ctx: WorkspaceContext,
    config: ProjectConfig | None = None,
    *,
    tool_repo_root: Path | None = None,
) -> ResearchDocsPaths:
    """Resolve and validate append-only `docs/experiments` and `docs/adr` destination paths.

    Defaults to the external control-plane root (`ctx.control_root`) and fails closed on:
    - absolute or traversing subdirs,
    - symlink escapes on root, ancestor components, or subdirectory components,
    - any overlap with the ForgeCruise tool repository checkout (requiring an explicit
      external machine-local `research_policy.experiments_docs_root` override whenever
      single-repo mode points at the ForgeCruise tool repo),
    - any overlap with worktrees, `.forgecruise/state/`, or managed repo clones.
    """
    effective_cfg = config if config is not None else ctx.config
    rp = effective_cfg.research_policy
    try:
        exp_subdir = _validate_research_docs_subdir(
            rp.experiments_docs_subdir, field_name="experiments_docs_subdir"
        )
        adr_subdir = _validate_research_docs_subdir(
            rp.adr_docs_subdir, field_name="adr_docs_subdir"
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc

    detected_tool_root: Path | None
    if tool_repo_root is not None:
        detected_tool_root = tool_repo_root.expanduser().resolve(strict=False)
    else:
        pkg_parent = Path(__file__).resolve().parent.parent
        detected_tool_root = (
            pkg_parent if _looks_like_forgecruise_source_checkout(pkg_parent) else None
        )

    if rp.experiments_docs_root is not None:
        raw_root = Path(rp.experiments_docs_root).expanduser()
        if not raw_root.is_absolute() or ".." in raw_root.parts:
            raise ConfigError(
                f"Invalid research_policy.experiments_docs_root: {rp.experiments_docs_root!r}"
            )
        _reject_ancestor_symlinks(raw_root, label="research_policy.experiments_docs_root")
        base_root = raw_root
    else:
        base_root = ctx.control_root
        _reject_ancestor_symlinks(base_root, label="research docs root")

    resolved_root = base_root.resolve(strict=False)
    if _is_forgecruise_tool_checkout(resolved_root, tool_repo_root=detected_tool_root):
        raise ConfigError(
            f"Research docs root {resolved_root} overlaps the ForgeCruise tool repository "
            "checkout. Host research specs/docs in an external control-plane workspace or "
            "configure an explicit external machine-local `research_policy.experiments_docs_root` "
            "in `.forgecruise/local.yaml`."
        )

    experiments_dir = _validate_no_symlink_escape(
        base_root, exp_subdir, label="experiments_docs_subdir"
    )
    adr_dir = _validate_no_symlink_escape(base_root, adr_subdir, label="adr_docs_subdir")

    if (
        experiments_dir == adr_dir
        or experiments_dir.is_relative_to(adr_dir)
        or adr_dir.is_relative_to(experiments_dir)
    ):
        raise ConfigError(
            f"Research docs directories cannot overlap: experiments_dir={experiments_dir}, "
            f"adr_dir={adr_dir}"
        )

    forbidden_roots: list[tuple[Path, str]] = [
        (ctx.state_dir.resolve(strict=False), "state_dir"),
        (state_dir_path(ctx.workspace_root).resolve(strict=False), ".forgecruise/state"),
        (state_dir_path(ctx.control_root).resolve(strict=False), ".forgecruise/state"),
        (ctx.worktrees_dir.resolve(strict=False), "worktrees_dir"),
    ]
    if detected_tool_root is not None:
        forbidden_roots.insert(0, (detected_tool_root, "ForgeCruise tool repository"))
    if effective_cfg.worktree_root:
        forbidden_roots.append(
            (Path(effective_cfg.worktree_root).expanduser().resolve(strict=False), "worktree_root")
        )
    if ctx.managed_repo_dir is not None:
        forbidden_roots.append((ctx.managed_repo_dir.resolve(strict=False), "managed_repo_dir"))

    # The base root itself must never sit inside state/worktrees/managed_repo/tool_repo.
    for forbidden, label in forbidden_roots:
        if resolved_root == forbidden or resolved_root.is_relative_to(forbidden):
            raise ConfigError(
                f"Research docs root {resolved_root} overlaps forbidden {label} ({forbidden})."
            )
        for target_dir, target_label in (
            (experiments_dir, "experiments_dir"),
            (adr_dir, "adr_dir"),
        ):
            if (
                target_dir == forbidden
                or target_dir.is_relative_to(forbidden)
                or forbidden.is_relative_to(target_dir)
            ):
                raise ConfigError(
                    f"Research {target_label} ({target_dir}) overlaps forbidden {label} "
                    f"({forbidden})."
                )
            if _is_forgecruise_tool_checkout(target_dir, tool_repo_root=detected_tool_root):
                raise ConfigError(
                    f"Research {target_label} ({target_dir}) overlaps the ForgeCruise tool "
                    "repository checkout."
                )

    return ResearchDocsPaths(
        root=resolved_root,
        experiments_dir=experiments_dir,
        adr_dir=adr_dir,
    )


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


class LessonPolicyConfig(BaseModel):
    """Declarative lesson injection budget and read-only health threshold policy."""

    model_config = ConfigDict(extra="forbid")

    max_injected_lessons: int = Field(default=8, ge=1, le=50)
    max_injected_bytes: int = Field(default=6144, ge=512, le=32768)
    dormant_min_runs: int = Field(default=15, ge=1, le=500)
    candidate_stale_days: int = Field(default=30, ge=1, le=365)
    high_churn_commits: int = Field(default=20, ge=1, le=1000)
    churn_window_days: int = Field(default=90, ge=1, le=3650)
    ineffective_min_injections: int = Field(default=3, ge=1, le=100)
    ineffective_recurrence_rate: float = Field(default=0.5, gt=0.0, le=1.0)
    graduation_min_injections: int = Field(default=6, ge=1, le=200)
    deprecation_observation_runs: int = Field(default=5, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return {k: v for k, v in data.items() if not (v is None and k in cls.model_fields)}
        return data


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
    """Control-plane policy governing review scoping, skeptic adjudication, and Council."""

    model_config = ConfigDict(extra="forbid")

    scope_policy: ReviewScopePolicy = Field(default=ReviewScopePolicy.FROZEN_DELTA)
    skeptic_verifier_mode: Literal["auto", "off", "blocking_only", "all"] = Field(default="auto")
    skeptic_verifier_runner: RunnerKind | None = Field(default=None)
    skeptic_verifier_model: str | None = Field(default=None)
    skeptic_verifier_effort: ReasoningEffort | None = Field(default=None)
    council: CouncilPolicyConfig = Field(default_factory=CouncilPolicyConfig)

    @property
    def enforce_monotonic_convergence(self) -> bool:
        """Deprecated compatibility shim retained for solo.py until REFACTOR-013."""
        return True

    @property
    def max_stagnant_rounds(self) -> int:
        """Deprecated compatibility shim retained for solo.py until REFACTOR-013."""
        return 1

    @model_validator(mode="before")
    @classmethod
    def _normalize_review_policy(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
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


class _OrcaConfigError(ValidationError, ConfigError):
    """Keep direct Orca validation errors catchable by existing ConfigError handlers."""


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

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            errors = exc.errors()
            if not all(e["type"] == "extra_forbidden" for e in errors):
                raise
            raise _OrcaConfigError.from_exception_data(
                exc.title,
                [{"type": e["type"], "loc": e["loc"], "input": e["input"]} for e in errors],
                hide_input=True,
            ) from None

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


_VERSION_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)(?:[-.]?([A-Za-z0-9.-]+))?(?:\+.*)?\s*$")
_PRE_STAGE_ALIAS: dict[str, str] = {
    "dev": "0",
    "a": "1",
    "alpha": "1",
    "b": "2",
    "beta": "2",
    "c": "3",
    "pre": "3",
    "preview": "3",
    "rc": "3",
}


def _version_key(raw: str) -> tuple[tuple[int, ...], int, tuple[tuple[int, int, str], ...]]:
    """Convert a SemVer / PEP-440 version string into a comparable tuple."""
    match = _VERSION_RE.match(raw)
    if not match:
        nums = tuple(int(x) for x in re.findall(r"\d+", raw))
        return ((nums + (0, 0, 0))[: max(3, len(nums))], 1, ())
    core_nums = tuple(int(x) for x in match.group(1).split("."))
    core = (core_nums + (0, 0, 0))[: max(3, len(core_nums))]
    pre = match.group(2)
    if not pre:
        return (core, 1, ())
    parts = re.findall(r"\d+|[A-Za-z]+", pre)
    rank = 2 if parts and parts[0].lower() == "post" else 0
    tokens = tuple(
        (0, int(p), "") if p.isdigit() else (1, 0, _PRE_STAGE_ALIAS.get(p.lower(), p.lower()))
        for p in (parts[1:] if rank == 2 else parts)
    )
    return (core, rank, tokens)


def is_engine_version_compatible(current: str, minimum: str) -> bool:
    """Return True when `current` engine version is >= `minimum` under SemVer/PEP-440 order."""
    return _version_key(current) >= _version_key(minimum)


_YAML_INT = TypeAdapter(int)


class VerifyProfileRule(BaseModel):
    """Declarative branch-aware verification command and timeout profile."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    branches: list[str] = Field(min_length=1)
    rank: StrictInt = Field(default=0, ge=0, le=100)
    default_verify_cmd: str | None = None
    dispatch_verify_cmd: str | None = None
    converge_verify_cmd: str | None = None
    fast_verify_cmd: str | None = None
    timeout_sec: StrictInt | None = Field(default=None, ge=30, le=86400)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if _has_control_chars(value):
            raise ValueError("verify profile name cannot contain ASCII control characters")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("verify profile name cannot be empty or whitespace-only")
        return cleaned

    @field_validator("branches")
    @classmethod
    def _validate_branches(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("verify profile branches cannot be empty")
        cleaned: list[str] = []
        for item in values:
            if _has_control_chars(item):
                raise ValueError(
                    "verify profile branch pattern cannot contain ASCII control characters"
                )
            stripped = item.strip()
            if not stripped:
                raise ValueError("verify profile branch pattern cannot be empty or whitespace-only")
            cleaned.append(stripped)
        return cleaned

    @field_validator(
        "default_verify_cmd",
        "dispatch_verify_cmd",
        "converge_verify_cmd",
        "fast_verify_cmd",
    )
    @classmethod
    def _strip_optional_cmd(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("timeout_sec", mode="before")
    @classmethod
    def _normalize_timeout_sec(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


class BranchPolicyRule(BaseModel):
    """Monotonic declarative per-branch governance rule (first match wins)."""

    model_config = ConfigDict(extra="forbid")

    branches: list[str] = Field(min_length=1)
    allowed_kinds: list[SpecKind] | None = None
    allow_promotion: bool = True
    require_human_approval: bool = False
    auto_merge: bool = True
    merge_strategy: MergeStrategy | None = None
    promotion_merge_strategy: MergeStrategy | None = None
    default_backport_targets: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_null_lists(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            copied = dict(data)
            if "default_backport_targets" in copied and copied["default_backport_targets"] is None:
                copied["default_backport_targets"] = []
            return copied
        return data

    @field_validator("branches")
    @classmethod
    def _validate_branches(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("branch policy branches cannot be empty")
        cleaned: list[str] = []
        for item in values:
            if _has_control_chars(item):
                raise ValueError(
                    "branch policy branch pattern cannot contain ASCII control characters"
                )
            stripped = item.strip()
            if not stripped:
                raise ValueError("branch policy branch pattern cannot be empty or whitespace-only")
            cleaned.append(stripped)
        return cleaned

    @field_validator("allowed_kinds")
    @classmethod
    def _dedupe_allowed_kinds(cls, values: list[SpecKind] | None) -> list[SpecKind] | None:
        if values is None:
            return None
        deduped: list[SpecKind] = []
        for kind in values:
            if kind not in deduped:
                deduped.append(kind)
        return deduped

    @field_validator("default_backport_targets")
    @classmethod
    def _validate_default_backport_targets(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = validate_git_branch_name(item, field_name="default_backport_targets")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized


NOTIFICATION_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run.needs_human",
        "run.merged",
        "run.aborted",
        "scheduler.queue_stalled",
    }
)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})
_RESERVED_WEBHOOK_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "content-length",
        "host",
        "transfer-encoding",
        "x-forgecruise-signature-256",
    }
)
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_env_var_name(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid environment variable name for {field_name}: {value!r}")
    return cleaned


def _validate_notification_events(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str) or _has_control_chars(raw):
            raise ValueError(f"Invalid notification event name: {raw!r}")
        cleaned = raw.strip()
        if cleaned not in NOTIFICATION_EVENT_TYPES:
            valid = ", ".join(sorted(NOTIFICATION_EVENT_TYPES))
            raise ValueError(
                f"Unsupported notification event {cleaned!r}; expected one of: {valid}"
            )
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return normalized


def validate_webhook_sink_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate an outbound notification webhook URL (HTTPS unless loopback or opt-in)."""
    if not isinstance(url, str) or not url.strip():
        raise err_cls("Webhook sink URL cannot be empty.")
    cleaned = url.strip()
    if _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
        raise err_cls("Webhook sink URL cannot contain whitespace or control characters.")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        raise err_cls("Invalid webhook sink URL.") from None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise err_cls("Webhook sink URL must use https:// (or http:// for explicit loopback).")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise err_cls("Webhook sink URL must not embed credentials.")
    hostname = parsed.hostname
    try:
        port = parsed.port
    except ValueError:
        raise err_cls("Webhook sink URL has an invalid port.") from None
    if not hostname or (port is not None and not (1 <= port <= 65535)):
        raise err_cls("Webhook sink URL must specify a valid host.")
    is_loopback = hostname.lower() in _LOOPBACK_HOSTS
    if scheme == "http" and not is_loopback and not allow_insecure_http:
        raise err_cls(
            "Webhook sink URL requires https:// for non-loopback hosts unless "
            "`allow_insecure_http: true` is explicitly set in `.forgecruise/local.yaml`."
        )
    return cleaned


class WebhookSinkConfig(BaseModel):
    """Machine-local outbound webhook notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["webhook"] = "webhook"
    name: str | None = None
    url: str
    secret_env: str | None = None
    allow_insecure_http: bool = False
    timeout_sec: float = Field(default=10.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("secret_env")
    @classmethod
    def _validate_secret_env(cls, value: str | None) -> str | None:
        return _validate_env_var_name(value, field_name="secret_env")

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("headers")
    @classmethod
    def _validate_headers(cls, values: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for key, val in values.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise ValueError("Webhook headers must map strings to strings.")
            k = key.strip()
            if not k or _has_control_chars(k) or _has_control_chars(val) or ":" in k:
                raise ValueError(f"Invalid webhook header name or value: {key!r}")
            if k.lower() in _RESERVED_WEBHOOK_HEADERS:
                raise ValueError(f"Cannot override reserved webhook header {k!r}.")
            cleaned[k] = val
        return cleaned

    @model_validator(mode="after")
    def _validate_url(self) -> WebhookSinkConfig:
        self.url = validate_webhook_sink_url(
            self.url, allow_insecure_http=self.allow_insecure_http, err_cls=ValueError
        )
        return self


class CommandSinkConfig(BaseModel):
    """Machine-local CLI command notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["command"] = "command"
    name: str | None = None
    argv: list[str] = Field(min_length=1)
    timeout_sec: float = Field(default=10.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("argv")
    @classmethod
    def _validate_argv(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("command sink argv cannot be empty.")
        for item in values:
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError("command sink argv entries cannot contain control characters.")
        exe = values[0]
        if not exe or not Path(exe).is_absolute():
            raise ValueError(
                f"command sink argv[0] must be an absolute executable path, got {exe!r}."
            )
        return list(values)

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


class OrcaBotSinkConfig(BaseModel):
    """Machine-local Orca Bot notification sink configuration."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["orca_bot"] = "orca_bot"
    name: str | None = None
    bot_name: str = Field(min_length=1)
    item_id: str | None = None
    cli_bin: str | None = None
    environment: str | None = None
    timeout_sec: float = Field(default=15.0, ge=1.0, le=60.0)
    events: list[str] | None = None
    dedupe_window_sec: StrictInt | None = Field(default=None, ge=0, le=86400)

    @field_validator("bot_name")
    @classmethod
    def _validate_bot_name(cls, value: str) -> str:
        cleaned = value.strip().removeprefix("bot:")
        if not cleaned or _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(
                "orca_bot sink bot_name must be a non-empty identifier without spaces."
            )
        return cleaned

    @field_validator("name", "item_id", "cli_bin", "environment")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _has_control_chars(value):
            raise ValueError("orca_bot sink fields cannot contain control characters.")
        cleaned = value.strip()
        return cleaned or None

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)

    @field_validator("dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_dedupe_window(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value


NotificationSinkConfig = Annotated[
    WebhookSinkConfig | CommandSinkConfig | OrcaBotSinkConfig,
    Field(discriminator="type"),
]


class NotificationConfig(BaseModel):
    """Strictly machine-local daemon notification configuration (`.forgecruise/local.yaml`)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    stall_threshold_sec: StrictInt = Field(default=600, ge=60, le=86400)
    dedupe_window_sec: StrictInt = Field(default=300, ge=0, le=86400)
    events: list[str] | None = None
    sinks: list[NotificationSinkConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_null_sinks(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            copied = dict(data)
            if "sinks" in copied and copied["sinks"] is None:
                copied["sinks"] = []
            return copied
        return data

    @field_validator("stall_threshold_sec", "dedupe_window_sec", mode="before")
    @classmethod
    def _normalize_ints(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: list[str] | None) -> list[str] | None:
        return _validate_notification_events(values)


WebhookProvider = Literal["github", "gitlab", "bitbucket_server", "bitbucket_cloud"]


class WebhookTriggerConfig(BaseModel):
    """Strictly machine-local daemon signal-only webhook wakeup listener configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    provider: WebhookProvider | None = None
    secret_env: str | None = None
    bind_host: str = Field(default="127.0.0.1", min_length=1)
    bind_port: StrictInt = Field(default=8788, ge=0, le=65535)
    path: str = Field(default="/webhook", min_length=1)
    debounce_sec: float = Field(default=1.0, ge=0.0, le=30.0)
    max_body_bytes: StrictInt = Field(default=262144, ge=1024, le=10 * 1024 * 1024)
    max_concurrent_requests: StrictInt = Field(default=8, ge=1, le=128)
    socket_timeout_sec: float = Field(default=5.0, ge=0.1, le=60.0)

    @field_validator("provider", mode="before")
    @classmethod
    def _normalize_provider(cls, value: Any) -> Any:
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned or None
        return value

    @field_validator("secret_env")
    @classmethod
    def _validate_secret_env(cls, value: str | None) -> str | None:
        return _validate_env_var_name(value, field_name="webhook_trigger.secret_env")

    @field_validator("bind_host")
    @classmethod
    def _validate_bind_host(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            cleaned = cleaned[1:-1]
        if not cleaned or _has_control_chars(cleaned) or any(ch.isspace() for ch in cleaned):
            raise ValueError(f"Invalid webhook_trigger.bind_host: {value!r}")
        return cleaned

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = value.strip()
        if (
            not cleaned.startswith("/")
            or _has_control_chars(cleaned)
            or any(ch.isspace() for ch in cleaned)
            or "?" in cleaned
            or "#" in cleaned
        ):
            raise ValueError(
                f"Invalid webhook_trigger.path {value!r}; must start with '/' without query/spaces."
            )
        return cleaned

    @field_validator("bind_port", "max_body_bytes", "max_concurrent_requests", mode="before")
    @classmethod
    def _normalize_ints(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @model_validator(mode="after")
    def _validate_enabled_requirements(self) -> WebhookTriggerConfig:
        if self.enabled:
            if self.provider is None:
                raise ValueError(
                    "webhook_trigger.provider is required when webhook_trigger.enabled is true."
                )
            if not self.secret_env:
                raise ValueError(
                    "webhook_trigger.secret_env is required when webhook_trigger.enabled is true."
                )
        return self

    def resolve_secret(self, env: Mapping[str, str] | None = None) -> str:
        """Fail-closed lookup of runtime webhook secret from `self.secret_env`."""
        if not self.secret_env:
            raise ConfigError("webhook_trigger.secret_env is not configured.")
        source = os.environ if env is None else env
        secret = source.get(self.secret_env, "").strip()
        if not secret:
            raise ConfigError(
                f"Webhook trigger secret environment variable {self.secret_env!r} is unset or "
                "empty; refusing to start webhook listener without a valid secret."
            )
        return secret


class VerifyCacheMount(BaseModel):
    """Logical controller-managed cache mount for container verification (`docker_run`)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    target: str
    scope: VerifyCacheMountScope = VerifyCacheMountScope.SHARED

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not isinstance(value, str) or not _VERIFY_CACHE_MOUNT_NAME_RE.fullmatch(value):
            raise ValueError(
                "Invalid verify cache mount name: must match ^[a-z0-9][a-z0-9_-]{0,63}$."
            )
        return value

    @field_validator("target")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="cache_mounts.target",
            forbid_system_roots=True,
            forbid_work_prefix=True,
            forbid_docker_sock=True,
        )


class ContainerMountMapping(BaseModel):
    """Machine-local host-to-container prefix mapping for `docker_exec` verification."""

    model_config = ConfigDict(extra="forbid")

    host_prefix: str
    container_prefix: str

    @field_validator("host_prefix")
    @classmethod
    def _validate_host_prefix(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="mount_mappings.host_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("container_prefix")
    @classmethod
    def _validate_container_prefix(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="mount_mappings.container_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )


class HostReadOnlyMount(BaseModel):
    """Machine-local read-only bind mount for `docker_run` verification."""

    model_config = ConfigDict(extra="forbid")

    host_path: str
    container_path: str

    @field_validator("host_path")
    @classmethod
    def _validate_host_path(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="extra_ro_mounts.host_path",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("container_path")
    @classmethod
    def _validate_container_path(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="extra_ro_mounts.container_path",
            forbid_system_roots=True,
            forbid_work_prefix=True,
            forbid_docker_sock=True,
        )


class VerifyExecutorConfig(BaseModel):
    """Trust-split config for verify execution (`host` | `docker_run` | `docker_exec`)."""

    model_config = ConfigDict(extra="forbid")

    # Tracked-allowed fields
    mode: VerifyExecutorMode = VerifyExecutorMode.HOST
    image: str | None = None
    workdir: str = "/work"
    network: Literal["none", "bridge"] = "none"
    read_only_rootfs: bool = True
    cache_mounts: list[VerifyCacheMount] = Field(default_factory=list)
    tmpfs_size_mb: StrictInt = Field(default=512, ge=64, le=16384)
    shm_size_mb: StrictInt | None = Field(default=None, ge=64, le=16384)
    shell: str = "/bin/sh"
    entrypoint_prefix: list[str] = Field(default_factory=list)

    # Strictly machine-local fields (`local.yaml`-only)
    container: str | None = None
    mount_mappings: list[ContainerMountMapping] = Field(default_factory=list)
    extra_ro_mounts: list[HostReadOnlyMount] = Field(default_factory=list)
    docker_bin: str | None = None
    user: str | None = None
    _partial_layer: bool = PrivateAttr(default=False)

    @model_validator(mode="before")
    @classmethod
    def _strip_null_defaults(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        for key in (
            "mode",
            "workdir",
            "network",
            "read_only_rootfs",
            "cache_mounts",
            "tmpfs_size_mb",
            "shell",
            "entrypoint_prefix",
            "mount_mappings",
            "extra_ro_mounts",
        ):
            if key in copied and copied[key] is None:
                copied.pop(key)
        return copied

    @field_validator("tmpfs_size_mb", "shm_size_mb", mode="before")
    @classmethod
    def _normalize_yaml_int(cls, value: Any) -> Any:
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("image")
    @classmethod
    def _validate_image(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_oci_image_ref(value, key_name="verify_executor.image")

    @field_validator("workdir")
    @classmethod
    def _validate_workdir(cls, value: str) -> str:
        return _validate_canonical_posix_abs_path(
            value,
            key_name="verify_executor.workdir",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
        )

    @field_validator("shell")
    @classmethod
    def _validate_shell(cls, value: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid verify_executor.shell: must be an absolute POSIX shell path.")
        if (
            _has_control_chars(value)
            or any(ch.isspace() for ch in value)
            or "\\" in value
            or value == "/"
            or value.endswith("/")
            or not _POSIX_SHELL_PATH_RE.fullmatch(value)
            or any(seg in {".", ".."} for seg in value.split("/"))
            or posixpath.normpath(value) != value
        ):
            raise ValueError(
                f"Invalid verify_executor.shell ({value!r}): "
                "must be a canonical absolute POSIX path."
            )
        return value

    @field_validator("entrypoint_prefix")
    @classmethod
    def _validate_entrypoint_prefix(cls, values: list[str]) -> list[str]:
        if not values:
            return []
        for idx, item in enumerate(values):
            if not isinstance(item, str) or _has_control_chars(item):
                raise ValueError(
                    f"Invalid verify_executor.entrypoint_prefix[{idx}]: "
                    "entries must be strings without control characters."
                )
        argv0 = values[0]
        if (
            not argv0
            or any(ch.isspace() for ch in argv0)
            or "\\" in argv0
            or not argv0.startswith("/")
            or argv0.startswith("//")
            or argv0 == "/"
            or argv0.endswith("/")
            or any(seg in {".", ".."} for seg in argv0.split("/"))
            or posixpath.normpath(argv0) != argv0
        ):
            raise ValueError(
                f"Invalid verify_executor.entrypoint_prefix[0] ({argv0!r}): "
                "argv[0] must be a canonical absolute POSIX path."
            )
        return list(values)

    @field_validator("container")
    @classmethod
    def _validate_container(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not _CONTAINER_NAME_RE.fullmatch(value):
            raise ValueError(
                "Invalid verify_executor.container: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$."
            )
        return value

    @field_validator("docker_bin")
    @classmethod
    def _validate_docker_bin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (
            not isinstance(value, str)
            or not value
            or _has_control_chars(value)
            or any(ch.isspace() for ch in value)
            or value.startswith("-")
            or "\\" in value
        ):
            raise ValueError(
                "Invalid verify_executor.docker_bin: must be an executable name or absolute path."
            )
        if value.startswith("/"):
            if (
                value.startswith("//")
                or value == "/"
                or value.endswith("/")
                or any(seg in {".", ".."} for seg in value.split("/"))
                or posixpath.normpath(value) != value
            ):
                raise ValueError(
                    f"Invalid verify_executor.docker_bin ({value!r}): "
                    "must be a canonical absolute path."
                )
        elif not _DOCKER_BIN_NAME_RE.fullmatch(value):
            raise ValueError(
                f"Invalid verify_executor.docker_bin ({value!r}): invalid executable name."
            )
        return value

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or _has_control_chars(value):
            raise ValueError("Invalid verify_executor.user: expected '<uid>:<gid>'.")
        match = _CONTAINER_USER_RE.fullmatch(value)
        if not match:
            raise ValueError("Invalid verify_executor.user: expected numeric '<uid>:<gid>'.")
        uid, gid = int(match.group(1)), int(match.group(2))
        if uid > 4294967294 or gid > 4294967294:
            raise ValueError("Invalid verify_executor.user: uid/gid out of valid POSIX range.")
        return value

    @field_validator("cache_mounts")
    @classmethod
    def _validate_cache_mounts_unique(
        cls, values: list[VerifyCacheMount]
    ) -> list[VerifyCacheMount]:
        seen_names: set[str] = set()
        seen_targets: list[str] = []
        for item in values:
            if item.name in seen_names:
                raise ValueError(f"Duplicate verify_executor.cache_mounts name: {item.name!r}")
            seen_names.add(item.name)
            for existing in seen_targets:
                if _posix_paths_overlap(item.target, existing):
                    raise ValueError(
                        f"Overlapping verify_executor.cache_mounts targets: "
                        f"{item.target!r} and {existing!r}."
                    )
            seen_targets.append(item.target)
        return values

    @field_validator("mount_mappings")
    @classmethod
    def _validate_mount_mappings_unique(
        cls, values: list[ContainerMountMapping]
    ) -> list[ContainerMountMapping]:
        seen_hosts: set[str] = set()
        seen_containers: set[str] = set()
        for item in values:
            if item.host_prefix in seen_hosts:
                raise ValueError(
                    f"Duplicate verify_executor.mount_mappings host_prefix: {item.host_prefix!r}"
                )
            if item.container_prefix in seen_containers:
                raise ValueError(
                    "Duplicate verify_executor.mount_mappings container_prefix: "
                    f"{item.container_prefix!r}"
                )
            seen_hosts.add(item.host_prefix)
            seen_containers.add(item.container_prefix)
        return values

    @field_validator("extra_ro_mounts")
    @classmethod
    def _validate_extra_ro_mounts_unique(
        cls, values: list[HostReadOnlyMount]
    ) -> list[HostReadOnlyMount]:
        seen_targets: list[str] = []
        for item in values:
            for existing in seen_targets:
                if _posix_paths_overlap(item.container_path, existing):
                    raise ValueError(
                        f"Overlapping verify_executor.extra_ro_mounts container_path: "
                        f"{item.container_path!r} and {existing!r}."
                    )
            seen_targets.append(item.container_path)
        return values

    @model_validator(mode="after")
    def _validate_mode_completeness(self, info: ValidationInfo) -> VerifyExecutorConfig:
        # Cross-field checks against sibling layers are deferred for partial overlays
        # (`_validate_overlay_mapping`, `WorkspaceConfig._fold_workspace_defaults`),
        # and enforced unconditionally on the final merged `ProjectConfig`.
        if self._partial_layer or (
            isinstance(info.context, Mapping) and info.context.get("partial_verify_executor")
        ):
            self._partial_layer = True
            return self

        if self.mode == VerifyExecutorMode.HOST:
            bad_host: list[str] = []
            if self.image is not None:
                bad_host.append("image")
            if self.container is not None:
                bad_host.append("container")
            if self.mount_mappings:
                bad_host.append("mount_mappings")
            if self.extra_ro_mounts:
                bad_host.append("extra_ro_mounts")
            if self.cache_mounts:
                bad_host.append("cache_mounts")
            if self.shm_size_mb is not None:
                bad_host.append("shm_size_mb")
            if self.docker_bin is not None:
                bad_host.append("docker_bin")
            if self.user is not None:
                bad_host.append("user")
            if self.entrypoint_prefix:
                bad_host.append("entrypoint_prefix")
            if self.workdir != "/work":
                bad_host.append("workdir")
            if self.network != "none":
                bad_host.append("network")
            if self.read_only_rootfs is not True:
                bad_host.append("read_only_rootfs")
            if self.tmpfs_size_mb != 512:
                bad_host.append("tmpfs_size_mb")
            if self.shell != "/bin/sh":
                bad_host.append("shell")
            if bad_host:
                raise ValueError(
                    "verify_executor mode 'host' does not allow container setting(s): "
                    f"{', '.join(bad_host)}."
                )
            return self

        if self.mode == VerifyExecutorMode.DOCKER_RUN:
            if not self.image:
                raise ValueError("verify_executor mode 'docker_run' requires `image`.")
            bad_run: list[str] = []
            if self.container is not None:
                bad_run.append("container")
            if self.mount_mappings:
                bad_run.append("mount_mappings")
            if bad_run:
                raise ValueError(
                    "verify_executor mode 'docker_run' forbids `docker_exec`-only key(s): "
                    f"{', '.join(bad_run)}."
                )
            for cm in self.cache_mounts:
                if _posix_paths_overlap(cm.target, self.workdir):
                    raise ValueError(
                        f"verify_executor.cache_mounts target {cm.target!r} overlaps "
                        f"workdir {self.workdir!r}."
                    )
            for ro in self.extra_ro_mounts:
                if _posix_paths_overlap(ro.container_path, self.workdir):
                    raise ValueError(
                        f"verify_executor.extra_ro_mounts container_path {ro.container_path!r} "
                        f"overlaps workdir {self.workdir!r}."
                    )
                for cm in self.cache_mounts:
                    if _posix_paths_overlap(ro.container_path, cm.target):
                        raise ValueError(
                            f"verify_executor.extra_ro_mounts container_path {ro.container_path!r} "
                            f"overlaps cache_mount target {cm.target!r}."
                        )
            return self

        if self.mode == VerifyExecutorMode.DOCKER_EXEC:
            if not self.container:
                raise ValueError("verify_executor mode 'docker_exec' requires `container`.")
            if not self.mount_mappings:
                raise ValueError(
                    "verify_executor mode 'docker_exec' requires non-empty `mount_mappings`."
                )
            bad_exec: list[str] = []
            if self.image is not None:
                bad_exec.append("image")
            if self.cache_mounts:
                bad_exec.append("cache_mounts")
            if self.extra_ro_mounts:
                bad_exec.append("extra_ro_mounts")
            if self.shm_size_mb is not None:
                bad_exec.append("shm_size_mb")
            for dr_key, default_val in (
                ("workdir", "/work"),
                ("network", "none"),
                ("read_only_rootfs", True),
                ("tmpfs_size_mb", 512),
            ):
                if dr_key in self.model_fields_set or getattr(self, dr_key) != default_val:
                    bad_exec.append(dr_key)
            if bad_exec:
                raise ValueError(
                    "verify_executor mode 'docker_exec' forbids `docker_run`-only key(s): "
                    f"{', '.join(bad_exec)}."
                )
            return self

        return self


def validate_commit_status_context(
    value: Any,
    *,
    err_cls: type[Exception] = ValueError,
) -> str:
    """Validate `commit_status_context` as a strict safe token (<= 128 chars)."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or not _COMMIT_STATUS_CONTEXT_RE.fullmatch(value)
    ):
        raise err_cls(
            "Invalid commit_status_context: must match ^[A-Za-z0-9._:/-]+$ "
            "and be at most 128 characters."
        )
    return value


def validate_spec_id_scope(
    value: Any,
    *,
    err_cls: type[Exception] = ConfigError,
    source: str = "spec_id_scope",
) -> str | None:
    """Validate optional member Spec ID scope as raw ASCII `^[A-Za-z0-9]{2,8}$`."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise err_cls(
            f"Invalid {source}: expected an ASCII alphanumeric string matching "
            "^[A-Za-z0-9]{2,8}$ (2-8 ASCII letters/digits)."
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if not SPEC_SCOPE_PATTERN.fullmatch(cleaned):
        raise err_cls(
            f"Invalid {source} {value!r}: must match ^[A-Za-z0-9]{{2,8}}$ "
            "(2-8 ASCII letters/digits)."
        )
    return cleaned.upper()


class ProjectConfig(BaseModel):
    """Canonical project-level configuration (single-repo or per-project in a workspace)."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="forgecruise", min_length=1)
    repo_url: str | None = None
    repo_path: str | None = None
    default_branch: str = Field(default="main", min_length=1)
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])
    branch_policies: list[BranchPolicyRule] = Field(default_factory=list)
    protected_paths: list[str] = Field(
        default_factory=lambda: ["tests/", ".github/", ".forgecruise/"]
    )
    setup_cmd: str | None = None
    default_verify_cmd: str = Field(default="pytest -q", min_length=1)
    fast_verify_cmd: str | None = None
    verify_profiles: list[VerifyProfileRule] = Field(default_factory=list)
    prepend_worktree_pythonpath: bool = Field(default=False)
    verify_env_allowlist: list[str] = Field(default_factory=list)
    verify_env_passthrough: list[str] = Field(default_factory=list)
    verify_timeout_sec: StrictInt = Field(default=DEFAULT_VERIFY_TIMEOUT_SEC, ge=30, le=86400)
    verify_idle_timeout_sec: StrictInt = Field(
        default=DEFAULT_VERIFY_IDLE_TIMEOUT_SEC, ge=0, le=86400
    )
    verify_transient_retries: StrictInt = Field(default=0, ge=0, le=3)
    verify_total_budget_sec: StrictInt | None = Field(default=None, ge=1, le=86400)
    verify_proxy_url: str | None = None
    verify_cache_dir: str | None = None
    worktree_root: str | None = None
    submodules: SubmoduleMode = Field(default=SubmoduleMode.NONE)
    submodule_mirrors: dict[str, str] = Field(default_factory=dict)
    verify_executor: VerifyExecutorConfig = Field(default_factory=VerifyExecutorConfig)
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
    max_conflict_resolve_rounds: StrictInt = Field(default=2, ge=0, le=3)
    coding_timeout_sec: int = Field(default=DEFAULT_CODING_TIMEOUT_SEC, ge=30, le=86400)
    review_timeout_sec: int = Field(default=DEFAULT_REVIEW_TIMEOUT_SEC, ge=30, le=86400)
    agent_idle_timeout_sec: StrictInt = Field(
        default=DEFAULT_AGENT_IDLE_TIMEOUT_SEC, ge=0, le=86400
    )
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
    _bitbucket_root: Path | None = PrivateAttr(default=None)
    github_app: GitHubAppConfig | None = None
    worker_role: WorkerRole = Field(default=WorkerRole.ALL)
    handoff_mode: HandoffMode = Field(default=HandoffMode.NONE)
    handoff_branch: str = Field(default="fc/state", min_length=1)
    pr_creation_mode: PrCreationMode = Field(default=PrCreationMode.LOCAL_BOT)
    default_dispatch_mode: DispatchMode = Field(default=DispatchMode.ANY)
    spec_id_strategy: SpecIdStrategy = Field(default=SpecIdStrategy.SEQUENTIAL)
    spec_id_scope: str | None = None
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
    publish_commit_status: bool = Field(default=False)
    commit_status_context: str = Field(default="forgecruise/verify", min_length=1, max_length=128)
    publish_pending_commit_status: bool = Field(default=False)
    review_policy: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)
    pr_report: PrReportConfig = Field(default_factory=PrReportConfig)
    boundary_policy: BoundaryPolicyConfig = Field(default_factory=BoundaryPolicyConfig)
    approval_policy: ApprovalPolicyConfig = Field(default_factory=ApprovalPolicyConfig)
    control_policy: ControlPolicyConfig = Field(default_factory=ControlPolicyConfig)
    lesson_policy: LessonPolicyConfig = Field(default_factory=LessonPolicyConfig)
    research_policy: ResearchPolicyConfig = Field(default_factory=ResearchPolicyConfig)
    notifications: NotificationConfig | None = None
    webhook_trigger: WebhookTriggerConfig | None = None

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
        if "approval_policy" in copied and copied["approval_policy"] is None:
            copied.pop("approval_policy")
        if "control_policy" in copied and copied["control_policy"] is None:
            copied.pop("control_policy")
        if "lesson_policy" in copied and copied["lesson_policy"] is None:
            copied.pop("lesson_policy")
        if "research_policy" in copied and copied["research_policy"] is None:
            copied.pop("research_policy")
        if "verify_executor" in copied and copied["verify_executor"] is None:
            copied.pop("verify_executor")
        if "verify_env_allowlist" in copied and copied["verify_env_allowlist"] is None:
            copied.pop("verify_env_allowlist")
        if "verify_env_passthrough" in copied and copied["verify_env_passthrough"] is None:
            copied.pop("verify_env_passthrough")
        if "verify_profiles" in copied and copied["verify_profiles"] is None:
            copied.pop("verify_profiles")
        if "branch_policies" in copied and copied["branch_policies"] is None:
            copied.pop("branch_policies")
        if "submodules" in copied and copied["submodules"] is None:
            copied.pop("submodules")
        if "submodule_mirrors" in copied and copied["submodule_mirrors"] is None:
            copied.pop("submodule_mirrors")
        for effort_key in ("coding_effort", "review_effort", "converge_effort"):
            if effort_key in copied:
                copied[effort_key] = _normalize_optional_effort(copied[effort_key])
        return copied

    @field_validator("verify_profiles")
    @classmethod
    def _validate_verify_profiles_unique(
        cls, values: list[VerifyProfileRule]
    ) -> list[VerifyProfileRule]:
        seen: set[str] = set()
        for rule in values:
            if rule.name in seen:
                raise ValueError(f"Duplicate verify_profiles rule name: {rule.name!r}")
            seen.add(rule.name)
        return values

    @field_validator("verify_env_allowlist", mode="before")
    @classmethod
    def _validate_verify_env_allowlist(cls, value: Any) -> list[str]:
        return validate_verify_env_allowlist(value, err_cls=ConfigError)

    @field_validator("verify_env_passthrough", mode="before")
    @classmethod
    def _validate_verify_env_passthrough(cls, value: Any) -> list[str]:
        return validate_verify_env_passthrough(value, err_cls=ConfigError)

    @field_validator("spec_id_scope", mode="before")
    @classmethod
    def _validate_spec_id_scope(cls, value: Any) -> str | None:
        return validate_spec_id_scope(value, err_cls=ConfigError)

    def configured_credential_env_keys(self) -> tuple[str, ...]:
        """Return configured host/app/notification/webhook credential env var names."""
        keys: list[str] = []
        if self.host_auth is not None:
            for raw in (self.host_auth.token_env, self.host_auth.human_token_env):
                if raw and raw not in keys:
                    keys.append(raw)
        if (
            self.webhook_trigger is not None
            and self.webhook_trigger.secret_env
            and self.webhook_trigger.secret_env not in keys
        ):
            keys.append(self.webhook_trigger.secret_env)
        if self.notifications is not None:
            for sink in self.notifications.sinks:
                if (
                    isinstance(sink, WebhookSinkConfig)
                    and sink.secret_env
                    and sink.secret_env not in keys
                ):
                    keys.append(sink.secret_env)
        return tuple(keys)

    @model_validator(mode="after")
    def _validate_verify_env_passthrough_credentials(self) -> ProjectConfig:
        self.validate_env_passthrough_credentials(self.configured_credential_env_keys())
        return self

    def validate_env_passthrough_credentials(self, forbidden_creds: Sequence[str]) -> None:
        """Keep project and workspace credentials out of verify and research workers."""
        validate_verify_env_passthrough(
            self.verify_env_passthrough, extra_forbidden_keys=forbidden_creds
        )
        for binding in self.research_policy.backend_bindings.values():
            validate_verify_env_passthrough(
                binding.env_allowlist, extra_forbidden_keys=forbidden_creds
            )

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

    @field_validator("worktree_root", mode="before")
    @classmethod
    def _validate_worktree_root(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_worktree_root(value, key_name="worktree_root", err_cls=ConfigError)

    @field_validator("submodule_mirrors", mode="before")
    @classmethod
    def _validate_submodule_mirrors(cls, value: Any) -> dict[str, str]:
        return validate_submodule_mirrors(value, err_cls=ConfigError)

    @field_validator(
        "verify_timeout_sec",
        "verify_idle_timeout_sec",
        "verify_transient_retries",
        "verify_total_budget_sec",
        "agent_idle_timeout_sec",
        "max_conflict_resolve_rounds",
        mode="before",
    )
    @classmethod
    def _normalize_yaml_integer(cls, value: Any) -> Any:
        # Preserve Pydantic's numeric strings and integral floats. StrictInt rejects bool.
        return _YAML_INT.validate_python(value) if isinstance(value, (str, float)) else value

    @field_validator("agent_idle_timeout_sec", "verify_idle_timeout_sec")
    @classmethod
    def _validate_idle_timeout_sec(cls, value: int, info: ValidationInfo) -> int:
        if 1 <= value <= 29:
            raise ValueError(
                f"{info.field_name} must be 0 (disabled) or between 30 and 86400 seconds"
            )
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

    @field_validator("commit_status_context")
    @classmethod
    def _validate_commit_status_context(cls, value: str) -> str:
        return validate_commit_status_context(value)

    @field_validator(
        "repo_url",
        "repo_path",
        "setup_cmd",
        "fast_verify_cmd",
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

    def match_branch_policy(self, target_branch: str | None) -> BranchPolicyRule | None:
        """Return the first `BranchPolicyRule` matching `target_branch` via `fnmatchcase`."""
        if not target_branch:
            return None
        for rule in self.branch_policies:
            if any(fnmatch.fnmatchcase(target_branch, pattern) for pattern in rule.branches):
                return rule
        return None

    def resolved_host_id(self) -> str:
        """Return explicit `host_id`, falling back to the local machine hostname."""
        return self.host_id or socket.gethostname()


def match_branch_policy(
    config: ProjectConfig, target_branch: str | None
) -> BranchPolicyRule | None:
    """Return the first `BranchPolicyRule` matching `target_branch` via `fnmatchcase`."""
    return config.match_branch_policy(target_branch)


def requires_human_approval(config: ProjectConfig, target_branch: str) -> bool:
    """Monotonic human-approval floor: protected_branches OR policy tightening / manual hold."""
    if config.is_protected_branch(target_branch):
        return True
    rule = config.match_branch_policy(target_branch)
    return bool(rule is not None and (rule.require_human_approval or not rule.auto_merge))


def resolve_merge_strategy(config: ProjectConfig, spec: SpecContract) -> MergeStrategy:
    if spec.merge_strategy is not None:
        return spec.merge_strategy
    rule = match_branch_policy(config, spec.target_branch)
    if spec.is_promotion:
        if rule is not None and rule.promotion_merge_strategy is not None:
            return rule.promotion_merge_strategy
        return config.default_promotion_merge_strategy
    if rule is not None and rule.merge_strategy is not None:
        return rule.merge_strategy
    return config.default_merge_strategy


SQUASH_FF_ONLY_ERROR = "Merge strategy squash_ff_only requires Bitbucket Server."


def _supports_squash_ff_only(config: ProjectConfig) -> bool:
    if config.host != HostKind.BITBUCKET:
        return False
    from forgecruise.hosts.bitbucket import resolve_bitbucket_flavor

    flavor = resolve_bitbucket_flavor(
        config._bitbucket_root, host_auth=config.host_auth, repo_url=config.repo_url
    )
    return flavor == "server"


def _validate_merge_strategies(config: ProjectConfig, target_repo: Path) -> None:
    """Check the effective host after workspace, local and environment overrides."""
    if config.host == HostKind.BITBUCKET:
        # Spec overrides need the same origin lookup as the adapter. Never serialize this path.
        config._bitbucket_root = target_repo
    strategies: set[MergeStrategy | None] = {
        config.default_merge_strategy,
        config.default_promotion_merge_strategy,
    }
    for rule in config.branch_policies:
        strategies.update((rule.merge_strategy, rule.promotion_merge_strategy))
    if MergeStrategy.SQUASH_FF_ONLY in strategies and not _supports_squash_ff_only(config):
        raise ConfigError(SQUASH_FF_ONLY_ERROR)


def validate_branch_policy_for_spec(config: ProjectConfig, spec: SpecContract) -> str | None:
    """Check the effective strategy, allowed kinds and promotion eligibility."""
    strategy = resolve_merge_strategy(config, spec)
    if strategy == MergeStrategy.SQUASH_FF_ONLY and not _supports_squash_ff_only(config):
        return SQUASH_FF_ONLY_ERROR
    rule = config.match_branch_policy(spec.target_branch)
    if rule is None:
        return None
    if spec.is_promotion:
        if not rule.allow_promotion:
            return (
                f"Branch policy for {spec.target_branch!r} forbids Promotion Specs "
                f"(allow_promotion: false) for {spec.id}."
            )
        return None
    if rule.allowed_kinds is not None and spec.kind not in rule.allowed_kinds:
        allowed_str = ", ".join(k.value for k in rule.allowed_kinds) or "(none)"
        return (
            f"Branch policy for {spec.target_branch!r} does not allow kind "
            f"{spec.kind.value!r} for {spec.id} (allowed_kinds: {allowed_str})."
        )
    return None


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

        if key == "submodule_mirrors":
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `submodule_mirrors` must be a YAML "
                    f"mapping or null, got {type(val).__name__}."
                )
            if not val:
                merged[key] = {}
            elif isinstance(merged.get(key), Mapping):
                merged[key] = {**merged[key], **val}
            else:
                merged[key] = dict(val)
            continue

        if key in _NESTED_MAPPING_FIELDS:
            if not isinstance(val, Mapping):
                raise ConfigError(
                    f"Invalid configuration in {source}: `{key}` must be a YAML mapping "
                    f"or null, got {type(val).__name__}."
                )
            base_val = merged.get(key)
            if isinstance(base_val, BaseModel):
                base_val = (
                    base_val.model_dump(mode="python", exclude_unset=True)
                    if key == "verify_executor"
                    else base_val.model_dump(mode="python")
                )
            if isinstance(base_val, Mapping):
                if key == "host_auth":
                    over_provider = val.get("provider")
                    base_provider = base_val.get("provider")
                    if over_provider and base_provider and str(over_provider) != str(base_provider):
                        merged[key] = dict(val)
                        continue
                if key == "verify_executor":
                    over_mode = val.get("mode")
                    base_mode = base_val.get("mode")
                    if (
                        over_mode is not None
                        and base_mode is not None
                        and str(over_mode).strip().lower() != str(base_mode).strip().lower()
                    ):
                        merged[key] = dict(val)
                        continue
                if key == "research_policy":
                    base_rp = dict(base_val)
                    over_rp = dict(val)
                    has_bindings_override = "backend_bindings" in over_rp
                    over_bindings = over_rp.pop("backend_bindings", None)
                    base_bindings = base_rp.pop("backend_bindings", None)
                    merged_rp = deep_merge_config_dicts(base_rp, over_rp, source=f"{source}.{key}")
                    if not has_bindings_override:
                        if isinstance(base_bindings, Mapping):
                            merged_rp["backend_bindings"] = dict(base_bindings)
                    elif over_bindings is None or over_bindings == {}:
                        merged_rp["backend_bindings"] = {}
                    else:
                        if not isinstance(over_bindings, Mapping):
                            raise ConfigError(
                                f"Invalid configuration in {source}.research_policy: "
                                "`backend_bindings` must be a YAML mapping or null."
                            )
                        merged_bindings: dict[str, Any] = (
                            dict(base_bindings) if isinstance(base_bindings, Mapping) else {}
                        )
                        for b_key, b_val in over_bindings.items():
                            if b_val is None:
                                merged_bindings.pop(b_key, None)
                            elif isinstance(b_val, BaseModel):
                                merged_bindings[b_key] = b_val.model_dump(mode="python")
                            elif isinstance(b_val, Mapping):
                                merged_bindings[b_key] = dict(b_val)
                            else:
                                merged_bindings[b_key] = b_val
                        merged_rp["backend_bindings"] = merged_bindings
                    merged[key] = merged_rp
                    continue
                merged[key] = deep_merge_config_dicts(base_val, val, source=f"{source}.{key}")
            else:
                if key == "research_policy" and isinstance(val.get("backend_bindings"), Mapping):
                    rp_copy = dict(val)
                    rp_copy["backend_bindings"] = {
                        k: v for k, v in val["backend_bindings"].items() if v is not None
                    }
                    merged[key] = rp_copy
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
                local_only_set: dict[str, Any] = {
                    k: v
                    for k, v in raw_defaults.items()
                    if k in _LOCAL_ONLY_FIELDS
                    and (bool(v) or (k in raw_block.model_fields_set and v is not None))
                }
                if "verify_executor" in raw_block.model_fields_set:
                    local_only_set["verify_executor"] = raw_block.verify_executor
                if "orca" in raw_block.model_fields_set or raw_block.orca is not None:
                    local_only_set["orca"] = raw_block.orca
                if (
                    "research_policy" in raw_block.model_fields_set
                    or raw_block.research_policy.backend_bindings
                    or raw_block.research_policy.experiments_docs_root is not None
                ):
                    local_only_set["research_policy"] = raw_block.research_policy
                _reject_local_only_keys(local_only_set, source="workspace.yaml (defaults)")
                for k in _LOCAL_ONLY_FIELDS:
                    raw_defaults.pop(k, None)
                raw_rp = raw_defaults.get("research_policy")
                if isinstance(raw_rp, dict):
                    for k in _RESEARCH_POLICY_LOCAL_ONLY_KEYS:
                        raw_rp.pop(k, None)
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
        if "verify_executor" in raw_defaults:
            raw_ve = raw_defaults["verify_executor"]
            if raw_ve is None:
                raw_defaults.pop("verify_executor")
            elif isinstance(raw_ve, Mapping):
                raw_defaults["verify_executor"] = VerifyExecutorConfig.model_validate(
                    raw_ve, context={"partial_verify_executor": True}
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

    @property
    def worker_role(self) -> WorkerRole:
        return self.defaults.worker_role

    @property
    def owner_filter(self) -> str | None:
        return self.defaults.owner_filter

    def __getattr__(self, name: str) -> Any:
        if name in _WORKSPACE_DEFAULT_FIELDS:
            return getattr(self.defaults, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def to_flat_dict(self) -> dict[str, Any]:
        """Serialize workspace config as flat YAML-compatible dict (omitting `None` defaults)."""
        payload: dict[str, Any] = {"projects_dir": self.projects_dir}
        if self.min_engine_version is not None:
            payload["min_engine_version"] = self.min_engine_version
        dumped_defaults = _strip_local_only_tracked_fields(
            self.defaults.model_dump(mode="json", exclude_none=True)
        )
        for key, val in dumped_defaults.items():
            if key in _WORKSPACE_DEFAULT_FIELDS:
                payload[key] = val
        return payload


_OVERLAY_SUBMODELS: dict[str, type[BaseModel]] = {
    "orca": OrcaConfig,
    "review_policy": ReviewPolicyConfig,
    "pr_report": PrReportConfig,
    "boundary_policy": BoundaryPolicyConfig,
    "approval_policy": ApprovalPolicyConfig,
    "control_policy": ControlPolicyConfig,
    "lesson_policy": LessonPolicyConfig,
    "research_policy": ResearchPolicyConfig,
    "host_auth": HostAuthConfig,
    "github_app": GitHubAppConfig,
    "notifications": NotificationConfig,
    "webhook_trigger": WebhookTriggerConfig,
    "verify_executor": VerifyExecutorConfig,
}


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

        submodel = _OVERLAY_SUBMODELS.get(key)
        if submodel is None:
            cleaned[key] = val
            probe_top[key] = val
            continue

        assert isinstance(val, Mapping)
        extra_allowed = DEPRECATED_REVIEW_POLICY_KEYS if key == "review_policy" else ()
        sub_unknown = sorted(set(val.keys()) - set(submodel.model_fields) - set(extra_allowed))
        if sub_unknown:
            raise ConfigError(f"Unknown key(s) in {source} ({key}): {', '.join(sub_unknown)}")

        stored_val = (
            _strip_deprecated_review_policy_keys(dict(val), source=f"{source} (review_policy)")
            if key == "review_policy"
            else dict(val)
        )
        probe = {k: v for k, v in stored_val.items() if v is not None}
        if key == "review_policy":
            raw_council = probe.get("council")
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
                c_probe = {k: v for k, v in raw_council.items() if v is not None}
                if (
                    "seats" not in c_probe
                    and isinstance(c_probe.get("members"), list)
                    and len(c_probe["members"]) > 3
                ):
                    c_probe["seats"] = min(5, len(c_probe["members"]))
                probe["council"] = c_probe
        elif key == "research_policy":
            raw_bindings = probe.get("backend_bindings")
            if isinstance(raw_bindings, Mapping):
                probe["backend_bindings"] = {
                    b_key: b_val for b_key, b_val in raw_bindings.items() if b_val is not None
                }
        elif key == "host_auth":
            probe.setdefault("provider", "github")
        elif key == "github_app":
            probe.setdefault("app_id", 1)
            probe.setdefault("installation_id", 1)

        try:
            if key == "verify_executor":
                VerifyExecutorConfig.model_validate(
                    probe, context={"partial_verify_executor": True}
                )
            else:
                submodel.model_validate(stored_val if key == "notifications" else probe)
        except ValidationError as exc:
            raise ConfigError(f"Invalid `{key}` override in {source}: {exc}") from exc
        cleaned[key] = stored_val

    if probe_top:
        try:
            ProjectConfig.model_validate(probe_top)
        except ValidationError as exc:
            raise ConfigError(f"Invalid override value in {source}: {exc}") from exc

    return cleaned


def _coerce_optional_github_app(val: Any) -> GitHubAppConfig | None:
    if isinstance(val, GitHubAppConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return GitHubAppConfig.model_validate(val)
    except ValidationError:
        return None


def _coerce_optional_notifications(val: Any) -> NotificationConfig | None:
    if isinstance(val, NotificationConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return NotificationConfig.model_validate(val)
    except ValidationError:
        return None


def _coerce_optional_webhook_trigger(val: Any) -> WebhookTriggerConfig | None:
    if isinstance(val, WebhookTriggerConfig):
        return val
    if not isinstance(val, Mapping):
        return None
    try:
        return WebhookTriggerConfig.model_validate(val)
    except ValidationError:
        return None


def _webhook_listener_signature(cfg: WebhookTriggerConfig) -> tuple[Any, ...]:
    return (
        cfg.enabled,
        cfg.bind_host,
        cfg.bind_port,
        cfg.path,
        cfg.provider,
        cfg.secret_env,
    )


def _validate_webhook_trigger_consistency(
    validated_global: Mapping[str, Any],
    normalized_projects: Mapping[str, Mapping[str, Any]],
) -> None:
    """Enforce a single workspace/daemon-level webhook_trigger without conflicting project binds."""
    top_raw = validated_global.get("webhook_trigger")
    top_cfg: WebhookTriggerConfig | None = None
    if top_raw is not None:
        try:
            top_cfg = WebhookTriggerConfig.model_validate(top_raw)
        except ValidationError as exc:
            raise ConfigError(f"Invalid `webhook_trigger` in local.yaml: {exc}") from exc

    resolved_entries: list[tuple[str, WebhookTriggerConfig]] = []
    if top_cfg is not None:
        resolved_entries.append(("local.yaml", top_cfg))

    for pid, proj_map in sorted(normalized_projects.items()):
        if "webhook_trigger" not in proj_map:
            continue
        proj_raw = proj_map.get("webhook_trigger")
        if proj_raw is None:
            if top_cfg is not None and top_cfg.enabled:
                raise ConfigError(
                    f"Conflicting `webhook_trigger` configuration in local.yaml (projects.{pid}): "
                    "cannot override workspace-level webhook_trigger per project."
                )
            continue
        merged_raw: dict[str, Any]
        if isinstance(top_raw, Mapping):
            merged_raw = deep_merge_config_dicts(
                top_raw, proj_raw, source=f"local.yaml (projects.{pid}).webhook_trigger"
            )
        else:
            merged_raw = dict(proj_raw)
        try:
            proj_cfg = WebhookTriggerConfig.model_validate(merged_raw)
        except ValidationError as exc:
            raise ConfigError(
                f"Invalid `webhook_trigger` in local.yaml (projects.{pid}): {exc}"
            ) from exc
        resolved_entries.append((f"projects.{pid}", proj_cfg))

    if len(resolved_entries) <= 1:
        return

    first_src, first_cfg = resolved_entries[0]
    first_sig = _webhook_listener_signature(first_cfg)
    for other_src, other_cfg in resolved_entries[1:]:
        if _webhook_listener_signature(other_cfg) != first_sig:
            raise ConfigError(
                f"Conflicting `webhook_trigger` listener configuration between {first_src} "
                f"({first_cfg.bind_host}:{first_cfg.bind_port}{first_cfg.path}, "
                f"provider={first_cfg.provider}) and {other_src} "
                f"({other_cfg.bind_host}:{other_cfg.bind_port}{other_cfg.path}, "
                f"provider={other_cfg.provider}). Configure a single daemon-level "
                "`webhook_trigger` in `.forgecruise/local.yaml`."
            )


_LOCAL_OVERRIDE_COERCERS: dict[str, Callable[[Any], Any]] = {
    "max_concurrent_runs": int,
    "host": HostKind,
    "runner": RunnerKind,
    "handoff_mode": HandoffMode,
    "handoff_branch": lambda v: str(v).strip() or None,
    "worker_role": WorkerRole,
    "pr_creation_mode": PrCreationMode,
    "default_dispatch_mode": DispatchMode,
    "owner_filter": lambda v: str(v).strip() or None,
    "spec_id_scope": lambda v: validate_spec_id_scope(v, err_cls=ConfigError),
    "github_app": _coerce_optional_github_app,
    "notifications": _coerce_optional_notifications,
    "webhook_trigger": _coerce_optional_webhook_trigger,
}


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
        _validate_webhook_trigger_consistency(validated_global, normalized_projects)
        return {"overrides": validated_global, "projects": normalized_projects}

    @model_validator(mode="after")
    def _validate_workspace_passthrough(self) -> LocalOverridesConfig:
        # Each verification command and research backend inherits from the same daemon environment.
        forbidden = self.configured_secret_env_keys()
        for mapping in (self.overrides, *self.projects.values()):
            validate_verify_env_passthrough(
                mapping.get("verify_env_passthrough"), extra_forbidden_keys=forbidden
            )
            rp = mapping.get("research_policy")
            if isinstance(rp, Mapping) and isinstance(rp.get("backend_bindings"), Mapping):
                for binding in rp["backend_bindings"].values():
                    if isinstance(binding, Mapping) and binding.get("env_allowlist"):
                        validate_verify_env_passthrough(
                            binding.get("env_allowlist"), extra_forbidden_keys=forbidden
                        )
        return self

    def project_override(self, project_id: str) -> dict[str, Any] | None:
        """Return raw override mapping for `project_id` (case-insensitive), or None."""
        return self.projects.get(project_id.strip().lower())

    @property
    def worker_role(self) -> WorkerRole | None:
        val = self.overrides.get("worker_role")
        return WorkerRole(val) if val is not None else None

    @property
    def owner_filter(self) -> str | None:
        val = self.overrides.get("owner_filter")
        return str(val).strip() or None if val is not None else None

    def __getattr__(self, name: str) -> Any:
        if name in _LOCAL_OVERRIDE_COERCERS:
            val = self.overrides.get(name)
            return None if val is None else _LOCAL_OVERRIDE_COERCERS[name](val)
        if name in _LOCAL_OVERRIDE_ALLOWED_FIELDS:
            return self.overrides.get(name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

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

    def resolve_orca(self, base: OrcaConfig | None) -> OrcaConfig | None:
        """Apply the global machine-local Orca overlay to workspace defaults."""
        if "orca" not in self.overrides:
            return base
        override = self.overrides["orca"]
        if override is None:
            return None
        merged = deep_merge_config_dicts(
            base.model_dump() if base else {}, override, source="local.yaml.orca"
        )
        try:
            return OrcaConfig.model_validate(merged)
        except ValidationError as exc:
            raise ConfigError(f"Invalid effective `orca` configuration: {exc}") from exc

    def resolve_webhook_trigger(self) -> WebhookTriggerConfig | None:
        """Resolve the single workspace/daemon-level `WebhookTriggerConfig`, if configured."""
        top_raw = self.overrides.get("webhook_trigger")
        if top_raw is not None:
            return _coerce_optional_webhook_trigger(top_raw)
        for proj_map in self.projects.values():
            proj_raw = proj_map.get("webhook_trigger")
            if proj_raw is not None:
                return _coerce_optional_webhook_trigger(proj_raw)
        return None

    def configured_secret_env_keys(self) -> tuple[str, ...]:
        """Collect all configured host, webhook and notifier credential names in `local.yaml`."""
        keys: list[str] = []

        def _collect_from_mapping(mapping: Mapping[str, Any]) -> None:
            wt = _coerce_optional_webhook_trigger(mapping.get("webhook_trigger"))
            if wt is not None and wt.secret_env and wt.secret_env not in keys:
                keys.append(wt.secret_env)
            notif = _coerce_optional_notifications(mapping.get("notifications"))
            if notif is not None:
                for sink in notif.sinks:
                    if (
                        isinstance(sink, WebhookSinkConfig)
                        and sink.secret_env
                        and sink.secret_env not in keys
                    ):
                        keys.append(sink.secret_env)
            ha = mapping.get("host_auth")
            if isinstance(ha, Mapping):
                for field in ("token_env", "human_token_env"):
                    raw = ha.get(field)
                    if isinstance(raw, str) and raw.strip() and raw.strip() not in keys:
                        keys.append(raw.strip())

        _collect_from_mapping(self.overrides)
        for proj_map in self.projects.values():
            _collect_from_mapping(proj_map)
        return tuple(keys)


class WorkspaceContext(BaseModel):
    """Fully resolved runtime paths and effective config for a single- or multi-project run."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    mode: WorkspaceMode
    workspace_root: Path
    control_root: Path
    project_id: str | None = None
    config: ProjectConfig
    workspace_config: WorkspaceConfig | None = None
    workspace_secret_env_keys: tuple[str, ...] = Field(default=(), exclude=True)
    specs_root: Path
    lessons_dir: Path
    state_dir: Path
    runtime_db: Path
    worktrees_dir: Path
    verify_scratch_root: Path | None = None
    managed_repo_dir: Path | None = None
    target_repo: Path
    is_managed_checkout: bool = False

    @property
    def resolved_verify_scratch_root(self) -> Path:
        """Return explicit `verify_scratch_root` or default `trial-merge-scratch` path."""
        if self.verify_scratch_root is not None:
            return self.verify_scratch_root
        base_dir = self.state_dir or self.worktrees_dir.parent
        return base_dir / "trial-merge-scratch"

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


def validate_orca_surface_compatibility(
    config: ProjectConfig,
    *,
    source: str = "configuration",
) -> None:
    """Reject `orca.surface == 'terminal'` whenever coding or converge uses `RunnerKind.ORCA`."""
    if config.orca is None or config.orca.surface != "terminal":
        return
    orca_stages: list[str] = []
    if config.runner == RunnerKind.ORCA:
        orca_stages.append("runner: orca")
    if config.converge_runner == RunnerKind.ORCA:
        orca_stages.append("converge_runner: orca")
    if not orca_stages:
        return
    joined = " / ".join(orca_stages)
    raise ConfigError(
        f"Invalid {source}: `{joined}` cannot be combined with `orca.surface: terminal`. "
        "OrcaAgentRunner requires `orca.surface: chat` (structured chat sessions); "
        "set `orca.surface: chat`, or use `sandbox: orca` with a headless coding runner "
        "such as `antigravity` or `codex`."
    )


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

    raw_spec_scope = source.get(ENV_SPEC_SCOPE, "").strip()
    if raw_spec_scope:
        updates["spec_id_scope"] = validate_spec_id_scope(
            raw_spec_scope,
            err_cls=ConfigError,
            source=ENV_SPEC_SCOPE,
        )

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
        (ENV_CODING_TIMEOUT_SEC, "coding_timeout_sec", 30, 86400),
        (ENV_REVIEW_TIMEOUT_SEC, "review_timeout_sec", 30, 86400),
        (ENV_VERIFY_TIMEOUT_SEC, "verify_timeout_sec", 30, 86400),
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

    effective = config if not updates else config.model_copy(update=updates)
    validate_orca_surface_compatibility(effective, source="effective configuration")
    return effective


def load_config(
    repo_root: Path,
    *,
    apply_overrides: bool = True,
    env: Mapping[str, str] | None = None,
) -> ProjectConfig:
    """Load and validate `.forgecruise/config.yaml` from `repo_root` (single-repo mode)."""
    config, _ = _load_single_config(
        repo_root, None, apply_overrides, os.environ if env is None else env
    )
    return config


def _load_single_config(
    repo_root: Path, repo_override: Path | None, apply_overrides: bool, env: Mapping[str, str]
) -> tuple[ProjectConfig, Path]:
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

    effective = apply_env_overrides(loaded, env=env) if apply_overrides else loaded
    target_repo = repo_override.expanduser().resolve() if repo_override else repo_root
    if not repo_override:
        env_repo = env.get(ENV_REPO_PATH, "").strip() if apply_overrides else ""
        if env_repo:
            target_repo = Path(env_repo).expanduser().resolve()
        elif effective.repo_path:
            target_repo = _resolve_path_entry(effective.repo_path, anchor=repo_root)
    _validate_merge_strategies(effective, target_repo)
    validate_orca_surface_compatibility(effective, source=str(cfg_path))
    if effective.worktree_root:
        _validate_worktree_root_overlap(
            effective.worktree_root,
            resolved_base=Path(effective.worktree_root),
            target_repo=target_repo,
            specs_root=specs_root_path(repo_root, effective),
        )
    return effective, target_repo


def save_config(repo_root: Path, config: ProjectConfig) -> Path:
    """Write `config` to `.forgecruise/config.yaml` and ensure `.forgecruise/state` exists."""
    cfg_path = config_file_path(repo_root)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    state_dir_path(repo_root).mkdir(parents=True, exist_ok=True)
    payload = _strip_local_only_tracked_fields(
        config.model_dump(mode="json", exclude_none=True, exclude=set(_LOCAL_ONLY_FIELDS))
    )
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
    """Load optional gitignored `.forgecruise/local.yaml` overrides (rejecting tracked/symlinks)."""
    local_path = local_overrides_path(workspace_root)
    if local_path.is_symlink():
        raise ConfigError(
            f"Refusing symlinked local override file {local_path}: "
            "`.forgecruise/local.yaml` must be a regular, untracked machine-local file."
        )
    if local_path.parent.is_symlink() and local_path.exists():
        raise ConfigError(
            f"Refusing local override file inside symlinked directory {local_path.parent}: "
            "`.forgecruise/local.yaml` must be a regular, untracked machine-local file."
        )
    if not local_path.is_file():
        return LocalOverridesConfig()
    if _is_git_tracked_file(workspace_root, ".forgecruise/local.yaml"):
        raise ConfigError(
            f"Refusing Git-tracked local override file {local_path}: "
            "`.forgecruise/local.yaml` must remain untracked and machine-local."
        )
    raw_data = _read_yaml_mapping(local_path, required=False)
    try:
        return LocalOverridesConfig.model_validate(raw_data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid local override file in {local_path}: {exc}") from exc


def save_project_config(project_dir: Path, config: ProjectConfig) -> Path:
    """Write a project's `config.yaml` inside `project_dir` (omitting `None` & local-only keys)."""
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = project_config_path(project_dir)
    payload = _strip_local_only_tracked_fields(
        config.model_dump(mode="json", exclude_none=True, exclude=set(_LOCAL_ONLY_FIELDS))
    )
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
    project_local_set_worktree_root = False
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
            if "worktree_root" in proj_local and proj_local["worktree_root"] is not None:
                project_local_set_worktree_root = True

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
    validate_orca_surface_compatibility(
        effective,
        source=f"project {clean_id!r} ({proj_cfg_file})",
    )

    # Project overrides can clear host_auth without removing the workspace credentials
    # from the daemon environment.
    workspace_secrets = set(ws_cfg.defaults.configured_credential_env_keys())
    if apply_overrides:
        workspace_secrets.update(local_cfg.configured_secret_env_keys())
    workspace_secret_env_keys = tuple(sorted(workspace_secrets))
    effective.validate_env_passthrough_credentials(workspace_secret_env_keys)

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

    _validate_merge_strategies(effective, target_repo)
    specs_root = specs_root_path(proj_dir, effective)
    p_state = project_state_dir(ws_root, clean_id)
    if effective.worktree_root:
        wt_base = (
            Path(effective.worktree_root)
            if project_local_set_worktree_root
            else Path(effective.worktree_root) / clean_id
        )
        _validate_worktree_root_overlap(
            effective.worktree_root,
            resolved_base=wt_base,
            target_repo=target_repo,
            specs_root=specs_root,
        )
        resolved_worktrees_dir = wt_base / "worktrees"
        resolved_verify_scratch_root = wt_base / "trial-merge-scratch"
    else:
        resolved_worktrees_dir = p_state / "worktrees"
        resolved_verify_scratch_root = p_state / "trial-merge-scratch"
    return WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=ws_root,
        control_root=proj_dir,
        project_id=clean_id,
        config=effective,
        workspace_config=ws_cfg,
        workspace_secret_env_keys=workspace_secret_env_keys,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=p_state,
        runtime_db=p_state / "runtime.db",
        worktrees_dir=resolved_worktrees_dir,
        verify_scratch_root=resolved_verify_scratch_root,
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
    cfg, target_repo = _load_single_config(single_root, repo_override, apply_overrides, source_env)
    specs_root = specs_root_path(single_root, cfg)
    s_dir = state_dir_path(single_root)
    if cfg.worktree_root:
        wt_base = Path(cfg.worktree_root)
        _validate_worktree_root_overlap(
            cfg.worktree_root,
            resolved_base=wt_base,
            target_repo=target_repo,
            specs_root=specs_root,
        )
        resolved_worktrees_dir = wt_base / "worktrees"
        resolved_verify_scratch_root = wt_base / "trial-merge-scratch"
    else:
        resolved_worktrees_dir = worktrees_dir_path(single_root)
        resolved_verify_scratch_root = s_dir / "trial-merge-scratch"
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
        worktrees_dir=resolved_worktrees_dir,
        verify_scratch_root=resolved_verify_scratch_root,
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
