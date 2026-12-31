"""Configuration errors, enums, constants, and low-level path/YAML validation primitives."""

from __future__ import annotations

import fnmatch
import logging
import posixpath
import re
import urllib.parse
import warnings
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, TypeAdapter

from forgecruise._yaml import safe_load_yaml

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


class ResearchIsolationMode(StrEnum):
    """Declared host/container isolation boundary for a local research backend binding."""

    TRUSTED_LOCAL = "trusted_local"
    ISOLATED_CONTAINER = "isolated_container"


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
