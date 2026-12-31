"""Bounded subprocess execution, hardened Git invocation, environment sanitization, and locks."""

from __future__ import annotations

import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from forgecruise.config import (
    SENSITIVE_ENV_KEYS as SENSITIVE_ENV_KEYS,
)
from forgecruise.config import (
    VERIFY_ENV_ALLOWED_KEYS,
    VERIFY_ENV_CASE_PAIRS,
    VERIFY_PROXY_ENV_KEYS,
    validate_verify_cache_dir,
    validate_verify_env_allowlist,
    validate_verify_env_passthrough,
    validate_verify_env_passthrough_value,
    validate_verify_env_value,
    validate_verify_proxy_url,
)

SAFE_ENV_WHITELIST: frozenset[str] = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "PATH",
        "PYTHONPATH",
        "SYSTEMROOT",
        "TEMP",
        "TERM",
        "TMP",
        "TMPDIR",
        "USER",
        "VIRTUAL_ENV",
    }
)

_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")


class WorkspaceError(RuntimeError):
    """Raised when Git worktree management or verification setup fails."""


@dataclass(frozen=True)
class BoundedSubprocessResult:
    """Outcome of a process-group bounded subprocess execution."""

    returncode: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    cancelled: bool = False
    non_retryable: bool = False
    runtime_identity: str | None = None
    timeout_reason: Literal["idle", "ceiling"] | None = None
    cancellation_confirmed: bool = False


class GitRepoLocks:
    """Two-tier reentrant lock registry synchronizing shared Git repository mutations.

    Global lock ordering (must be strictly observed across all callers):
        ``merge_branch(target_branch)`` -> ``git_admin()`` -> ``spec_store`` -> ``runtime_store``

    - ``merge_branch(target_branch)`` serializes merges targeting the same branch while
      allowing merges targeting different branches to proceed concurrently.
    - ``git_admin()`` serializes short shared ``.git`` metadata operations such as
      ``worktree add/remove/prune``, ``git fetch``, ``git branch``, and ``update-ref``.
    """

    def __init__(self) -> None:
        self._admin_lock = threading.RLock()
        self._branch_registry_lock = threading.Lock()
        self._branch_locks: dict[str, threading.RLock] = {}

    def _get_branch_lock(self, target_branch: str) -> threading.RLock:
        key = target_branch.strip()
        with self._branch_registry_lock:
            lock = self._branch_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._branch_locks[key] = lock
            return lock

    @contextmanager
    def git_admin(self, *, blocking: bool = True) -> Iterator[None]:
        """Acquire the reentrant lock guarding shared `.git` metadata operations."""
        if not self._admin_lock.acquire(blocking=blocking):
            raise WorkspaceError("Git administration lock is busy")
        try:
            yield
        finally:
            self._admin_lock.release()

    @contextmanager
    def merge_branch(self, target_branch: str) -> Iterator[None]:
        """Acquire the per-branch reentrant lock for merges targeting `target_branch`."""
        branch_lock = self._get_branch_lock(target_branch)
        with branch_lock:
            yield


