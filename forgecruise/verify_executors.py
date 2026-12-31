"""Verification execution protocol, `HostVerifyExecutor`, `DockerRun`, `DockerExec`, and helpers."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from forgecruise._safe_files import atomic_write_bytes_nofollow, fsync_dir, read_bytes_nofollow
from forgecruise.config import (
    _CONTAINER_NAME_RE,
    SENSITIVE_ENV_KEYS,
    ContainerMountMapping,
    HostReadOnlyMount,
    ResearchIsolationMode,
    VerifyCacheMount,
    VerifyCacheMountScope,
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
_PER_SLOT_CACHE_DIR_NAME = ".per-slot"
_PER_SLOT_PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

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
        "FORGECRUISE_CHANGED_FILES_FILE",
        "FORGECRUISE_VERIFY_SLOT_ID",
    }
)

DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH = "/run/fc-meta/changed-files.json"
_DOCKER_RUN_META_DIR = "/run/fc-meta"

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
_DEFAULT_DOCKER_EXEC_CLEANUP_GRACE_STEPS = 10

_DOCKER_EXEC_INNER_SCRIPT = r"""
_fc_stat() {
    set -f
    _s=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
    _r="${_s##*) }"
    set -- $_r
    [ -n "${3:-}" ] && [ -n "${20:-}" ] || return 1
    printf '%s:%s\n' "$3" "${20}"
}
nonce="$1"
marker_dir="$2"
outer_pgid="$3"
shift 3
if ! info=$(_fc_stat "$$"); then
    echo "fc-exec: /proc/$$/stat unavailable; refusing unisolated execution" >&2
    exit 125
fi
my_pgid="${info%%:*}"
my_start="${info#*:}"
case "$my_pgid" in
    ''|*[!0-9]*) echo "fc-exec: invalid pgid $my_pgid" >&2; exit 125 ;;
esac
case "$my_start" in
    ''|*[!0-9]*) echo "fc-exec: invalid start_marker $my_start" >&2; exit 125 ;;
esac
if [ "$my_pgid" != "$$" ] || [ "$my_pgid" = "$outer_pgid" ] || [ "$my_pgid" -le 1 ]; then
    echo "fc-exec: process-group isolation failed (pid=$$ pgid=$my_pgid outer=$outer_pgid)" >&2
    exit 125
fi
old_umask=$(umask)
umask 077
if ! mkdir -m 0700 "$marker_dir"; then
    echo "fc-exec: failed to create private marker dir $marker_dir" >&2
    exit 125
fi
if ! printf '%s:%s:%s\n' "$my_pgid" "$my_start" "$nonce" > "$marker_dir/pgid.tmp"; then
    rm -rf "$marker_dir" 2>/dev/null || true
    exit 125
fi
if ! mv -f "$marker_dir/pgid.tmp" "$marker_dir/pgid"; then
    rm -rf "$marker_dir" 2>/dev/null || true
    exit 125
fi
umask "$old_umask"
exec "$@"
""".strip()

_DOCKER_EXEC_PY_SETSID = (
    "import os, sys; os.setsid(); "
    'os.execv("/bin/sh", ["/bin/sh", "-c", sys.argv[1], "fc-exec-inner"] + sys.argv[2:])'
)

_DOCKER_EXEC_OUTER_SCRIPT = r"""
_fc_pgid() {
    set -f
    _s=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
    _r="${_s##*) }"
    set -- $_r
    [ -n "${3:-}" ] || return 1
    printf '%s\n' "$3"
}
nonce="$1"
marker_dir="$2"
inner_script="$3"
py_setsid="$4"
shift 4
if ! outer_pgid=$(_fc_pgid "$$"); then
    echo "fc-exec: /proc/$$/stat unavailable; refusing unisolated execution" >&2
    exit 125
fi
if command -v setsid >/dev/null 2>&1; then
    (
        :
        exec setsid /bin/sh -c "$inner_script" fc-exec-inner \
            "$nonce" "$marker_dir" "$outer_pgid" "$@"
    )
    rc=$?
elif command -v python3 >/dev/null 2>&1; then
    (
        :
        exec python3 -c "$py_setsid" "$inner_script" \
            "$nonce" "$marker_dir" "$outer_pgid" "$@"
    )
    rc=$?
elif command -v python >/dev/null 2>&1; then
    (
        :
        exec python -c "$py_setsid" "$inner_script" \
            "$nonce" "$marker_dir" "$outer_pgid" "$@"
    )
    rc=$?
else
    if set -m 2>/dev/null; then
        /bin/sh -c "$inner_script" fc-exec-inner \
            "$nonce" "$marker_dir" "$outer_pgid" "$@" &
        cpid=$!
        wait "$cpid"
        rc=$?
    else
        echo "fc-exec: no setsid, python, or POSIX job control for process-group isolation" >&2
        exit 125
    fi
fi
exit "$rc"
""".strip()

_DOCKER_EXEC_CLEANUP_SCRIPT = r"""
nonce="$1"
marker_dir="$2"
grace_steps="${3:-10}"
self_pid="$$"

_fc_sleep_step() {
    sleep 0.2 2>/dev/null || sleep 1
}

_fc_stat_fields() {
    set -f
    _s=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
    _r="${_s##*) }"
    set -- $_r
    [ -n "${1:-}" ] && [ -n "${3:-}" ] && [ -n "${20:-}" ] || return 1
    printf '%s:%s:%s\n' "$1" "$3" "${20}"
}

_fc_environ_nonce_status() {
    [ -r "/proc/$1/environ" ] || { printf 'unreadable\n'; return 0; }
    _env=$(tr '\0' '\n' < "/proc/$1/environ" 2>/dev/null) || { printf 'unreadable\n'; return 0; }
    case "
$_env
" in
        *"
FORGECRUISE_EXEC_NONCE=${nonce}
"*)
            printf 'match\n'
            ;;
        *"
FORGECRUISE_EXEC_NONCE="*)
            printf 'conflict\n'
            ;;
        *)
            printf 'absent\n'
            ;;
    esac
}

_fc_live_pids_in_pgid() {
    _target="$1"
    _found=""
    for _d in /proc/[0-9]*; do
        [ -d "$_d" ] || continue
        _p="${_d#/proc/}"
        [ "$_p" = "$self_pid" ] && continue
        _st=$(_fc_stat_fields "$_p") || continue
        _state="${_st%%:*}"
        _rest="${_st#*:}"
        _pg="${_rest%%:*}"
        [ "$_pg" = "$_target" ] || continue
        [ "$_state" = "Z" ] && continue
        _found="${_found:+$_found }$_p"
    done
    printf '%s\n' "$_found"
}

_fc_live_pids_with_nonce() {
    _found=""
    for _d in /proc/[0-9]*; do
        [ -d "$_d" ] || continue
        _p="${_d#/proc/}"
        [ "$_p" = "$self_pid" ] && continue
        [ "$_p" -le 1 ] 2>/dev/null && continue
        _st=$(_fc_stat_fields "$_p") || continue
        _state="${_st%%:*}"
        [ "$_state" = "Z" ] && continue
        _ns=$(_fc_environ_nonce_status "$_p")
        [ "$_ns" = "match" ] || continue
        _found="${_found:+$_found }$_p"
    done
    printf '%s\n' "$_found"
}

_fc_sweep_nonce_pids() {
    _stray=$(_fc_live_pids_with_nonce)
    if [ -n "$_stray" ]; then
        for _p in $_stray; do
            kill -TERM "$_p" 2>/dev/null || true
        done
        _i=0
        while [ "$_i" -lt "$grace_steps" ]; do
            _stray=$(_fc_live_pids_with_nonce)
            [ -z "$_stray" ] && break
            _fc_sleep_step
            _i=$((_i + 1))
        done
        _stray=$(_fc_live_pids_with_nonce)
        if [ -n "$_stray" ]; then
            for _p in $_stray; do
                kill -KILL "$_p" 2>/dev/null || true
            done
            _j=0
            while [ "$_j" -lt "$grace_steps" ]; do
                _stray=$(_fc_live_pids_with_nonce)
                [ -z "$_stray" ] && break
                _fc_sleep_step
                _j=$((_j + 1))
            done
        fi
        _stray=$(_fc_live_pids_with_nonce)
        if [ -n "$_stray" ]; then
            echo "FC_CLEANUP_UNCONFIRMED: processes with matching nonce still alive: $_stray"
            return 1
        fi
    fi
    return 0
}

if [ ! -d /proc ] || [ ! -r "/proc/$self_pid/stat" ]; then
    echo "FC_CLEANUP_UNCONFIRMED: /proc unavailable inside container"
    exit 5
fi

if ! self_fields=$(_fc_stat_fields "$self_pid"); then
    echo "FC_CLEANUP_UNCONFIRMED: unable to read self stat"
    exit 5
fi
self_rest="${self_fields#*:}"
self_pgid="${self_rest%%:*}"

marker_status=0
marker_msg=""

if [ -L "$marker_dir" ] || [ -L "$marker_dir/pgid" ] || [ ! -f "$marker_dir/pgid" ]; then
    marker_status=5
    marker_msg="FC_CLEANUP_UNCONFIRMED: missing or unsafe PGID marker"
