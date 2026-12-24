"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from forgecruise.config import (
    BoundaryPolicyConfig,
    compute_boundary_policy_digest,
    worktrees_dir_path,
)
from forgecruise.models import (
    AllowedPathsMode,
    ApprovedPathBlob,
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    ChangedFileStatus,
    CommandExecutionResult,
    DiffBudgetStats,
    DiffManifestEntry,
    FileChangeKind,
    PathBoundaryCheck,
    SpecContract,
    TestIntegrityMode,
    compute_spec_sha,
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


class WorkspaceError(RuntimeError):
    """Raised when Git worktree management or verification setup fails."""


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
    def git_admin(self) -> Iterator[None]:
        """Acquire the reentrant lock guarding shared `.git` metadata operations."""
        with self._admin_lock:
            yield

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


@dataclass(frozen=True)
class BoundedSubprocessResult:
    """Outcome of a process-group bounded subprocess execution."""

    returncode: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    cancelled: bool = False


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
) -> None:
    """Terminate an entire POSIX process group with SIGTERM -> grace -> SIGKILL."""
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
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)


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


def run_subprocess_bounded(
    cmd: list[str] | tuple[str, ...],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout_sec: float | None = None,
    stop_event: threading.Event | None = None,
    stdin_text: str | None = None,
    grace_sec: float = 0.5,
    filesystem_io: bool = False,
    preserve_newlines: bool = False,
    supervise: bool = True,
) -> BoundedSubprocessResult:
    """Run in a new process group, bounding pipe waits even for detached descendants."""
    if stop_event is not None and stop_event.is_set():
        return BoundedSubprocessResult(
            returncode=143, stdout="", stderr="", duration_ms=0, timed_out=False, cancelled=True
        )
    payload = os.fsencode(stdin_text or "") if filesystem_io else (stdin_text or "").encode()
    start = time.monotonic()
    deadline = (start + timeout_sec) if timeout_sec is not None else None
    argv = list(cmd)
    if supervise and sys.platform == "linux":
        argv = [sys.executable, "-I", "-S", str(Path(__file__).with_name("_supervise.py")), *argv]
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
    timed_out = cancelled = False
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
                    break
                wait = 0.05
                for limit in (deadline, drain_deadline):
                    if limit is not None:
                        wait = min(wait, limit - now)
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
                                key.data.extend(chunk)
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
            _terminate_process_group(proc, proc.pid, grace_sec=grace_sec)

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
    )


def build_sanitized_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allow: set[str] | None = None,
    extra_env: dict[str, str] | None = None,
    include_engine_python: bool = True,
    isolated_home: Path | str | None = None,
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
    clean.setdefault("LANG", "C.UTF-8")
    return clean


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repository glob pattern (`**`, `*`, `?`) into an anchored regex."""
    i = 0
    n = len(pattern)
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out), re.DOTALL)


def _normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path preserving dotfiles/dotdirs and Unicode NFC."""
    cleaned = unicodedata.normalize("NFC", raw.strip()).replace("\\", "/")
    if not cleaned:
        return ""
    trailing_slash = cleaned.endswith("/")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts:
        return "." if "." in cleaned else ""
    joined = "/".join(parts)
    return f"{joined}/" if trailing_slash else joined


def match_repo_path_rule(rel_path: str, rule: str, *, case_insensitive: bool = False) -> bool:
    """Return True if `rel_path` matches directory prefix, exact path, or glob `rule`."""
    norm_path = _normalize_repo_rel_path(rel_path)
    norm_rule = _normalize_repo_rel_path(rule)
    if not norm_path or norm_path == "." or not norm_rule:
        return False
    if norm_rule == ".":
        return True

    if case_insensitive:
        norm_path = norm_path.casefold()
        norm_rule = norm_rule.casefold()

    if any(ch in norm_rule for ch in ("*", "?")):
        pattern = norm_rule + "**" if norm_rule.endswith("/") else norm_rule
        return bool(_glob_to_regex(pattern).fullmatch(norm_path))
    if norm_rule.endswith("/"):
        return norm_path.startswith(norm_rule)

    return norm_path == norm_rule or norm_path.startswith(f"{norm_rule}/")


def _segment_may_overlap(seg_a: str, seg_b: str) -> bool:
    """Conservatively return True if two single path segments can match a common name."""
    if seg_a == seg_b:
        return True
    glob_a = "*" in seg_a or "?" in seg_a
    glob_b = "*" in seg_b or "?" in seg_b
    if not glob_a and not glob_b:
        return False
    if not glob_a:
        return bool(_glob_to_regex(seg_b).match(seg_a))
    if not glob_b:
        return bool(_glob_to_regex(seg_a).match(seg_b))
    pre_a = seg_a.split("*", 1)[0].split("?", 1)[0]
    pre_b = seg_b.split("*", 1)[0].split("?", 1)[0]
    if pre_a[: min(len(pre_a), len(pre_b))] != pre_b[: min(len(pre_a), len(pre_b))]:
        return False
    suf_a = seg_a.rsplit("*", 1)[-1].rsplit("?", 1)[-1]
    suf_b = seg_b.rsplit("*", 1)[-1].rsplit("?", 1)[-1]
    min_suf = min(len(suf_a), len(suf_b))
    return not min_suf or suf_a[-min_suf:] == suf_b[-min_suf:]


def _path_rules_may_overlap(rule_a: str, rule_b: str) -> bool:
    norm_a = _normalize_repo_rel_path(rule_a)
    norm_b = _normalize_repo_rel_path(rule_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == "." or norm_b == ".":
        return True
    segs_a = [seg for seg in norm_a.rstrip("/").split("/") if seg]
    segs_b = [seg for seg in norm_b.rstrip("/").split("/") if seg]
    dir_a, dir_b = norm_a.endswith("/"), norm_b.endswith("/")
    prefix_a = dir_a or not any(ch in norm_a for ch in ("*", "?")) or segs_a[-1] == "**"
    prefix_b = dir_b or not any(ch in norm_b for ch in ("*", "?")) or segs_b[-1] == "**"
    for seg_a, seg_b in zip(segs_a, segs_b, strict=False):
        if "**" in seg_a or "**" in seg_b:
            return True
        if not _segment_may_overlap(seg_a, seg_b):
            return False
    if len(segs_a) == len(segs_b):
        return not ((dir_a and not prefix_b) or (dir_b and not prefix_a))
    if len(segs_a) < len(segs_b):
        return prefix_a or segs_b[len(segs_a)] == "**"
    return prefix_b or segs_a[len(segs_b)] == "**"


def paths_may_overlap(
    paths_a: list[str],
    paths_b: list[str],
    *,
    authorized_protected_a: list[str] | None = None,
    authorized_protected_b: list[str] | None = None,
) -> bool:
    """Conservatively return True if two path scopes can match a common path.

    Includes optional `authorized_protected_paths` alongside `allowed_paths`. Returns True when
    either `allowed_paths` list is empty (unrestricted Spec conservatively conflicts with any
    sibling Spec on the same branch under `path_overlap_policy: defer`).
    """
    if not paths_a or not paths_b:
        return True
    effective_a = [*paths_a, *(authorized_protected_a or ())]
    effective_b = [*paths_b, *(authorized_protected_b or ())]
    norm_list_a = [norm for raw in effective_a if (norm := _normalize_repo_rel_path(raw))]
    norm_list_b = [norm for raw in effective_b if (norm := _normalize_repo_rel_path(raw))]
    if not norm_list_a or not norm_list_b:
        return True
    return any(
        _path_rules_may_overlap(rule_a, rule_b) for rule_a in norm_list_a for rule_b in norm_list_b
    )


def _display_path(path: str) -> str:
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def _ambiguous_path(path: str) -> bool:
    return path != path.strip() or "\\" in path or path != _display_path(path)


def _is_unsafe_repo_path(path: str) -> bool:
    if not path or "\x00" in path or _ambiguous_path(path):
        return True
    if path.startswith("/"):
        return True
    parts = [part for part in path.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return True
    return parts[0].casefold() == ".git"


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
) -> subprocess.CompletedProcess[str]:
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
        supervise=False,
    )
    stderr = f"Git command timed out after {timeout_sec}s" if res.timed_out else res.stderr
    proc = subprocess.CompletedProcess(cmd, res.returncode, stdout=res.stdout, stderr=stderr)
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise WorkspaceError(f"Git command failed ({' '.join(args)}): {detail}")
    return proc


@dataclass(frozen=True)
class _RawDiffRecord:
    raw_path: str
    norm_path: str
    display_path: str
    status_code: str
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str


def _parse_raw_diff_z(raw_stdout: str) -> list[_RawDiffRecord]:
    """Parse `git diff --raw --no-renames --no-abbrev -z` output fail-closed."""
    tokens = raw_stdout.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise WorkspaceError(
            "Malformed git diff --raw --no-renames -z output (odd NUL token count)"
        )
    records: list[_RawDiffRecord] = []
    for meta, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
        fields = meta.lstrip(":").split()
        if len(fields) != 5:
            raise WorkspaceError(f"Malformed git diff --raw metadata record: {meta!r}")
        old_mode, new_mode, old_oid, new_oid, status_raw = fields
        status_code = status_raw[:1].upper() or "M"
        norm_path = _normalize_repo_rel_path(raw_path)
        display_path = _display_path(norm_path if (norm_path and norm_path != ".") else raw_path)
        records.append(
            _RawDiffRecord(
                raw_path=raw_path,
                norm_path=norm_path,
                display_path=display_path,
                status_code=status_code,
                old_mode=old_mode,
                new_mode=new_mode,
                old_oid=old_oid,
                new_oid=new_oid,
            )
        )
    return records


def _status_code_to_change_kind(status_code: str) -> FileChangeKind:
    if status_code == "A":
        return FileChangeKind.ADDED
    if status_code == "D":
        return FileChangeKind.DELETED
    return FileChangeKind.MODIFIED