class _CombinedStopEvent(threading.Event):
    """Read-only `threading.Event` view set when ANY underlying stop event is set."""

    def __init__(self, events: tuple[threading.Event, ...]) -> None:
        super().__init__()
        self._events = events

    def is_set(self) -> bool:
        return super().is_set() or any(ev.is_set() for ev in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        # Child events cannot notify this view's condition directly.
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            remaining = 0.05 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            super().wait(min(0.05, remaining))
        return True


def combine_stop_events(*events: threading.Event | None) -> threading.Event | None:
    """Combine zero or more optional stop events without mutating any shared event."""
    active = tuple(ev for ev in events if ev is not None)
    if not active:
        return None
    if len(active) == 1:
        return active[0]
    return _CombinedStopEvent(active)


def resolve_subprocess_stop_event(
    stop_event: threading.Event | None,
) -> threading.Event | None:
    """Extract the immediate hard-cancel event if `stop_event` distinguishes graceful/immediate."""
    if stop_event is None:
        return None
    immediate = getattr(stop_event, "immediate", None)
    if isinstance(immediate, threading.Event):
        return immediate
    return stop_event


def _acquire_semaphore_cancellable(
    sem: threading.Semaphore | None,
    *,
    stop_event: threading.Event | None,
    deadline: float | None,
) -> Literal["acquired", "cancelled", "timed_out"]:
    """Acquire `sem` cancellably under `stop_event` and monotonic `deadline`."""
    if sem is None:
        if stop_event is not None and stop_event.is_set():
            return "cancelled"
        if deadline is not None and time.monotonic() >= deadline:
            return "timed_out"
        return "acquired"
    while True:
        if stop_event is not None and stop_event.is_set():
            return "cancelled"
        wait = 0.05
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timed_out"
            wait = min(wait, remaining)
        if sem.acquire(blocking=True, timeout=wait):
            if stop_event is not None and stop_event.is_set():
                sem.release()
                return "cancelled"
            return "acquired"


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def _terminate_process_group(
    proc: subprocess.Popen[bytes],
    pgid: int,
    *,
    grace_sec: float = 0.5,
) -> bool:
    """Return whether the leader exited normally and the process group is gone."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)

    deadline = time.monotonic() + max(0.0, grace_sec)
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.02)

    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)

    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        with suppress(OSError):
            proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            return False

    # _supervise forwards the child's status (including 143) after reaping.
    # A negative status means the supervisor itself was signalled. Status 1
    # is ambiguous because an uncaught Python exception also exits with 1.
    if proc.returncode is None or proc.returncode < 0 or proc.returncode == 1:
        return False
    try:
        return not _group_alive(pgid)
    except PermissionError:
        return False


def _split_lf_lines(text: str) -> list[str]:
    """Split `text` strictly on LF (`\\n`), preserving trailing `\\n` on each line.

    Unlike `str.splitlines(keepends=True)`, never splits on `\\r`, `\\x0b`, `\\x0c`,
    `\\x85`, `\\u2028`, or `\\u2029`, preventing diff-header smuggling across lines.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _split_nul_paths(raw: str) -> list[str]:
    """Split a NUL-delimited Git path listing into non-empty path entries."""
    return [item for item in raw.split("\x00") if item]


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate `text` cleanly to at most `max_bytes` UTF-8 bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 3:
        return encoded[: max(0, max_bytes)].decode("utf-8", errors="ignore"), True
    clipped = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return f"{clipped}...", True


def _validate_pinned_rev(rev: str, *, label: str) -> str:
    """Validate a single pinned Git revision/ref string fail-closed."""
    cleaned = rev.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or "\x00" in cleaned
        or any(ch.isspace() for ch in cleaned)
    ):
        raise WorkspaceError(f"Invalid {label}: {rev!r}")
    return cleaned


def _make_scratch_tree_writable(root: Path) -> None:
    """Safely add owner write/traverse bits inside an ephemeral scratch dir without following links.

    Ensures container-created read-only files/directories (e.g. `0444`/`0555`) never break
    retry `git clean -ffdx` or disposable `_verification_checkout` teardown.
    """
    try:
        root_st = os.lstat(root)
    except OSError:
        return
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            st = os.lstat(current)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue
        if stat.S_ISDIR(st.st_mode):
            desired = stat.S_IMODE(st.st_mode) | 0o700
            if desired != stat.S_IMODE(st.st_mode):
                with suppress(OSError):
                    os.chmod(current, desired)
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            entry_path = Path(entry.path)
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry_path)
                            elif entry.is_file(follow_symlinks=False):
                                file_st = entry.stat(follow_symlinks=False)
                                file_desired = stat.S_IMODE(file_st.st_mode) | 0o600
                                if file_desired != stat.S_IMODE(file_st.st_mode):
                                    with suppress(OSError):
                                        os.chmod(entry_path, file_desired)
                        except OSError:
                            continue
            except OSError:
                continue