else
    marker_valid=0
    if ! marker=$(cat "$marker_dir/pgid" 2>/dev/null); then
        marker_status=5
        marker_msg="FC_CLEANUP_UNCONFIRMED: unable to read $marker_dir/pgid"
    else
        pgid="${marker%%:*}"
        mrest="${marker#*:}"
        start_marker="${mrest%%:*}"
        file_nonce="${mrest#*:}"
        case "$pgid" in
            ''|*[!0-9]*)
                marker_status=3
                marker_msg="FC_CLEANUP_MISMATCH: invalid pgid in marker"
                ;;
        esac
        if [ "$marker_status" -eq 0 ]; then
            case "$start_marker" in
                ''|*[!0-9]*)
                    marker_status=3
                    marker_msg="FC_CLEANUP_MISMATCH: invalid start_marker in marker"
                    ;;
            esac
        fi
        if [ "$marker_status" -eq 0 ]; then
            if [ "$file_nonce" != "$nonce" ] \
                || [ "$pgid" -le 1 ] \
                || [ "$pgid" = "$self_pgid" ]; then
                marker_status=3
                marker_msg="FC_CLEANUP_MISMATCH: marker nonce or pgid rejected (pgid=$pgid)"
            fi
        fi

        if [ "$marker_status" -eq 0 ]; then
            if [ -r "/proc/$pgid/stat" ]; then
                if ! lfields=$(_fc_stat_fields "$pgid"); then
                    marker_status=5
                    marker_msg="FC_CLEANUP_UNCONFIRMED: unable to parse leader stat"
                else
                    lrest="${lfields#*:}"
                    lpgid="${lrest%%:*}"
                    lstart="${lrest#*:}"
                    if [ "$lpgid" != "$pgid" ] || [ "$lstart" != "$start_marker" ]; then
                        marker_status=3
                        marker_msg="FC_CLEANUP_MISMATCH: leader pid=$pgid changed"
                        marker_msg="$marker_msg (start=$lstart vs $start_marker)"
                    else
                        lnonce=$(_fc_environ_nonce_status "$pgid")
                        if [ "$lnonce" = "conflict" ]; then
                            marker_status=3
                            marker_msg="FC_CLEANUP_MISMATCH: leader pid=$pgid"
                            marker_msg="$marker_msg carries conflicting nonce"
                        else
                            marker_valid=1
                            live=$(_fc_live_pids_in_pgid "$pgid")
                        fi
                    fi
                fi
            else
                live=$(_fc_live_pids_in_pgid "$pgid")
                if [ -n "$live" ]; then
                    matched_nonce=0
                    for _p in $live; do
                        _pfields=$(_fc_stat_fields "$_p") || continue
                        _prest="${_pfields#*:}"
                        _pstart="${_prest#*:}"
                        case "$_pstart" in ''|*[!0-9]*) continue ;; esac
                        if [ "$_pstart" -lt "$start_marker" ]; then
                            marker_status=3
                            marker_msg="FC_CLEANUP_MISMATCH: member $_p"
                            marker_msg="$marker_msg predates start_marker=$start_marker"
                            break
                        fi
                        _pnonce=$(_fc_environ_nonce_status "$_p")
                        if [ "$_pnonce" = "conflict" ]; then
                            marker_status=3
                            marker_msg="FC_CLEANUP_MISMATCH: member pid=$_p"
                            marker_msg="$marker_msg carries conflicting nonce"
                            break
                        fi
                        if [ "$_pnonce" = "match" ]; then
                            matched_nonce=1
                        fi
                    done
                    if [ "$marker_status" -eq 0 ] && [ "$matched_nonce" -ne 1 ]; then
                        marker_status=3
                        marker_msg="FC_CLEANUP_MISMATCH: remaining pgid=$pgid"
                        marker_msg="$marker_msg members lack matching nonce"
                    fi
                fi
                if [ "$marker_status" -eq 0 ]; then
                    marker_valid=1
                fi
            fi
        fi

        if [ "$marker_valid" -eq 1 ] && [ -n "${live:-}" ]; then
            kill -TERM -"$pgid" 2>/dev/null || true
            i=0
            while [ "$i" -lt "$grace_steps" ]; do
                live=$(_fc_live_pids_in_pgid "$pgid")
                [ -z "$live" ] && break
                _fc_sleep_step
                i=$((i + 1))
            done
            live=$(_fc_live_pids_in_pgid "$pgid")
            if [ -n "$live" ]; then
                kill -KILL -"$pgid" 2>/dev/null || true
                j=0
                while [ "$j" -lt "$grace_steps" ]; do
                    live=$(_fc_live_pids_in_pgid "$pgid")
                    [ -z "$live" ] && break
                    _fc_sleep_step
                    j=$((j + 1))
                done
            fi
            live=$(_fc_live_pids_in_pgid "$pgid")
            if [ -n "$live" ]; then
                marker_status=4
                marker_msg="FC_CLEANUP_UNCONFIRMED: processes still alive in pgid=$pgid: $live"
            fi
        fi
    fi
fi

# Unconditionally sweep individual PIDs carrying FORGECRUISE_EXEC_NONCE=<nonce> across
# valid, absent, and mismatched/unreadable marker branches (never signaling unverified PGIDs).
if _fc_sweep_nonce_pids; then
    sweep_rc=0
else
    sweep_rc=1
fi

rm -rf "$marker_dir" 2>/dev/null || true
marker_rm_failed=0
if [ -e "$marker_dir" ]; then
    marker_rm_failed=1
fi

if [ "$sweep_rc" -ne 0 ]; then
    [ -n "$marker_msg" ] && echo "$marker_msg"
    exit 5
fi
if [ "$marker_status" -eq 5 ]; then
    echo "$marker_msg"
    exit 5
fi
if [ "$marker_status" -eq 4 ]; then
    echo "$marker_msg"
    exit 4
fi
if [ "$marker_status" -eq 3 ]; then
    echo "$marker_msg"
    exit 3
fi
if [ "$marker_rm_failed" -ne 0 ]; then
    echo "FC_CLEANUP_UNCONFIRMED: failed to remove marker dir $marker_dir"
    exit 5