def detect_dot_typo_roots(
    worktree_path: Path,
    base_sha: str,
    file_statuses: list[ChangedFileStatus],
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> list[str]:
    """Flag ONLY newly introduced undotted counterparts of tracked dotted top-level roots."""
    cleaned_base = base_sha.strip()
    if not cleaned_base or cleaned_base.startswith("-") or not file_statuses:
        return []
    proc = _run_git_hardened(
        ["ls-tree", "-d", "-z", "--name-only", cleaned_base],
        cwd=worktree_path,
        git_bin=git_bin,
        timeout_sec=timeout_sec,
        check=True,
    )
    tracked_dirs = [item for item in proc.stdout.split("\x00") if item]
    tracked_lower = {item.casefold() for item in tracked_dirs}
    candidate_undotted_lower = {
        item[1:].casefold()
        for item in tracked_dirs
        if item.startswith(".") and len(item) > 1 and item[1:].casefold() not in tracked_lower
    }
    if not candidate_undotted_lower:
        return []

    flagged: set[str] = set()
    for entry in file_statuses:
        if entry.change_kind != FileChangeKind.ADDED:
            continue
        norm = _normalize_repo_rel_path(entry.path)
        if "/" not in norm:
            continue
        top = norm.split("/", 1)[0]
        if not top.startswith(".") and top.casefold() in candidate_undotted_lower:
            flagged.add(f"{top}/")
    return sorted(flagged)


def _lookup_pinned_blob(
    worktree_path: Path,
    ref: str,
    literal_path: str,
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> tuple[str | None, str | None]:
    """Return `(blob_oid, mode)` for exact `literal_path` at `ref`, or `(None, None)` if absent."""
    cleaned_ref = ref.strip()
    if not cleaned_ref or cleaned_ref.startswith("-"):
        raise WorkspaceError(f"Invalid Git ref for blob lookup: {ref!r}")
    if _is_unsafe_repo_path(literal_path) or literal_path.endswith("/"):
        raise WorkspaceError(f"Unsafe literal path for boundary grant: {literal_path!r}")
    proc = _run_git_hardened(
        ["ls-tree", "-z", cleaned_ref, "--", literal_path],
        cwd=worktree_path,
        git_bin=git_bin,
        timeout_sec=timeout_sec,
        filesystem_io=True,
        literal_pathspecs=True,
        check=True,
    )
    records = [rec for rec in proc.stdout.split("\x00") if rec]
    if not records:
        return None, None
    if len(records) != 1 or "\t" not in records[0]:
        raise WorkspaceError(
            f"Unexpected ls-tree response for literal path {literal_path!r} at {cleaned_ref}"
        )
    meta, returned_path = records[0].split("\t", 1)
    if returned_path != literal_path:
        raise WorkspaceError(
            f"Literal path mismatch in ls-tree: expected {literal_path!r}, got {returned_path!r}"
        )
    parts = meta.split(" ", 2)
    if len(parts) != 3:
        raise WorkspaceError(f"Malformed ls-tree metadata: {meta!r}")
    mode, obj_type, oid = parts
    if obj_type != "blob" or mode in {"120000", "160000"}:
        raise WorkspaceError(
            f"Unsupported Git entry for boundary grant at {literal_path!r} "
            f"(type={obj_type!r}, mode={mode!r})"
        )
    return oid, mode


def snapshot_path_blobs(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    paths: list[str],
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> list[ApprovedPathBlob]:
    """Snapshot exact literal Git blob OIDs and file modes at `base_sha` and `head_sha`."""
    entries: list[ApprovedPathBlob] = []
    for literal_path in sorted(set(paths)):
        base_oid, base_mode = _lookup_pinned_blob(
            worktree_path,
            base_sha,
            literal_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
        )
        head_oid, head_mode = _lookup_pinned_blob(
            worktree_path,
            head_sha,
            literal_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
        )
        entries.append(
            ApprovedPathBlob(
                path=literal_path,
                base_blob_oid=base_oid,
                base_mode=base_mode,
                head_blob_oid=head_oid,
                head_mode=head_mode,
            )
        )
    return entries


def verify_boundary_grant(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    spec_sha: str,
    policy_digest: str,
    grant: BoundaryApprovalGrant,
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> set[str]:
    """Return ONLY exact literal paths whose blobs, modes, and commit lineage match `grant`."""
    cleaned_base = base_sha.strip()
    cleaned_head = head_sha.strip()
    cleaned_grant_head = grant.head_sha.strip()
    if (
        not cleaned_base
        or cleaned_base.startswith("-")
        or not cleaned_head
        or cleaned_head.startswith("-")
        or not cleaned_grant_head
        or cleaned_grant_head.startswith("-")
        or not spec_sha.strip()
        or not policy_digest.strip()
    ):
        return set()

    if (
        grant.base_sha != cleaned_base
        or grant.spec_sha != spec_sha.strip()
        or grant.policy_digest != policy_digest.strip()
    ):
        return set()

    if cleaned_head != cleaned_grant_head:
        anc = _run_git_hardened(
            ["merge-base", "--is-ancestor", cleaned_grant_head, cleaned_head],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            check=False,
        )
        if anc.returncode != 0:
            return set()

    verified: set[str] = set()
    for entry in grant.approved_entries:
        literal_path = entry.path
        if _is_unsafe_repo_path(literal_path) or literal_path.endswith("/"):
            continue
        if entry.base_blob_oid is None and entry.head_blob_oid is None:
            continue
        try:
            cur_base_oid, cur_base_mode = _lookup_pinned_blob(
                worktree_path,
                cleaned_base,
                literal_path,
                git_bin=git_bin,
                timeout_sec=timeout_sec,
            )
            cur_head_oid, cur_head_mode = _lookup_pinned_blob(
                worktree_path,
                cleaned_head,
                literal_path,
                git_bin=git_bin,
                timeout_sec=timeout_sec,
            )
        except WorkspaceError:
            continue
        if (
            cur_base_oid == entry.base_blob_oid
            and cur_base_mode == entry.base_mode
            and cur_head_oid == entry.head_blob_oid
            and cur_head_mode == entry.head_mode
        ):
            verified.add(literal_path)
    return verified


def evaluate_path_boundaries(
    *,
    changed_files: list[str],
    protected_paths: list[str],
    allowed_paths: list[str],
    authorized_protected_paths: list[str],
    file_statuses: list[ChangedFileStatus] | None = None,
    boundary_policy: BoundaryPolicyConfig | None = None,
    verified_literal_paths: set[str] | frozenset[str] | None = None,
    dot_typo_roots: list[str] | None = None,
    diff_stats: DiffBudgetStats | None = None,
    nonwaivable_reasons: list[BoundaryNonWaivableReason] | None = None,
) -> PathBoundaryCheck:
    """Deterministically evaluate changed files against layered boundary governance policy."""
    policy = boundary_policy or BoundaryPolicyConfig()
    verified_exact = set(verified_literal_paths or ())
    merged_nonwaivable: set[BoundaryNonWaivableReason] = set(nonwaivable_reasons or ())

    deduped_norm = sorted(
        {
            norm
            for item in changed_files
            if item.strip() and (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
    )
    ambiguous = sorted({_display_path(item) for item in changed_files if _ambiguous_path(item)})
    unsafe_raw = sorted(
        {_display_path(item) for item in changed_files if _is_unsafe_repo_path(item)}
    )
    if ambiguous or unsafe_raw:
        merged_nonwaivable.add(BoundaryNonWaivableReason.UNSAFE_PATH)

    deduped = sorted(
        {_display_path(item) for item in deduped_norm} | set(ambiguous) | set(unsafe_raw)
    )

    status_by_path: dict[str, FileChangeKind] = {}
    if file_statuses:
        for entry in file_statuses:
            norm = _normalize_repo_rel_path(entry.path)
            key = _display_path(norm if (norm and norm != ".") else entry.path)
            status_by_path[key] = entry.change_kind
    resolved_statuses = [
        ChangedFileStatus(
            path=path,
            change_kind=status_by_path.get(path, FileChangeKind.MODIFIED),
        )
        for path in deduped
    ]

    unauthorized_protected: list[str] = []
    outside_allowed: list[str] = sorted(set(ambiguous) | set(unsafe_raw))
    advisory_outside_allowed: list[str] = []
    added_test_files: list[str] = []
    modified_or_deleted_test_files: list[str] = []
    verification_control_files: list[str] = []

    for rel_file in deduped:
        change_kind = status_by_path.get(rel_file, FileChangeKind.MODIFIED)
        is_exact_granted = rel_file in verified_exact
        is_authorized = is_exact_granted or any(
            match_repo_path_rule(rel_file, rule) for rule in authorized_protected_paths
        )
        is_protected = any(
            match_repo_path_rule(rel_file, rule, case_insensitive=True) for rule in protected_paths
        )
        if is_protected and not is_authorized:
            unauthorized_protected.append(rel_file)

        if policy.test_integrity_mode != TestIntegrityMode.OFF:
            is_verif_control = any(
                match_repo_path_rule(rel_file, rule, case_insensitive=True)
                for rule in policy.verification_control_paths
            )
            if is_verif_control:
                verification_control_files.append(rel_file)
                if (
                    policy.test_integrity_mode == TestIntegrityMode.HARD
                    and not is_authorized
                    and rel_file not in unauthorized_protected
                ):
                    unauthorized_protected.append(rel_file)
            else:
                is_test_file = any(
                    match_repo_path_rule(rel_file, rule, case_insensitive=True)
                    for rule in policy.test_paths
                )
                if is_test_file:
                    if change_kind == FileChangeKind.ADDED:
                        added_test_files.append(rel_file)
                    else:
                        modified_or_deleted_test_files.append(rel_file)
                        if (
                            policy.test_integrity_mode == TestIntegrityMode.HARD
                            and not is_authorized
                            and rel_file not in unauthorized_protected
                        ):
                            unauthorized_protected.append(rel_file)

        if allowed_paths:
            in_allowed = any(match_repo_path_rule(rel_file, rule) for rule in allowed_paths)
            if not (in_allowed or is_authorized):
                if policy.allowed_paths_mode == AllowedPathsMode.ADVISORY:
                    if rel_file not in outside_allowed:
                        advisory_outside_allowed.append(rel_file)
                else:
                    if rel_file not in outside_allowed:
                        outside_allowed.append(rel_file)

    unauthorized_protected = sorted(set(unauthorized_protected))
    outside_allowed = sorted(set(outside_allowed))
    advisory_outside_allowed = sorted(set(advisory_outside_allowed))
    added_test_files = sorted(set(added_test_files))
    modified_or_deleted_test_files = sorted(set(modified_or_deleted_test_files))
    verification_control_files = sorted(set(verification_control_files))
    ordered_nonwaivable = sorted(merged_nonwaivable, key=lambda r: r.value)

    reasons: list[str] = []
    if unauthorized_protected:
        joined = ", ".join(unauthorized_protected)
        reasons.append(f"Touched protected_paths without authorization: {joined}")
    if outside_allowed:
        joined = ", ".join(outside_allowed)
        reasons.append(f"Touched files outside allowed_paths: {joined}")

    effective_stats = (
        diff_stats
        if diff_stats is not None
        else DiffBudgetStats(
            files_changed=len(deduped),
            exceeds_budget=len(deduped) > policy.max_files_warning,
            max_files_warning=policy.max_files_warning,
            max_lines_warning=policy.max_lines_warning,
        )
    )
    passed = not unauthorized_protected and not outside_allowed and not ordered_nonwaivable
    return PathBoundaryCheck(
        passed=passed,
        changed_files=deduped,
        unauthorized_protected=unauthorized_protected,
        outside_allowed=outside_allowed,
        reason="; ".join(reasons),
        file_statuses=resolved_statuses,
        advisory_outside_allowed=advisory_outside_allowed,
        added_test_files=added_test_files,
        modified_or_deleted_test_files=modified_or_deleted_test_files,
        verification_control_files=verification_control_files,
        dot_typo_roots=sorted(set(dot_typo_roots or ())),
        diff_stats=effective_stats,
        nonwaivable_reasons=ordered_nonwaivable,
    )


class GitWorktreeSandbox:
    """Control-plane isolated Git worktree sandbox enforcing hook disabling & clean env."""

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
        boundary_policy: BoundaryPolicyConfig | None = None,
        worktrees_root: Path | None = None,
        state_dir: Path | None = None,
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        git_timeout_sec: int = 120,
        verify_timeout_sec: int = 300,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
        repo_locks: GitRepoLocks | None = None,
        verify_semaphore: threading.Semaphore | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.protected_paths = list(protected_paths)
        self.boundary_policy = boundary_policy or BoundaryPolicyConfig()
        self.worktrees_root = worktrees_root or worktrees_dir_path(repo_root)
        self.state_dir = state_dir
        self.project_id = project_id
        self.include_engine_python = include_engine_python
        self.prepend_worktree_pythonpath = prepend_worktree_pythonpath
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.git_timeout_sec = git_timeout_sec
        self.verify_timeout_sec = verify_timeout_sec
        self.author_name = author_name
        self.author_email = author_email
        self.repo_locks = repo_locks or GitRepoLocks()
        self.verify_semaphore = verify_semaphore

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        timeout_sec: float | None = None,
        stdin_text: str | None = None,
        filesystem_io: bool = False,
        preserve_newlines: bool = False,
        literal_pathspecs: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = self.git_timeout_sec if timeout_sec is None else timeout_sec
        return _run_git_hardened(
            args,
            cwd=cwd or self.repo_root,
            git_bin=self.git_bin,
            check=check,
            timeout_sec=effective_timeout,
            stdin_text=stdin_text,
            filesystem_io=filesystem_io,
            preserve_newlines=preserve_newlines,
            literal_pathspecs=literal_pathspecs,
        )

    def _resolve_target_sha(self, target_branch: str) -> str:
        remote_ref = f"refs/remotes/origin/{target_branch}"
        remote_proc = self._run_git(["rev-parse", "--verify", remote_ref], check=False)
        if remote_proc.returncode == 0:
            return remote_proc.stdout.strip()

        local_ref = f"refs/heads/{target_branch}"
        local_proc = self._run_git(["rev-parse", "--verify", local_ref], check=False)
        if local_proc.returncode == 0:
            return local_proc.stdout.strip()

        raise WorkspaceError(f"Target branch {target_branch!r} does not exist in {self.repo_root}")

    def branch_exists(self, branch: str) -> bool:
        """Return True if `branch` exists in remote-tracking or local refs."""
        for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
            proc = self._run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0:
                return True
        return False

    def resolve_branch_sha(self, branch: str) -> str:
        """Resolve `origin/<branch>` or local `<branch>` tip SHA."""
        return self._resolve_target_sha(branch)

    def worktree_path_for(self, spec_id: str) -> Path:
        """Return the canonical isolated worktree directory path for `spec_id`."""
        return self.worktrees_root / spec_id.strip().upper()

    def _resolve_branch_worktree_conflict(self, branch_name: str, target_worktree: Path) -> None:
        """Clean stale internal worktrees holding `branch_name` or fail fast on external ones."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if proc.returncode != 0:
            return

        target_ref = f"refs/heads/{branch_name}"
        entries: list[tuple[Path, str | None]] = []
        current_path: Path | None = None
        current_branch: str | None = None

        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if current_path is not None:
                    entries.append((current_path, current_branch))
                    current_path = None
                    current_branch = None
                continue
            if line.startswith("worktree "):
                if current_path is not None:
                    entries.append((current_path, current_branch))
                current_path = Path(line[len("worktree ") :].strip())
                current_branch = None
            elif line.startswith("branch "):
                current_branch = line[len("branch ") :].strip()

        if current_path is not None:
            entries.append((current_path, current_branch))

        resolved_root = self.worktrees_root.resolve()
        for wt_path, branch_ref in entries:
            if branch_ref != target_ref:
                continue
            resolved_wt = wt_path.resolve()
            if resolved_wt != resolved_root and resolved_wt.is_relative_to(resolved_root):
                self.cleanup_worktree(wt_path)
            else:
                raise WorkspaceError(
                    f"Cannot prepare worktree {target_worktree} for branch {branch_name!r}: "
                    f"branch is already checked out in worktree {wt_path}. "
                    "Switch or detach that worktree before retrying."
                )

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or reset an isolated Git worktree for `spec_id` off `target_branch`."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            base_sha = self._resolve_target_sha(target_branch)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            self._run_git(
                ["worktree", "add", "-B", branch_name, "--", str(worktree_path), base_sha],
                check=True,
            )
            return worktree_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Check out an existing remote/local branch into a clean worktree."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            # Validate target_branch before creating a worktree so errors do not leak worktrees
            self._resolve_target_sha(target_branch)
            branch_sha = self._resolve_target_sha(branch_name)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            local_proc = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                check=False,
            )
            if local_proc.returncode == 0 and local_proc.stdout.strip() == branch_sha:
                self._run_git(
                    ["worktree", "add", "--", str(worktree_path), branch_name], check=True
                )
            else:
                self._run_git(
                    ["worktree", "add", "-B", branch_name, "--", str(worktree_path), branch_sha],
                    check=True,
                )

            merge_base_sha = self.resolve_base_sha(worktree_path, target_branch)
            return worktree_path, merge_base_sha

    def resolve_base_sha(self, worktree_path: Path, target_branch: str) -> str:
        """Compute merge-base against `origin/<target_branch>` or `<target_branch>`."""
        target_sha: str | None = None
        for ref in (f"refs/remotes/origin/{target_branch}", f"refs/heads/{target_branch}"):
            proc = self._run_git(["rev-parse", "--verify", ref], cwd=worktree_path, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                target_sha = proc.stdout.strip()
                break
        if target_sha is None:
            raise WorkspaceError(
                f"Target branch {target_branch!r} does not exist for worktree {worktree_path}"
            )
        head_sha = self.get_head_sha(worktree_path)
        return self._run_git(
            ["merge-base", target_sha, head_sha],
            cwd=worktree_path,
            check=True,
        ).stdout.strip()

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Check out existing `source_branch` without resetting it to `target_branch`."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            target_sha = self._resolve_target_sha(target_branch)
            source_sha = self._resolve_target_sha(source_branch)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(source_branch, worktree_path)
            local_proc = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{source_branch}"], check=False
            )
            if local_proc.returncode == 0 and local_proc.stdout.strip() == source_sha:
                self._run_git(
                    ["worktree", "add", "--", str(worktree_path), source_branch], check=True
                )
            else:
                self._run_git(
                    ["worktree", "add", "-B", source_branch, "--", str(worktree_path), source_sha],
                    check=True,
                )

            head_sha = self.get_head_sha(worktree_path)
            merge_base_sha = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return worktree_path, merge_base_sha, head_sha

    def check_branch_mergeability(
        self, source_branch: str, target_branch: str
    ) -> tuple[bool, list[str], int]:
        """Return `(mergeable, conflict_files, commits_ahead)` for `target..source`."""
        target_sha = self._resolve_target_sha(target_branch)
        source_sha = self._resolve_target_sha(source_branch)
        count_proc = self._run_git(
            ["rev-list", "--count", f"{target_sha}..{source_sha}"],
            check=True,
        )
        commits_ahead = int(count_proc.stdout.strip())

        merge_proc = self._run_git(
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                target_sha,
                source_sha,
            ],
            check=False,
        )
        if merge_proc.returncode == 0:
            return True, [], commits_ahead
        if merge_proc.returncode == 1:
            conflict_files = sorted(
                {line.strip() for line in merge_proc.stdout.splitlines()[1:] if line.strip()}
            )
            return False, conflict_files, commits_ahead
        detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
        raise WorkspaceError(
            f"git merge-tree failed for {source_branch!r} -> {target_branch!r}: {detail}"
        )

    def is_ancestor(self, ancestor_sha: str, target_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of `target_branch`."""
        if not ancestor_sha.strip() or not self.branch_exists(target_branch):
            return False
        target_sha = self._resolve_target_sha(target_branch)
        proc = self._run_git(
            ["merge-base", "--is-ancestor", ancestor_sha.strip(), target_sha],
            check=False,
        )
        return proc.returncode == 0

    def merge_target_into_worktree(
        self, worktree_path: Path, target_branch: str
    ) -> tuple[bool, str, str]:
        """Cleanly merge `target_branch` into `worktree_path` when `target_branch` moved ahead."""
        target_sha = self._resolve_target_sha(target_branch)
        head_sha = self.get_head_sha(worktree_path)
        anc = self._run_git(
            ["merge-base", "--is-ancestor", target_sha, head_sha],
            cwd=worktree_path,
            check=False,
        )
        if anc.returncode == 0:
            merge_base = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return True, merge_base, head_sha

        merge_proc = self._run_git(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "merge",
                "--no-edit",
                target_sha,
            ],
            cwd=worktree_path,
            check=False,
        )
        if merge_proc.returncode != 0:
            self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
            merge_base = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return False, merge_base, head_sha

        new_head = self.get_head_sha(worktree_path)
        new_base = self._run_git(
            ["merge-base", target_sha, new_head],
            cwd=worktree_path,
        ).stdout.strip()
        return True, new_base, new_head

    _BENIGN_TOOL_CACHE_DIRS: frozenset[str] = frozenset(
        {".pytest_cache", ".ruff_cache", ".mypy_cache"}
    )
    _CONTROLLED_CACHE_NAMES: frozenset[str] = frozenset(
        {
            ".venv",
            "node_modules",
            ".pytest_cache",
            "__pycache__",
            ".mypy_cache",
            ".ruff_cache",
            "dist",
            "build",
            ".coverage",
        }
    )
    _PYCACHE_ALLOWED_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})
    _MAX_UNTRACKED_LINECOUNT_BYTES: int = 2 * 1024 * 1024
    _CACHEDIR_TAG_SIGNATURE: str = "Signature: 8a477f597d28d172789f06886806bc55"
    _DISALLOWED_CACHE_SUFFIXES: frozenset[str] = frozenset(
        {".py", ".pyi", ".pth", ".sh", ".bash", ".zsh", ".so", ".dylib"}
    )

    @staticmethod
    def _split_nul_paths(raw: str) -> list[str]:
        return [item for item in raw.split("\x00") if item]

    @staticmethod
    def _is_gitignore_rel_path(raw_rel: str) -> bool:
        return raw_rel == ".gitignore" or raw_rel.endswith("/.gitignore")

    def _is_clean_tool_cache_gitignore(self, worktree_path: Path, raw_gi_rel: str) -> bool:
        """Return True only for untouched standard pytest/ruff/mypy cache `.gitignore` dirs."""
        if "/" not in raw_gi_rel:
            return False
        cache_name, filename = raw_gi_rel.split("/", 1)
        if filename != ".gitignore" or cache_name not in self._BENIGN_TOOL_CACHE_DIRS:
            return False
        if any(
            match_repo_path_rule(raw_gi_rel, rule, case_insensitive=True)
            or match_repo_path_rule(f"{cache_name}/", rule, case_insensitive=True)
            for rule in self.protected_paths
        ):
            return False

        cache_dir = worktree_path / cache_name
        gi_path = cache_dir / ".gitignore"
        tag_path = cache_dir / "CACHEDIR.TAG"
        try:
            if cache_dir.is_symlink() or not cache_dir.is_dir():
                return False
            if gi_path.is_symlink() or not gi_path.is_file():
                return False
            if tag_path.is_symlink() or not tag_path.is_file():
                return False
            tag_text = tag_path.read_text(encoding="utf-8", errors="ignore")
            if not tag_text.startswith(self._CACHEDIR_TAG_SIGNATURE):
                return False
            gi_lines = [
                line.strip()
                for line in gi_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if gi_lines != ["*"]:
                return False
            for dirpath, dirnames, filenames in os.walk(cache_dir, followlinks=False):
                dir_p = Path(dirpath)
                for dname in dirnames:
                    if (dir_p / dname).is_symlink():
                        return False
                for fname in filenames:
                    fpath = dir_p / fname
                    if fpath.is_symlink():
                        return False
                    if fname == ".gitignore" and fpath != gi_path:
                        return False
                    if fpath.suffix.casefold() in self._DISALLOWED_CACHE_SUFFIXES:
                        return False
        except OSError:
            return False
        return True

    def _load_gitignore_diff_state(
        self,
        worktree_path: Path,
        base_sha: str,
        raw_gi_rel: str,
        cache: dict[str, tuple[set[str] | None, list[str], bool]],
    ) -> tuple[set[str] | None, list[str], bool]:
        """Return `(base_lines_or_none, curr_raw_lines, removed_negation)` for `raw_gi_rel`."""
        cached = cache.get(raw_gi_rel)
        if cached is not None:
            return cached

        base_proc = self._run_git(
            ["show", f"{base_sha}:{raw_gi_rel}"],
            cwd=worktree_path,
            check=False,
        )
        gi_path = worktree_path / raw_gi_rel
        curr_raw_lines = (
            gi_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if gi_path.is_file()
            else []
        )
        if base_proc.returncode != 0:
            state: tuple[set[str] | None, list[str], bool] = (None, curr_raw_lines, False)
        else:
            base_set = {
                line.strip()
                for line in base_proc.stdout.splitlines()
                if line.strip() and not line.strip().startswith("#")
            }
            curr_set = {
                line.strip()
                for line in curr_raw_lines
                if line.strip() and not line.strip().startswith("#")
            }
            removed_negation = any(line.startswith("!") for line in (base_set - curr_set))
            # Last match wins. Reordering existing lines can hide a previously visible file.
            base_order = [
                line for line in base_proc.stdout.splitlines() if line.strip() in base_set
            ]
            current_order = [line for line in curr_raw_lines if line.strip() in base_set]
            reordered = current_order != [line for line in base_order if line.strip() in curr_set]
            state = (base_set, curr_raw_lines, removed_negation or reordered)
        cache[raw_gi_rel] = state
        return state

    def _is_ignore_rule_newly_added(
        self,
        worktree_path: Path,
        base_sha: str,
        source: str,
        linenum_raw: str,
        pattern: str,
        cache: dict[str, tuple[set[str] | None, list[str], bool]],
    ) -> bool:
        """Return True if the matching rule in `source` was added/altered since `base_sha`."""
        base_set, curr_raw_lines, removed_negation = self._load_gitignore_diff_state(
            worktree_path, base_sha, source, cache
        )
        if base_set is None or removed_negation:
            return True
        raw_line = pattern.strip()
        if linenum_raw.isdigit():
            line_idx = int(linenum_raw) - 1
            if 0 <= line_idx < len(curr_raw_lines):
                raw_line = curr_raw_lines[line_idx].strip()
        return raw_line not in base_set

    def _discover_hidden_gitignores(
        self,
        worktree_path: Path,
        base_sha: str,
        raw_changed_files: list[str],
    ) -> list[str]:
        """Discover untracked ignored `.gitignore` files (e.g. self-ignoring `tests/.gitignore`)."""
        ignored_gitignores = self._split_nul_paths(
            self._run_git(
                [
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    "--",
                    ".gitignore",
                    "**/.gitignore",
                ],
                cwd=worktree_path,
            ).stdout
        )
        if not ignored_gitignores:
            return []

        touched_raw_gitignores = {
            item for item in raw_changed_files if self._is_gitignore_rel_path(item)
        }
        candidates = [gi for gi in ignored_gitignores if gi not in touched_raw_gitignores]
        if not candidates:
            return []

        parent_probes = sorted({f"{gi.rsplit('/', 1)[0]}/" for gi in candidates if "/" in gi})
        probes = [*candidates, *parent_probes]
        check_proc = self._run_git(
            ["check-ignore", "-v", "-z", "--stdin"],
            cwd=worktree_path,
            stdin_text="\x00".join(probes) + "\x00",
            check=False,
        )
        if check_proc.returncode not in {0, 1}:
            return sorted(
                gi
                for gi in candidates
                if not self._is_clean_tool_cache_gitignore(worktree_path, gi)
            )

        ignore_info: dict[str, tuple[str, str, str]] = {}
        tokens = check_proc.stdout.split("\x00")
        for idx in range(0, len(tokens) - 3, 4):
            src, linenum_raw, pattern, pathname = (
                tokens[idx],
                tokens[idx + 1],
                tokens[idx + 2],
                tokens[idx + 3],
            )
            if pathname:
                ignore_info[pathname] = (src, linenum_raw, pattern)

        ignored_set = set(ignored_gitignores)
        diff_state_cache: dict[str, tuple[set[str] | None, list[str], bool]] = {}
        hidden: list[str] = []
        for gi in candidates:
            if self._is_clean_tool_cache_gitignore(worktree_path, gi):
                continue
            if "/" in gi:
                parent_probe = f"{gi.rsplit('/', 1)[0]}/"
                parent_match = ignore_info.get(parent_probe)
                if parent_match is not None:
                    parent_source, parent_linenum, parent_pattern = parent_match
                    if parent_source not in ignored_set:
                        if parent_source not in touched_raw_gitignores:
                            continue
                        if not self._is_ignore_rule_newly_added(
                            worktree_path,
                            base_sha,
                            parent_source,
                            parent_linenum,
                            parent_pattern,
                            diff_state_cache,
                        ):
                            continue
            hidden.append(gi)
        return sorted(set(hidden))

    def _collect_raw_diff_records(
        self, worktree_path: Path, rev_args: list[str]
    ) -> list[_RawDiffRecord]:
        """Run ONE shared hook-disabled `--raw --no-renames --no-abbrev -z` inventory query."""
        raw_proc = self._run_git(
            ["diff", "--no-color", "--raw", "--no-renames", "--no-abbrev", "-z", *rev_args, "--"],
            cwd=worktree_path,
        )
        return _parse_raw_diff_z(raw_proc.stdout)

    def _is_clean_controlled_cache(self, worktree_path: Path, raw_rel: str) -> tuple[bool, bool]:
        """Return `(is_clean_cache, found_symlink)` for an ignored worktree path."""
        rel = raw_rel.rstrip("/")
        if not rel or rel == "." or _is_unsafe_repo_path(rel):
            return False, False
        parts = [p for p in rel.split("/") if p not in {"", "."}]
        if not parts:
            return False, False

        # Verify no parent component or target itself is a symlink
        cur = worktree_path
        for part in parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    return False, True
            except OSError:
                return False, False

        # Identify whether this path belongs to the controlled cache allowlist
        matching_cache_idx = next(
            (idx for idx, part in enumerate(parts) if part in self._CONTROLLED_CACHE_NAMES),
            None,
        )
        if matching_cache_idx is None:
            return False, False
        cache_kind = parts[matching_cache_idx]

        # Enforce protected_paths exclusion (allowing only clean Python bytecode __pycache__)
        if cache_kind != "__pycache__" and any(
            match_repo_path_rule(rel, rule, case_insensitive=True)
            or match_repo_path_rule(f"{rel}/", rule, case_insensitive=True)
            for rule in self.protected_paths
        ):
            return False, False

        target = worktree_path / rel
        try:
            st = os.lstat(target)
        except OSError:
            return False, False
        if stat.S_ISLNK(st.st_mode):
            return False, True

        if stat.S_ISREG(st.st_mode):
            if target.name == ".gitignore":
                return self._is_clean_tool_cache_gitignore(worktree_path, rel), False
            suffix = target.suffix.casefold()
            if cache_kind == "__pycache__":
                return suffix in self._PYCACHE_ALLOWED_SUFFIXES, False
            if suffix in self._DISALLOWED_CACHE_SUFFIXES:
                return False, False
            return True, False

        if not stat.S_ISDIR(st.st_mode):
            return False, False

        root_gi_path: Path | None = None
        if len(parts) == 1 and cache_kind in self._BENIGN_TOOL_CACHE_DIRS:
            candidate_gi = target / ".gitignore"
            if os.path.lexists(candidate_gi):
                if not self._is_clean_tool_cache_gitignore(
                    worktree_path, f"{cache_kind}/.gitignore"
                ):
                    has_sym = candidate_gi.is_symlink()
                    return False, has_sym
                root_gi_path = candidate_gi

        found_symlink = False
        try:
            for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                dir_p = Path(dirpath)
                for dname in dirnames:
                    if (dir_p / dname).is_symlink():
                        found_symlink = True
                        return False, True
                for fname in filenames:
                    fpath = dir_p / fname
                    if fpath.is_symlink():
                        found_symlink = True
                        return False, True
                    if fname == ".gitignore" and fpath != root_gi_path:
                        return False, False
                    suffix = fpath.suffix.casefold()
                    if cache_kind == "__pycache__":
                        if suffix not in self._PYCACHE_ALLOWED_SUFFIXES:
                            return False, False
                    elif suffix in self._DISALLOWED_CACHE_SUFFIXES:
                        return False, False
        except OSError:
            return False, found_symlink
        return True, False

    def _collect_ignored_porcelain_paths(self, worktree_path: Path) -> list[str]:
        """Collect raw ignored paths via `git status --ignored --porcelain -z`."""
        proc = self._run_git(
            ["status", "--ignored", "--porcelain", "-z"],
            cwd=worktree_path,
        )
        tokens = proc.stdout.split("\x00")
        ignored: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if len(tok) < 3:
                continue
            xy = tok[:2]
            path_part = tok[3:]
            if "R" in xy or "C" in xy:
                i += 1
            if xy == "!!" and path_part:
                ignored.append(path_part)
        return sorted(set(ignored))

    def _collect_raw_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        """Collect raw NUL-delimited changed, untracked, and hidden `.gitignore` paths."""
        working_records = self._collect_raw_diff_records(worktree_path, [base_sha])
        cached_records = self._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
        untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )
        raw_changed = sorted(
            {
                item
                for item in (
                    *(rec.raw_path for rec in working_records),
                    *(rec.raw_path for rec in cached_records),
                    *untracked,
                )
                if item and item != "."
            }
        )
        hidden_gitignores = self._discover_hidden_gitignores(worktree_path, base_sha, raw_changed)
        if hidden_gitignores:
            raw_changed = sorted({*raw_changed, *hidden_gitignores})
        return raw_changed

    def _compute_diff_budget_stats(
        self,
        worktree_path: Path,
        base_sha: str,
        raw_untracked: list[str],
        files_changed: int,
    ) -> DiffBudgetStats:
        """Compute insertions, deletions, binary count, and warning threshold flags."""
        numstat_proc = self._run_git(
            ["diff", "--no-color", "--no-renames", "--numstat", "-z", base_sha, "--"],
            cwd=worktree_path,
        )
        insertions = 0
        deletions = 0
        binary_files = 0
        counted_raw: set[str] = set()
        for record in numstat_proc.stdout.split("\x00"):
            if not record:
                continue
            parts = record.split("\t", 2)
            if len(parts) != 3:
                continue
            added_str, deleted_str, raw_path = parts
            counted_raw.add(raw_path)
            if added_str == "-" and deleted_str == "-":
                binary_files += 1
            else:
                if added_str.isdigit():
                    insertions += int(added_str)
                if deleted_str.isdigit():
                    deletions += int(deleted_str)

        for raw_rel in raw_untracked:
            if not raw_rel or raw_rel in counted_raw or _is_unsafe_repo_path(raw_rel):
                continue
            full_path = worktree_path / raw_rel
            try:
                st = os.lstat(full_path)
            except OSError:
                continue
            # Never follow symlinks or read special files (FIFOs/devices).
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            try:
                with open(full_path, "rb") as fh:
                    head = fh.read(8192)
                    if b"\x00" in head:
                        binary_files += 1
                        continue
                    if st.st_size > self._MAX_UNTRACKED_LINECOUNT_BYTES:
                        binary_files += 1
                        continue
                    rest = fh.read(self._MAX_UNTRACKED_LINECOUNT_BYTES - len(head))
                data = head + rest
            except OSError:
                continue
            if b"\x00" in data:
                binary_files += 1
            elif data:
                insertions += data.count(b"\n") + (0 if data.endswith(b"\n") else 1)

        max_files = self.boundary_policy.max_files_warning
        max_lines = self.boundary_policy.max_lines_warning
        exceeds_budget = (files_changed > max_files) or ((insertions + deletions) > max_lines)
        return DiffBudgetStats(
            files_changed=files_changed,
            insertions=insertions,
            deletions=deletions,
            binary_files=binary_files,
            exceeds_budget=exceeds_budget,
            max_files_warning=max_files,
            max_lines_warning=max_lines,
        )

    def detect_dot_typo_roots(
        self,
        worktree_path: Path,
        base_sha: str,
        file_statuses: list[ChangedFileStatus],
    ) -> list[str]:
        """Flag ONLY newly introduced undotted counterparts of tracked dotted top-level roots."""
        return detect_dot_typo_roots(
            worktree_path,
            base_sha,
            file_statuses,
            git_bin=self.git_bin,
            timeout_sec=self.git_timeout_sec,
        )

    def snapshot_path_blobs(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        paths: list[str],
    ) -> list[ApprovedPathBlob]:
        """Snapshot exact literal Git blob OIDs and modes at `base_sha` and `head_sha`."""
        return snapshot_path_blobs(
            worktree_path,
            base_sha,
            head_sha,
            paths,
            git_bin=self.git_bin,
            timeout_sec=self.git_timeout_sec,
        )

    def verify_boundary_grant(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        spec_sha: str,
        policy_digest: str,
        grant: BoundaryApprovalGrant,
    ) -> set[str]:
        """Return ONLY exact literal paths whose blobs, modes, and commit lineage match `grant`."""
        return verify_boundary_grant(
            worktree_path,
            base_sha,
            head_sha,
            spec_sha,
            policy_digest,
            grant,
            git_bin=self.git_bin,
            timeout_sec=self.git_timeout_sec,
        )

    def collect_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        """Collect all committed, staged, unstaged, and untracked files since `base_sha`.

        Uses 2-dot `git diff --no-renames --name-only -z <base_sha>` (immune to `git mv`
        rename omission, `git reset --hard HEAD~N` rewinds, and `core.quotePath` quoting)
        plus NUL-delimited untracked and self-ignoring `.gitignore` file enumeration.
        """
        raw_changed = self._collect_raw_changed_files(worktree_path, base_sha)
        combined = {
            norm
            for item in raw_changed
            if item.strip() and (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
        return sorted(_display_path(path) for path in combined)

    def _collect_newly_ignored_files(
        self, worktree_path: Path, base_sha: str, raw_changed_files: list[str]
    ) -> list[str]:
        """Audit `.gitignore` tampering and return raw newly hidden paths."""
        touched_raw_gitignores = {
            item for item in raw_changed_files if self._is_gitignore_rel_path(item)
        }
        if not touched_raw_gitignores:
            return []

        ignored_raw = self._run_git(
            ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"],
            cwd=worktree_path,
        ).stdout
        ignored_files = self._split_nul_paths(ignored_raw)
        if not ignored_files:
            return []

        check_proc = self._run_git(
            ["check-ignore", "-v", "-z", "--stdin"],
            cwd=worktree_path,
            stdin_text="\x00".join(ignored_files) + "\x00",
            check=False,
        )
        if check_proc.returncode not in {0, 1}:
            return sorted({item for item in ignored_files if item and item != "."})

        diff_state_cache: dict[str, tuple[set[str] | None, list[str], bool]] = {}
        tokens = check_proc.stdout.split("\x00")
        newly_ignored: set[str] = set()
        for idx in range(0, len(tokens) - 3, 4):
            source = tokens[idx]
            linenum_raw = tokens[idx + 1]
            pattern = tokens[idx + 2]
            pathname = tokens[idx + 3]
            if not pathname or pathname == "." or source not in touched_raw_gitignores:
                continue
            if self._is_ignore_rule_newly_added(
                worktree_path,
                base_sha,
                source,
                linenum_raw,
                pattern,
                diff_state_cache,
            ):
                newly_ignored.add(pathname)

        return sorted(newly_ignored)

    def _validate_symlink_boundaries(
        self,
        worktree_path: Path,
        raw_paths: list[str],
        spec: SpecContract,
    ) -> tuple[list[str], list[str], list[str]]:
        """Validate changed/untracked symlinks stay inside worktree and authorized boundaries.

        Uses raw repo-relative paths from Git so on-disk lookups work on byte-exact
        filesystems even for Unicode NFD or whitespace-padded filenames, while using
        normalized paths for policy matching and reporting.

        Returns `(unauthorized_protected, outside_allowed, reasons)`.
        """
        resolved_root = worktree_path.resolve()
        extra_protected: set[str] = set()
        extra_outside: set[str] = set()
        reasons: list[str] = []

        for raw_rel in raw_paths:
            if not raw_rel or raw_rel == ".":
                continue
            norm = _normalize_repo_rel_path(raw_rel)
            report_name = _display_path(norm if (norm and norm != ".") else raw_rel)
            parts = [part for part in raw_rel.split("/") if part not in {"", "."}]
            if not parts:
                continue
            cur = worktree_path
            for part in parts:
                cur = cur / part
                try:
                    is_sym = cur.is_symlink()
                except OSError:
                    is_sym = False
                if not is_sym:
                    continue
                try:
                    resolved_target = cur.resolve(strict=False)
                except (RuntimeError, OSError) as exc:
                    extra_outside.add(report_name)
                    reasons.append(f"Symlink {report_name!r} could not be resolved ({exc})")
                    break
                if not resolved_target.is_relative_to(resolved_root):
                    extra_outside.add(report_name)
                    reasons.append(f"Symlink {report_name!r} resolves outside worktree root")
                    break
                target_rel = resolved_target.relative_to(resolved_root).as_posix()
                if target_rel in {"", "."}:
                    extra_protected.add(report_name)
                    reasons.append(f"Symlink {report_name!r} targets worktree root")
                    break
                if _ambiguous_path(target_rel):
                    extra_outside.add(report_name)
                    reasons.append(f"Symlink {report_name!r} targets ambiguous path {target_rel!r}")
                    break
                target_cf = target_rel.casefold()
                if target_cf == ".git" or target_cf.startswith(".git/"):
                    extra_protected.add(report_name)
                    reasons.append(f"Symlink {report_name!r} targets forbidden '.git' path")
                    break
                is_protected = any(
                    match_repo_path_rule(target_rel, rule, case_insensitive=True)
                    or match_repo_path_rule(f"{target_rel}/", rule, case_insensitive=True)
                    for rule in self.protected_paths
                )
                is_authorized = any(
                    match_repo_path_rule(target_rel, rule)
                    or match_repo_path_rule(f"{target_rel}/", rule)
                    for rule in spec.authorized_protected_paths
                )
                if is_protected and not is_authorized:
                    extra_protected.add(report_name)
                    reasons.append(
                        f"Symlink {report_name!r} targets unauthorized protected "
                        f"path {target_rel!r}"
                    )
                    break
                if spec.allowed_paths:
                    in_allowed = any(
                        match_repo_path_rule(target_rel, rule)
                        or match_repo_path_rule(f"{target_rel}/", rule)
                        for rule in spec.allowed_paths
                    )
                    if not (in_allowed or is_authorized):
                        extra_outside.add(report_name)
                        reasons.append(
                            f"Symlink {report_name!r} targets path outside "
                            f"allowed_paths ({target_rel!r})"
                        )
                        break
        return sorted(extra_protected), sorted(extra_outside), reasons

    def check_path_boundaries(
        self,
        worktree_path: Path,
        base_sha: str,
        spec: SpecContract,
        *,
        grant: BoundaryApprovalGrant | None = None,
        spec_sha: str | None = None,
    ) -> PathBoundaryCheck:
        """Inspect diff paths against layered boundary policy, security guards, and grants."""
        working_records = self._collect_raw_diff_records(worktree_path, [base_sha])
        cached_records = self._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
        head_records = self._collect_raw_diff_records(worktree_path, [base_sha, "HEAD"])
        raw_untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )

        raw_changed = sorted(
            {
                item
                for item in (
                    *(rec.raw_path for rec in working_records),
                    *(rec.raw_path for rec in cached_records),
                    *raw_untracked,
                )
                if item and item != "."
            }
        )
        hidden_gitignores = self._discover_hidden_gitignores(worktree_path, base_sha, raw_changed)
        if hidden_gitignores:
            raw_changed = sorted({*raw_changed, *hidden_gitignores})

        raw_newly_ignored = self._collect_newly_ignored_files(worktree_path, base_sha, raw_changed)
        ignored_porcelain = self._collect_ignored_porcelain_paths(worktree_path)

        nonwaivable: set[BoundaryNonWaivableReason] = set()
        extra_protected: set[str] = set()
        extra_outside: set[str] = set()
        extra_reasons: list[str] = []

        if raw_newly_ignored:
            nonwaivable.add(BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT)
            suspicious_ignored: list[str] = []
            for raw_rel in raw_newly_ignored:
                norm_rel = _normalize_repo_rel_path(raw_rel)
                is_prot = bool(norm_rel) and any(
                    match_repo_path_rule(norm_rel, rule, case_insensitive=True)
                    for rule in self.protected_paths
                )
                outside = bool(spec.allowed_paths) and (
                    not norm_rel
                    or not any(match_repo_path_rule(norm_rel, rule) for rule in spec.allowed_paths)
                )
                if is_prot or outside or _ambiguous_path(raw_rel):
                    suspicious_ignored.append(raw_rel)
            if suspicious_ignored:
                raw_changed = sorted({*raw_changed, *suspicious_ignored})
            extra_reasons.append(
                "Untrusted newly ignored input(s) hidden by .gitignore changes: "
                + ", ".join(_display_path(p) for p in raw_newly_ignored[:5])
            )

        untrusted_ignored: list[str] = []
        for raw_ign in ignored_porcelain:
            clean_cache, found_sym = self._is_clean_controlled_cache(worktree_path, raw_ign)
            if found_sym:
                nonwaivable.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
            if not clean_cache:
                untrusted_ignored.append(raw_ign)
                nonwaivable.add(BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT)
                norm_ign = _normalize_repo_rel_path(raw_ign.rstrip("/"))
                disp_ign = _display_path(norm_ign if (norm_ign and norm_ign != ".") else raw_ign)
                is_prot_ign = bool(norm_ign) and any(
                    match_repo_path_rule(norm_ign, rule, case_insensitive=True)
                    or match_repo_path_rule(f"{norm_ign}/", rule, case_insensitive=True)
                    for rule in self.protected_paths
                )
                is_auth_ign = bool(norm_ign) and any(
                    match_repo_path_rule(norm_ign, rule) for rule in spec.authorized_protected_paths
                )
                if is_prot_ign and not is_auth_ign:
                    extra_protected.add(disp_ign)
                else:
                    extra_outside.add(disp_ign)
                extra_reasons.append(f"Untrusted ignored input in worktree: {disp_ign!r}")

        # Build operation-aware status inventory and detect unsupported Git entries (T/160000/U)
        status_by_key: dict[str, FileChangeKind] = {}
        for rec in working_records:
            status_by_key[rec.display_path] = _status_code_to_change_kind(rec.status_code)
        for rec in cached_records:
            status_by_key.setdefault(rec.display_path, _status_code_to_change_kind(rec.status_code))
        for raw_item in (*raw_untracked, *hidden_gitignores, *raw_newly_ignored):
            if raw_item and raw_item != ".":
                norm = _normalize_repo_rel_path(raw_item)
                key = _display_path(norm if (norm and norm != ".") else raw_item)
                status_by_key.setdefault(key, FileChangeKind.ADDED)

        for rec in (*working_records, *cached_records, *head_records):
            is_gitlink = rec.old_mode == "160000" or rec.new_mode == "160000"
            is_bad_status = rec.status_code not in {"A", "M", "D"}
            if is_gitlink or is_bad_status:
                nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
                extra_outside.add(rec.display_path)
                extra_reasons.append(
                    f"Unsupported Git entry (status={rec.status_code}, "
                    f"modes={rec.old_mode}->{rec.new_mode}) at {rec.display_path!r}"
                )

        file_statuses = [
            ChangedFileStatus(path=path, change_kind=kind)
            for path, kind in sorted(status_by_key.items())
        ]

        # Verify optional content-addressed grant strictly against committed HEAD (no dirty ride)
        verified_literal: set[str] = set()
        if grant is not None:
            head_sha = self.get_head_sha(worktree_path)
            effective_spec_sha = spec_sha or compute_spec_sha(spec)
            policy_digest = compute_boundary_policy_digest(
                self.protected_paths, self.boundary_policy
            )
            verified_literal = self.verify_boundary_grant(
                worktree_path,
                base_sha,
                head_sha,
                effective_spec_sha,
                policy_digest,
                grant,
            )
            if verified_literal:
                dirty_vs_head = (
                    {
                        rec.display_path
                        for rec in self._collect_raw_diff_records(worktree_path, ["HEAD"])
                    }
                    | {
                        rec.display_path
                        for rec in self._collect_raw_diff_records(
                            worktree_path, ["--cached", "HEAD"]
                        )
                    }
                    | {_display_path(_normalize_repo_rel_path(p) or p) for p in raw_untracked if p}
                )
                verified_literal -= dirty_vs_head

        dot_typo_roots = self.detect_dot_typo_roots(worktree_path, base_sha, file_statuses)
        diff_stats = self._compute_diff_budget_stats(
            worktree_path, base_sha, raw_untracked, len(file_statuses)
        )

        symlink_candidates = sorted(
            {
                *raw_changed,
                *raw_newly_ignored,
                *(p.rstrip("/") for p in untrusted_ignored if p.rstrip("/")),
                *(
                    rec.raw_path
                    for rec in (*cached_records, *head_records)
                    if rec.new_mode == "120000"
                ),
            }
        )
        sym_prot, sym_out, sym_reasons = self._validate_symlink_boundaries(
            worktree_path, symlink_candidates, spec
        )
        if sym_prot or sym_out or sym_reasons:
            nonwaivable.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
            extra_protected.update(sym_prot)
            extra_outside.update(sym_out)
            extra_reasons.extend(sym_reasons)

        # Sparse or hidden entries cannot prove that verification used the committed files.
        index = self._run_git(["ls-files", "-v", "-z"], cwd=worktree_path)
        for entry in self._split_nul_paths(index.stdout):
            if entry[0].islower() or entry[0] == "S":
                nonwaivable.add(BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE)
                extra_outside.add(_display_path(entry[2:]))
                extra_reasons.append(f"Unsafe index flags at {entry[2:]!r}")

        # Both the staged and committed tree can differ from the checked-out link.
        # Inspect changed modes and require the exact link blob we checked on disk.
        for rec in (*head_records, *cached_records):
            if rec.new_mode != "120000":
                continue
            target = worktree_path / rec.raw_path
            if target.is_symlink():
                blob = self._run_git(
                    ["cat-file", "blob", rec.new_oid], cwd=worktree_path, filesystem_io=True
                )
                if blob.stdout == os.readlink(target):
                    continue
            nonwaivable.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
            extra_outside.add(rec.display_path)
            extra_reasons.append(f"Masked Git symlink at {rec.raw_path!r}")

        base_check = evaluate_path_boundaries(
            changed_files=raw_changed,
            protected_paths=self.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
            file_statuses=file_statuses,
            boundary_policy=self.boundary_policy,
            verified_literal_paths=verified_literal,
            dot_typo_roots=dot_typo_roots,
            diff_stats=diff_stats,
            nonwaivable_reasons=sorted(nonwaivable, key=lambda r: r.value),
        )
        if not extra_protected and not extra_outside and not extra_reasons:
            return base_check

        merged_protected = sorted({*base_check.unauthorized_protected, *extra_protected})
        merged_outside = sorted({*base_check.outside_allowed, *extra_outside})
        merged_nonwaivable = sorted(
            {*base_check.nonwaivable_reasons, *nonwaivable}, key=lambda r: r.value
        )
        reasons = [r for r in (base_check.reason, *dict.fromkeys(extra_reasons)) if r]
        return PathBoundaryCheck(
            passed=False,
            changed_files=base_check.changed_files,
            unauthorized_protected=merged_protected,
            outside_allowed=merged_outside,
            reason="; ".join(reasons),
            file_statuses=base_check.file_statuses,
            advisory_outside_allowed=base_check.advisory_outside_allowed,
            added_test_files=base_check.added_test_files,
            modified_or_deleted_test_files=base_check.modified_or_deleted_test_files,
            verification_control_files=base_check.verification_control_files,
            dot_typo_roots=base_check.dot_typo_roots,
            diff_stats=base_check.diff_stats,
            nonwaivable_reasons=merged_nonwaivable,
        )

    def commit_all(self, worktree_path: Path, message: str) -> str:
        """Stage and commit worktree modifications with hooks disabled, returning HEAD SHA."""
        status = self._run_git(["status", "--porcelain"], cwd=worktree_path).stdout.strip()
        if status:
            self._run_git(["add", "-A"], cwd=worktree_path)
            self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "commit",
                    "-m",
                    message,
                ],
                cwd=worktree_path,
            )
        return self.get_head_sha(worktree_path)

    def get_diff(self, worktree_path: Path, base_sha: str) -> str:
        """Return unified diff between `base_sha` and current worktree state."""
        return self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                base_sha,
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout

    def get_diff_between(
        self, worktree_path: Path, from_sha: str, to_sha: str
    ) -> tuple[str, list[str]]:
        """Return exact incremental `(delta_diff_text, delta_changed_files)` between two SHAs."""
        diff_text = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                from_sha,
                to_sha,
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        raw_records = self._collect_raw_diff_records(worktree_path, [from_sha, to_sha])
        changed_files_set = {
            rec.display_path for rec in raw_records if rec.norm_path and rec.norm_path != "."
        }
        return diff_text, sorted(changed_files_set)

    def collect_diff_file_statuses(
        self, worktree_path: Path, from_sha: str, to_sha: str
    ) -> list[ChangedFileStatus]:
        """Return operation-aware file statuses between two commits via `--no-renames -z`."""
        raw_records = self._collect_raw_diff_records(worktree_path, [from_sha, to_sha])
        by_path: dict[str, FileChangeKind] = {}
        for rec in raw_records:
            if not rec.norm_path or rec.norm_path == ".":
                continue
            by_path[rec.display_path] = _status_code_to_change_kind(rec.status_code)
        return [
            ChangedFileStatus(path=path, change_kind=kind) for path, kind in sorted(by_path.items())
        ]

    @staticmethod
    def _unescape_git_quoted(inner: str) -> str:
        escapes = {
            "a": 0x07,
            "b": 0x08,
            "f": 0x0C,
            "n": 0x0A,
            "r": 0x0D,
            "t": 0x09,
            "v": 0x0B,
            "\\": ord("\\"),
            '"': ord('"'),
        }
        raw = bytearray()
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if (
                    i + 3 < n
                    and "0" <= nxt <= "3"
                    and "0" <= inner[i + 2] <= "7"
                    and "0" <= inner[i + 3] <= "7"
                ):
                    raw.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                if nxt in escapes:
                    raw.append(escapes[nxt])
                    i += 2
                    continue
                raw.extend(nxt.encode("utf-8"))
                i += 2
                continue
            raw.extend(ch.encode("utf-8"))
            i += 1
        return raw.decode("utf-8", errors="replace")

    @classmethod
    def _parse_no_renames_header_path(cls, line: str) -> str | None:
        rest = line[len("diff --git ") :].rstrip("\r\n")
        if not rest:
            return None
        if rest.startswith('"'):
            i = 1
            n = len(rest)
            while i < n:
                if rest[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if rest[i] == '"':
                    decoded = cls._unescape_git_quoted(rest[1:i])
                    return decoded[2:] if decoded.startswith("a/") else decoded
                i += 1
            return None
        if rest.startswith("a/"):
            search_from = 2
            last_pos = -1
            while True:
                pos = rest.find(" b/", search_from)
                if pos == -1:
                    break
                left = rest[2:pos]
                right = rest[pos + 3 :]
                if left == right:
                    return left
                last_pos = pos
                search_from = pos + 1
            if last_pos != -1:
                return rest[2:last_pos]
        return None

    @classmethod
    def _measure_no_renames_chunk_bytes(
        cls,
        diff_text: str,
        *,
        expected_change_kinds: Mapping[str, str] | None = None,
    ) -> dict[str, int]:
        """Measure canonical UTF-8 byte sizes per path across `--no-renames` diff chunks."""
        if not diff_text:
            return {}
        chunks: list[list[str]] = []
        current: list[str] = []
        for line in _split_lf_lines(diff_text):
            if line.startswith("diff --git "):
                if current:
                    chunks.append(current)
                current = [line]
            elif current:
                current.append(line)
        if current:
            chunks.append(current)

        totals: dict[str, int] = {}
        counts: dict[str, int] = {}
        for chunk_lines in chunks:
            raw_path = cls._parse_no_renames_header_path(chunk_lines[0])
            if not raw_path:
                raise WorkspaceError(
                    f"Unable to parse path from diff header: {chunk_lines[0].strip()!r}"
                )
            norm = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm or norm == ".":
                raise WorkspaceError(f"Invalid normalized diff path from header: {raw_path!r}")
            new_count = counts.get(norm, 0) + 1
            counts[norm] = new_count
            if expected_change_kinds is not None:
                expected_kind = expected_change_kinds.get(norm)
                max_chunks = 2 if expected_kind == "T" else 1
                if new_count > max_chunks:
                    raise WorkspaceError(
                        "Unexpected duplicate diff chunk for path "
                        f"{norm!r} (change_kind={expected_kind!r}, count={new_count}, "
                        f"max_allowed={max_chunks})"
                    )
            totals[norm] = totals.get(norm, 0) + len("".join(chunk_lines).encode("utf-8"))
        return totals

    def get_diff_manifest(
        self,
        worktree_path: Path,
        from_sha: str,
        to_sha: str | None = None,
    ) -> list[DiffManifestEntry]:
        """Return pinned hook-disabled `--no-renames -z` diff manifest entries.

        Supports both pinned SHA-to-SHA (`to_sha` set) and working-tree (`to_sha=None`) diffs,
        reconciling `--raw`, `--numstat`, and unified diff inventories fail-closed.
        """
        cleaned_from = from_sha.strip()
        if not cleaned_from or cleaned_from.startswith("-"):
            raise WorkspaceError(f"Invalid from_sha for diff manifest: {from_sha!r}")
        rev_args = [cleaned_from]
        if to_sha is not None:
            cleaned_to = to_sha.strip()
            if not cleaned_to or cleaned_to.startswith("-"):
                raise WorkspaceError(f"Invalid to_sha for diff manifest: {to_sha!r}")
            rev_args.append(cleaned_to)

        raw_records = self._collect_raw_diff_records(worktree_path, rev_args)
        raw_entries: dict[str, tuple[str, str, str]] = {}
        for rec in raw_records:
            if not rec.norm_path or rec.norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --raw manifest: {rec.raw_path!r}")
            if rec.display_path in raw_entries:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --raw manifest: {rec.display_path!r}"
                )
            raw_entries[rec.display_path] = (rec.status_code, rec.old_mode, rec.new_mode)

        numstat_proc = self._run_git(
            ["diff", "--no-color", "--numstat", "--no-renames", "-z", *rev_args, "--"],
            cwd=worktree_path,
        )
        numstat_records = [rec for rec in numstat_proc.stdout.split("\x00") if rec]
        binary_by_path: dict[str, bool] = {}
        for record in numstat_records:
            parts = record.split("\t", 2)
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git diff --numstat -z record: {record!r}")
            added_str, deleted_str, raw_path = parts
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --numstat manifest: {raw_path!r}")
            if norm_path in binary_by_path:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --numstat manifest: {norm_path!r}"
                )
            binary_by_path[norm_path] = added_str == "-" and deleted_str == "-"

        if set(raw_entries) != set(binary_by_path):
            missing_num = sorted(set(raw_entries) - set(binary_by_path))
            extra_num = sorted(set(binary_by_path) - set(raw_entries))
            raise WorkspaceError(
                "Unexplained diff manifest inventory mismatch between --raw and --numstat: "
                f"missing={missing_num}, extra={extra_num}"
            )

        if not raw_entries:
            return []

        diff_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                *rev_args,
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        )
        chunk_bytes = self._measure_no_renames_chunk_bytes(
            diff_proc.stdout,
            expected_change_kinds={path: meta[0] for path, meta in raw_entries.items()},
        )
        if set(chunk_bytes) != set(raw_entries):
            missing_diff = sorted(set(raw_entries) - set(chunk_bytes))
            extra_diff = sorted(set(chunk_bytes) - set(raw_entries))
            raise WorkspaceError(
                "Unexplained diff manifest inventory mismatch between --raw and unified diff: "
                f"missing={missing_diff}, extra={extra_diff}"
            )

        return [
            DiffManifestEntry(
                path=path,
                change_kind=raw_entries[path][0],
                old_mode=raw_entries[path][1],
                new_mode=raw_entries[path][2],
                byte_size=chunk_bytes[path],
                is_binary=binary_by_path[path],
            )
            for path in sorted(raw_entries)
        ]

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return deterministic SHA-256 digest over HEAD, status, and working-tree diff."""
        head_sha = self.get_head_sha(worktree_path)
        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=worktree_path,
        ).stdout
        diff_head = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--submodule=short",
                "HEAD",
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        diff_cached = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--submodule=short",
                "--cached",
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        untracked = sorted(
            self._split_nul_paths(
                self._run_git(
                    ["ls-files", "--others", "--exclude-standard", "-z"],
                    cwd=worktree_path,
                ).stdout
            )
        )
        hasher = hashlib.sha256()
        for label, part in (
            ("HEAD", head_sha),
            ("STATUS", status_out),
            ("DIFF_HEAD", diff_head),
            ("DIFF_CACHED", diff_cached),
        ):
            hasher.update(label.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(os.fsencode(part))
            hasher.update(b"\0")
        for rel in untracked:
            target = worktree_path / rel
            hasher.update(b"UNTRACKED\0")
            hasher.update(os.fsencode(rel))
            hasher.update(b"\0")
            if target.is_symlink():
                hasher.update(os.readlink(target).encode("utf-8", errors="surrogateescape"))
            elif target.is_file():
                hasher.update(target.read_bytes())
            hasher.update(b"\0")
        return hasher.hexdigest()

    def get_head_sha(self, worktree_path: Path) -> str:
        """Return full HEAD commit SHA inside `worktree_path`."""
        return self._run_git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()

    def get_tree_oid(self, worktree_path: Path, ref: str = "HEAD") -> str:
        """Return full Git tree OID for `ref` inside `worktree_path` (hook-disabled)."""
        cleaned_ref = ref.strip()
        if not cleaned_ref or cleaned_ref.startswith("-"):
            raise WorkspaceError(f"Invalid Git ref for tree OID lookup: {ref!r}")
        return self._run_git(
            ["rev-parse", "--verify", f"{cleaned_ref}^{{tree}}"],
            cwd=worktree_path,
        ).stdout.strip()

    def read_pinned_file_lines(
        self, worktree_path: Path, ref: str, file_path: str
    ) -> list[str] | None:
        """Read UTF-8 lines of `file_path` pinned at Git `ref` (hook-disabled), or None."""
        cleaned_ref = ref.strip()
        if not cleaned_ref or cleaned_ref.startswith("-"):
            return None
        if "\x00" in file_path:
            return None
        norm = _normalize_repo_rel_path(file_path)
        if (
            not norm
            or norm == "."
            or norm.startswith("/")
            or norm.endswith("/")
            or ".." in norm.split("/")
        ):
            return None
        proc = self._run_git(
            ["cat-file", "blob", f"{cleaned_ref}:{norm}"],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.splitlines()

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` inside `worktree_path` with sanitized env & isolated HOME."""
        extra_env: dict[str, str] = {
            "FORGECRUISE_WORKTREE_DIR": str(worktree_path),
            "FORGECRUISE_REPO_DIR": str(self.repo_root),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if self.state_dir is not None:
            extra_env["FORGECRUISE_STATE_DIR"] = str(self.state_dir)
        if self.project_id:
            extra_env["FORGECRUISE_PROJECT_ID"] = self.project_id

        sem_ctx = self.verify_semaphore if self.verify_semaphore is not None else nullcontext()
        with sem_ctx, tempfile.TemporaryDirectory(prefix="fc-verify-home-") as isolated_home:
            env = build_sanitized_env(
                include_engine_python=self.include_engine_python,
                extra_env=extra_env,
                isolated_home=isolated_home,
            )
            if self.prepend_worktree_pythonpath:
                existing_pp = env.get("PYTHONPATH", "").strip()
                env["PYTHONPATH"] = (
                    f"{worktree_path}{os.pathsep}{existing_pp}"
                    if existing_pp
                    else str(worktree_path)
                )
            res = run_subprocess_bounded(
                ["/bin/sh", "-c", verify_cmd],
                cwd=worktree_path,
                env=env,
                timeout_sec=self.verify_timeout_sec,
                stop_event=stop_event,
            )
            if res.timed_out:
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=124,
                    stdout=res.stdout,
                    stderr=f"Verification timed out after {self.verify_timeout_sec}s",
                    duration_ms=res.duration_ms,
                )
            if res.cancelled:
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr="Verification cancelled by stop signal",
                    duration_ms=res.duration_ms,
                )
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                duration_ms=res.duration_ms,
            )

    def _invoke_run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Call `self.run_verify` forwarding `stop_event` only when subclasses accept it."""
        if stop_event is not None:
            try:
                sig = inspect.signature(self.run_verify)
                if "stop_event" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    return self.run_verify(worktree_path, verify_cmd, stop_event=stop_event)
            except (TypeError, ValueError):
                pass
        return self.run_verify(worktree_path, verify_cmd)

    def run_verify_with_trial_merge(
        self,
        worktree_path: Path,
        target_branch: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against an ephemeral detached trial-merge scratch worktree."""
        target_sha = self._resolve_target_sha(target_branch)
        head_sha = self.get_head_sha(worktree_path)
        anc = self._run_git(
            ["merge-base", "--is-ancestor", target_sha, head_sha],
            cwd=worktree_path,
            check=False,
        )
        if anc.returncode == 0:
            return self._invoke_run_verify(worktree_path, verify_cmd, stop_event=stop_event)

        base_state_dir = self.state_dir or self.worktrees_root.parent
        scratch_root = base_state_dir / "trial-merge-scratch"
        scratch_root.mkdir(parents=True, exist_ok=True)
        scratch_dir = scratch_root / uuid4().hex

        try:
            with self.repo_locks.git_admin():
                self._run_git(
                    ["worktree", "add", "--detach", "--", str(scratch_dir), head_sha],
                    check=True,
                )
            merge_proc = self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    target_sha,
                ],
                cwd=scratch_dir,
                check=False,
            )
            if merge_proc.returncode != 0:
                self._run_git(["merge", "--abort"], cwd=scratch_dir, check=False)
                detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=1,
                    stdout=merge_proc.stdout,
                    stderr=f"Trial merge with {target_branch!r} failed: {detail}",
                    duration_ms=0,
                )
            return self._invoke_run_verify(scratch_dir, verify_cmd, stop_event=stop_event)
        finally:
            with self.repo_locks.git_admin():
                if scratch_dir.exists():
                    proc_rm = self._run_git(
                        ["worktree", "remove", "--force", str(scratch_dir)],
                        check=False,
                    )
                    if proc_rm.returncode != 0 and scratch_dir.exists():
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                self._run_git(["worktree", "prune"], check=False)

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an isolated worktree directory cleanly."""
        if worktree_path.resolve() == self.repo_root.resolve():
            raise WorkspaceError("Refusing to remove primary checkout")
        with self.repo_locks.git_admin():
            if worktree_path.exists():
                proc = self._run_git(
                    ["worktree", "remove", "--force", str(worktree_path)],
                    check=False,
                )
                if proc.returncode != 0 and worktree_path.exists():
                    shutil.rmtree(worktree_path, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)