def run_subprocess_bounded(
    cmd: list[str] | tuple[str, ...],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout_sec: float | None = None,
    idle_timeout_sec: float | None = None,
    stop_event: threading.Event | None = None,
    stdin_text: str | None = None,
    grace_sec: float = 0.5,
    filesystem_io: bool = False,
    preserve_newlines: bool = False,
    supervise: bool = True,
    max_output_bytes: int | None = None,
) -> BoundedSubprocessResult:
    """Run in a new process group, bounding pipe waits even for detached descendants."""
    if stop_event is not None and stop_event.is_set():
        return BoundedSubprocessResult(
            returncode=143, stdout="", stderr="", duration_ms=0, timed_out=False, cancelled=True
        )
    payload = os.fsencode(stdin_text or "") if filesystem_io else (stdin_text or "").encode()
    start = time.monotonic()
    deadline = (start + timeout_sec) if timeout_sec is not None else None
    effective_idle = (
        float(idle_timeout_sec) if idle_timeout_sec is not None and idle_timeout_sec > 0 else None
    )
    last_activity = start
    argv = list(cmd)
    supervised = supervise and sys.platform == "linux"
    if supervised:
        supervise_script = Path(__file__).resolve().parent.parent / "_supervise.py"
        argv = [sys.executable, "-I", "-S", str(supervise_script), *argv]
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    stdout = bytearray()
    stderr = bytearray()
    offset = 0
    timed_out = cancelled = cancellation_confirmed = False
    timeout_reason: Literal["idle", "ceiling"] | None = None
    drain_deadline: float | None = None
    try:
        with selectors.DefaultSelector() as selector:
            for stream, buffer in ((proc.stdout, stdout), (proc.stderr, stderr)):
                assert stream is not None
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, buffer)
            if proc.stdin is not None:
                if payload:
                    os.set_blocking(proc.stdin.fileno(), False)
                    selector.register(proc.stdin, selectors.EVENT_WRITE)
                else:
                    proc.stdin.close()

            while True:
                now = time.monotonic()
                if stop_event is not None and stop_event.is_set():
                    cancelled = True
                    break
                if proc.poll() is not None:
                    if not selector.get_map():
                        break
                    # A background descendant may still hold a pipe after the leader exits.
                    if drain_deadline is None:
                        drain_deadline = now + 0.5
                    if now >= drain_deadline:
                        _terminate_process_group(proc, proc.pid, grace_sec=min(0.2, grace_sec))
                        break
                if deadline is not None and now >= deadline:
                    timed_out = True
                    timeout_reason = "ceiling"
                    break
                idle_deadline = (
                    (last_activity + effective_idle) if effective_idle is not None else None
                )
                if idle_deadline is not None and now >= idle_deadline:
                    timed_out = True
                    timeout_reason = "idle"
                    break
                wait = 0.05
                for limit in (deadline, idle_deadline, drain_deadline):
                    if limit is not None:
                        wait = min(wait, max(0.0, limit - now))
                if not selector.get_map():
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=wait)
                    continue
                for key, events in selector.select(wait):
                    try:
                        if events & selectors.EVENT_WRITE:
                            offset += os.write(key.fd, payload[offset : offset + 16384])
                            if offset < len(payload):
                                continue
                        else:
                            chunk = os.read(key.fd, 65536)
                            if chunk:
                                if max_output_bytes is not None and (
                                    len(stdout) + len(stderr) + len(chunk) > max_output_bytes
                                ):
                                    raise WorkspaceError(
                                        f"Subprocess output exceeded {max_output_bytes} bytes"
                                    )
                                key.data.extend(chunk)
                                last_activity = time.monotonic()
                                continue
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pass
                    selector.unregister(key.fd)
                    if events & selectors.EVENT_WRITE:
                        assert proc.stdin is not None
                        proc.stdin.close()
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        if timed_out or cancelled or proc.poll() is None or _group_alive(proc.pid):
            reaped = _terminate_process_group(proc, proc.pid, grace_sec=grace_sec)
            # Only the Linux supervisor waits until it has no children left.
            cancellation_confirmed = supervised and reaped

    def decode_text(data: bytearray, *, keep_newlines: bool = False) -> str:
        decoded = data.decode("utf-8", errors="replace")
        if keep_newlines:
            return decoded
        return decoded.replace("\r\n", "\n").replace("\r", "\n")

    elapsed_ms = int((time.monotonic() - start) * 1000)
    if timed_out:
        returncode = 124
    elif cancelled:
        returncode = 143
    else:
        returncode = proc.returncode if proc.returncode is not None else 1

    return BoundedSubprocessResult(
        returncode=returncode,
        stdout=(
            os.fsdecode(bytes(stdout))
            if filesystem_io
            else decode_text(stdout, keep_newlines=preserve_newlines)
        ),
        stderr=decode_text(stderr),
        duration_ms=elapsed_ms,
        timed_out=timed_out,
        cancelled=cancelled,
        timeout_reason=timeout_reason,
        cancellation_confirmed=cancellation_confirmed,
    )