fi
echo "FC_CLEANUP_OK: confirmed_absent"
exit 0
""".strip()


@dataclass(frozen=True)
class DockerContainerMount:
    """Single mount entry parsed from `docker inspect --format '{{json .}}'`."""

    mount_type: str
    source: str
    destination: str
    rw: bool


@dataclass(frozen=True)
class DockerContainerInspectInfo:
    """Live container state and mounts parsed from `docker inspect`."""

    container: str
    container_id: str | None
    running: bool
    paused: bool
    restarting: bool
    status: str
    mounts: tuple[DockerContainerMount, ...]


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
                (
                    {"name": item.name, "target": item.target}
                    if item.scope == VerifyCacheMountScope.SHARED
                    else {"name": item.name, "target": item.target, "scope": item.scope.value}
                )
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


def inspect_docker_container(
    docker_bin: str,
    container: str,
    *,
    timeout_sec: float = _DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC,
    stop_event: threading.Event | None = None,
) -> tuple[DockerContainerInspectInfo | None, str | None, bool]:
    """Inspect a live Docker container via bounded `docker inspect --format '{{json .}}'`.

    Returns `(info, error_detail, cancelled)`.
    """
    from forgecruise import workspace as _workspace_mod

    try:
        res = _workspace_mod.run_subprocess_bounded(
            [docker_bin, "inspect", "--format", "{{json .}}", "--", container],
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
        return None, f"docker inspect timed out after {timeout_sec}s", False
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        return None, detail, False

    raw_out = res.stdout.strip()
    if not raw_out:
        return None, f"docker inspect returned empty output for {container!r}", False
    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from docker inspect for {container!r}: {exc}", False
    if not isinstance(payload, dict):
        return (
            None,
            f"unexpected docker inspect JSON payload type for {container!r}: "
            f"{type(payload).__name__}",
            False,
        )

    state = payload.get("State")
    if not isinstance(state, dict):
        return None, f"docker inspect output for {container!r} missing 'State' object", False

    running = state.get("Running") is True
    paused = state.get("Paused") is True
    restarting = state.get("Restarting") is True
    raw_status = state.get("Status")
    status = (
        raw_status.strip()
        if isinstance(raw_status, str) and raw_status.strip()
        else ("running" if running else "unknown")
    )
    raw_id = payload.get("Id")
    container_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None

    raw_mounts = payload.get("Mounts")
    if raw_mounts is None:
        raw_mounts = []
    if not isinstance(raw_mounts, list):
        return None, f"docker inspect output for {container!r} has invalid 'Mounts' field", False

    mounts: list[DockerContainerMount] = []
    for item in raw_mounts:
        if not isinstance(item, dict):
            return None, f"docker inspect output for {container!r} has non-object mount", False
        mtype = str(item.get("Type") or "").strip().lower()
        source = str(item.get("Source") or "").strip()
        destination = str(item.get("Destination") or "").strip()
        rw = item.get("RW") is True
        mounts.append(
            DockerContainerMount(
                mount_type=mtype,
                source=source,
                destination=destination,
                rw=rw,
            )
        )

    return (
        DockerContainerInspectInfo(
            container=container,
            container_id=container_id,
            running=running,
            paused=paused,
            restarting=restarting,
            status=status,
            mounts=tuple(mounts),
        ),
        None,
        False,
    )


def validate_live_container_state(info: DockerContainerInspectInfo) -> str | None:
    """Return `None` iff `info` represents a live running (non-paused/restarting) container."""
    if not info.running:
        return f"Docker container {info.container!r} is not running (status={info.status!r})."
    if info.paused:
        return f"Docker container {info.container!r} is paused (status={info.status!r})."
    if info.restarting:
        return f"Docker container {info.container!r} is restarting (status={info.status!r})."
    return None


def _normalize_mount_posix_abs_path(raw: str) -> str | None:
    """Normalize a POSIX absolute path from Docker inspect, rejecting invalid forms."""
    if (
        not isinstance(raw, str)
        or not raw
        or _has_control_chars(raw)
        or "\\" in raw
        or not raw.startswith("/")
        or raw.startswith("//")
    ):
        return None
    norm = posixpath.normpath(raw)
    if norm.startswith("//"):
        return None
    return norm


def _is_posix_subpath(path: str, prefix: str) -> bool:
    """Return True iff canonical POSIX absolute `path` is equal to or nested inside `prefix`."""
    if prefix == "/":
        return path.startswith("/")
    return path == prefix or path.startswith(f"{prefix}/")


def _join_posix_rel(prefix: str, rel: Path) -> str:
    """Join a canonical POSIX absolute `prefix` with a relative `Path` cleanly."""
    rel_posix = rel.as_posix()
    if rel_posix in {"", "."}:
        return prefix
    if prefix == "/":
        return posixpath.normpath(f"/{rel_posix}")
    return posixpath.normpath(f"{prefix}/{rel_posix}")


def _verify_path_against_live_mounts(
    host_real: Path,
    expected_container_path: str,
    *,
    container_info: DockerContainerInspectInfo,
    label: str,
) -> DockerContainerMount:
    """Verify `host_real -> expected_container_path` against live writable bind mounts."""
    from forgecruise.workspace import WorkspaceError

    covering: list[tuple[int, str, DockerContainerMount]] = []
    for mount in container_info.mounts:
        norm_dest = _normalize_mount_posix_abs_path(mount.destination)
        if norm_dest is None:
            continue
        if _is_posix_subpath(expected_container_path, norm_dest):
            covering.append((len(norm_dest), norm_dest, mount))

    if not covering:
        raise WorkspaceError(
            f"{label}: container {container_info.container!r} has no live mount backing "
            f"container path {expected_container_path!r}."
        )

    max_len = max(item[0] for item in covering)
    deepest = [item for item in covering if item[0] == max_len]
    if len(deepest) > 1:
        raise WorkspaceError(
            f"{label}: container {container_info.container!r} reports ambiguous mounts at "
            f"{deepest[0][1]!r}."
        )
    _, norm_dest, mount = deepest[0]

    if mount.mount_type != "bind":
        raise WorkspaceError(
            f"{label}: container path {expected_container_path!r} is backed by non-bind "
            f"mount type {mount.mount_type!r} at {norm_dest!r}; a writable bind mount is required."
        )
    if not mount.rw:
        raise WorkspaceError(
            f"{label}: live bind mount {mount.source!r} -> {norm_dest!r} is read-only "
            "(RW=false); a writable bind mount is required."
        )

    norm_source = _normalize_mount_posix_abs_path(mount.source)
    if norm_source is None:
        raise WorkspaceError(
            f"{label}: live bind mount at {norm_dest!r} has invalid Source {mount.source!r}."
        )
    source_path = Path(norm_source)
    _assert_no_symlink_components(
        source_path, label=f"container bind mount Source ({norm_source!r})"
    )
    if not source_path.exists():
        raise WorkspaceError(
            f"{label}: live bind mount Source {norm_source!r} does not exist on host (stale mount)."
        )
    try:
        source_real = source_path.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(
            f"{label}: unable to resolve live bind mount Source {norm_source!r}: {exc}"
        ) from exc
    if str(source_real) != norm_source:
        raise WorkspaceError(
            f"{label}: live bind mount Source {norm_source!r} resolved to {str(source_real)!r} "
            "(symlinked bind mount Source is forbidden)."
        )
    if not source_real.is_dir():
        raise WorkspaceError(f"{label}: live bind mount Source {norm_source!r} is not a directory.")

    if not host_real.is_relative_to(source_real):
        raise WorkspaceError(
            f"{label}: host path {str(host_real)!r} is outside live bind mount Source "
            f"{str(source_real)!r} (destination {norm_dest!r})."
        )
    live_rel = host_real.relative_to(source_real)
    live_container_path = _join_posix_rel(norm_dest, live_rel)
    if live_container_path != expected_container_path:
        raise WorkspaceError(
            f"{label}: declared mapping computes {expected_container_path!r}, but live bind "
            f"mount {str(source_real)!r} -> {norm_dest!r} maps {str(host_real)!r} to "
            f"{live_container_path!r}."
        )
    return mount


def verify_container_mount_mapping(
    mapping: ContainerMountMapping,
    *,
    container_info: DockerContainerInspectInfo,
) -> tuple[Path, str]:
    """Validate a single declared `mount_mappings` entry against live container bind mounts."""
    from forgecruise.workspace import WorkspaceError

    canonical_host = _validate_canonical_posix_abs_path(
        mapping.host_prefix,
        key_name="mount_mappings.host_prefix",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    canonical_container = _validate_canonical_posix_abs_path(
        mapping.container_prefix,
        key_name="mount_mappings.container_prefix",
        forbid_system_roots=True,
        forbid_work_prefix=False,
        forbid_docker_sock=True,
        err_cls=WorkspaceError,
    )
    host_path = Path(canonical_host)
    _assert_no_symlink_components(host_path, label="mount_mappings.host_prefix")
    if not host_path.exists():
        raise WorkspaceError(
            f"Configured mount_mappings.host_prefix does not exist on host: {canonical_host}"
        )
    try:
        host_real = host_path.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(
            f"Unable to resolve mount_mappings.host_prefix {canonical_host}: {exc}"
        ) from exc
    if str(host_real) != canonical_host:
        raise WorkspaceError(
            f"Invalid mount_mappings.host_prefix ({canonical_host!r}): "
            f"resolved realpath {str(host_real)!r} differs (symlinks are forbidden)."
        )
    if not host_real.is_dir():
        raise WorkspaceError(
            f"Configured mount_mappings.host_prefix is not a directory: {canonical_host}"
        )

    _verify_path_against_live_mounts(
        host_real,
        canonical_container,
        container_info=container_info,
        label=f"mount_mappings ({canonical_host} -> {canonical_container})",
    )
    return host_real, canonical_container


def resolve_verified_docker_exec_workdir(
    host_path: Path,
    *,
    mount_mappings: Sequence[ContainerMountMapping],
    container_info: DockerContainerInspectInfo,
    must_exist: bool = True,
) -> tuple[Path, str, ContainerMountMapping]:
    """Resolve `host_path` via longest `mount_mappings` prefix and verify live bind mounts."""
    from forgecruise.workspace import WorkspaceError

    if not mount_mappings:
        raise WorkspaceError("verify_executor.mount_mappings cannot be empty for docker_exec.")
    if host_path.is_symlink():
        raise WorkspaceError(f"Refusing symlinked verification path for docker_exec: {host_path}")
    if not host_path.is_absolute():
        raise WorkspaceError(f"Verification path for docker_exec must be absolute: {host_path}")
    _assert_no_symlink_components(host_path, label="docker_exec verification path")

    if must_exist:
        try:
            host_real = host_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Verification checkout path unavailable ({host_path}): {exc}"
            ) from exc
        if not host_real.is_dir():
            raise WorkspaceError(f"Verification checkout path is not a directory: {host_real}")
    else:
        if host_path.exists() and not host_path.is_dir():
            raise WorkspaceError(f"Configured path is not a directory: {host_path}")
        host_real = host_path.resolve(strict=False)

    candidates: list[tuple[int, int, Path, ContainerMountMapping]] = []
    for mapping in mount_mappings:
        canonical_host = _validate_canonical_posix_abs_path(
            mapping.host_prefix,
            key_name="mount_mappings.host_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
            err_cls=WorkspaceError,
        )
        _validate_canonical_posix_abs_path(
            mapping.container_prefix,
            key_name="mount_mappings.container_prefix",
            forbid_system_roots=True,
            forbid_work_prefix=False,
            forbid_docker_sock=True,
            err_cls=WorkspaceError,
        )
        hp = Path(canonical_host)
        _assert_no_symlink_components(hp, label="mount_mappings.host_prefix")
        if not hp.exists():
            continue
        try:
            hp_real = hp.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Unable to resolve mount_mappings.host_prefix {canonical_host}: {exc}"
            ) from exc
        if str(hp_real) != canonical_host:
            raise WorkspaceError(
                f"Invalid mount_mappings.host_prefix ({canonical_host!r}): "
                f"resolved realpath {str(hp_real)!r} differs (symlinks are forbidden)."
            )
        if not hp_real.is_dir():
            continue
        if host_real.is_relative_to(hp_real):
            candidates.append((len(hp_real.parts), len(str(hp_real)), hp_real, mapping))

    if not candidates:
        raise WorkspaceError(
            f"Host path {str(host_real)!r} does not match any configured "
            "verify_executor.mount_mappings host_prefix. Set `worktree_root` in "
            "`.forgecruise/local.yaml` inside a bind-mounted host prefix or add a matching "
            "writable `mount_mappings` entry."
        )

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, matched_hp_real, matched_mapping = candidates[0]
    rel = host_real.relative_to(matched_hp_real)
    container_workdir = _join_posix_rel(matched_mapping.container_prefix, rel)

    _verify_path_against_live_mounts(
        host_real,
        container_workdir,
        container_info=container_info,
        label=f"docker_exec checkout ({str(host_real)} -> {container_workdir})",
    )
    return host_real, container_workdir, matched_mapping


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
    if _posix_paths_overlap(canonical_container, _DOCKER_RUN_META_DIR):
        raise WorkspaceError(
            f"Invalid extra_ro_mounts.container_path {canonical_container!r}: "
            f"overlaps reserved metadata path {_DOCKER_RUN_META_DIR!r}."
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


def _validate_verify_slot_id(slot_id: int | None, *, required: bool = False) -> int | None:
    """Validate optional/required verification slot ID as a non-negative `int` (not `bool`)."""
    from forgecruise.workspace import WorkspaceError

    if slot_id is None:
        if required:
            raise WorkspaceError(
                "Configured per_slot verify_executor.cache_mounts requires a non-negative "
                "integer verify_slot_id."
            )
        return None
    if isinstance(slot_id, bool) or not isinstance(slot_id, int) or slot_id < 0:
        raise WorkspaceError(
            f"Invalid verify_slot_id: expected a non-negative integer, got {slot_id!r}."
        )
    return slot_id


def _per_slot_quarantine_marker_path(per_slot_base: Path, slot_id: int) -> Path:
    """Return the outside-mount quarantine marker path for `slot_id`."""
    return per_slot_base / f".slot-{slot_id}.quarantined.json"


def _read_slot_quarantine_marker(
    marker_path: Path,
    *,
    expected_slot_id: int,
) -> tuple[dict[str, object] | None, bool, str | None]:
    """Read and validate a `.slot-<id>.quarantined.json` marker without following symlinks.

    Returns `(payload_or_none, exists, error_or_none)`.
    """
    raw_bytes, exists, err = read_bytes_nofollow(marker_path, max_bytes=64 * 1024)
    if err is not None:
        return None, exists, err
    if not exists or raw_bytes is None:
        return None, False, None

    try:
        decoded = raw_bytes.decode("utf-8")
        parsed = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, True, f"corrupt quarantine marker JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, True, "corrupt quarantine marker: JSON root must be an object"

    container_name = parsed.get("container_name")
    if not isinstance(container_name, str) or not _CONTAINER_NAME_RE.fullmatch(container_name):
        return None, True, f"corrupt quarantine marker: invalid container_name {container_name!r}"

    nonce = parsed.get("nonce")
    if (
        not isinstance(nonce, str)
        or not nonce
        or _has_control_chars(nonce)
        or any(ch.isspace() for ch in nonce)
    ):
        return None, True, f"corrupt quarantine marker: invalid nonce {nonce!r}"

    marker_slot_id = parsed.get("slot_id")
    if (
        isinstance(marker_slot_id, bool)
        or not isinstance(marker_slot_id, int)
        or marker_slot_id != expected_slot_id
    ):
        return (
            None,
            True,
            f"corrupt quarantine marker: slot_id {marker_slot_id!r} != {expected_slot_id}",
        )

    return parsed, True, None


def _resolve_per_slot_namespace(
    *,
    state_dir: Path | None,
    project_id: str | None,
) -> str:
    """Compute a collision-free namespace directory name under an explicit `verify_cache_dir`."""
    from forgecruise.workspace import WorkspaceError

    if state_dir is None:
        raise WorkspaceError(
            "Configured per_slot verify_executor.cache_mounts with explicit "
            "`verify_cache_dir` requires `state_dir`."
        )
    state_path = Path(state_dir)
    if not state_path.is_absolute():
        raise WorkspaceError(f"Invalid state_dir for per_slot verify caches: {state_path}")
    if ".." in state_path.parts:
        raise WorkspaceError(
            f"Invalid state_dir for per_slot verify caches (contains '..'): {state_path}"
        )
    _assert_no_symlink_components(state_path, label="state_dir")
    if state_path.exists() and not state_path.is_dir():
        raise WorkspaceError(
            f"Invalid state_dir for per_slot verify caches (not a directory): {state_path}"
        )
    resolved_state_dir = state_path.resolve(strict=False)
    state_hash = hashlib.sha256(str(resolved_state_dir).encode("utf-8")).hexdigest()[:12]

    if project_id is None or project_id == "":
        return f"ctx-{state_hash}"
    if (
        not isinstance(project_id, str)
        or not _PER_SLOT_PROJECT_ID_RE.fullmatch(project_id)
        or ".." in project_id
    ):
        raise WorkspaceError(
            f"Invalid project_id for per_slot cache mount namespace: {project_id!r}"
        )
    return f"proj-{project_id}-{state_hash}"


def resolve_cache_mount_host_dir(
    mount: VerifyCacheMount,
    *,
    verify_cache_dir: str | Path | None,
    state_dir: Path | None,
    workdir: str,
    create: bool,
    slot_id: int | None = None,
    project_id: str | None = None,
) -> Path:
    """Resolve and validate host directory for a controller-managed `VerifyCacheMount`."""
    from forgecruise.workspace import WorkspaceError

    if not isinstance(mount.name, str) or not _VERIFY_CACHE_MOUNT_NAME_RE.fullmatch(mount.name):
        raise WorkspaceError(f"Invalid cache_mounts name: {mount.name!r}")
    if not isinstance(mount.scope, VerifyCacheMountScope):
        raise WorkspaceError(f"Invalid cache_mounts scope: {mount.scope!r}")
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
    if _posix_paths_overlap(canonical_target, _DOCKER_RUN_META_DIR):
        raise WorkspaceError(
            f"Invalid cache_mounts.target {canonical_target!r}: "
            f"overlaps reserved metadata path {_DOCKER_RUN_META_DIR!r}."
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

    if mount.scope == VerifyCacheMountScope.SHARED:
        if slot_id is not None:
            _validate_verify_slot_id(slot_id, required=False)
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
        if resolved_entry.parent != resolved_root or not resolved_entry.is_relative_to(
            resolved_root
        ):
            raise WorkspaceError(f"Verify cache mount {entry} escaped cache root {resolved_root}.")
        if ":" in str(resolved_entry):
            raise WorkspaceError(
                f"Invalid resolved cache_mount path ({str(resolved_entry)!r}): ':' is forbidden."
            )
        return resolved_entry

    # scope == VerifyCacheMountScope.PER_SLOT: strictly disjoint under `<cache_root>/.per-slot/`
    validated_slot_id = _validate_verify_slot_id(slot_id, required=create)
    base_components: list[str] = [_PER_SLOT_CACHE_DIR_NAME, mount.name]
    if from_verify_cache_dir:
        namespace = _resolve_per_slot_namespace(state_dir=state_dir, project_id=project_id)
        base_components.append(namespace)
    slot_component = f"slot-{validated_slot_id}" if validated_slot_id is not None else None

    if not create:
        if not cache_root.exists():
            candidate = cache_root.joinpath(
                *base_components, *([slot_component] if slot_component is not None else [])
            )
            if ":" in str(candidate):
                raise WorkspaceError(
                    f"Invalid resolved cache_mount path ({str(candidate)!r}): ':' is forbidden."
                )
            return candidate

        resolved_root = cache_root.resolve(strict=True)
        if not from_verify_cache_dir and state_dir is not None and state_dir.exists():
            resolved_state = state_dir.resolve(strict=True)
            if not resolved_root.is_relative_to(resolved_state):
                raise WorkspaceError(
                    f"Verify cache root {cache_root} escaped state_dir {resolved_state}."
                )
        if ":" in str(resolved_root):
            raise WorkspaceError(
                f"Invalid resolved cache_mount path ({str(resolved_root)!r}): ':' is forbidden."
            )

        cur = resolved_root
        base_exists = True
        for idx, comp in enumerate(base_components):
            nxt = cur / comp
            if nxt.is_symlink():
                raise WorkspaceError(f"Refusing symlinked per_slot cache_mount directory: {nxt}")
            if nxt.exists():
                if not nxt.is_dir():
                    raise WorkspaceError(
                        f"Verify per_slot cache mount path is not a directory: {nxt}"
                    )
                resolved_nxt = nxt.resolve(strict=True)
                if resolved_nxt.parent != cur or not resolved_nxt.is_relative_to(resolved_root):
                    raise WorkspaceError(
                        f"Verify per_slot cache mount {nxt} escaped cache root {resolved_root}."
                    )
                if ":" in str(resolved_nxt):
                    raise WorkspaceError(
                        f"Invalid resolved cache_mount path ({str(resolved_nxt)!r}): "
                        "':' is forbidden."
                    )
                cur = resolved_nxt
            else:
                base_exists = False
                cur = nxt.joinpath(*base_components[idx + 1 :])
                break

        if slot_component is None:
            if ":" in str(cur):
                raise WorkspaceError(
                    f"Invalid resolved cache_mount path ({str(cur)!r}): ':' is forbidden."
                )
            return cur

        assert validated_slot_id is not None
        if base_exists:
            marker_path = _per_slot_quarantine_marker_path(cur, validated_slot_id)
            marker_payload, marker_exists, marker_err = _read_slot_quarantine_marker(
                marker_path, expected_slot_id=validated_slot_id
            )
            if marker_err is not None:
                raise WorkspaceError(
                    f"Verify cache mount {mount.name!r} slot-{validated_slot_id} has invalid "
                    f"or unsafe quarantine marker {marker_path}: {marker_err}"
                )
            if marker_exists and marker_payload is not None:
                stale_container = str(marker_payload["container_name"])
                raise WorkspaceError(
                    f"Verify cache mount {mount.name!r} slot-{validated_slot_id} is quarantined "
                    f"by lingering marker {marker_path} for container {stale_container!r}; "
                    f"confirm container absence or run `docker rm -f {stale_container}`."
                )

            slot_dir = cur / slot_component
            if slot_dir.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked per_slot cache_mount directory: {slot_dir}"
                )
            if slot_dir.exists():
                if not slot_dir.is_dir():
                    raise WorkspaceError(
                        f"Verify per_slot cache mount path is not a directory: {slot_dir}"
                    )
                resolved_slot = slot_dir.resolve(strict=True)
                if resolved_slot.parent != cur or not resolved_slot.is_relative_to(resolved_root):
                    raise WorkspaceError(
                        f"Verify per_slot cache mount {slot_dir} escaped cache root "
                        f"{resolved_root}."
                    )
                if ":" in str(resolved_slot):
                    raise WorkspaceError(
                        f"Invalid resolved cache_mount path ({str(resolved_slot)!r}): "
                        "':' is forbidden."
                    )
                return resolved_slot
            if ":" in str(slot_dir):
                raise WorkspaceError(
                    f"Invalid resolved cache_mount path ({str(slot_dir)!r}): ':' is forbidden."
                )
            return slot_dir

        candidate = cur / slot_component
        if ":" in str(candidate):
            raise WorkspaceError(
                f"Invalid resolved cache_mount path ({str(candidate)!r}): ':' is forbidden."
            )
        return candidate

    # create=True for PER_SLOT
    assert validated_slot_id is not None and slot_component is not None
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
    if ":" in str(resolved_root):
        raise WorkspaceError(
            f"Invalid resolved cache_mount path ({str(resolved_root)!r}): ':' is forbidden."
        )

    cur = resolved_root
    for comp in (*base_components, slot_component):
        nxt = cur / comp
        if nxt.is_symlink():
            raise WorkspaceError(f"Refusing symlinked per_slot cache_mount directory: {nxt}")
        if nxt.exists() and not nxt.is_dir():
            raise WorkspaceError(f"Verify per_slot cache mount path is not a directory: {nxt}")
        nxt.mkdir(parents=False, exist_ok=True)
        if nxt.is_symlink():
            raise WorkspaceError(f"Refusing symlinked per_slot cache_mount directory: {nxt}")
        resolved_nxt = nxt.resolve(strict=True)
        if not resolved_nxt.is_dir():
            raise WorkspaceError(
                f"Verify per_slot cache mount path is not a directory: {resolved_nxt}"
            )
        if resolved_nxt.parent != cur or not resolved_nxt.is_relative_to(resolved_root):
            raise WorkspaceError(
                f"Verify per_slot cache mount {nxt} escaped cache root {resolved_root}."
            )
        if ":" in str(resolved_nxt):
            raise WorkspaceError(
                f"Invalid resolved cache_mount path ({str(resolved_nxt)!r}): ':' is forbidden."
            )
        cur = resolved_nxt
    return cur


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
    changed_files_manifest: Path | None = None
    verify_scratch_root: Path | None = None
    idle_timeout_sec: float | None = None
    verify_slot_id: int | None = None
    deadline_monotonic: float | None = None

    def remaining_timeout(self) -> float:
        if self.deadline_monotonic is None:
            return self.timeout_sec
        remaining = self.deadline_monotonic - time.monotonic()
        if remaining <= 0:
            from forgecruise.workspace import WorkspaceError

            raise WorkspaceError("Absolute replay deadline expired during Docker setup")
        return min(self.timeout_sec, remaining)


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

        env = dict(request.env)
        if request.changed_files_manifest is not None:
            manifest_path = request.changed_files_manifest
            if manifest_path.is_symlink():
                raise _workspace_mod.WorkspaceError(
                    f"Refusing symlinked changed-files manifest path: {manifest_path}"
                )
            try:
                resolved_manifest = manifest_path.resolve(strict=True)
                manifest_st = os.lstat(resolved_manifest)
            except OSError as exc:
                raise _workspace_mod.WorkspaceError(
                    f"Changed-files manifest unavailable ({manifest_path}): {exc}"
                ) from exc
            if stat.S_ISLNK(manifest_st.st_mode) or not stat.S_ISREG(manifest_st.st_mode):
                raise _workspace_mod.WorkspaceError(
                    f"Changed-files manifest is not a regular file: {resolved_manifest}"
                )
            env["FORGECRUISE_CHANGED_FILES_FILE"] = str(resolved_manifest)
        else:
            env.pop("FORGECRUISE_CHANGED_FILES_FILE", None)

        slot_id = _validate_verify_slot_id(request.verify_slot_id, required=False)
        if slot_id is not None:
            env["FORGECRUISE_VERIFY_SLOT_ID"] = str(slot_id)
        else:
            env.pop("FORGECRUISE_VERIFY_SLOT_ID", None)

        return _workspace_mod.run_subprocess_bounded(
            ["/bin/sh", "-c", request.verify_cmd],
            cwd=request.checkout_path,
            env=env,
            timeout_sec=request.timeout_sec,
            idle_timeout_sec=request.idle_timeout_sec,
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
    if inspect_res.timed_out or inspect_res.cancelled or inspect_res.returncode != 1:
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
        if request.changed_files_manifest is not None:
            translated["FORGECRUISE_CHANGED_FILES_FILE"] = DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH
        else:
            translated.pop("FORGECRUISE_CHANGED_FILES_FILE", None)

        slot_id = _validate_verify_slot_id(request.verify_slot_id, required=False)
        if slot_id is not None:
            translated["FORGECRUISE_VERIFY_SLOT_ID"] = str(slot_id)
        else:
            translated.pop("FORGECRUISE_VERIFY_SLOT_ID", None)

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
        with contextlib.ExitStack() as slot_locks:
            return self._execute(request, slot_locks)

    def _execute(
        self, request: VerifyExecutionRequest, slot_locks: contextlib.ExitStack
    ) -> BoundedSubprocessResult:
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

        if _posix_paths_overlap(self._config.workdir, _DOCKER_RUN_META_DIR):
            raise WorkspaceError(
                f"Invalid verify_executor.workdir {self._config.workdir!r}: "
                f"overlaps reserved metadata path {_DOCKER_RUN_META_DIR!r}."
            )
        for cm in self._config.cache_mounts:
            if _posix_paths_overlap(cm.target, _DOCKER_RUN_META_DIR):
                raise WorkspaceError(
                    f"Invalid cache_mounts.target {cm.target!r}: "
                    f"overlaps reserved metadata path {_DOCKER_RUN_META_DIR!r}."
                )
        for ro in self._config.extra_ro_mounts:
            if _posix_paths_overlap(ro.container_path, _DOCKER_RUN_META_DIR):
                raise WorkspaceError(
                    f"Invalid extra_ro_mounts.container_path {ro.container_path!r}: "
                    f"overlaps reserved metadata path {_DOCKER_RUN_META_DIR!r}."
                )

        manifest_bytes: bytes | None = None
        if request.changed_files_manifest is not None:
            if request.changed_files_manifest.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked changed-files manifest path: "
                    f"{request.changed_files_manifest}"
                )
            raw_manifest, manifest_exists, manifest_err = read_bytes_nofollow(
                request.changed_files_manifest
            )
            if manifest_err is not None or not manifest_exists or raw_manifest is None:
                raise WorkspaceError(
                    f"Unable to read changed-files manifest {request.changed_files_manifest}: "
                    f"{manifest_err or 'missing'}"
                )
            manifest_bytes = raw_manifest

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
        resolved_cache_mounts: list[tuple[Path, str]] = []
        per_slot_mounts: list[tuple[VerifyCacheMount, Path, Path]] = []
        verified_slot_id = _validate_verify_slot_id(request.verify_slot_id, required=False)
        for cm in self._config.cache_mounts:
            host_cache_dir = resolve_cache_mount_host_dir(
                cm,
                verify_cache_dir=effective_cache_dir,
                state_dir=effective_state_dir,
                workdir=self._config.workdir,
                create=True,
                slot_id=verified_slot_id,
                project_id=request.project_id,
            )
            resolved_cache_mounts.append((host_cache_dir, cm.target))
            if cm.scope == VerifyCacheMountScope.PER_SLOT:
                assert verified_slot_id is not None
                per_slot_mounts.append(
                    (
                        cm,
                        host_cache_dir,
                        _per_slot_quarantine_marker_path(host_cache_dir.parent, verified_slot_id),
                    )
                )
        resolved_ro_mounts: list[tuple[Path, str]] = [
            (
                validate_extra_ro_mount_host_path(ro, workdir=self._config.workdir),
                ro.container_path,
            )
            for ro in self._config.extra_ro_mounts
        ]

        container_env = self._build_container_env(request)

        # Pre-launch quarantine check for per_slot cache mounts (before image inspect / docker run)
        inspect_timeout = min(self._inspect_timeout_sec, request.remaining_timeout())
        if per_slot_mounts:
            assert verified_slot_id is not None
            # Lock the stable directory inode, not the marker replaced at each launch.
            # Acquire all mounts before inspecting or clearing any previous quarantine.
            for slot_dir in sorted({path for _, path, _ in per_slot_mounts}):
                try:
                    fd = os.open(slot_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    slot_locks.callback(os.close, fd)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise WorkspaceError(f"Verify cache {slot_dir} is already in use.") from exc
                except OSError as exc:
                    raise WorkspaceError(f"Cannot lock verify cache {slot_dir}: {exc}") from exc
            confirmed_absent_containers: set[str] = set()
            docker_cli_env = build_docker_cli_env()
            for cm, _slot_host_dir, marker_path in per_slot_mounts:
                marker_payload, marker_exists, marker_err = _read_slot_quarantine_marker(
                    marker_path, expected_slot_id=verified_slot_id
                )
                if marker_err is not None:
                    raise WorkspaceError(
                        f"Verify cache mount {cm.name!r} slot-{verified_slot_id} has invalid "
                        f"or unsafe quarantine marker {marker_path}: {marker_err}"
                    )
                if not marker_exists or marker_payload is None:
                    continue
                stale_container = str(marker_payload["container_name"])
                if stale_container not in confirmed_absent_containers:
                    try:
                        stale_inspect = _workspace_mod.run_subprocess_bounded(
                            [docker_bin, "inspect", stale_container],
                            env=docker_cli_env,
                            timeout_sec=inspect_timeout,
                            stop_event=request.stop_event,
                            supervise=False,
                        )
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Verify cache mount {cm.name!r} slot-{verified_slot_id} is "
                            f"quarantined for container {stale_container!r} and docker inspect "
                            f"failed ({exc}). Recover with: docker rm -f {stale_container}"
                        ) from exc
                    if stale_inspect.cancelled:
                        return _workspace_mod.BoundedSubprocessResult(
                            returncode=143,
                            stdout="",
                            stderr="",
                            duration_ms=0,
                            timed_out=False,
                            cancelled=True,
                        )
                    if not _is_confirmed_container_absent(stale_inspect):
                        raise WorkspaceError(
                            f"Verify cache mount {cm.name!r} slot-{verified_slot_id} is "
                            f"quarantined because previous container {stale_container!r} is "
                            f"not confirmed absent. Recover with: docker rm -f {stale_container}"
                        )
                    confirmed_absent_containers.add(stale_container)
                try:
                    if marker_path.is_symlink():
                        raise WorkspaceError(
                            f"Refusing to unlink symlinked quarantine marker {marker_path}"
                        )
                    os.unlink(marker_path)
                    fsync_dir(marker_path.parent)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise WorkspaceError(
                        f"Failed to clear stale quarantine marker {marker_path} after "
                        f"confirming container {stale_container!r} is absent: {exc}"
                    ) from exc

        assert self._config.image is not None
        image_id, inspect_err, inspect_cancelled = inspect_docker_image_id(
            docker_bin,
            self._config.image,
            timeout_sec=min(inspect_timeout, request.remaining_timeout()),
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
        manifest_stage_dir: Path | None = None
        staged_manifest_path: Path | None = None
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

            if manifest_bytes is not None:
                manifest_stage_dir = Path(tempfile.mkdtemp(prefix="fc-docker-meta-"))
                os.chmod(manifest_stage_dir, 0o755)
                staged_manifest_path = manifest_stage_dir / "changed-files.json"
                if ":" in str(staged_manifest_path):
                    raise WorkspaceError(
                        "Staged changed-files manifest path cannot contain ':' for Docker mount: "
                        f"{staged_manifest_path}"
                    )
                mf_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                mf_fd = os.open(staged_manifest_path, mf_flags, 0o444)
                try:
                    view = memoryview(manifest_bytes)
                    written = 0
                    while written < len(view):
                        written += os.write(mf_fd, view[written:])
                    os.fsync(mf_fd)
                finally:
                    os.close(mf_fd)
                os.chmod(staged_manifest_path, 0o444)
                os.chmod(manifest_stage_dir, 0o755)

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
            if staged_manifest_path is not None:
                cmd.extend(
                    ["-v", f"{staged_manifest_path}:{DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH}:ro"]
                )
            for host_cache, target in resolved_cache_mounts:
                cmd.extend(["-v", f"{host_cache}:{target}:rw"])
            for host_ro, container_ro in resolved_ro_mounts:
                cmd.extend(["-v", f"{host_ro}:{container_ro}:ro"])

            cmd.extend(["--entrypoint", "", image_id])
            cmd.extend(self._config.entrypoint_prefix)
            cmd.extend([self._config.shell, "-c", request.verify_cmd])

            written_markers: list[Path] = []
            if per_slot_mounts:
                assert verified_slot_id is not None
                marker_bytes = (
                    json.dumps(
                        {
                            "container_name": container_name,
                            "nonce": nonce,
                            "slot_id": verified_slot_id,
                        },
                        sort_keys=True,
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
                try:
                    for _cm, slot_host_dir, marker_path in per_slot_mounts:
                        atomic_write_bytes_nofollow(
                            marker_path,
                            marker_bytes,
                            state_dir=slot_host_dir.parent,
                            file_mode=0o600,
                            sync_dir=True,
                        )
                        written_markers.append(marker_path)
                except (OSError, ValueError) as exc:
                    for prior_marker in written_markers:
                        with contextlib.suppress(OSError):
                            if not prior_marker.is_symlink():
                                os.unlink(prior_marker)
                                fsync_dir(prior_marker.parent)
                    raise WorkspaceError(
                        f"Failed to persist write-ahead quarantine marker for "
                        f"slot-{verified_slot_id}: {exc}"
                    ) from exc

            def _clear_provisional_markers() -> None:
                for marker_path in written_markers:
                    try:
                        if not marker_path.is_symlink():
                            os.unlink(marker_path)
                            fsync_dir(marker_path.parent)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        logger.warning(
                            "Failed to clear provisional quarantine marker %s: %s",
                            marker_path,
                            exc,
                        )

            container_launched = False
            try:
                try:
                    run_timeout = request.remaining_timeout()
                except WorkspaceError:
                    _clear_provisional_markers()
                    raise
                container_launched = True
                res = _workspace_mod.run_subprocess_bounded(
                    cmd,
                    cwd=checkout_real,
                    env=build_docker_cli_env(),
                    timeout_sec=run_timeout,
                    idle_timeout_sec=request.idle_timeout_sec,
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
                    _clear_provisional_markers()
                raise

            # Nonzero docker run exits can come from the client itself, even when
            # the daemon-managed container is still writing to the slot.
            if res.timed_out or res.cancelled or (written_markers and res.returncode != 0):
                cleanup_err = self._confirm_container_cleanup(
                    docker_bin, container_name, nonce=nonce
                )
                if cleanup_err is None:
                    _clear_provisional_markers()
                else:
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
                        timeout_reason=res.timeout_reason,
                    )
            else:
                _clear_provisional_markers()
            return replace(res, runtime_identity=image_id)
        finally:
            if mask_path is not None and mask_path.exists():
                with contextlib.suppress(OSError):
                    os.chmod(mask_path, 0o700 if mask_path.is_dir() else 0o600)
            if staged_manifest_path is not None and staged_manifest_path.exists():
                with contextlib.suppress(OSError):
                    os.chmod(staged_manifest_path, 0o600)
            if manifest_stage_dir is not None:
                shutil.rmtree(manifest_stage_dir, ignore_errors=True)
            shutil.rmtree(ephemeral_dir, ignore_errors=True)


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True iff `a` equals, contains, or is contained inside `b`."""
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def _assert_host_path_excluded_from_container_mounts(
    host_path: Path,
    *,
    container_info: DockerContainerInspectInfo,
    mount_mappings: Sequence[ContainerMountMapping],
    label: str,
) -> None:
    """Fail closed if `host_path` overlaps any live container bind mount or `mount_mappings`."""
    from forgecruise.workspace import WorkspaceError

    if not host_path.is_absolute():
        raise WorkspaceError(f"{label} must be an absolute host path: {host_path}")
    _assert_no_symlink_components(host_path, label=label)
    host_real = host_path.resolve(strict=False)

    for mount in container_info.mounts:
        if mount.mount_type != "bind" and not mount.source.startswith("/"):
            continue
        norm_source = _normalize_mount_posix_abs_path(mount.source)
        if norm_source is None:
            continue
        src_raw = Path(norm_source)
        src_real = src_raw.resolve(strict=False)
        for src_candidate in (src_raw, src_real):
            if _paths_overlap(host_real, src_candidate) or _paths_overlap(host_path, src_candidate):
                raise WorkspaceError(
                    f"{label} ({host_real}) overlaps container bind mount "
                    f"{mount.source!r} -> {mount.destination!r}; refusing to expose Git "
                    "metadata to container."
                )

    for mapping in mount_mappings:
        norm_hp = _normalize_mount_posix_abs_path(mapping.host_prefix)
        if norm_hp is None:
            continue
        hp_raw = Path(norm_hp)
        hp_real = hp_raw.resolve(strict=False)
        for hp_candidate in (hp_raw, hp_real):
            if _paths_overlap(host_real, hp_candidate) or _paths_overlap(host_path, hp_candidate):
                raise WorkspaceError(
                    f"{label} ({host_real}) overlaps configured mount_mappings host_prefix "
                    f"{mapping.host_prefix!r}; refusing to expose Git metadata to container."
                )


