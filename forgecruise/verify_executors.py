"""Verification execution protocol, `HostVerifyExecutor`, `DockerRunVerifyExecutor`, and helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from forgecruise.config import (
    SENSITIVE_ENV_KEYS,
    HostReadOnlyMount,
    VerifyCacheMount,
    VerifyExecutorConfig,
    VerifyExecutorMode,
    _has_control_chars,
    _posix_paths_overlap,
    _validate_canonical_posix_abs_path,
    validate_verify_cache_dir,
)

if TYPE_CHECKING:
    from forgecruise.workspace import BoundedSubprocessResult, VerifyContext

logger = logging.getLogger(__name__)

_DIGEST_PINNED_IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
_DOCKER_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_VERIFY_CACHE_MOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_DOCKER_CLI_EXTRA_ENV: frozenset[str] = frozenset(
    {
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
        "DOCKER_CONFIG",
        "XDG_RUNTIME_DIR",
    }
)

_CONTAINER_EXCLUDED_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMP",
        "TEMP",
        "TMPDIR",
        "SYSTEMROOT",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "PIP_CACHE_DIR",
        "GOCACHE",
        "GOMODCACHE",
        "CARGO_HOME",
        "npm_config_cache",
        "FORGECRUISE_REPO_DIR",
        "FORGECRUISE_STATE_DIR",
    }
)

_CONTAINER_ABSENCE_MARKERS: tuple[str, ...] = (
    "no such object",
    "no such container",
)

_DAEMON_ERROR_MARKERS: tuple[str, ...] = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "permission denied",
    "connection refused",
    "dial unix",
    "context deadline exceeded",
)

_DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC = 15.0
_DEFAULT_DOCKER_CLEANUP_TIMEOUT_SEC = 15.0
_DEFAULT_DOCKER_VERSION_TIMEOUT_SEC = 10.0


def is_digest_pinned_image(image: str | None) -> bool:
    """Return True iff `image` is pinned to a lowercase 64-hex `@sha256:` OCI digest."""
    return isinstance(image, str) and bool(_DIGEST_PINNED_IMAGE_RE.search(image))


def verify_executor_config_fingerprint(config: VerifyExecutorConfig) -> str:
    """Return deterministic `sha256:<hex>` fingerprint over execution-affecting executor config."""
    payload: dict[str, object]
    if config.mode == VerifyExecutorMode.HOST:
        payload = {"mode": VerifyExecutorMode.HOST.value}
    elif config.mode == VerifyExecutorMode.DOCKER_RUN:
        payload = {
            "mode": VerifyExecutorMode.DOCKER_RUN.value,
            "image": config.image,
            "workdir": config.workdir,
            "network": config.network,
            "read_only_rootfs": config.read_only_rootfs,
            "cache_mounts": [
                {"name": item.name, "target": item.target}
                for item in sorted(config.cache_mounts, key=lambda x: (x.name, x.target))
            ],
            "tmpfs_size_mb": config.tmpfs_size_mb,
            "shm_size_mb": config.shm_size_mb,
            "shell": config.shell,
            "entrypoint_prefix": list(config.entrypoint_prefix),
            "extra_ro_mounts": [
                {"host_path": item.host_path, "container_path": item.container_path}
                for item in sorted(
                    config.extra_ro_mounts, key=lambda x: (x.container_path, x.host_path)
                )
            ],
            "user": config.user,
        }
    else:
        payload = {
            "mode": VerifyExecutorMode.DOCKER_EXEC.value,
            "container": config.container,
            "mount_mappings": [
                {"host_prefix": item.host_prefix, "container_prefix": item.container_prefix}
                for item in sorted(
                    config.mount_mappings, key=lambda x: (x.host_prefix, x.container_prefix)
                )
            ],
            "shell": config.shell,
            "entrypoint_prefix": list(config.entrypoint_prefix),
            "user": config.user,
        }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def config_allows_same_host_reuse(
    config: VerifyExecutorConfig,
    *,
    runtime_identity: str | None = None,
) -> bool:
    """Evaluate fail-closed same-host verification evidence reuse policy for `config`."""
    if config.mode == VerifyExecutorMode.HOST:
        return True
    if config.mode == VerifyExecutorMode.DOCKER_RUN:
        if is_digest_pinned_image(config.image):
            return True
        return bool(isinstance(runtime_identity, str) and runtime_identity.strip())
    return False


def config_allows_cross_host_reuse(config: VerifyExecutorConfig) -> bool:
    """Evaluate fail-closed cross-host verification evidence reuse policy for `config`."""
    if config.mode == VerifyExecutorMode.HOST:
        return True
    if config.mode == VerifyExecutorMode.DOCKER_RUN:
        return is_digest_pinned_image(config.image) and not config.extra_ro_mounts
    return False


def resolve_docker_bin(docker_bin: str | None = None) -> str | None:
    """Resolve `docker_bin` executable path without shell lookup, or return None if missing."""
    raw = (docker_bin or "docker").strip()
    if not raw or _has_control_chars(raw) or raw.startswith("-"):
        return None
    if raw.startswith("/"):
        candidate = Path(raw)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return raw
        return None
    return shutil.which(raw)


def build_docker_cli_env() -> dict[str, str]:
    """Build a minimal sanitized environment for invoking the host `docker` CLI."""
    from forgecruise import workspace as _workspace_mod

    return _workspace_mod.build_sanitized_env(
        include_engine_python=False,
        extra_allow=set(_DOCKER_CLI_EXTRA_ENV),
    )


def probe_docker_daemon_version(
    docker_bin: str,
    *,
    timeout_sec: float = _DEFAULT_DOCKER_VERSION_TIMEOUT_SEC,
) -> tuple[str | None, str | None]:
    """Probe Docker daemon reachability via bounded `docker version`."""
    from forgecruise import workspace as _workspace_mod

    try:
        res = _workspace_mod.run_subprocess_bounded(
            [docker_bin, "version", "--format", "{{.Server.Version}}"],
            env=build_docker_cli_env(),
            timeout_sec=timeout_sec,
            supervise=False,
        )
    except OSError as exc:
        return None, f"failed to execute {docker_bin!r}: {exc}"
    if res.timed_out:
        return None, f"docker version timed out after {timeout_sec}s"
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        return None, detail
    version = res.stdout.strip()
    if not version:
        return None, "docker version returned an empty server version"
    return version, None


def inspect_docker_image_id(
    docker_bin: str,
    image: str,
    *,
    timeout_sec: float = _DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC,
    stop_event: threading.Event | None = None,
) -> tuple[str | None, str | None, bool]:
    """Inspect local Docker `image` via bounded `docker image inspect` without pulling.

    Returns `(image_id, error_detail, cancelled)`.
    """
    from forgecruise import workspace as _workspace_mod

    try:
        res = _workspace_mod.run_subprocess_bounded(
            [docker_bin, "image", "inspect", "--format", "{{.Id}}", "--", image],
            env=build_docker_cli_env(),
            timeout_sec=timeout_sec,
            stop_event=stop_event,
            supervise=False,
        )
    except OSError as exc:
        return None, f"failed to execute {docker_bin!r}: {exc}", False
    if res.cancelled:
        return None, "cancelled by stop signal", True
    if res.timed_out:
        return None, f"docker image inspect timed out after {timeout_sec}s", False
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        return None, detail, False
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if len(lines) != 1 or not _DOCKER_IMAGE_ID_RE.fullmatch(lines[0]):
        return (
            None,
            f"unexpected docker image inspect output for {image!r}: {res.stdout.strip()!r}",
            False,
        )
    return lines[0], None, False


def _assert_no_symlink_components(path: Path, *, label: str) -> None:
    """Fail closed if any existing component of absolute `path` is a symlink."""
    from forgecruise.workspace import WorkspaceError

    if not path.is_absolute():
        raise WorkspaceError(f"Invalid {label}: path must be absolute ({path}).")
    cur = Path("/")
    for part in path.parts[1:]:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise WorkspaceError(
                    f"Invalid {label}: symlinked path component forbidden ({cur})."
                )
        except OSError as exc:
            raise WorkspaceError(f"Invalid {label}: unable to inspect {cur}: {exc}") from exc


def validate_extra_ro_mount_host_path(
    mount: HostReadOnlyMount,
    *,
    workdir: str,
) -> Path:
    """Validate a machine-local `extra_ro_mounts` entry fail-closed and return real host path."""
    from forgecruise.workspace import WorkspaceError

    canonical_host = _validate_canonical_posix_abs_path(
        mount.host_path,
        key_name="extra_ro_mounts.host_path",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    if ":" in canonical_host:
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.host_path ({canonical_host!r}): ':' is forbidden."
        )
    canonical_container = _validate_canonical_posix_abs_path(
        mount.container_path,
        key_name="extra_ro_mounts.container_path",
        forbid_system_roots=True,
        forbid_work_prefix=True,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    if ":" in canonical_container:
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.container_path ({canonical_container!r}): ':' is forbidden."
        )
    if _posix_paths_overlap(canonical_container, workdir):
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.container_path {canonical_container!r}: "
            f"overlaps workdir {workdir!r}."
        )

    host_path = Path(canonical_host)
    _assert_no_symlink_components(host_path, label="extra_ro_mounts.host_path")
    if not host_path.exists():
        raise WorkspaceError(
            f"Configured extra_ro_mounts.host_path does not exist: {canonical_host}"
        )
    try:
        real_host = host_path.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(
            f"Unable to resolve extra_ro_mounts.host_path {canonical_host}: {exc}"
        ) from exc
    if str(real_host) != canonical_host:
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.host_path ({canonical_host!r}): "
            f"resolved realpath {str(real_host)!r} differs (symlinks are forbidden)."
        )
    try:
        st = os.lstat(real_host)
    except OSError as exc:
        raise WorkspaceError(
            f"Unable to stat extra_ro_mounts.host_path {canonical_host}: {exc}"
        ) from exc
    if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.host_path ({canonical_host!r}): "
            "must be a regular file or directory."
        )
    _validate_canonical_posix_abs_path(
        str(real_host),
        key_name="extra_ro_mounts.host_path",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    return real_host


def resolve_cache_mount_base(
    *,
    verify_cache_dir: str | Path | None,
    state_dir: Path | None,
) -> tuple[Path, bool]:
    """Return `(cache_root, derived_from_verify_cache_dir)` or raise `WorkspaceError`."""
    from forgecruise.workspace import WorkspaceError

    if verify_cache_dir is not None:
        raw = str(verify_cache_dir)
        validated = validate_verify_cache_dir(
            raw, key_name="verify_cache_dir", err_cls=WorkspaceError
        )
        if ":" in validated:
            raise WorkspaceError(
                f"Invalid verify_cache_dir ({validated!r}): ':' is forbidden for Docker mounts."
            )
        return Path(validated), True
    if state_dir is not None:
        state_path = Path(state_dir)
        if not state_path.is_absolute():
            raise WorkspaceError(f"Invalid state_dir for verify caches: {state_path}")
        if state_path.is_symlink():
            raise WorkspaceError(f"Refusing symlinked state_dir for verify caches: {state_path}")
        cache_root = state_path / "verify-caches"
        if ":" in str(cache_root):
            raise WorkspaceError(
                f"Invalid verify-caches path ({str(cache_root)!r}): ':' is forbidden."
            )
        return cache_root, False
    raise WorkspaceError(
        "Configured verify_executor.cache_mounts requires `verify_cache_dir` or `state_dir`."
    )


def resolve_cache_mount_host_dir(
    mount: VerifyCacheMount,
    *,
    verify_cache_dir: str | Path | None,
    state_dir: Path | None,
    workdir: str,
    create: bool,
) -> Path:
    """Resolve and validate host directory for a controller-managed `VerifyCacheMount`."""
    from forgecruise.workspace import WorkspaceError

    if not isinstance(mount.name, str) or not _VERIFY_CACHE_MOUNT_NAME_RE.fullmatch(mount.name):
        raise WorkspaceError(f"Invalid cache_mounts name: {mount.name!r}")
    canonical_target = _validate_canonical_posix_abs_path(
        mount.target,
        key_name="cache_mounts.target",
        forbid_system_roots=True,
        forbid_work_prefix=True,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    if ":" in canonical_target:
        raise WorkspaceError(
            f"Invalid cache_mounts.target ({canonical_target!r}): ':' is forbidden."
        )
    if _posix_paths_overlap(canonical_target, workdir):
        raise WorkspaceError(
            f"Invalid cache_mounts.target {canonical_target!r}: overlaps workdir {workdir!r}."
        )

    cache_root, from_verify_cache_dir = resolve_cache_mount_base(
        verify_cache_dir=verify_cache_dir,
        state_dir=state_dir,
    )

    if from_verify_cache_dir:
        _assert_no_symlink_components(cache_root, label="verify_cache_dir")
    else:
        assert state_dir is not None
        if state_dir.is_symlink():
            raise WorkspaceError(f"Refusing symlinked state_dir: {state_dir}")
        if cache_root.is_symlink():
            raise WorkspaceError(f"Refusing symlinked verify-caches root: {cache_root}")

    if cache_root.exists() and not cache_root.is_dir():
        raise WorkspaceError(f"Verify cache root is not a directory: {cache_root}")

    if not create:
        if cache_root.exists():
            resolved_root = cache_root.resolve(strict=True)
            if not from_verify_cache_dir and state_dir is not None and state_dir.exists():
                resolved_state = state_dir.resolve(strict=True)
                if not resolved_root.is_relative_to(resolved_state):
                    raise WorkspaceError(
                        f"Verify cache root {cache_root} escaped state_dir {resolved_state}."
                    )
            entry = resolved_root / mount.name
            if entry.is_symlink():
                raise WorkspaceError(f"Refusing symlinked cache_mount directory: {entry}")
            if entry.exists():
                if not entry.is_dir():
                    raise WorkspaceError(f"Verify cache mount path is not a directory: {entry}")
                resolved_entry = entry.resolve(strict=True)
                if resolved_entry.parent != resolved_root or not resolved_entry.is_relative_to(
                    resolved_root
                ):
                    raise WorkspaceError(
                        f"Verify cache mount {entry} escaped cache root {resolved_root}."
                    )
                return resolved_entry
            return entry
        return cache_root / mount.name

    cache_root.mkdir(parents=True, exist_ok=True)
    if cache_root.is_symlink():
        raise WorkspaceError(f"Refusing symlinked verify cache root: {cache_root}")
    resolved_root = cache_root.resolve(strict=True)
    if not resolved_root.is_dir():
        raise WorkspaceError(f"Verify cache root is not a directory: {resolved_root}")
    if not from_verify_cache_dir and state_dir is not None:
        resolved_state = state_dir.resolve(strict=True)
        if not resolved_root.is_relative_to(resolved_state):
            raise WorkspaceError(
                f"Verify cache root {cache_root} escaped state_dir {resolved_state}."
            )

    entry = resolved_root / mount.name
    if entry.is_symlink():
        raise WorkspaceError(f"Refusing symlinked cache_mount directory: {entry}")
    if entry.exists() and not entry.is_dir():
        raise WorkspaceError(f"Verify cache mount path is not a directory: {entry}")
    entry.mkdir(parents=True, exist_ok=True)
    if entry.is_symlink():
        raise WorkspaceError(f"Refusing symlinked cache_mount directory: {entry}")
    resolved_entry = entry.resolve(strict=True)
    if resolved_entry.parent != resolved_root or not resolved_entry.is_relative_to(resolved_root):
        raise WorkspaceError(f"Verify cache mount {entry} escaped cache root {resolved_root}.")
    if ":" in str(resolved_entry):
        raise WorkspaceError(
            f"Invalid resolved cache_mount path ({str(resolved_entry)!r}): ':' is forbidden."
        )
    return resolved_entry


@dataclass(frozen=True)
class VerifyExecutionRequest:
    """Immutable execution request handed by `GitWorktreeSandbox` to a `VerifyExecutor`."""

    checkout_path: Path
    verify_cmd: str
    env: Mapping[str, str]
    timeout_sec: float
    stop_event: threading.Event | None = None
    verify_context: VerifyContext | None = None
    cache_dir: Path | None = None
    isolated_home: Path | None = None
    repo_root: Path | None = None
    state_dir: Path | None = None
    project_id: str | None = None
    verify_cache_dir: str | None = None
    prepend_worktree_pythonpath: bool | None = None


@runtime_checkable
class VerifyExecutor(Protocol):
    """Execution backend contract for running `verify_cmd` and reporting execution identity."""

    @property
    def mode(self) -> VerifyExecutorMode:
        """Return the active `VerifyExecutorMode`."""

    @property
    def requires_clean_detached_checkout(self) -> bool:
        """Return True when verification must run only against a clean detached Git checkout."""

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        """Execute `request.verify_cmd` and return a `BoundedSubprocessResult`."""

    def config_fingerprint(self) -> str:
        """Return deterministic SHA-256 fingerprint of execution-affecting executor config."""

    def runtime_identity(self) -> str | None:
        """Return resolved runtime environment identity (e.g. image ID), or None."""

    def allows_same_host_reuse(self) -> bool:
        """Return True iff verification evidence may be reused on the same host."""

    def allows_cross_host_reuse(self) -> bool:
        """Return True iff verification evidence from this executor may be reused across hosts."""


class HostVerifyExecutor:
    """Default host subprocess executor preserving existing sanitized verification behavior."""

    def __init__(self, config: VerifyExecutorConfig | None = None) -> None:
        resolved = config if config is not None else VerifyExecutorConfig()
        if resolved.mode != VerifyExecutorMode.HOST:
            raise ValueError(
                f"HostVerifyExecutor requires mode='host', got {resolved.mode.value!r}."
            )
        self._config = resolved

    @property
    def mode(self) -> VerifyExecutorMode:
        return VerifyExecutorMode.HOST

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return False

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        from forgecruise import workspace as _workspace_mod

        return _workspace_mod.run_subprocess_bounded(
            ["/bin/sh", "-c", request.verify_cmd],
            cwd=request.checkout_path,
            env=request.env,
            timeout_sec=request.timeout_sec,
            stop_event=request.stop_event,
        )

    def config_fingerprint(self) -> str:
        return verify_executor_config_fingerprint(self._config)

    def runtime_identity(self) -> str | None:
        return None

    def allows_same_host_reuse(self) -> bool:
        return True

    def allows_cross_host_reuse(self) -> bool:
        return True


def _validate_env_file_entry(key: str, value: str) -> None:
    from forgecruise.workspace import WorkspaceError

    if (
        not isinstance(key, str)
        or not key
        or "=" in key
        or _has_control_chars(key)
        or any(ch.isspace() for ch in key)
    ):
        raise WorkspaceError(f"Invalid container environment variable name: {key!r}")
    if not isinstance(value, str) or "\x00" in value or "\n" in value or "\r" in value:
        raise WorkspaceError(
            f"Invalid newline or NUL character in container environment value for {key!r}."
        )


def _is_confirmed_container_absent(inspect_res: BoundedSubprocessResult) -> bool:
    """Return True iff `docker inspect` unambiguously proves the container does not exist."""
    if inspect_res.timed_out or inspect_res.cancelled or inspect_res.returncode == 0:
        return False
    combined = f"{inspect_res.stderr}\n{inspect_res.stdout}".strip().lower()
    if not combined:
        return False
    if any(marker in combined for marker in _DAEMON_ERROR_MARKERS):
        return False
    return any(marker in combined for marker in _CONTAINER_ABSENCE_MARKERS)


class DockerRunVerifyExecutor:
    """Hardened, clean detached Git-free `docker run` verification executor."""

    def __init__(
        self,
        config: VerifyExecutorConfig,
        *,
        state_dir: Path | None = None,
        verify_cache_dir: str | Path | None = None,
        prepend_worktree_pythonpath: bool = False,
        inspect_timeout_sec: float = _DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC,
        cleanup_timeout_sec: float = _DEFAULT_DOCKER_CLEANUP_TIMEOUT_SEC,
    ) -> None:
        if config.mode != VerifyExecutorMode.DOCKER_RUN:
            raise ValueError(
                f"DockerRunVerifyExecutor requires mode='docker_run', got {config.mode.value!r}."
            )
        if not config.image:
            raise ValueError("DockerRunVerifyExecutor requires a non-empty `image`.")
        self._config = config
        self._state_dir = state_dir
        self._verify_cache_dir = str(verify_cache_dir) if verify_cache_dir is not None else None
        self._prepend_worktree_pythonpath = bool(prepend_worktree_pythonpath)
        self._inspect_timeout_sec = max(1.0, float(inspect_timeout_sec))
        self._cleanup_timeout_sec = max(1.0, float(cleanup_timeout_sec))

    @property
    def config(self) -> VerifyExecutorConfig:
        """Return the active `VerifyExecutorConfig`."""
        return self._config

    @property
    def mode(self) -> VerifyExecutorMode:
        return VerifyExecutorMode.DOCKER_RUN

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return True

    def config_fingerprint(self) -> str:
        return verify_executor_config_fingerprint(self._config)

    def runtime_identity(self) -> str | None:
        """Inspect local Docker image fresh on every call; never pin a stale floating-tag ID."""
        docker_bin = resolve_docker_bin(self._config.docker_bin)
        if docker_bin is None or not self._config.image:
            return None
        image_id, _err, _cancelled = inspect_docker_image_id(
            docker_bin,
            self._config.image,
            timeout_sec=self._inspect_timeout_sec,
        )
        return image_id

    def allows_same_host_reuse(self) -> bool:
        if is_digest_pinned_image(self._config.image):
            return True
        return config_allows_same_host_reuse(
            self._config,
            runtime_identity=self.runtime_identity(),
        )

    def allows_cross_host_reuse(self) -> bool:
        return config_allows_cross_host_reuse(self._config)

    def _build_container_env(self, request: VerifyExecutionRequest) -> dict[str, str]:
        """Translate sanitized host verify env into container-safe key/value pairs."""
        from forgecruise import workspace as _workspace_mod

        translated: dict[str, str] = {}
        for key, value in request.env.items():
            if key in _CONTAINER_EXCLUDED_HOST_ENV_KEYS or key in SENSITIVE_ENV_KEYS:
                continue
            _validate_env_file_entry(key, value)
            translated[key] = value

        for ctx_key, ctx_val in _workspace_mod._build_verify_context_env(
            request.verify_context
        ).items():
            _validate_env_file_entry(ctx_key, ctx_val)
            translated[ctx_key] = ctx_val

        translated["FORGECRUISE_WORKTREE_DIR"] = self._config.workdir
        translated["FORGECRUISE_VERIFY_EXECUTOR"] = VerifyExecutorMode.DOCKER_RUN.value
        if request.project_id and "FORGECRUISE_PROJECT_ID" not in translated:
            _validate_env_file_entry("FORGECRUISE_PROJECT_ID", request.project_id)
            translated["FORGECRUISE_PROJECT_ID"] = request.project_id

        translated.pop("FORGECRUISE_REPO_DIR", None)
        translated.pop("FORGECRUISE_STATE_DIR", None)

        translated["GIT_TERMINAL_PROMPT"] = "0"
        translated["GIT_NO_REPLACE_OBJECTS"] = "1"
        translated["GIT_CONFIG_GLOBAL"] = "/dev/null"
        translated["GIT_CONFIG_NOSYSTEM"] = "1"
        translated.setdefault("LANG", "C.UTF-8")

        if self._config.read_only_rootfs:
            translated["HOME"] = "/run/fc-home"
            translated["XDG_CONFIG_HOME"] = "/run/fc-home/.config"
            translated["XDG_CACHE_HOME"] = "/run/fc-home/.cache"
            translated["XDG_DATA_HOME"] = "/run/fc-home/.local/share"
            translated["TMPDIR"] = "/tmp"

        prepend_pp = (
            request.prepend_worktree_pythonpath
            if request.prepend_worktree_pythonpath is not None
            else self._prepend_worktree_pythonpath
        )
        if prepend_pp:
            translated["PYTHONPATH"] = self._config.workdir

        for k, v in translated.items():
            _validate_env_file_entry(k, v)
        return translated

    def _confirm_container_cleanup(
        self,
        docker_bin: str,
        container_name: str,
        *,
        nonce: str,
    ) -> str | None:
        """Run bounded `docker rm -f` + `docker inspect` absence confirmation.

        Returns `None` iff the container is confirmed absent; otherwise logs a structured warning
        and returns an explicit non-silent failure diagnostic string.
        """
        from forgecruise import workspace as _workspace_mod

        docker_env = build_docker_cli_env()
        rm_detail = ""
        rm_rc: int | None = None
        try:
            rm_res = _workspace_mod.run_subprocess_bounded(
                [docker_bin, "rm", "-f", container_name],
                env=docker_env,
                timeout_sec=self._cleanup_timeout_sec,
                stop_event=None,
                supervise=False,
            )
            rm_rc = rm_res.returncode
            if rm_res.timed_out:
                rm_detail = f"docker rm -f timed out after {self._cleanup_timeout_sec}s"
            elif rm_res.returncode != 0:
                rm_detail = rm_res.stderr.strip() or rm_res.stdout.strip() or f"exit {rm_rc}"
        except OSError as exc:
            rm_detail = f"docker rm -f failed to start: {exc}"

        try:
            inspect_res = _workspace_mod.run_subprocess_bounded(
                [docker_bin, "inspect", container_name],
                env=docker_env,
                timeout_sec=self._cleanup_timeout_sec,
                stop_event=None,
                supervise=False,
            )
        except OSError as exc:
            diag = (
                f"Docker container cleanup unconfirmed for {container_name} (nonce={nonce}): "
                f"docker inspect failed to execute ({exc}); rm_rc={rm_rc}, rm_detail={rm_detail!r}"
            )
            logger.warning("%s", diag)
            return diag

        if _is_confirmed_container_absent(inspect_res):
            return None

        if inspect_res.timed_out:
            inspect_reason = f"docker inspect timed out after {self._cleanup_timeout_sec}s"
        elif inspect_res.returncode == 0:
            inspect_reason = "container still exists after docker rm -f"
        else:
            raw_err = inspect_res.stderr.strip() or inspect_res.stdout.strip()
            inspect_reason = (
                f"docker inspect returned exit {inspect_res.returncode} without absence "
                f"confirmation ({raw_err or 'no output'})"
            )

        diag = (
            f"Docker container cleanup unconfirmed for {container_name} (nonce={nonce}): "
            f"{inspect_reason} (rm_rc={rm_rc}"
            + (f", rm_detail={rm_detail!r}" if rm_detail else "")
            + ")"
        )
        logger.warning("%s", diag)
        return diag

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        """Execute `request.verify_cmd` in a hardened ephemeral Git-free `docker run` container."""
        from forgecruise import workspace as _workspace_mod
        from forgecruise.workspace import WorkspaceError

        if request.stop_event is not None and request.stop_event.is_set():
            return _workspace_mod.BoundedSubprocessResult(
                returncode=143,
                stdout="",
                stderr="",
                duration_ms=0,
                timed_out=False,
                cancelled=True,
            )

        if request.checkout_path.is_symlink():
            raise WorkspaceError(
                f"Refusing symlinked verification checkout path: {request.checkout_path}"
            )
        try:
            checkout_real = request.checkout_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Verification checkout path unavailable ({request.checkout_path}): {exc}"
            ) from exc
        if not checkout_real.is_dir():
            raise WorkspaceError(f"Verification checkout path is not a directory: {checkout_real}")
        if ":" in str(checkout_real):
            raise WorkspaceError(
                f"Verification checkout path cannot contain ':' for Docker mount: {checkout_real}"
            )

        git_entry = checkout_real / ".git"
        if git_entry.is_symlink():
            raise WorkspaceError(f"Refusing symlinked .git entry in checkout: {git_entry}")
        if not git_entry.exists():
            raise WorkspaceError(
                f"Docker verification requires a Git checkout containing .git: {checkout_real}"
            )
        try:
            git_stat = os.lstat(git_entry)
        except OSError as exc:
            raise WorkspaceError(f"Unable to inspect {git_entry}: {exc}") from exc
        if stat.S_ISDIR(git_stat.st_mode):
            git_is_dir = True
        elif stat.S_ISREG(git_stat.st_mode):
            git_is_dir = False
        else:
            raise WorkspaceError(
                f"Unsupported .git entry type in verification checkout: {git_entry}"
            )

        docker_bin = resolve_docker_bin(self._config.docker_bin)
        if docker_bin is None:
            raise WorkspaceError(
                f"Docker executable not found: {self._config.docker_bin or 'docker'}"
            )

        effective_cache_dir = (
            request.verify_cache_dir
            if request.verify_cache_dir is not None
            else self._verify_cache_dir
        )
        effective_state_dir = (
            request.state_dir if request.state_dir is not None else self._state_dir
        )
        resolved_cache_mounts: list[tuple[Path, str]] = [
            (
                resolve_cache_mount_host_dir(
                    cm,
                    verify_cache_dir=effective_cache_dir,
                    state_dir=effective_state_dir,
                    workdir=self._config.workdir,
                    create=True,
                ),
                cm.target,
            )
            for cm in self._config.cache_mounts
        ]
        resolved_ro_mounts: list[tuple[Path, str]] = [
            (
                validate_extra_ro_mount_host_path(ro, workdir=self._config.workdir),
                ro.container_path,
            )
            for ro in self._config.extra_ro_mounts
        ]

        container_env = self._build_container_env(request)

        assert self._config.image is not None
        inspect_timeout = min(self._inspect_timeout_sec, max(1.0, float(request.timeout_sec)))
        image_id, inspect_err, inspect_cancelled = inspect_docker_image_id(
            docker_bin,
            self._config.image,
            timeout_sec=inspect_timeout,
            stop_event=request.stop_event,
        )
        if inspect_cancelled:
            return _workspace_mod.BoundedSubprocessResult(
                returncode=143,
                stdout="",
                stderr="",
                duration_ms=0,
                timed_out=False,
                cancelled=True,
            )
        if image_id is None:
            raise WorkspaceError(
                f"Configured Docker verify image {self._config.image!r} is unavailable locally "
                f"(image pulling is disabled): {inspect_err}"
            )

        ephemeral_dir = Path(tempfile.mkdtemp(prefix="fc-docker-verify-"))
        mask_path: Path | None = None
        try:
            os.chmod(ephemeral_dir, 0o700)
            if git_is_dir:
                mask_path = ephemeral_dir / "git-mask-dir"
                mask_path.mkdir(mode=0o555)
                os.chmod(mask_path, 0o555)
            else:
                mask_path = ephemeral_dir / "git-mask-file"
                mask_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                mask_fd = os.open(mask_path, mask_flags, 0o444)
                os.close(mask_fd)
                os.chmod(mask_path, 0o444)

            env_file = ephemeral_dir / "verify.env"
            env_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            env_fd = os.open(env_file, env_flags, 0o600)
            try:
                lines = "".join(f"{k}={v}\n" for k, v in sorted(container_env.items()))
                os.write(env_fd, lines.encode("utf-8"))
            finally:
                os.close(env_fd)
            os.chmod(env_file, 0o600)

            nonce = secrets.token_hex(8)
            container_name = f"fc-verify-{nonce}"
            effective_user = self._config.user or f"{os.getuid()}:{os.getgid()}"

            cmd: list[str] = [
                docker_bin,
                "run",
                "--rm",
                "--init",
                "--pull=never",
                "--name",
                container_name,
                "--label",
                "forgecruise.managed=1",
                "--label",
                f"forgecruise.verify_nonce={nonce}",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--network",
                self._config.network,
                "--workdir",
                self._config.workdir,
                "--user",
                effective_user,
            ]
            if self._config.read_only_rootfs:
                cmd.extend(
                    [
                        "--read-only",
                        "--tmpfs",
                        f"/tmp:rw,nosuid,nodev,size={self._config.tmpfs_size_mb}m",
                        "--tmpfs",
                        "/run/fc-home:rw,nosuid,nodev,size=64m",
                    ]
                )
            if self._config.shm_size_mb is not None:
                cmd.append(f"--shm-size={self._config.shm_size_mb}m")

            cmd.extend(["--env-file", str(env_file)])
            cmd.extend(["-v", f"{checkout_real}:{self._config.workdir}:rw"])
            cmd.extend(["-v", f"{mask_path}:{self._config.workdir}/.git:ro"])
            for host_cache, target in resolved_cache_mounts:
                cmd.extend(["-v", f"{host_cache}:{target}:rw"])
            for host_ro, container_ro in resolved_ro_mounts:
                cmd.extend(["-v", f"{host_ro}:{container_ro}:ro"])

            cmd.append(image_id)
            cmd.extend(self._config.entrypoint_prefix)
            cmd.extend([self._config.shell, "-c", request.verify_cmd])

            container_launched = False
            try:
                container_launched = True
                res = _workspace_mod.run_subprocess_bounded(
                    cmd,
                    cwd=checkout_real,
                    env=build_docker_cli_env(),
                    timeout_sec=request.timeout_sec,
                    stop_event=request.stop_event,
                    supervise=False,
                )
            except BaseException as exc:
                if container_launched:
                    cleanup_err = self._confirm_container_cleanup(
                        docker_bin, container_name, nonce=nonce
                    )
                    if cleanup_err is not None:
                        raise WorkspaceError(
                            f"Docker verification interrupted ({exc}) and {cleanup_err}"
                        ) from exc
                raise

            if res.timed_out or res.cancelled:
                cleanup_err = self._confirm_container_cleanup(
                    docker_bin, container_name, nonce=nonce
                )
                if cleanup_err is not None:
                    merged_stderr = (
                        f"{res.stderr.rstrip()}\n{cleanup_err}"
                        if res.stderr.strip()
                        else cleanup_err
                    )
                    res = _workspace_mod.BoundedSubprocessResult(
                        returncode=res.returncode if res.returncode != 0 else 1,
                        stdout=res.stdout,
                        stderr=merged_stderr,
                        duration_ms=res.duration_ms,
                        timed_out=res.timed_out,
                        cancelled=res.cancelled,
                    )
            return res
        finally:
            if mask_path is not None and mask_path.exists():
                with contextlib.suppress(OSError):
                    os.chmod(mask_path, 0o700 if mask_path.is_dir() else 0o600)
            shutil.rmtree(ephemeral_dir, ignore_errors=True)


__all__ = [
    "DockerRunVerifyExecutor",
    "HostVerifyExecutor",
    "VerifyExecutionRequest",
    "VerifyExecutor",
    "build_docker_cli_env",
    "config_allows_cross_host_reuse",
    "config_allows_same_host_reuse",
    "inspect_docker_image_id",
    "is_digest_pinned_image",
    "probe_docker_daemon_version",
    "resolve_cache_mount_base",
    "resolve_cache_mount_host_dir",
    "resolve_docker_bin",
    "validate_extra_ro_mount_host_path",
    "verify_executor_config_fingerprint",
]