def resolve_verify_passthrough_env(
    source: Mapping[str, str],
    *,
    verify_env_passthrough: Sequence[str] | None,
    forbidden_keys: Sequence[str] | None = None,
) -> dict[str, str]:
    """Validate and resolve machine-local `verify_env_passthrough` strictly for `verify_cmd`."""
    validated_keys = validate_verify_env_passthrough(
        verify_env_passthrough,
        extra_forbidden_keys=forbidden_keys,
        err_cls=WorkspaceError,
    )
    resolved: dict[str, str] = {}
    for key in validated_keys:
        if key not in source:
            continue
        raw_val = source[key]
        if raw_val == "":
            continue
        resolved[key] = validate_verify_env_passthrough_value(key, raw_val, err_cls=WorkspaceError)
    return resolved


def _resolve_validated_verify_env(
    source: Mapping[str, str],
    *,
    verify_env_allowlist: Sequence[str] | None,
    verify_proxy_url: str | None,
    verify_cache_dir: str | None,
) -> dict[str, str]:
    """Validate and resolve strictly allowlisted verify env vars and local-only overrides."""
    allowed_keys = validate_verify_env_allowlist(verify_env_allowlist, err_cls=WorkspaceError)
    resolved: dict[str, str] = {}
    for key in allowed_keys:
        if key not in VERIFY_ENV_ALLOWED_KEYS or key in SENSITIVE_ENV_KEYS:
            raise WorkspaceError(f"Unsupported verify environment key: {key}")
        if key not in source:
            continue
        raw_val = source[key]
        if raw_val == "":
            continue
        resolved[key] = validate_verify_env_value(key, raw_val, err_cls=WorkspaceError)

    for upper_key, lower_key in VERIFY_ENV_CASE_PAIRS:
        if (
            upper_key in resolved
            and lower_key in resolved
            and resolved[upper_key] != resolved[lower_key]
        ):
            raise WorkspaceError(
                f"Conflicting verify environment values for {upper_key!r} and {lower_key!r}."
            )

    if verify_proxy_url is not None:
        validated_proxy = validate_verify_proxy_url(
            verify_proxy_url, key_name="verify_proxy_url", err_cls=WorkspaceError
        )
        for proxy_key in VERIFY_PROXY_ENV_KEYS:
            resolved[proxy_key] = validated_proxy

    if verify_cache_dir is not None:
        validated_cache = validate_verify_cache_dir(
            verify_cache_dir, key_name="verify_cache_dir", err_cls=WorkspaceError
        )
        resolved["npm_config_cache"] = validated_cache

    return resolved