def _assert_dir_tree_no_symlinks_or_special(root: Path, *, label: str) -> None:
    """Fail closed if `root` or any descendant is a symlink or non-regular/non-dir entry."""
    from forgecruise.workspace import WorkspaceError

    root_st = os.lstat(root)
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise WorkspaceError(f"{label} must be a non-symlink directory: {root}")
    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        with os.scandir(cur) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                st = os.lstat(entry_path)
                if stat.S_ISLNK(st.st_mode):
                    raise WorkspaceError(f"Refusing symlink inside {label}: {entry_path}")
                if stat.S_ISDIR(st.st_mode):
                    stack.append(entry_path)
                elif not stat.S_ISREG(st.st_mode):
                    raise WorkspaceError(
                        f"Refusing unsupported entry type inside {label}: {entry_path}"
                    )


def _preflight_docker_exec_git_isolation(
    checkout_real: Path,
    *,
    git_entry: Path,
    git_is_dir: bool,
    stash_dir: Path,
    container_info: DockerContainerInspectInfo,
    mount_mappings: Sequence[ContainerMountMapping],
) -> None:
    """Preflight `.git` stash and worktree gitdir/common-dir exclusion before any mutation."""
    from forgecruise.workspace import WorkspaceError

    _assert_host_path_excluded_from_container_mounts(
        stash_dir,
        container_info=container_info,
        mount_mappings=mount_mappings,
        label="docker_exec .git stash directory",
    )

    if git_is_dir:
        _assert_dir_tree_no_symlinks_or_special(git_entry, label="standalone .git directory")
        return

    raw_bytes, exists, read_err = read_bytes_nofollow(git_entry, max_bytes=64 * 1024)
    if read_err is not None or not exists or raw_bytes is None:
        raise WorkspaceError(
            f"Unable to read worktree .git pointer file {git_entry}: {read_err or 'missing'}"
        )
    try:
        raw_text = raw_bytes.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise WorkspaceError(f"Non-UTF-8 worktree .git pointer file {git_entry}: {exc}") from exc
    if not raw_text.startswith("gitdir:"):
        raise WorkspaceError(f"Malformed worktree .git pointer file (missing gitdir:): {git_entry}")
    raw_gitdir = raw_text[len("gitdir:") :].strip()
    if not raw_gitdir or "\n" in raw_gitdir or "\r" in raw_gitdir or "\x00" in raw_gitdir:
        raise WorkspaceError(f"Malformed gitdir target in {git_entry}")

    gitdir_candidate = Path(raw_gitdir)
    if not gitdir_candidate.is_absolute():
        gitdir_candidate = checkout_real / gitdir_candidate
    _assert_no_symlink_components(gitdir_candidate, label="worktree gitdir")
    gitdir_resolved = gitdir_candidate.resolve(strict=False)
    _assert_host_path_excluded_from_container_mounts(
        gitdir_resolved,
        container_info=container_info,
        mount_mappings=mount_mappings,
        label="worktree gitdir",
    )

    common_resolved: Path | None = None
    if gitdir_resolved.is_dir():
        commondir_file = gitdir_resolved / "commondir"
        if commondir_file.is_symlink():
            raise WorkspaceError(
                f"Refusing symlinked commondir file in worktree gitdir: {commondir_file}"
            )
        if commondir_file.exists():
            cd_bytes, cd_exists, cd_err = read_bytes_nofollow(commondir_file, max_bytes=16 * 1024)
            if cd_err is not None or not cd_exists or cd_bytes is None:
                raise WorkspaceError(
                    f"Unable to read worktree commondir {commondir_file}: {cd_err or 'missing'}"
                )
            try:
                cd_text = cd_bytes.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise WorkspaceError(
                    f"Non-UTF-8 worktree commondir {commondir_file}: {exc}"
                ) from exc
            if not cd_text or "\n" in cd_text or "\r" in cd_text or "\x00" in cd_text:
                raise WorkspaceError(f"Malformed commondir target in {commondir_file}")
            cd_path = Path(cd_text)
            if not cd_path.is_absolute():
                cd_path = gitdir_resolved / cd_path
            common_resolved = cd_path.resolve(strict=False)
            _assert_no_symlink_components(common_resolved, label="worktree git-common-dir")
    if common_resolved is None and gitdir_resolved.parent.name == "worktrees":
        common_resolved = gitdir_resolved.parent.parent.resolve(strict=False)

    if common_resolved is not None:
        _assert_host_path_excluded_from_container_mounts(
            common_resolved,
            container_info=container_info,
            mount_mappings=mount_mappings,
            label="worktree git-common-dir",
        )


