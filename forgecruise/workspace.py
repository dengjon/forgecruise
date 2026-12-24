"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import selectors
import shutil
import signal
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

from forgecruise.config import worktrees_dir_path
from forgecruise.models import (
    CommandExecutionResult,
    DiffManifestEntry,
    PathBoundaryCheck,
    SpecContract,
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


def paths_may_overlap(paths_a: list[str], paths_b: list[str]) -> bool:
    """Conservatively return True if two `allowed_paths` rule lists can match a common path.

    Returns True when either list is empty (unrestricted Spec conservatively conflicts with any
    sibling Spec on the same branch under `path_overlap_policy: defer`).
    """
    if not paths_a or not paths_b:
        return True
    norm_list_a = [norm for raw in paths_a if (norm := _normalize_repo_rel_path(raw))]
    norm_list_b = [norm for raw in paths_b if (norm := _normalize_repo_rel_path(raw))]
    if not norm_list_a or not norm_list_b:
        return True
    return any(
        _path_rules_may_overlap(rule_a, rule_b) for rule_a in norm_list_a for rule_b in norm_list_b
    )


def _display_path(path: str) -> str:
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def _ambiguous_path(path: str) -> bool:
    return path != path.strip() or "\\" in path or path != _display_path(path)


def evaluate_path_boundaries(
    *,
    changed_files: list[str],
    protected_paths: list[str],
    allowed_paths: list[str],
    authorized_protected_paths: list[str],
) -> PathBoundaryCheck:
    """Deterministically check changed files against `protected_paths` and `allowed_paths`."""
    deduped = sorted(
        {
            norm
            for item in changed_files
            if item.strip() and (norm := _normalize_repo_rel_path(item))
        }
    )
    ambiguous = sorted({_display_path(item) for item in changed_files if _ambiguous_path(item)})
    deduped = sorted({_display_path(item) for item in deduped} | set(ambiguous))
    unauthorized_protected: list[str] = []
    outside_allowed: list[str] = list(ambiguous)

    for rel_file in deduped:
        is_protected = any(
            match_repo_path_rule(rel_file, rule, case_insensitive=True) for rule in protected_paths
        )
        is_authorized = any(
            match_repo_path_rule(rel_file, rule) for rule in authorized_protected_paths
        )
        if is_protected and not is_authorized:
            unauthorized_protected.append(rel_file)

        if allowed_paths:
            in_allowed = any(match_repo_path_rule(rel_file, rule) for rule in allowed_paths)
            if not (in_allowed or is_authorized) and rel_file not in outside_allowed:
                outside_allowed.append(rel_file)

    reasons: list[str] = []
    if unauthorized_protected:
        joined = ", ".join(unauthorized_protected)
        reasons.append(f"Touched protected_paths without authorization: {joined}")
    if outside_allowed:
        joined = ", ".join(outside_allowed)
        reasons.append(f"Touched files outside allowed_paths: {joined}")

    passed = not unauthorized_protected and not outside_allowed
    return PathBoundaryCheck(
        passed=passed,
        changed_files=deduped,
        unauthorized_protected=unauthorized_protected,
        outside_allowed=outside_allowed,
        reason="; ".join(reasons),
    )


class GitWorktreeSandbox:
    """Control-plane isolated Git worktree sandbox enforcing hook disabling & clean env."""

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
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
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = self.git_timeout_sec if timeout_sec is None else timeout_sec
        cmd = [
            self.git_bin,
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
            cwd=cwd or self.repo_root,
            env=env,
            timeout_sec=effective_timeout,
            stdin_text=stdin_text,
            # NUL records must round-trip through Git and on-disk symlink checks.
            filesystem_io=filesystem_io or "-z" in args,
            preserve_newlines=preserve_newlines,
            supervise=False,
        )
        stderr = (
            f"Git command timed out after {effective_timeout}s" if res.timed_out else res.stderr
        )
        proc = subprocess.CompletedProcess(cmd, res.returncode, stdout=res.stdout, stderr=stderr)
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(f"Git command failed ({' '.join(args)}): {detail}")
        return proc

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

    def resolve_local_branch_sha(self, branch: str) -> str:
        """Resolve strictly local `refs/heads/<branch>` tip SHA (never `origin/<branch>`)."""
        cleaned = branch.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid local branch name: {branch!r}")
        local_ref = f"refs/heads/{cleaned}"
        proc = self._run_git(["rev-parse", "--verify", f"{local_ref}^{{commit}}"], check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(
                f"Local branch {cleaned!r} does not exist in {self.repo_root}: {detail}"
            )
        return proc.stdout.strip()

    def worktree_path_for(self, spec_id: str) -> Path:
        """Return the canonical isolated worktree directory path for `spec_id`."""
        return self.worktrees_root / spec_id.strip().upper()

    def _list_git_worktrees(self, *, check: bool = False) -> list[tuple[Path, str | None]]:
        """Parse `git worktree list --porcelain` into `(worktree_path, branch_ref)` pairs."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=check)
        if proc.returncode != 0:
            return []

        entries: list[tuple[Path, str | None]] = []
        current_path: Path | None = None
        current_branch: str | None = None

        for raw_line in proc.stdout.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                if current_path is not None:
                    entries.append((current_path, current_branch))
                    current_path = None
                    current_branch = None
                continue
            if line.startswith("worktree "):
                if current_path is not None:
                    entries.append((current_path, current_branch))
                current_path = Path(line[len("worktree ") :])
                current_branch = None
            elif line.startswith("branch "):
                current_branch = line[len("branch ") :].strip()

        if current_path is not None:
            entries.append((current_path, current_branch))
        return entries

    def _resolve_branch_worktree_conflict(self, branch_name: str, target_worktree: Path) -> None:
        """Clean stale internal worktrees holding `branch_name` or fail fast on external ones."""
        entries = self._list_git_worktrees(check=False)
        if not entries:
            return

        target_ref = f"refs/heads/{branch_name}"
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

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        """Create a brand-new worktree via `-b` (never `-B`), failing closed on conflicts."""
        cleaned_task_id = task_id.strip()
        if (
            not cleaned_task_id
            or cleaned_task_id in {".", ".."}
            or "/" in cleaned_task_id
            or "\\" in cleaned_task_id
            or "\x00" in cleaned_task_id
        ):
            raise WorkspaceError(f"Invalid task_id for worktree creation: {task_id!r}")

        cleaned_branch = branch_name.strip()
        if (
            not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            raise WorkspaceError(f"Invalid branch_name for worktree creation: {branch_name!r}")

        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")

        with self.repo_locks.git_admin():
            if self.worktrees_root.is_symlink():
                raise WorkspaceError(
                    f"Refusing to create worktree under symlinked root: {self.worktrees_root}"
                )
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            resolved_root = self.worktrees_root.resolve(strict=True)
            worktree_path = self.worktree_path_for(cleaned_task_id)
            if worktree_path.parent.resolve() != resolved_root:
                raise WorkspaceError(
                    f"Worktree path {worktree_path} escapes configured root {resolved_root}"
                )
            if worktree_path.is_symlink() or worktree_path.exists():
                raise WorkspaceError(
                    f"Refusing to overwrite existing worktree path: {worktree_path}"
                )

            existing_branch = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{cleaned_branch}"],
                check=False,
            )
            if existing_branch.returncode == 0:
                raise WorkspaceError(
                    f"Refusing to overwrite existing local branch {cleaned_branch!r}"
                )

            self._run_git(
                ["rev-parse", "--verify", f"{cleaned_base}^{{commit}}"],
                check=True,
            )
            self._run_git(
                ["worktree", "add", "-b", cleaned_branch, "--", str(worktree_path), cleaned_base],
                check=True,
            )
            return worktree_path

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

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of local `refs/heads/<base_branch>`."""
        cleaned_sha = ancestor_sha.strip()
        cleaned_branch = base_branch.strip()
        if (
            not cleaned_sha
            or cleaned_sha.startswith("-")
            or "\x00" in cleaned_sha
            or any(ch.isspace() for ch in cleaned_sha)
            or not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            return False
        proc = self._run_git(
            ["merge-base", "--is-ancestor", cleaned_sha, f"refs/heads/{cleaned_branch}"],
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

    def _collect_raw_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        """Collect raw NUL-delimited changed, untracked, and hidden `.gitignore` paths."""
        working_vs_base = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-renames", "--name-only", "-z", base_sha, "--"],
                cwd=worktree_path,
            ).stdout
        )
        cached_vs_base = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-renames", "--name-only", "-z", "--cached", base_sha, "--"],
                cwd=worktree_path,
            ).stdout
        )
        untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )
        raw_changed = sorted(
            {
                item
                for item in (*working_vs_base, *cached_vs_base, *untracked)
                if item and item != "."
            }
        )
        hidden_gitignores = self._discover_hidden_gitignores(worktree_path, base_sha, raw_changed)
        if hidden_gitignores:
            raw_changed = sorted({*raw_changed, *hidden_gitignores})
        return raw_changed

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
        self, worktree_path: Path, base_sha: str, spec: SpecContract
    ) -> PathBoundaryCheck:
        """Inspect diff paths against `spec.allowed_paths` and project `protected_paths`."""
        raw_changed = self._collect_raw_changed_files(worktree_path, base_sha)
        raw_newly_ignored = self._collect_newly_ignored_files(worktree_path, base_sha, raw_changed)
        if raw_newly_ignored:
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

        base_check = evaluate_path_boundaries(
            changed_files=raw_changed,
            protected_paths=self.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )
        symlink_candidates = sorted({*raw_changed, *raw_newly_ignored})
        sym_prot, sym_out, sym_reasons = self._validate_symlink_boundaries(
            worktree_path, symlink_candidates, spec
        )
        # Sparse or hidden entries cannot prove that verification used the committed files.
        index = self._run_git(["ls-files", "-v", "-z"], cwd=worktree_path)
        for entry in self._split_nul_paths(index.stdout):
            if entry[0].islower() or entry[0] == "S":
                sym_out.append(_display_path(entry[2:]))
                sym_reasons.append(f"Unsafe index flags at {entry[2:]!r}")

        # Both the staged and committed tree can differ from the checked-out link.
        # Inspect changed modes and require the exact link blob we checked on disk.
        for revisions in ([base_sha, "HEAD"], ["--cached", base_sha]):
            raw = self._run_git(
                ["diff", "--raw", "--no-renames", "--no-abbrev", "-z", *revisions, "--"],
                cwd=worktree_path,
            )
            records = self._split_nul_paths(raw.stdout)
            for meta, path in zip(records[::2], records[1::2], strict=True):
                fields = meta.split()
                if fields[1] != "120000":
                    continue
                target = worktree_path / path
                if target.is_symlink():
                    blob = self._run_git(
                        ["cat-file", "blob", fields[3]], cwd=worktree_path, filesystem_io=True
                    )
                    if blob.stdout == os.readlink(target):
                        continue
                sym_out.append(_display_path(path))
                sym_reasons.append(f"Masked Git symlink at {path!r}")
        if not sym_prot and not sym_out and not sym_reasons:
            return base_check

        merged_protected = sorted({*base_check.unauthorized_protected, *sym_prot})
        merged_outside = sorted({*base_check.outside_allowed, *sym_out})
        reasons = [r for r in (base_check.reason, *sym_reasons) if r]
        return PathBoundaryCheck(
            passed=False,
            changed_files=base_check.changed_files,
            unauthorized_protected=merged_protected,
            outside_allowed=merged_outside,
            reason="; ".join(reasons),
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
        raw_names = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-color", "--no-renames", "--name-only", "-z", from_sha, to_sha, "--"],
                cwd=worktree_path,
            ).stdout
        )
        changed_files_set = {
            norm for item in raw_names if (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
        return diff_text, sorted(_display_path(path) for path in changed_files_set)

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

    @staticmethod
    def _validate_pinned_rev(rev: str, *, label: str) -> str:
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

    def _get_raw_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")
        cleaned_head = self._validate_pinned_rev(head_sha, label="head_sha")
        raw_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--name-status",
                "--no-renames",
                "-z",
                f"{cleaned_base}..{cleaned_head}",
                "--",
            ],
            cwd=worktree_path,
        )
        tokens = raw_proc.stdout.split("\x00")
        if tokens and tokens[-1] == "":
            tokens.pop()
        if len(tokens) % 2 != 0:
            raise WorkspaceError(
                "Malformed git diff --name-status --no-renames -z output (odd NUL token count)"
            )
        entries: list[tuple[str, str]] = []
        for raw_status, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
            status = raw_status.strip().upper()[:1]
            if not status:
                raise WorkspaceError(
                    f"Malformed git diff --name-status status token: {raw_status!r}"
                )
            if not raw_path or raw_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --name-status output: {raw_path!r}")
            entries.append((status, raw_path))
        return entries

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        """Return pinned `(status, path)` pairs from `diff --name-status --no-renames -z`."""
        raw_entries = self._get_raw_diff_name_status(worktree_path, base_sha, head_sha)
        normalized: list[tuple[str, str]] = []
        for status, raw_path in raw_entries:
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --name-status output: {raw_path!r}")
            normalized.append((status, norm_path))
        normalized.sort(key=lambda item: (item[1], item[0]))
        return normalized

    def get_patch_between(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        *,
        stat: bool = False,
    ) -> str:
        """Return deterministic binary/full-index patch (or `--stat`) for `base_sha..head_sha`."""
        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")
        cleaned_head = self._validate_pinned_rev(head_sha, label="head_sha")
        rev_range = f"{cleaned_base}..{cleaned_head}"
        if stat:
            args = [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--stat",
                rev_range,
                "--",
            ]
        else:
            args = [
                "diff",
                "--no-color",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                rev_range,
                "--",
            ]
        return self._run_git(args, cwd=worktree_path, preserve_newlines=True).stdout

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        """Safely remove untracked verify artifacts without touching tracked files or hooks."""
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to clean symlinked worktree path: {worktree_path}")
        try:
            resolved_wt = worktree_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Cannot clean nonexistent worktree path {worktree_path}: {exc}"
            ) from exc
        if not resolved_wt.is_dir():
            raise WorkspaceError(f"Worktree path is not a directory: {resolved_wt}")
        if resolved_wt == self.repo_root.resolve():
            raise WorkspaceError("Refusing to clean primary checkout")

        registered = False
        for wt_entry, _branch_ref in self._list_git_worktrees(check=True):
            try:
                if wt_entry.resolve(strict=True) == resolved_wt:
                    registered = True
                    break
            except OSError:
                continue
        if not registered:
            raise WorkspaceError(f"Refusing to clean unregistered worktree path: {resolved_wt}")

        self._run_git(["clean", "-fdx"], cwd=resolved_wt, check=True)

    def _find_local_ff_collisions(self, base_sha: str, head_sha: str) -> list[str]:
        """Detect untracked or ignored filesystem collisions against `base_sha..head_sha`."""
        raw_diff = self._get_raw_diff_name_status(self.repo_root, base_sha, head_sha)
        if not raw_diff:
            return []

        incoming_paths = [raw_path for _status, raw_path in raw_diff]
        collisions: set[str] = set()

        chunk_size = 500
        for idx in range(0, len(incoming_paths), chunk_size):
            chunk = incoming_paths[idx : idx + chunk_size]
            proc = self._run_git(
                ["--literal-pathspecs", "ls-files", "--others", "-z", "--", *chunk],
                cwd=self.repo_root,
                check=True,
            )
            collisions.update(self._split_nul_paths(proc.stdout))

        non_dir_ancestors: set[str] = set()
        for raw_path in incoming_paths:
            parts = raw_path.split("/")
            for depth in range(1, len(parts)):
                anc = "/".join(parts[:depth])
                full_anc = self.repo_root / anc
                if os.path.lexists(full_anc) and (
                    os.path.islink(full_anc) or not os.path.isdir(full_anc)
                ):
                    non_dir_ancestors.add(anc)

        if non_dir_ancestors:
            anc_list = sorted(non_dir_ancestors)
            for idx in range(0, len(anc_list), chunk_size):
                chunk = anc_list[idx : idx + chunk_size]
                proc = self._run_git(
                    ["--literal-pathspecs", "ls-files", "--others", "-z", "--", *chunk],
                    cwd=self.repo_root,
                    check=True,
                )
                collisions.update(self._split_nul_paths(proc.stdout))

        for status, raw_path in raw_diff:
            if status != "A":
                continue
            full_path = self.repo_root / raw_path
            if os.path.isdir(full_path) and not os.path.islink(full_path):
                tracked = self._run_git(
                    ["--literal-pathspecs", "ls-files", "-z", "--", raw_path],
                    cwd=self.repo_root,
                    check=True,
                ).stdout
                if not tracked:
                    collisions.add(raw_path)

        return sorted(_display_path(item) for item in collisions)

    def _check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str | None,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        cleaned_base_branch = base_branch.strip()
        if (
            not cleaned_base_branch
            or cleaned_base_branch.startswith("-")
            or "\x00" in cleaned_base_branch
            or any(ch.isspace() for ch in cleaned_base_branch)
        ):
            return False, f"Invalid base_branch: {base_branch!r}"
        try:
            cleaned_base_sha = self._validate_pinned_rev(
                expected_base_sha, label="expected_base_sha"
            )
            cleaned_head_sha = self._validate_pinned_rev(
                expected_head_sha, label="expected_head_sha"
            )
        except WorkspaceError as exc:
            return False, str(exc)

        cleaned_branch_name: str | None = None
        if branch_name is not None:
            cleaned_branch_name = branch_name.strip()
            if (
                not cleaned_branch_name
                or cleaned_branch_name.startswith("-")
                or "\x00" in cleaned_branch_name
                or any(ch.isspace() for ch in cleaned_branch_name)
            ):
                return False, f"Invalid branch_name: {branch_name!r}"

        # 1. Absence of in-progress Git operations (checked first so rebase/bisect report clearly).
        git_dir_proc = self._run_git(["rev-parse", "--git-dir"], cwd=self.repo_root, check=False)
        if git_dir_proc.returncode != 0 or not git_dir_proc.stdout.strip():
            detail = git_dir_proc.stderr.strip() or git_dir_proc.stdout.strip() or "unknown error"
            return False, f"Failed to resolve Git directory for {self.repo_root}: {detail}"
        raw_git_dir = Path(git_dir_proc.stdout.strip())
        git_dir = raw_git_dir if raw_git_dir.is_absolute() else (self.repo_root / raw_git_dir)
        in_progress_markers = (
            "MERGE_HEAD",
            "REBASE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_LOG",
            "rebase-merge",
            "rebase-apply",
        )
        active_ops = [marker for marker in in_progress_markers if os.path.lexists(git_dir / marker)]
        if active_ops:
            return (
                False,
                f"In-progress Git operation detected ({', '.join(active_ops)}); "
                "finish or abort it before landing.",
            )

        # 2. Symbolic branch check on primary checkout.
        sym_proc = self._run_git(
            ["symbolic-ref", "--quiet", "HEAD"], cwd=self.repo_root, check=False
        )
        expected_base_ref = f"refs/heads/{cleaned_base_branch}"
        if sym_proc.returncode != 0:
            return (
                False,
                f"Primary checkout HEAD is detached; expected symbolic branch "
                f"{expected_base_ref!r}.",
            )
        actual_sym = sym_proc.stdout.strip()
        if actual_sym != expected_base_ref:
            return (
                False,
                f"Primary checkout is on {actual_sym!r}; expected {expected_base_ref!r}.",
            )

        # 3. Zero base drift against strictly local refs/heads/<base_branch>.
        try:
            actual_base_sha = self.resolve_local_branch_sha(cleaned_base_branch)
        except WorkspaceError as exc:
            return False, str(exc)
        if actual_base_sha != cleaned_base_sha:
            return (
                False,
                f"Base branch {cleaned_base_branch!r} drifted: expected {cleaned_base_sha}, "
                f"found {actual_base_sha}.",
            )
        head_proc = self._run_git(
            ["rev-parse", "--verify", "HEAD^{commit}"], cwd=self.repo_root, check=False
        )
        if head_proc.returncode != 0 or head_proc.stdout.strip() != cleaned_base_sha:
            return (
                False,
                f"Primary checkout HEAD does not match expected base SHA {cleaned_base_sha}.",
            )

        # 4. Candidate SHA intact (and candidate branch SHA match when provided).
        if cleaned_branch_name is not None:
            try:
                actual_candidate_sha = self.resolve_local_branch_sha(cleaned_branch_name)
            except WorkspaceError as exc:
                return False, str(exc)
            if actual_candidate_sha != cleaned_head_sha:
                return (
                    False,
                    f"Candidate branch {cleaned_branch_name!r} SHA mismatch: expected "
                    f"{cleaned_head_sha}, found {actual_candidate_sha}.",
                )
        candidate_proc = self._run_git(
            ["rev-parse", "--verify", f"{cleaned_head_sha}^{{commit}}"],
            cwd=self.repo_root,
            check=False,
        )
        if candidate_proc.returncode != 0 or candidate_proc.stdout.strip() != cleaned_head_sha:
            detail = candidate_proc.stderr.strip() or candidate_proc.stdout.strip()
            return (
                False,
                f"Candidate commit {cleaned_head_sha!r} is missing or not a full commit SHA"
                + (f": {detail}" if detail else "."),
            )
        anc_proc = self._run_git(
            ["merge-base", "--is-ancestor", cleaned_base_sha, cleaned_head_sha],
            cwd=self.repo_root,
            check=False,
        )
        if anc_proc.returncode != 0:
            return (
                False,
                f"Cannot fast-forward: {cleaned_base_sha} is not an ancestor of "
                f"{cleaned_head_sha}.",
            )

        # 5. Clean index and tracked working tree.
        tracked_status = self._run_git(
            ["status", "--porcelain", "--untracked-files=no"],
            cwd=self.repo_root,
            check=True,
        ).stdout
        if tracked_status:
            return (
                False,
                "Primary checkout has uncommitted staged or unstaged changes; "
                "commit or stash them before landing.",
            )

        # 6. Zero untracked or ignored file collisions with incoming diff.
        try:
            collisions = self._find_local_ff_collisions(cleaned_base_sha, cleaned_head_sha)
        except WorkspaceError as exc:
            return False, str(exc)
        if collisions:
            joined = ", ".join(collisions)
            return (
                False,
                f"Untracked or ignored file collision(s) would be overwritten by merge: {joined}",
            )

        return True, ""

    def check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        """Verify zero-drift, clean-tree, zero-collision preconditions for local ff-only landing."""
        return self._check_local_ff_landing_preconditions(
            base_branch=base_branch,
            expected_base_sha=expected_base_sha,
            branch_name=branch_name,
            expected_head_sha=expected_head_sha,
        )

    def execute_local_ff_merge(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        expected_head_sha: str,
    ) -> str:
        """Execute fail-closed `merge --ff-only --no-overwrite-ignore` under per-branch lock."""
        cleaned_base_branch = base_branch.strip()
        if (
            not cleaned_base_branch
            or cleaned_base_branch.startswith("-")
            or "\x00" in cleaned_base_branch
            or any(ch.isspace() for ch in cleaned_base_branch)
        ):
            raise WorkspaceError(f"Invalid base_branch: {base_branch!r}")
        cleaned_base_sha = self._validate_pinned_rev(expected_base_sha, label="expected_base_sha")
        cleaned_head_sha = self._validate_pinned_rev(expected_head_sha, label="expected_head_sha")

        with self.repo_locks.merge_branch(cleaned_base_branch):
            ok, reason = self._check_local_ff_landing_preconditions(
                base_branch=cleaned_base_branch,
                expected_base_sha=cleaned_base_sha,
                branch_name=None,
                expected_head_sha=cleaned_head_sha,
            )
            if not ok:
                raise WorkspaceError(f"Refusing local ff-only merge: {reason}")

            self._run_git(
                ["merge", "--ff-only", "--no-overwrite-ignore", cleaned_head_sha],
                cwd=self.repo_root,
                check=True,
            )
            landed_sha = self.resolve_local_branch_sha(cleaned_base_branch)
            if landed_sha != cleaned_head_sha:
                raise WorkspaceError(
                    f"Unexpected post-merge SHA on {cleaned_base_branch!r}: "
                    f"expected {cleaned_head_sha}, found {landed_sha}"
                )
            return landed_sha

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
        cleaned_from = self._validate_pinned_rev(from_sha, label="from_sha for diff manifest")
        rev_args = [cleaned_from]
        if to_sha is not None:
            cleaned_to = self._validate_pinned_rev(to_sha, label="to_sha for diff manifest")
            rev_args.append(cleaned_to)

        raw_proc = self._run_git(
            ["diff", "--no-color", "--raw", "--no-renames", "--no-abbrev", "-z", *rev_args, "--"],
            cwd=worktree_path,
        )
        raw_tokens = raw_proc.stdout.split("\x00")
        if raw_tokens and raw_tokens[-1] == "":
            raw_tokens.pop()
        if len(raw_tokens) % 2 != 0:
            raise WorkspaceError(
                "Malformed git diff --raw --no-renames -z output (odd NUL token count)"
            )

        raw_entries: dict[str, tuple[str, str, str]] = {}
        for meta, raw_path in zip(raw_tokens[::2], raw_tokens[1::2], strict=True):
            fields = meta.lstrip(":").split()
            if len(fields) != 5:
                raise WorkspaceError(f"Malformed git diff --raw metadata record: {meta!r}")
            old_mode, new_mode, _old_oid, _new_oid, status_code = fields
            change_kind = status_code[:1].upper() or "M"
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --raw manifest: {raw_path!r}")
            if norm_path in raw_entries:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --raw manifest: {norm_path!r}"
                )
            raw_entries[norm_path] = (change_kind, old_mode, new_mode)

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
        cache_dir: Path | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` inside `worktree_path` with sanitized env & isolated HOME."""
        from forgecruise.detect import strip_host_toolchain_env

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

        cache_overrides: dict[str, str] = {}
        if cache_dir is not None:
            if cache_dir.is_symlink():
                raise WorkspaceError(f"Refusing to use symlinked cache_dir: {cache_dir}")
            cache_dir.mkdir(parents=True, exist_ok=True)
            resolved_cache = cache_dir.resolve(strict=True)
            if not resolved_cache.is_dir():
                raise WorkspaceError(f"Verify cache_dir is not a directory: {resolved_cache}")
            sub_specs = (
                ("XDG_CACHE_HOME", resolved_cache / "xdg"),
                ("PIP_CACHE_DIR", resolved_cache / "pip"),
                ("GOCACHE", resolved_cache / "go-build"),
                ("GOMODCACHE", resolved_cache / "go-mod"),
                ("CARGO_HOME", resolved_cache / "cargo"),
            )
            for env_key, sub_path in sub_specs:
                if sub_path.is_symlink():
                    raise WorkspaceError(
                        f"Refusing to use symlinked verify cache subdirectory: {sub_path}"
                    )
                sub_path.mkdir(parents=True, exist_ok=True)
                resolved_sub = sub_path.resolve(strict=True)
                if not resolved_sub.is_relative_to(resolved_cache):
                    raise WorkspaceError(
                        f"Verify cache subdirectory {sub_path} escaped {resolved_cache}"
                    )
                cache_overrides[env_key] = str(resolved_sub)

        sem_ctx = self.verify_semaphore if self.verify_semaphore is not None else nullcontext()
        with sem_ctx, tempfile.TemporaryDirectory(prefix="fc-verify-home-") as isolated_home:
            env = strip_host_toolchain_env(
                build_sanitized_env(
                    base_env=strip_host_toolchain_env(os.environ),
                    include_engine_python=self.include_engine_python,
                    extra_env=extra_env,
                    isolated_home=isolated_home,
                )
            )
            if cache_overrides:
                env.update(cache_overrides)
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

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        """Verify direct-child registration, branch, and cleanliness before `git worktree remove`.

        Never falls back to `shutil.rmtree`.
        """
        cleaned_branch = expected_branch.strip()
        if (
            not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            raise WorkspaceError(f"Invalid expected_branch: {expected_branch!r}")

        cleaned_head = expected_head_sha.strip()
        if not allow_dirty:
            cleaned_head = self._validate_pinned_rev(expected_head_sha, label="expected_head_sha")

        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")

        try:
            resolved_expected_root = expected_root.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Expected worktrees root does not exist ({expected_root}): {exc}"
            ) from exc
        if not resolved_expected_root.is_dir():
            raise WorkspaceError(
                f"Expected worktrees root is not a directory: {resolved_expected_root}"
            )

        try:
            resolved_wt = worktree_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(f"Worktree path does not exist ({worktree_path}): {exc}") from exc
        if not resolved_wt.is_dir():
            raise WorkspaceError(f"Worktree path is not a directory: {resolved_wt}")
        if resolved_wt == self.repo_root.resolve():
            raise WorkspaceError("Refusing to remove primary checkout")
        if resolved_wt.parent != resolved_expected_root:
            raise WorkspaceError(
                f"Refusing to remove worktree {resolved_wt}: not a direct child of "
                f"{resolved_expected_root}"
            )

        expected_ref = f"refs/heads/{cleaned_branch}"
        with self.repo_locks.git_admin():
            matched = False
            matched_branch: str | None = None
            for wt_entry, branch_ref in self._list_git_worktrees(check=True):
                try:
                    if wt_entry.resolve(strict=True) == resolved_wt:
                        matched = True
                        matched_branch = branch_ref
                        break
                except OSError:
                    continue
            if not matched:
                raise WorkspaceError(f"Refusing to remove unregistered worktree: {resolved_wt}")
            if matched_branch != expected_ref:
                raise WorkspaceError(
                    f"Refusing to remove worktree {resolved_wt}: expected branch "
                    f"{expected_ref!r}, found {matched_branch!r}"
                )

            if not allow_dirty:
                status_out = self._run_git(
                    ["status", "--porcelain", "--untracked-files=all"],
                    cwd=resolved_wt,
                    check=True,
                ).stdout
                if status_out != "":
                    raise WorkspaceError(
                        f"Refusing to remove dirty worktree {resolved_wt}: "
                        "uncommitted or untracked changes present"
                    )
                actual_head = self.get_head_sha(resolved_wt)
                if actual_head != cleaned_head:
                    raise WorkspaceError(
                        f"Refusing to remove worktree {resolved_wt}: HEAD {actual_head} "
                        f"does not match expected {cleaned_head}"
                    )

            rm_args = (
                ["worktree", "remove", "--force", "--", str(resolved_wt)]
                if allow_dirty
                else [
                    "-c",
                    "status.showUntrackedFiles=all",
                    "worktree",
                    "remove",
                    "--",
                    str(resolved_wt),
                ]
            )
            self._run_git(rm_args, check=True)
            self._run_git(["worktree", "prune"], check=True)

    def delete_local_branch(self, branch_name: str, *, force: bool = False) -> None:
        """Delete local `branch_name` under `repo_locks.git_admin()` (`-d` unless `force=True`)."""
        cleaned = branch_name.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid local branch name: {branch_name!r}")
        flag = "-D" if force else "-d"
        with self.repo_locks.git_admin():
            self._run_git(["branch", flag, "--", cleaned], check=True)