def build_sanitized_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allow: set[str] | None = None,
    extra_env: dict[str, str] | None = None,
    include_engine_python: bool = True,
    isolated_home: Path | str | None = None,
    verify_env_allowlist: Sequence[str] | None = None,
    verify_proxy_url: str | None = None,
    verify_cache_dir: str | None = None,
) -> dict[str, str]:
    """Construct a minimal environment stripping tokens, SSH sockets, and Git overrides."""
    source = dict(os.environ) if base_env is None else dict(base_env)
    allowed = set(SAFE_ENV_WHITELIST)
    if not include_engine_python:
        allowed.discard("VIRTUAL_ENV")
        allowed.discard("PYTHONPATH")
    if extra_allow:
        allowed |= extra_allow

    clean: dict[str, str] = {}
    for key, value in source.items():
        if key in SENSITIVE_ENV_KEYS and (extra_allow is None or key not in extra_allow):
            continue
        if key in allowed:
            clean[key] = value

    if (
        verify_env_allowlist is not None
        or verify_proxy_url is not None
        or verify_cache_dir is not None
    ):
        validated_verify = _resolve_validated_verify_env(
            source,
            verify_env_allowlist=verify_env_allowlist,
            verify_proxy_url=verify_proxy_url,
            verify_cache_dir=verify_cache_dir,
        )
        clean.update(validated_verify)

    if include_engine_python:
        py_bin_dir = str(Path(sys.executable).parent)
        existing_path = clean.get("PATH", "/usr/bin:/bin")
        path_parts = existing_path.split(os.pathsep) if existing_path else []
        if py_bin_dir not in path_parts:
            clean["PATH"] = f"{py_bin_dir}{os.pathsep}{existing_path}"

    if isolated_home is not None:
        home_path = Path(isolated_home)
        clean["HOME"] = str(home_path)
        clean["XDG_CONFIG_HOME"] = str(home_path / ".config")
        clean["XDG_CACHE_HOME"] = str(home_path / ".cache")
        clean["XDG_DATA_HOME"] = str(home_path / ".local" / "share")

    if extra_env:
        for key, value in extra_env.items():
            if key in SENSITIVE_ENV_KEYS and (extra_allow is None or key not in extra_allow):
                continue
            clean[key] = value

    clean["GIT_TERMINAL_PROMPT"] = "0"
    # Inspection, verification and publication must all see the original Git objects.
    clean["GIT_NO_REPLACE_OBJECTS"] = "1"
    clean.setdefault("LANG", "C.UTF-8")
    return clean


def _run_git_hardened(
    args: list[str],
    *,
    cwd: Path,
    git_bin: str = "git",
    check: bool = True,
    timeout_sec: float = 120.0,
    stdin_text: str | None = None,
    filesystem_io: bool = False,
    preserve_newlines: bool = False,
    literal_pathspecs: bool = False,
    max_output_bytes: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a local Git command with hooks disabled, global/system config ignored, and clean env."""
    resolved_git = shutil.which(git_bin) or "/usr/bin/git"
    prefix: list[str] = [resolved_git]
    if literal_pathspecs:
        prefix.append("--literal-pathspecs")
    cmd = [
        *prefix,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.quotePath=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "color.ui=false",
        "-c",
        "color.diff=false",
        "-c",
        "diff.external=",
        "-c",
        "diff.noprefix=false",
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "diff.relative=false",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "gc.auto=0",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "submodule.recurse=false",
        *args,
    ]
    env = build_sanitized_env(
        extra_env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    res = run_subprocess_bounded(
        cmd,
        cwd=cwd,
        env=env,
        timeout_sec=timeout_sec,
        stdin_text=stdin_text,
        filesystem_io=filesystem_io or "-z" in args,
        preserve_newlines=preserve_newlines,
        max_output_bytes=max_output_bytes,
        supervise=False,
    )
    stderr = f"Git command timed out after {timeout_sec}s" if res.timed_out else res.stderr
    proc = subprocess.CompletedProcess(cmd, res.returncode, stdout=res.stdout, stderr=stderr)
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise WorkspaceError(f"Git command failed ({' '.join(args)}): {detail}")
    return proc