def _describe_lstat_mode(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    return "special"


def _remove_entry_nofollow(path: Path) -> None:
    """Safely unlink a file/symlink or recursively remove a directory without following links."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        return
    if (stat.S_IMODE(st.st_mode) & 0o700) != 0o700:
        os.chmod(path, stat.S_IMODE(st.st_mode) | 0o700)
    with os.scandir(path) as entries:
        for entry in entries:
            _remove_entry_nofollow(Path(entry.path))
    os.rmdir(path)


def _copy_file_nofollow_verified(src: Path, dst: Path) -> bytes:
    """Copy a regular file with `O_NOFOLLOW`, `fsync`, and read-back verification."""
    from forgecruise.workspace import WorkspaceError

    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    src_fd = os.open(src, read_flags)
    try:
        src_st = os.fstat(src_fd)
        if not stat.S_ISREG(src_st.st_mode):
            raise WorkspaceError(f"Expected regular file while copying {src}")
        src_mode = stat.S_IMODE(src_st.st_mode)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(src_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        payload = b"".join(chunks)
    finally:
        os.close(src_fd)

    write_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    dst_fd = os.open(dst, write_flags, 0o600)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(dst_fd, view[written:])
        os.fsync(dst_fd)
    finally:
        os.close(dst_fd)

    os.chmod(dst, src_mode)
    fsync_dir(dst.parent)

    verified, exists, err = read_bytes_nofollow(dst)
    if err is not None or not exists or verified != payload:
        raise WorkspaceError(
            f"Verified nofollow copy mismatch for {src} -> {dst}: {err or 'content mismatch'}"
        )
    return payload


def _copy_dir_nofollow_verified(src: Path, dst: Path) -> None:
    """Copy a directory tree without following symlinks, verifying every file and directory."""
    from forgecruise.workspace import WorkspaceError

    src_st = os.lstat(src)
    if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISDIR(src_st.st_mode):
        raise WorkspaceError(f"Expected non-symlink directory for verified copy: {src}")

    os.mkdir(dst, 0o700)
    dir_modes: list[tuple[Path, int]] = [(dst, stat.S_IMODE(src_st.st_mode))]
    expected_files: dict[str, str] = {}
    stack: list[tuple[Path, Path]] = [(src, dst)]
    while stack:
        cur_src, cur_dst = stack.pop()
        with os.scandir(cur_src) as entries:
            for entry in entries:
                s_child = Path(entry.path)
                d_child = cur_dst / entry.name
                st = os.lstat(s_child)
                if stat.S_ISLNK(st.st_mode):
                    raise WorkspaceError(f"Refusing symlink during .git copy: {s_child}")
                if stat.S_ISDIR(st.st_mode):
                    os.mkdir(d_child, 0o700)
                    dir_modes.append((d_child, stat.S_IMODE(st.st_mode)))
                    stack.append((s_child, d_child))
                elif stat.S_ISREG(st.st_mode):
                    data = _copy_file_nofollow_verified(s_child, d_child)
                    rel_key = s_child.relative_to(src).as_posix()
                    expected_files[rel_key] = hashlib.sha256(data).hexdigest()
                else:
                    raise WorkspaceError(f"Refusing unsupported entry during .git copy: {s_child}")
        fsync_dir(cur_dst)

    # Verify copied file count and digests match source snapshot.
    actual_files: dict[str, str] = {}
    verify_stack: list[Path] = [dst]
    while verify_stack:
        cur = verify_stack.pop()
        with os.scandir(cur) as entries:
            for entry in entries:
                p = Path(entry.path)
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    raise WorkspaceError(f"Unexpected symlink in staged .git copy: {p}")
                if stat.S_ISDIR(st.st_mode):
                    verify_stack.append(p)
                elif stat.S_ISREG(st.st_mode):
                    read_data, ok, err = read_bytes_nofollow(p)
                    if err is not None or not ok or read_data is None:
                        raise WorkspaceError(f"Failed verifying staged .git copy {p}: {err}")
                    actual_files[p.relative_to(dst).as_posix()] = hashlib.sha256(
                        read_data
                    ).hexdigest()
    if actual_files != expected_files:
        raise WorkspaceError(f"Verified .git directory copy mismatch for {src} -> {dst}")

    for d_path, mode in reversed(dir_modes):
        os.chmod(d_path, mode)
    fsync_dir(dst.parent)


class _GitStashUnlinkError(RuntimeError):
    """Raised when unlinking original `.git` fails after verified `EXDEV` staging into `dst`."""


def _stash_git_entry(src: Path, dst: Path, *, is_dir: bool) -> None:
    """Move `src` -> `dst` atomically, with `EXDEV`-safe verified nofollow copy+fsync fallback."""
    from forgecruise.workspace import WorkspaceError

    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise WorkspaceError(
                f"Failed to stash {src} into unmounted host dir {dst}: {exc}"
            ) from exc

    try:
        if is_dir:
            _copy_dir_nofollow_verified(src, dst)
        else:
            _copy_file_nofollow_verified(src, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            if os.path.lexists(dst):
                _remove_entry_nofollow(dst)
        raise

    try:
        _remove_entry_nofollow(src)
    except BaseException as exc:
        raise _GitStashUnlinkError(
            f"Failed to remove original {src} after staging verified .git backup at {dst}: {exc}"
        ) from exc


def _restore_git_entry(stash_src: Path, checkout_dst: Path, *, is_dir: bool) -> None:
    """Restore stashed `.git` into `checkout_dst`, preserving `stash_src` if restore fails."""
    try:
        os.rename(stash_src, checkout_dst)
        fsync_dir(checkout_dst.parent)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    tmp_dst = checkout_dst.parent / f".git.fc-restore-{secrets.token_hex(8)}"
    try:
        if is_dir:
            _copy_dir_nofollow_verified(stash_src, tmp_dst)
        else:
            _copy_file_nofollow_verified(stash_src, tmp_dst)
        os.rename(tmp_dst, checkout_dst)
        fsync_dir(checkout_dst.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            if os.path.lexists(tmp_dst):
                _remove_entry_nofollow(tmp_dst)
        raise

    with contextlib.suppress(OSError):
        _remove_entry_nofollow(stash_src)


class DockerExecVerifyExecutor:
    """Strictly machine-local, trusted dev-container `docker exec` verification executor."""

    def __init__(
        self,
        config: VerifyExecutorConfig,
        *,
        prepend_worktree_pythonpath: bool = False,
        inspect_timeout_sec: float = _DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC,
        cleanup_timeout_sec: float = _DEFAULT_DOCKER_CLEANUP_TIMEOUT_SEC,
        cleanup_grace_steps: int = _DEFAULT_DOCKER_EXEC_CLEANUP_GRACE_STEPS,
    ) -> None:
        if config.mode != VerifyExecutorMode.DOCKER_EXEC:
            raise ValueError(
                f"DockerExecVerifyExecutor requires mode='docker_exec', got {config.mode.value!r}."
            )
        if not config.container:
            raise ValueError("DockerExecVerifyExecutor requires a non-empty `container`.")
        if not config.mount_mappings:
            raise ValueError("DockerExecVerifyExecutor requires non-empty `mount_mappings`.")
        self._config = config
        self._prepend_worktree_pythonpath = bool(prepend_worktree_pythonpath)
        self._inspect_timeout_sec = max(1.0, float(inspect_timeout_sec))
        self._cleanup_timeout_sec = max(1.0, float(cleanup_timeout_sec))
        self._cleanup_grace_steps = max(1, int(cleanup_grace_steps))

    @property
    def config(self) -> VerifyExecutorConfig:
        """Return the active `VerifyExecutorConfig`."""
        return self._config

    @property
    def mode(self) -> VerifyExecutorMode:
        return VerifyExecutorMode.DOCKER_EXEC

    @property
    def requires_clean_detached_checkout(self) -> bool:
        return True

    def config_fingerprint(self) -> str:
        return verify_executor_config_fingerprint(self._config)

    def runtime_identity(self) -> str | None:
        """Long-running dev containers are mutable; never claim an immutable runtime identity."""
        return None

    def allows_same_host_reuse(self) -> bool:
        return False

    def allows_cross_host_reuse(self) -> bool:
        return False

    def _build_container_env(
        self,
        request: VerifyExecutionRequest,
        *,
        container_workdir: str,
        exec_nonce: str,
        changed_files_manifest_path: str | None = None,
    ) -> dict[str, str]:
        """Translate sanitized host verify env into container-safe `docker exec` env pairs."""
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

        translated["FORGECRUISE_WORKTREE_DIR"] = container_workdir
        translated["FORGECRUISE_VERIFY_EXECUTOR"] = VerifyExecutorMode.DOCKER_EXEC.value
        translated["FORGECRUISE_EXEC_NONCE"] = exec_nonce
        if request.project_id and "FORGECRUISE_PROJECT_ID" not in translated:
            _validate_env_file_entry("FORGECRUISE_PROJECT_ID", request.project_id)
            translated["FORGECRUISE_PROJECT_ID"] = request.project_id

        translated.pop("FORGECRUISE_REPO_DIR", None)
        translated.pop("FORGECRUISE_STATE_DIR", None)
        if changed_files_manifest_path is not None:
            _validate_env_file_entry("FORGECRUISE_CHANGED_FILES_FILE", changed_files_manifest_path)
            translated["FORGECRUISE_CHANGED_FILES_FILE"] = changed_files_manifest_path
        else:
            translated.pop("FORGECRUISE_CHANGED_FILES_FILE", None)

        slot_id = _validate_verify_slot_id(request.verify_slot_id, required=False)
        if slot_id is not None:
            translated["FORGECRUISE_VERIFY_SLOT_ID"] = str(slot_id)
        else:
            translated.pop("FORGECRUISE_VERIFY_SLOT_ID", None)

        translated["GIT_TERMINAL_PROMPT"] = "0"
        translated["GIT_NO_REPLACE_OBJECTS"] = "1"
        translated["GIT_CONFIG_GLOBAL"] = "/dev/null"
        translated["GIT_CONFIG_NOSYSTEM"] = "1"
        translated.setdefault("LANG", "C.UTF-8")

        prepend_pp = (
            request.prepend_worktree_pythonpath
            if request.prepend_worktree_pythonpath is not None
            else self._prepend_worktree_pythonpath
        )
        if prepend_pp:
            translated["PYTHONPATH"] = container_workdir

        for k, v in translated.items():
            _validate_env_file_entry(k, v)
        return translated

    def _confirm_in_container_cleanup(
        self,
        docker_bin: str,
        *,
        container: str,
        effective_user: str,
        nonce: str,
        marker_dir: str,
    ) -> str | None:
        """Run bounded in-container process-group cleanup (`TERM` -> `KILL` -> confirm absent).

        Returns `None` iff cleanup confirmed zero remaining processes in the recorded process
        group and removed `marker_dir`; otherwise logs a warning and returns an explicit
        non-silent diagnostic string.
        """
        from forgecruise import workspace as _workspace_mod

        cleanup_cmd = [
            docker_bin,
            "exec",
            "-u",
            effective_user,
            container,
            "/bin/sh",
            "-c",
            _DOCKER_EXEC_CLEANUP_SCRIPT,
            "fc-exec-cleanup",
            nonce,
            marker_dir,
            str(self._cleanup_grace_steps),
        ]
        try:
            res = _workspace_mod.run_subprocess_bounded(
                cleanup_cmd,
                env=build_docker_cli_env(),
                timeout_sec=self._cleanup_timeout_sec,
                stop_event=None,
                supervise=False,
            )
        except OSError as exc:
            diag = (
                f"Docker exec process-group cleanup unconfirmed in container {container!r} "
                f"(nonce={nonce}): cleanup command failed to execute ({exc})"
            )
            logger.warning("%s", diag)
            return diag

        if (
            not res.timed_out
            and not res.cancelled
            and res.returncode == 0
            and "FC_CLEANUP_OK" in res.stdout
        ):
            return None

        if res.timed_out:
            reason = f"cleanup docker exec timed out after {self._cleanup_timeout_sec}s"
        else:
            detail = (res.stdout.strip() + "\n" + res.stderr.strip()).strip()
            reason = f"cleanup exited {res.returncode} without termination confirmation" + (
                f" ({detail})" if detail else ""
            )

        diag = (
            f"Docker exec process-group cleanup unconfirmed in container {container!r} "
            f"(nonce={nonce}): {reason}"
        )
        logger.warning("%s", diag)
        return diag

    def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
        """Execute `request.verify_cmd` inside a verified live container via supervised `exec`."""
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
        _assert_no_symlink_components(request.checkout_path, label="verification checkout path")
        try:
            checkout_real = request.checkout_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Verification checkout path unavailable ({request.checkout_path}): {exc}"
            ) from exc
        if not checkout_real.is_dir():
            raise WorkspaceError(f"Verification checkout path is not a directory: {checkout_real}")

        git_entry = checkout_real / ".git"
        if git_entry.is_symlink():
            raise WorkspaceError(f"Refusing symlinked .git entry in checkout: {git_entry}")
        if not git_entry.exists():
            raise WorkspaceError(
                f"Docker exec verification requires a Git checkout containing .git: {checkout_real}"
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

        assert self._config.container is not None
        inspect_timeout = min(self._inspect_timeout_sec, request.remaining_timeout())
        container_info, inspect_err, inspect_cancelled = inspect_docker_container(
            docker_bin,
            self._config.container,
            timeout_sec=min(inspect_timeout, request.remaining_timeout()),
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
        if container_info is None:
            raise WorkspaceError(
                f"Configured docker_exec container {self._config.container!r} could not be "
                f"inspected: {inspect_err}"
            )
        container_id = container_info.container_id
        if not container_id or not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise WorkspaceError("docker_exec requires a full inspected container ID")
        state_err = validate_live_container_state(container_info)
        if state_err is not None:
            raise WorkspaceError(state_err)

        _, container_workdir, _ = resolve_verified_docker_exec_workdir(
            checkout_real,
            mount_mappings=self._config.mount_mappings,
            container_info=container_info,
            must_exist=True,
        )

        manifest_bytes: bytes | None = None
        manifest_parent_candidate: Path | None = None
        if request.changed_files_manifest is not None:
            if request.changed_files_manifest.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked changed-files manifest path: "
                    f"{request.changed_files_manifest}"
                )
            raw_manifest, manifest_exists, manifest_err = read_bytes_nofollow(
                request.changed_files_manifest
            )
            if manifest_err is not None or not manifest_exists or raw_manifest is None:
                raise WorkspaceError(
                    f"Unable to read changed-files manifest {request.changed_files_manifest}: "
                    f"{manifest_err or 'missing'}"
                )
            manifest_bytes = raw_manifest
            manifest_parent_candidate = (
                request.verify_scratch_root
                if request.verify_scratch_root is not None
                else checkout_real.parent
            )
            resolve_verified_docker_exec_workdir(
                manifest_parent_candidate,
                mount_mappings=self._config.mount_mappings,
                container_info=container_info,
                must_exist=False,
            )

        nonce = secrets.token_hex(12)
        marker_dir = f"/tmp/fc-exec-{nonce}"
        effective_user = self._config.user or f"{os.getuid()}:{os.getgid()}"

        ephemeral_dir = Path(tempfile.mkdtemp(prefix="fc-docker-exec-"))
        env_file = ephemeral_dir / "verify.env"
        stash_dir = ephemeral_dir / "git-stash"
        stash_path = stash_dir / ".git"
        staged_meta_dir: Path | None = None
        git_stashed = False
        exec_launched = False
        preserve_stash = False
        cleanup_err: str | None = None
        tamper_err: str | None = None
        restore_err: str | None = None
        exec_res: BoundedSubprocessResult | None = None
        exec_exc: BaseException | None = None
        pinned_checkout_id: tuple[int, int] | None = None

        try:
            os.chmod(ephemeral_dir, 0o700)
            stash_dir.mkdir(mode=0o700)
            os.chmod(stash_dir, 0o700)

            _preflight_docker_exec_git_isolation(
                checkout_real,
                git_entry=git_entry,
                git_is_dir=git_is_dir,
                stash_dir=stash_dir,
                container_info=container_info,
                mount_mappings=self._config.mount_mappings,
            )

            container_manifest_path: str | None = None
            if manifest_bytes is not None:
                assert manifest_parent_candidate is not None
                manifest_parent_candidate.mkdir(parents=True, exist_ok=True)
                parent_real, _, _ = resolve_verified_docker_exec_workdir(
                    manifest_parent_candidate,
                    mount_mappings=self._config.mount_mappings,
                    container_info=container_info,
                    must_exist=True,
                )
                staged_meta_dir = parent_real / f"fc-meta-{nonce}"
                os.mkdir(staged_meta_dir, 0o755)
                os.chmod(staged_meta_dir, 0o755)
                staged_meta_real, container_meta_dir, _ = resolve_verified_docker_exec_workdir(
                    staged_meta_dir,
                    mount_mappings=self._config.mount_mappings,
                    container_info=container_info,
                    must_exist=True,
                )
                staged_meta_file = staged_meta_real / "changed-files.json"
                mf_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                mf_fd = os.open(staged_meta_file, mf_flags, 0o444)
                try:
                    view = memoryview(manifest_bytes)
                    written = 0
                    while written < len(view):
                        written += os.write(mf_fd, view[written:])
                    os.fsync(mf_fd)
                finally:
                    os.close(mf_fd)
                os.chmod(staged_meta_file, 0o444)
                os.chmod(staged_meta_real, 0o755)
                container_manifest_path = _join_posix_rel(
                    container_meta_dir, Path("changed-files.json")
                )

            container_env = self._build_container_env(
                request,
                container_workdir=container_workdir,
                exec_nonce=nonce,
                changed_files_manifest_path=container_manifest_path,
            )

            try:
                checkout_lstat = os.lstat(checkout_real)
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to stat verification checkout {checkout_real}: {exc}"
                ) from exc
            if stat.S_ISLNK(checkout_lstat.st_mode) or not stat.S_ISDIR(checkout_lstat.st_mode):
                raise WorkspaceError(
                    f"Verification checkout path is not a regular directory: {checkout_real}"
                )
            pinned_checkout_id = (checkout_lstat.st_dev, checkout_lstat.st_ino)

            env_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            env_fd = os.open(env_file, env_flags, 0o600)
            try:
                lines = "".join(f"{k}={v}\n" for k, v in sorted(container_env.items()))
                os.write(env_fd, lines.encode("utf-8"))
            finally:
                os.close(env_fd)
            os.chmod(env_file, 0o600)

            try:
                _stash_git_entry(git_entry, stash_path, is_dir=git_is_dir)
            except _GitStashUnlinkError as exc:
                preserve_stash = True
                logger.warning(
                    "Preserving verified host .git backup at %s after partial unlink failure "
                    "on %s: %s",
                    stash_path,
                    git_entry,
                    exc,
                )
                raise WorkspaceError(str(exc)) from exc
            git_stashed = True
            if os.path.lexists(git_entry):
                raise WorkspaceError(
                    f"Refusing docker_exec: .git entry still present at {git_entry} after stashing."
                )

            cmd: list[str] = [
                docker_bin,
                "exec",
                "-w",
                container_workdir,
                "-u",
                effective_user,
                "--env-file",
                str(env_file),
                container_id,
                "/bin/sh",
                "-c",
                _DOCKER_EXEC_OUTER_SCRIPT,
                "fc-exec-outer",
                nonce,
                marker_dir,
                _DOCKER_EXEC_INNER_SCRIPT,
                _DOCKER_EXEC_PY_SETSID,
                *self._config.entrypoint_prefix,
                self._config.shell,
                "-c",
                request.verify_cmd,
            ]

            try:
                run_timeout = request.remaining_timeout()
                exec_launched = True
                exec_res = _workspace_mod.run_subprocess_bounded(
                    cmd,
                    cwd=checkout_real,
                    env=build_docker_cli_env(),
                    timeout_sec=run_timeout,
                    idle_timeout_sec=request.idle_timeout_sec,
                    stop_event=request.stop_event,
                    supervise=False,
                )
            except BaseException as exc:
                exec_exc = exc
        finally:
            if exec_launched:
                cleanup_err = self._confirm_in_container_cleanup(
                    docker_bin,
                    container=container_id,
                    effective_user=effective_user,
                    nonce=nonce,
                    marker_dir=marker_dir,
                )

            if git_stashed:
                if cleanup_err is not None:
                    preserve_stash = True
                    logger.warning(
                        "Preserving stashed host .git at %s because container cleanup was "
                        "unconfirmed for %s",
                        stash_path,
                        checkout_real,
                    )
                else:
                    identity_ok = False
                    try:
                        _assert_no_symlink_components(
                            checkout_real, label="verification checkout path"
                        )
                        cur_checkout_st = os.lstat(checkout_real)
                        identity_ok = (
                            not stat.S_ISLNK(cur_checkout_st.st_mode)
                            and stat.S_ISDIR(cur_checkout_st.st_mode)
                            and pinned_checkout_id is not None
                            and (cur_checkout_st.st_dev, cur_checkout_st.st_ino)
                            == pinned_checkout_id
                        )
                    except (OSError, WorkspaceError) as exc:
                        tamper_err = (
                            f"Docker exec verification checkout identity check failed for "
                            f"{checkout_real} ({exc}); preserving host .git at {stash_path}."
                        )
                        preserve_stash = True
                    else:
                        if not identity_ok:
                            tamper_err = (
                                f"Docker exec verification checkout identity changed or was "
                                f"swapped during execution ({checkout_real}); preserving host "
                                f".git at {stash_path}."
                            )
                            preserve_stash = True

                    if not preserve_stash:
                        tamper_st: os.stat_result | None = None
                        try:
                            tamper_st = os.lstat(git_entry)
                        except FileNotFoundError:
                            tamper_st = None
                        except OSError as exc:
                            restore_err = (
                                f"Unable to inspect {git_entry} before .git restore "
                                f"(preserved at {stash_path}): {exc}"
                            )
                            preserve_stash = True
                            tamper_st = None

                        if not preserve_stash and tamper_st is not None:
                            entry_kind = _describe_lstat_mode(tamper_st.st_mode)
                            tamper_err = (
                                f"Docker exec verification detected container-created .git "
                                f"{entry_kind} tamper at {git_entry}; refusing verification result."
                            )
                            try:
                                _remove_entry_nofollow(git_entry)
                            except OSError as exc:
                                restore_err = (
                                    f"Failed to remove container-created .git entry {git_entry} "
                                    f"before restore (preserved at {stash_path}): {exc}"
                                )
                                preserve_stash = True

                    if not preserve_stash:
                        try:
                            _restore_git_entry(stash_path, git_entry, is_dir=git_is_dir)
                        except BaseException as exc:
                            restore_err = (
                                f"Failed to restore stashed host .git into {checkout_real} "
                                f"(preserved at {stash_path}): {exc}"
                            )
                            preserve_stash = True
                            logger.warning("%s", restore_err)

            with contextlib.suppress(OSError):
                if staged_meta_dir is not None and os.path.lexists(staged_meta_dir):
                    _remove_entry_nofollow(staged_meta_dir)
            with contextlib.suppress(OSError):
                if os.path.lexists(env_file):
                    os.unlink(env_file)
            if not preserve_stash:
                shutil.rmtree(ephemeral_dir, ignore_errors=True)

        diagnostics: list[str] = []
        if cleanup_err is not None:
            if preserve_stash:
                diagnostics.append(f"{cleanup_err} (preserved stashed host .git at {stash_path})")
            else:
                diagnostics.append(cleanup_err)
        if tamper_err is not None:
            diagnostics.append(tamper_err)
        if restore_err is not None:
            diagnostics.append(restore_err)

        if exec_exc is not None:
            if diagnostics:
                raise WorkspaceError(
                    f"Docker exec verification interrupted ({exec_exc}) and "
                    + "; ".join(diagnostics)
                ) from exec_exc
            raise exec_exc

        assert exec_res is not None
        if diagnostics:
            diag_block = "\n".join(diagnostics)
            merged_stderr = (
                f"{exec_res.stderr.rstrip()}\n{diag_block}"
                if exec_res.stderr.strip()
                else diag_block
            )
            return _workspace_mod.BoundedSubprocessResult(
                returncode=exec_res.returncode if exec_res.returncode != 0 else 1,
                stdout=exec_res.stdout,
                stderr=merged_stderr,
                duration_ms=exec_res.duration_ms,
                timed_out=exec_res.timed_out,
                cancelled=exec_res.cancelled,
                non_retryable=True,
                timeout_reason=exec_res.timeout_reason,
            )
        return exec_res


class ReplayIsolationError(RuntimeError):
    """Raised fail-closed before invocation when a replay executor lacks required isolation."""


@dataclass(frozen=True)
class ReplayIsolationQualification:
    """Verified isolation capability snapshot for an independent research replay executor."""

    isolation_mode: ResearchIsolationMode
    executor_mode: VerifyExecutorMode
    image: str | None = None
    network: str | None = None
    read_only_rootfs: bool = False


_REPLAY_CREDENTIAL_PATTERNS: tuple[str, ...] = (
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
    "SSH_*",
    "FORGECRUISE_GITHUB_APP_*",
)


def strip_host_credentials_for_replay_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of `env` stripped of host credentials, tokens, keys, and SSH sockets."""
    cleaned: dict[str, str] = {}
    for key, value in env.items():
        upper = key.upper()
        if key in SENSITIVE_ENV_KEYS or upper in SENSITIVE_ENV_KEYS:
            continue
        if any(fnmatch.fnmatchcase(upper, pat) for pat in _REPLAY_CREDENTIAL_PATTERNS):
            continue
        cleaned[key] = value
    return cleaned


def qualify_research_replay_executor(
    executor: VerifyExecutor,
    *,
    require_isolated: bool = True,
    search_isolation: ResearchIsolationMode | None = None,
) -> ReplayIsolationQualification:
    """Pre-invocation isolation gate for independent research replay executors.

    Rules:
    - Never silently downgrade replay to a host shell when search ran in `isolated_container`
      or when `require_isolated=True`.
    - Reject `HostVerifyExecutor` and `DockerExecVerifyExecutor` fail-closed before invocation
      whenever isolated replay is required.
    - For `DockerRunVerifyExecutor`, reject any inherited `extra_ro_mounts` or shared
      `cache_mounts`, and require `@sha256:` digest-pinned image, `--network none`,
      `--read-only` rootfs, and `requires_clean_detached_checkout=True`.
    """
    must_isolate = bool(require_isolated) or (
        search_isolation == ResearchIsolationMode.ISOLATED_CONTAINER
    )

    if isinstance(executor, HostVerifyExecutor) or executor.mode == VerifyExecutorMode.HOST:
        if must_isolate:
            raise ReplayIsolationError(
                "Refusing research replay before invocation: HostVerifyExecutor shares the host "
                "OS UID and cannot satisfy isolated replay requirements "
                f"(require_isolated={require_isolated}, search_isolation="
                f"{search_isolation.value if search_isolation else None!r})."
            )
        return ReplayIsolationQualification(
            isolation_mode=ResearchIsolationMode.TRUSTED_LOCAL,
            executor_mode=VerifyExecutorMode.HOST,
        )

    if (
        isinstance(executor, DockerExecVerifyExecutor)
        or executor.mode == VerifyExecutorMode.DOCKER_EXEC
    ):
        raise ReplayIsolationError(
            "Refusing research replay before invocation: DockerExecVerifyExecutor shares a "
            "mutable local dev container and cannot provide isolated zero-reuse replay."
        )

    if (
        isinstance(executor, DockerRunVerifyExecutor)
        or executor.mode == VerifyExecutorMode.DOCKER_RUN
    ):
        cfg = getattr(executor, "config", None)
        if not isinstance(cfg, VerifyExecutorConfig):
            raise ReplayIsolationError(
                "Refusing research replay before invocation: docker_run executor does not expose "
                "a verifiable VerifyExecutorConfig."
            )
        if cfg.extra_ro_mounts:
            raise ReplayIsolationError(
                "Refusing research replay before invocation: DockerRunVerifyExecutor carries "
                "inherited extra_ro_mounts, which are forbidden for isolated research replay."
            )
        if cfg.cache_mounts:
            raise ReplayIsolationError(
                "Refusing research replay before invocation: DockerRunVerifyExecutor carries "
                "shared cache_mounts, which are forbidden for zero-reuse research replay."
            )
        if not is_digest_pinned_image(cfg.image):
            raise ReplayIsolationError(
                "Refusing research replay before invocation: DockerRunVerifyExecutor image "
                f"{cfg.image!r} must be pinned by '@sha256:<64-hex>' digest."
            )
        if cfg.network != "none":
            raise ReplayIsolationError(
                "Refusing research replay before invocation: DockerRunVerifyExecutor requires "
                f"network='none', got {cfg.network!r}."
            )
        if not cfg.read_only_rootfs:
            raise ReplayIsolationError(
                "Refusing research replay before invocation: DockerRunVerifyExecutor requires "
                "read_only_rootfs=True."
            )
        if not executor.requires_clean_detached_checkout:
            raise ReplayIsolationError(
                "Refusing research replay before invocation: replay executor must require "
                "clean detached checkouts."
            )
        return ReplayIsolationQualification(
            isolation_mode=ResearchIsolationMode.ISOLATED_CONTAINER,
            executor_mode=VerifyExecutorMode.DOCKER_RUN,
            image=cfg.image,
            network=cfg.network,
            read_only_rootfs=cfg.read_only_rootfs,
        )

    raise ReplayIsolationError(
        f"Refusing research replay before invocation: unrecognized executor mode {executor.mode!r}."
    )


__all__ = [
    "DOCKER_RUN_CHANGED_FILES_MANIFEST_PATH",
    "DockerContainerInspectInfo",
    "DockerContainerMount",
    "DockerExecVerifyExecutor",
    "DockerRunVerifyExecutor",
    "HostVerifyExecutor",
    "ReplayIsolationError",
    "ReplayIsolationQualification",
    "VerifyExecutionRequest",
    "VerifyExecutor",
    "build_docker_cli_env",
    "config_allows_cross_host_reuse",
    "config_allows_same_host_reuse",
    "inspect_docker_container",
    "inspect_docker_image_id",
    "is_digest_pinned_image",
    "probe_docker_daemon_version",
    "qualify_research_replay_executor",
    "resolve_cache_mount_base",
    "resolve_cache_mount_host_dir",
    "resolve_docker_bin",
    "resolve_verified_docker_exec_workdir",
    "strip_host_credentials_for_replay_env",
    "validate_extra_ro_mount_host_path",
    "validate_live_container_state",
    "verify_container_mount_mapping",
    "verify_executor_config_fingerprint",
]
