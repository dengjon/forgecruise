"""Verification execution protocol, `HostVerifyExecutor`, and executor-identity reuse helpers."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from forgecruise.config import VerifyExecutorConfig, VerifyExecutorMode

if TYPE_CHECKING:
    from forgecruise.workspace import BoundedSubprocessResult, VerifyContext

_DIGEST_PINNED_IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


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


__all__ = [
    "HostVerifyExecutor",
    "VerifyExecutionRequest",
    "VerifyExecutor",
    "config_allows_cross_host_reuse",
    "config_allows_same_host_reuse",
    "is_digest_pinned_image",
    "verify_executor_config_fingerprint",
]
