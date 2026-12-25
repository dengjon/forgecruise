"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import inspect
import json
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
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import PrivateAttr

from forgecruise.config import (
    VERIFY_ENV_ALLOWED_KEYS,
    VERIFY_ENV_CASE_PAIRS,
    VERIFY_PROXY_ENV_KEYS,
    BoundaryPolicyConfig,
    compute_boundary_policy_digest,
    validate_verify_cache_dir,
    validate_verify_env_allowlist,
    validate_verify_env_value,
    validate_verify_proxy_url,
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


@dataclass(frozen=True)
class TransientVerifyFailure:
    """Safe control-plane metadata for an exhausted transient verification infra failure."""

    reason_code: str
    attempts: int
    max_attempts: int


@dataclass(frozen=True)
class MergeTreeProbeResult:
    """Deterministic hook-disabled NUL `git merge-tree` probe result for `(T, H)`."""

    status: Literal["clean", "conflict", "error"]
    target_sha: str
    head_sha: str
    tree_oid: str | None = None
    conflict_files: tuple[str, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class ConflictBlock:
    """Line-indexed span `[start_line, end_line)` of an original Git merge conflict block."""

    start_line: int
    end_line: int
    marker_width: int
    has_diff3_base: bool = False


@dataclass(frozen=True)
class FileConflictLocalization:
    """Anchored conflict-block localization and exact non-conflict regions for one file."""

    path: str
    mode: str
    marker_width: int
    blocks: tuple[ConflictBlock, ...]
    non_conflict_segments: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class ActiveConflictMerge:
    """Pinned controller state for an in-progress `--no-commit --no-ff` conflict merge."""

    worktree_path: Path
    head_sha: str
    target_sha: str
    merge_base_sha: str
    conflict_paths: tuple[str, ...]
    conflict_modes: dict[str, str]
    localizations: dict[str, FileConflictLocalization]
    non_conflict_index: dict[str, tuple[str, str]]


@dataclass(frozen=True)
class ConflictMergeStartResult:
    """Result of attempting to open an in-progress conflict merge in a clean worktree."""

    status: Literal["conflict", "clean", "rejected", "error"]
    active_merge: ActiveConflictMerge | None = None
    reason: str = ""


@dataclass(frozen=True)
class ConflictStageResult:
    """Result of validating, controller-staging, and checking `T -> W` on conflict edits."""

    ok: bool
    tree_oid: str | None = None
    path_boundary_violation: bool = False
    boundary_check: PathBoundaryCheck | None = None
    reason: str = ""


@dataclass(frozen=True)
class ConflictCommitResult:
    """Result of committing a 2-parent conflict merge commit and verifying `[H, T]` / `W`."""

    ok: bool
    head_sha: str | None = None
    tree_oid: str | None = None
    parents: tuple[str, ...] = ()
    post_commit_invariant_failed: bool = False
    isolated_candidate_sha: str | None = None
    reason: str = ""


_NON_CONTENT_MERGE_MARKERS: tuple[str, ...] = (
    "CONFLICT (rename",
    "CONFLICT (modify/delete",
    "CONFLICT (file/directory",
    "CONFLICT (directory/file",
    "CONFLICT (add/add",
    "CONFLICT (submodule",
    "CONFLICT (binary",
    "Cannot merge binary files",
)

_STANDARD_CONFLICT_MARKER_RE = re.compile(
    r"^(?:<{7,}(?:[ \t].*)?|\|{7,}(?:[ \t].*)?|={7,}[ \t]*|>{7,}(?:[ \t].*)?)$"
)


def _strip_line_eol(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1]
    return line


def _is_conflict_marker_line(line: str, *, marker_width: int = 7) -> bool:
    """Return True if `line` starts with a standard (>=7) or custom-width conflict marker."""
    stripped = _strip_line_eol(line)
    if _STANDARD_CONFLICT_MARKER_RE.match(stripped):
        return True
    if 1 <= marker_width < 7:
        w = int(marker_width)
        custom_re = re.compile(
            rf"^(?:<{{{w},}}(?:[ \t].*)?|\|{{{w},}}(?:[ \t].*)?"
            rf"|={{{w},}}[ \t]*|>{{{w},}}(?:[ \t].*)?)$"
        )
        return bool(custom_re.match(stripped))
    return False


def _is_subsequence_contiguous(needle: Sequence[str], haystack: Sequence[str]) -> bool:
    """Return True if `needle` appears as a contiguous slice inside `haystack` (EOL-normalized)."""
    if not needle:
        return True
    norm_needle = [_strip_line_eol(ln) for ln in needle]
    norm_haystack = [_strip_line_eol(ln) for ln in haystack]
    n_len = len(norm_needle)
    h_len = len(norm_haystack)
    if n_len > h_len:
        return False
    first = norm_needle[0]
    for idx in range(h_len - n_len + 1):
        if norm_haystack[idx] == first and norm_haystack[idx : idx + n_len] == norm_needle:
            return True
    return False


def _localize_conflict_blocks(
    *,
    path: str,
    mode: str,
    marker_width: int,
    target_sha: str,
    base_lines: list[str],
    ours_lines: list[str],
    theirs_lines: list[str],
    merged_lines: list[str],
) -> FileConflictLocalization | None:
    """Localize Git-generated conflict blocks and preserve pre-existing non-conflict regions.

    Returns `None` if conflict blocks cannot be unambiguously localized (fail-closed).
    """
    if marker_width < 1 or not target_sha:
        return None
    start_prefix = "<" * marker_width + " HEAD"
    base_prefix = "|" * marker_width
    sep_exact = "=" * marker_width
    end_prefix = ">" * marker_width + " "

    def _matches_end(raw: str) -> bool:
        stripped = _strip_line_eol(raw)
        if not stripped.startswith(end_prefix):
            return False
        label = stripped[len(end_prefix) :].strip()
        if not label:
            return False
        return label == target_sha or (len(label) >= 7 and target_sha.startswith(label))

    def _matches_start(raw: str) -> bool:
        return _strip_line_eol(raw) == start_prefix

    def _matches_sep(raw: str) -> bool:
        return _strip_line_eol(raw) == sep_exact

    def _matches_base(raw: str) -> bool:
        stripped = _strip_line_eol(raw)
        return stripped == base_prefix or stripped.startswith(base_prefix + " ")

    allowed_preexisting = {_strip_line_eol(ln) for ln in (*ours_lines, *theirs_lines, *base_lines)}

    blocks: list[ConflictBlock] = []
    idx = 0
    total = len(merged_lines)
    while idx < total:
        if _matches_start(merged_lines[idx]):
            start_idx = idx
            scan = idx + 1
            base_idx: int | None = None
            sep_idx: int | None = None
            end_idx: int | None = None
            malformed = False
            while scan < total:
                cur = merged_lines[scan]
                if _matches_start(cur):
                    malformed = True
                    break
                if sep_idx is None:
                    if _matches_base(cur):
                        if base_idx is not None:
                            malformed = True
                            break
                        base_idx = scan
                    elif _matches_sep(cur):
                        sep_idx = scan
                    elif _matches_end(cur):
                        malformed = True
                        break
                else:
                    if _matches_sep(cur) or _matches_base(cur):
                        malformed = True
                        break
                    if _matches_end(cur):
                        end_idx = scan
                        break
                scan += 1

            matched_git_block = False
            if not malformed and sep_idx is not None and end_idx is not None:
                ours_end = base_idx if base_idx is not None else sep_idx
                ours_payload = merged_lines[start_idx + 1 : ours_end]
                theirs_payload = merged_lines[sep_idx + 1 : end_idx]
                base_ok = base_idx is None or _is_subsequence_contiguous(
                    merged_lines[base_idx + 1 : sep_idx], base_lines
                )
                if (
                    _is_subsequence_contiguous(ours_payload, ours_lines)
                    and _is_subsequence_contiguous(theirs_payload, theirs_lines)
                    and base_ok
                ):
                    matched_git_block = True

            if matched_git_block:
                assert end_idx is not None
                blocks.append(
                    ConflictBlock(
                        start_line=start_idx,
                        end_line=end_idx + 1,
                        marker_width=marker_width,
                        has_diff3_base=base_idx is not None,
                    )
                )
                idx = end_idx + 1
            else:
                if _strip_line_eol(merged_lines[idx]) not in allowed_preexisting:
                    return None
                idx += 1
        else:
            if _matches_end(merged_lines[idx]):
                return None
            idx += 1

    if not blocks:
        return None

    segments: list[tuple[str, ...]] = []
    cursor = 0
    for blk in blocks:
        segments.append(tuple(merged_lines[cursor : blk.start_line]))
        cursor = blk.end_line
    segments.append(tuple(merged_lines[cursor:]))

    # Every line-start conflict marker remaining outside localized blocks MUST be pre-existing
    # (present verbatim in ours, theirs, or base); any newly synthesized stray marker fails closed.
    for seg in segments:
        for ln in seg:
            if (
                _is_conflict_marker_line(ln, marker_width=marker_width)
                and _strip_line_eol(ln) not in allowed_preexisting
            ):
                return None

    return FileConflictLocalization(
        path=path,
        mode=mode,
        marker_width=marker_width,
        blocks=tuple(blocks),
        non_conflict_segments=tuple(segments),
    )


def _extract_resolved_block_slices(
    loc: FileConflictLocalization,
    resolved_lines: list[str],
) -> list[list[str]] | None:
    """Verify non-conflict segments are unchanged in order and return resolved block slices."""
    segs = loc.non_conflict_segments
    if len(segs) != len(loc.blocks) + 1:
        return None

    prefix = segs[0]
    suffix = segs[-1]
    if len(resolved_lines) < len(prefix) + len(suffix):
        return None
    if prefix and tuple(resolved_lines[: len(prefix)]) != prefix:
        return None
    if suffix and tuple(resolved_lines[len(resolved_lines) - len(suffix) :]) != suffix:
        return None

    mid_start = len(prefix)
    mid_end = len(resolved_lines) - len(suffix)
    if len(segs) == 2:
        return [resolved_lines[mid_start:mid_end]]

    slices: list[list[str]] = []
    cursor = mid_start
    for seg in segs[1:-1]:
        seg_len = len(seg)
        if seg_len == 0:
            slices.append([])
            continue
        found_at: int | None = None
        for pos in range(cursor, mid_end - seg_len + 1):
            if tuple(resolved_lines[pos : pos + seg_len]) == seg:
                found_at = pos
                break
        if found_at is None:
            return None
        slices.append(resolved_lines[cursor:found_at])
        cursor = found_at + seg_len
    slices.append(resolved_lines[cursor:mid_end])
    return slices


class _VerifyExecutionResult(CommandExecutionResult):
    """Internal verify result carrying control-plane-only transient retry metadata."""

    _attempts: int = PrivateAttr(default=1)
    _max_attempts: int = PrivateAttr(default=1)
    _transient_reason_code: str | None = PrivateAttr(default=None)
    _transient_exhausted: bool = PrivateAttr(default=False)
    _timed_out: bool = PrivateAttr(default=False)
    _cancelled: bool = PrivateAttr(default=False)

    @classmethod
    def create(
        cls,
        *,
        command: str,
        exit_code: int,
        stdout: str = "",
        stderr: str = "",
        duration_ms: int = 0,
        attempts: int = 1,
        max_attempts: int = 1,
        transient_reason_code: str | None = None,
        transient_exhausted: bool = False,
        timed_out: bool = False,
        cancelled: bool = False,
    ) -> _VerifyExecutionResult:
        obj = cls(
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
        )
        obj._attempts = attempts
        obj._max_attempts = max_attempts
        obj._transient_reason_code = transient_reason_code
        obj._transient_exhausted = transient_exhausted
        obj._timed_out = timed_out
        obj._cancelled = cancelled
        return obj

    @property
    def attempts(self) -> int:
        return self._attempts

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @property
    def transient_reason_code(self) -> str | None:
        return self._transient_reason_code

    @property
    def transient_exhausted(self) -> bool:
        return self._transient_exhausted

    @property
    def timed_out(self) -> bool:
        return self._timed_out

    @property
    def cancelled(self) -> bool:
        return self._cancelled


def extract_transient_verify_failure(
    result: CommandExecutionResult,
) -> TransientVerifyFailure | None:
    """Return transient infra metadata iff `result` is an exhausted internal verify result."""
    if (
        isinstance(result, _VerifyExecutionResult)
        and result.transient_exhausted
        and result.transient_reason_code
    ):
        return TransientVerifyFailure(
            reason_code=result.transient_reason_code,
            attempts=result.attempts,
            max_attempts=result.max_attempts,
        )
    return None


_CERT_VERIFY_ERROR_RE = re.compile(
    r"(?:"
    r"\bCERT_[A-Z0-9_]+\b"
    r"|\bUNABLE_TO_VERIFY_LEAF_SIGNATURE\b"
    r"|\bUNABLE_TO_GET_ISSUER_CERT(?:_LOCALLY)?\b"
    r"|\bSELF_SIGNED_CERT_IN_CHAIN\b"
    r"|\bDEPTH_ZERO_SELF_SIGNED_CERT\b"
    r"|\bERR_TLS_CERT_ALTNAME_INVALID\b"
    r"|\bCERTIFICATE_VERIFY_FAILED\b"
    r"|x509:\s*certificate"
    r")",
    re.IGNORECASE,
)

_CONFLICTING_VERIFY_FAILURE_RE = re.compile(
    r"(?:"
    r"\bAssertionError\b"
    r"|Traceback \(most recent call last\):"
    r"|={3,}\s*(?:FAILURES|ERRORS)\s*={3,}"
    r"|short test summary info"
    r"|(?:^|\n)\s*FAILED\s+\S+::"
    r"|(?:^|\n)\s*FAIL\s+\S+\.(?:test|spec)\.[jt]sx?\b"
    r"|(?:^|\n)\s*---\s*FAIL:"
    r"|test result:\s*FAILED"
    r"|\b\d+\s+failed\b"
    r"|(?:^|\n)\s*E\s+assert\b"
    r"|\berror\s+TS\d+:"
    r"|\berror\[E\d+\]:"
    r"|Found\s+\d+\s+errors?\s+in\s+\d+\s+files?"
    r"|would reformat\b"
    r"|\b(?:SyntaxError|ReferenceError|NameError|ImportError|ModuleNotFoundError):"
    r"|\bTypeError:(?!\s*fetch failed\b)"
    r"|npm\s+(?:error|ERR!)\s+Lifecycle script\b"
    r"|CONFLICT\s*\("
    r"|Trial merge with\b.*\bfailed:"
    r"|Automatic merge failed"
    r"|merge conflict"
    r")",
    re.IGNORECASE,
)

_PKG_MANAGER_NETWORK_CONTEXT_RE = re.compile(
    r"(?:"
    r"\bnpm\s+(?:error|ERR!|warn|http)\b"
    r"|\bERR_PNPM_[A-Z0-9_]+\b"
    r"|\bpnpm\s+(?:ERR_PNPM|error)\b"
    r"|\byarn\b.*(?:error|network|ETIMEDOUT|ECONNRESET)"
    r"|\bcorepack\b"
    r"|\bFetchError:"
    r"|request to https?://\S+ failed"
    r"|registry\.npmjs\.org"
    r"|pypi\.org|files\.pythonhosted\.org"
    r"|pip\._vendor\.urllib3"
    r"|Could not fetch URL"
    r"|error:\s*Failed to download"
    r")",
    re.IGNORECASE,
)

_TRANSIENT_TRANSPORT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ERR_SSL_BAD_RECORD_TYPE", re.compile(r"\bERR_SSL_BAD_RECORD_TYPE\b")),
    ("ECONNRESET", re.compile(r"\bECONNRESET\b")),
    ("ETIMEDOUT", re.compile(r"\b(?:ETIMEDOUT|ESOCKETTIMEDOUT)\b")),
    ("EAI_AGAIN", re.compile(r"\bEAI_AGAIN\b")),
    ("ENOTFOUND", re.compile(r"\bENOTFOUND\b")),
    ("SOCKET_HANG_UP", re.compile(r"\bsocket hang up\b", re.IGNORECASE)),
    ("FETCH_FAILED", re.compile(r"\bfetch failed\b", re.IGNORECASE)),
)


def _classify_transient_verify_failure(
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool,
    cancelled: bool,
) -> str | None:
    """Conservatively classify package-manager transient network/TLS transport failures."""
    if timed_out or cancelled or exit_code in {0, 124, 137, 143}:
        return None
    combined = "\n".join(part for part in (stdout, stderr) if part).strip()
    if not combined:
        return None
    if _CERT_VERIFY_ERROR_RE.search(combined):
        return None
    if _CONFLICTING_VERIFY_FAILURE_RE.search(combined):
        return None
    if not _PKG_MANAGER_NETWORK_CONTEXT_RE.search(combined):
        return None
    for reason_code, pattern in _TRANSIENT_TRANSPORT_PATTERNS:
        if pattern.search(combined):
            return reason_code
    return None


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


def _clean_repo_rel_path_raw(raw: str) -> str:
    """Clean a repo-relative path without Unicode normalization (preserves raw Git path bytes)."""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    trailing_slash = cleaned.endswith("/")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts:
        return "." if "." in cleaned else ""
    joined = "/".join(parts)
    return f"{joined}/" if trailing_slash else joined


def _normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path preserving dotfiles/dotdirs and Unicode NFC."""
    return _clean_repo_rel_path_raw(unicodedata.normalize("NFC", raw))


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
    cleaned_grant_base = grant.base_sha.strip()
    cleaned_grant_head = grant.head_sha.strip()
    if (
        not cleaned_base
        or cleaned_base.startswith("-")
        or not cleaned_head
        or cleaned_head.startswith("-")
        or not cleaned_grant_base
        or cleaned_grant_base.startswith("-")
        or not cleaned_grant_head
        or cleaned_grant_head.startswith("-")
        or not spec_sha.strip()
        or not policy_digest.strip()
    ):
        return set()

    if grant.spec_sha != spec_sha.strip() or grant.policy_digest != policy_digest.strip():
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

    if cleaned_grant_base != cleaned_base:
        # Accept an advanced base_sha (e.g. post-conflict 2-parent merge commit M=[H, T]
        # or drift target merge) ONLY when grant.base_sha is a common ancestor of both
        # grant.head_sha and cleaned_base, and cleaned_base itself is merged into cleaned_head.
        # Exact blob/mode verification below still fails closed if cleaned_base modified the path.
        if cleaned_grant_base != cleaned_grant_head:
            grant_anc = _run_git_hardened(
                ["merge-base", "--is-ancestor", cleaned_grant_base, cleaned_grant_head],
                cwd=worktree_path,
                git_bin=git_bin,
                timeout_sec=timeout_sec,
                check=False,
            )
            if grant_anc.returncode != 0:
                return set()
        base_anc = _run_git_hardened(
            ["merge-base", "--is-ancestor", cleaned_grant_base, cleaned_base],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            check=False,
        )
        if base_anc.returncode != 0:
            return set()
        merged_anc = _run_git_hardened(
            ["merge-base", "--is-ancestor", cleaned_base, cleaned_head],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            check=False,
        )
        if merged_anc.returncode != 0:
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

    raw_keys_set: set[str] = set()
    ambiguous_set: set[str] = set()
    unsafe_raw_set: set[str] = set()
    norm_to_raw_keys: dict[str, set[str]] = {}

    for item in changed_files:
        if not item.strip():
            continue
        is_amb = _ambiguous_path(item)
        is_unsafe = _is_unsafe_repo_path(item)
        if is_amb:
            disp = _display_path(item)
            ambiguous_set.add(disp)
            raw_keys_set.add(disp)
        if is_unsafe:
            disp = _display_path(item)
            unsafe_raw_set.add(disp)
            raw_keys_set.add(disp)
        if not is_amb and not is_unsafe:
            raw_clean = _clean_repo_rel_path_raw(item)
            if raw_clean and raw_clean != ".":
                disp = _display_path(raw_clean)
                raw_keys_set.add(disp)
                norm = _normalize_repo_rel_path(raw_clean)
                if norm and norm != ".":
                    norm_to_raw_keys.setdefault(norm, set()).add(disp)

    status_by_raw: dict[str, FileChangeKind] = {}
    status_by_norm: dict[str, FileChangeKind] = {}
    if file_statuses:
        for entry in file_statuses:
            raw_entry = _clean_repo_rel_path_raw(entry.path)
            raw_key = _display_path(raw_entry if (raw_entry and raw_entry != ".") else entry.path)
            status_by_raw[raw_key] = entry.change_kind
            norm_entry = _normalize_repo_rel_path(entry.path)
            if norm_entry and norm_entry != ".":
                norm_disp = _display_path(norm_entry)
                status_by_norm.setdefault(norm_disp, entry.change_kind)
                if not _ambiguous_path(entry.path) and not _is_unsafe_repo_path(entry.path):
                    norm_to_raw_keys.setdefault(norm_entry, set()).add(raw_key)

    colliding_raw: set[str] = set()
    for raw_variants in norm_to_raw_keys.values():
        if len(raw_variants) > 1:
            colliding_raw.update(raw_variants)

    if ambiguous_set or unsafe_raw_set or colliding_raw:
        merged_nonwaivable.add(BoundaryNonWaivableReason.UNSAFE_PATH)

    deduped = sorted(raw_keys_set)

    resolved_statuses: list[ChangedFileStatus] = []
    for path in deduped:
        if path in status_by_raw:
            kind = status_by_raw[path]
        elif path not in colliding_raw:
            norm_p = _normalize_repo_rel_path(path)
            kind = status_by_norm.get(_display_path(norm_p), FileChangeKind.MODIFIED)
        else:
            kind = FileChangeKind.MODIFIED
        resolved_statuses.append(ChangedFileStatus(path=path, change_kind=kind))

    status_lookup = {entry.path: entry.change_kind for entry in resolved_statuses}

    unauthorized_protected: list[str] = []
    outside_allowed: list[str] = sorted(ambiguous_set | unsafe_raw_set | colliding_raw)
    advisory_outside_allowed: list[str] = []
    added_test_files: list[str] = []
    modified_or_deleted_test_files: list[str] = []
    verification_control_files: list[str] = []
    verified_approved_paths: list[str] = []

    for rel_file in deduped:
        change_kind = status_lookup.get(rel_file, FileChangeKind.MODIFIED)
        is_unsafe_or_colliding = (
            rel_file in colliding_raw or rel_file in ambiguous_set or rel_file in unsafe_raw_set
        )
        is_exact_granted = (not is_unsafe_or_colliding) and (rel_file in verified_exact)
        if is_exact_granted:
            verified_approved_paths.append(rel_file)
        is_authorized = is_exact_granted or (
            (not is_unsafe_or_colliding)
            and any(match_repo_path_rule(rel_file, rule) for rule in authorized_protected_paths)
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
    verified_approved_paths = sorted(set(verified_approved_paths))
    ordered_nonwaivable = sorted(merged_nonwaivable, key=lambda r: r.value)

    reasons: list[str] = []
    if colliding_raw:
        joined = ", ".join(sorted(colliding_raw))
        reasons.append(f"Ambiguous canonical path collision: {joined}")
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
        verified_approved_paths=verified_approved_paths,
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
        verify_env_allowlist: Sequence[str] | None = None,
        verify_proxy_url: str | None = None,
        verify_cache_dir: str | None = None,
        verify_transient_retries: int = 0,
        verify_total_budget_sec: int | None = None,
        verify_retry_backoff_sec: float = 2.0,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
        repo_locks: GitRepoLocks | None = None,
        verify_semaphore: threading.Semaphore | None = None,
    ) -> None:
        if isinstance(verify_transient_retries, bool) or not (0 <= verify_transient_retries <= 3):
            raise WorkspaceError("Invalid verify_transient_retries: expected integer in 0..3.")
        if verify_total_budget_sec is not None and (
            isinstance(verify_total_budget_sec, bool) or verify_total_budget_sec < 1
        ):
            raise WorkspaceError("Invalid verify_total_budget_sec: expected positive integer.")
        validated_allowlist = validate_verify_env_allowlist(
            verify_env_allowlist, err_cls=WorkspaceError
        )
        validated_proxy = (
            validate_verify_proxy_url(
                verify_proxy_url, key_name="verify_proxy_url", err_cls=WorkspaceError
            )
            if verify_proxy_url is not None
            else None
        )
        validated_cache = (
            validate_verify_cache_dir(
                verify_cache_dir, key_name="verify_cache_dir", err_cls=WorkspaceError
            )
            if verify_cache_dir is not None
            else None
        )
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
        self.verify_env_allowlist: tuple[str, ...] = tuple(validated_allowlist)
        self.verify_proxy_url = validated_proxy
        self.verify_cache_dir = validated_cache
        self.verify_transient_retries = verify_transient_retries
        self.verify_total_budget_sec = verify_total_budget_sec
        self.verify_retry_backoff_sec = max(0.0, float(verify_retry_backoff_sec))
        self.author_name = author_name
        self.author_email = author_email
        self.repo_locks = repo_locks or GitRepoLocks()
        self.verify_semaphore = verify_semaphore
        self._trusted_cache_lock = threading.Lock()
        self._trusted_verify_caches: dict[str, dict[str, str]] = {}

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

    def probe_merge_tree(
        self,
        target_sha: str,
        head_sha: str,
        *,
        cwd: Path | None = None,
    ) -> MergeTreeProbeResult:
        """Run hook-disabled NUL-delimited `git merge-tree` classifying `clean|conflict|error`."""
        clean_target = target_sha.strip()
        clean_head = head_sha.strip()
        if (
            not clean_target
            or not clean_head
            or clean_target.startswith("-")
            or clean_head.startswith("-")
        ):
            return MergeTreeProbeResult(
                status="error",
                target_sha=clean_target,
                head_sha=clean_head,
                error="Invalid target_sha or head_sha for merge-tree probe.",
            )
        for label, sha in (("target", clean_target), ("head", clean_head)):
            chk = self._run_git(
                ["rev-parse", "--verify", f"{sha}^{{commit}}"],
                cwd=cwd,
                check=False,
            )
            if chk.returncode != 0:
                detail = chk.stderr.strip() or chk.stdout.strip() or f"exit {chk.returncode}"
                return MergeTreeProbeResult(
                    status="error",
                    target_sha=clean_target,
                    head_sha=clean_head,
                    error=f"Pinned {label} commit {sha!r} unavailable: {detail}",
                )

        merge_proc = self._run_git(
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                "-z",
                clean_target,
                clean_head,
            ],
            cwd=cwd,
            check=False,
        )
        tokens = merge_proc.stdout.split("\x00")
        tree_oid = tokens[0].strip() if tokens else ""
        if merge_proc.returncode == 0:
            return MergeTreeProbeResult(
                status="clean",
                target_sha=clean_target,
                head_sha=clean_head,
                tree_oid=tree_oid or None,
                conflict_files=(),
            )
        if merge_proc.returncode == 1:
            conflicts = tuple(sorted({tok for tok in tokens[1:] if tok}))
            return MergeTreeProbeResult(
                status="conflict",
                target_sha=clean_target,
                head_sha=clean_head,
                tree_oid=tree_oid or None,
                conflict_files=conflicts,
            )
        detail = (
            merge_proc.stderr.strip()
            or merge_proc.stdout.strip()
            or f"exit {merge_proc.returncode}"
        )
        return MergeTreeProbeResult(
            status="error",
            target_sha=clean_target,
            head_sha=clean_head,
            error=f"git merge-tree failed: {detail}",
        )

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

        probe = self.probe_merge_tree(target_sha, source_sha)
        if probe.status == "clean":
            return True, [], commits_ahead
        if probe.status == "conflict":
            return False, list(probe.conflict_files), commits_ahead
        raise WorkspaceError(
            f"git merge-tree failed for {source_branch!r} -> {target_branch!r}: {probe.error}"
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

    def _read_git_dir(self, worktree_path: Path) -> Path | None:
        proc = self._run_git(["rev-parse", "--git-dir"], cwd=worktree_path, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        raw = Path(proc.stdout.strip())
        return raw if raw.is_absolute() else (worktree_path / raw).resolve()

    def _read_merge_head(self, worktree_path: Path) -> str | None:
        proc = self._run_git(
            ["rev-parse", "--verify", "-q", "MERGE_HEAD"], cwd=worktree_path, check=False
        )
        if proc.returncode != 0:
            return None
        sha = proc.stdout.strip()
        return sha or None

    def _is_self_owned_clean_worktree(self, worktree_path: Path) -> str | None:
        """Return `None` iff `worktree_path` is a clean, self-owned linked worktree."""
        try:
            resolved_wt = worktree_path.resolve(strict=True)
            resolved_root = self.worktrees_root.resolve()
            resolved_repo = self.repo_root.resolve()
        except OSError as exc:
            return f"Worktree path {worktree_path} unavailable: {exc}"
        if resolved_wt == resolved_repo:
            return "Refusing conflict merge inside primary repository checkout."
        if resolved_wt == resolved_root or not resolved_wt.is_relative_to(resolved_root):
            return f"Refusing conflict merge outside managed worktrees root: {worktree_path}"
        if not resolved_wt.is_dir():
            return f"Worktree path {worktree_path} is not a directory."
        git_marker = resolved_wt / ".git"
        if not git_marker.is_file():
            return f"Worktree {worktree_path} is not a linked Git worktree."
        git_dir = self._read_git_dir(worktree_path)
        if git_dir is None:
            return f"Cannot resolve Git metadata directory for {worktree_path}."
        for state_name in (
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "REBASE_HEAD",
            "rebase-merge",
            "rebase-apply",
            "BISECT_LOG",
        ):
            if (git_dir / state_name).exists():
                return f"Worktree {worktree_path} already has in-progress Git state ({state_name})."

        status_proc = self._run_git(
            ["status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=worktree_path,
            check=False,
        )
        if status_proc.returncode != 0 or status_proc.stdout:
            return f"Worktree {worktree_path} is dirty; refusing conflict merge."

        idx_flags = self._run_git(["ls-files", "-v", "-z"], cwd=worktree_path, check=False)
        if idx_flags.returncode != 0:
            return f"Failed to inspect index flags in {worktree_path}."
        for entry in self._split_nul_paths(idx_flags.stdout):
            if entry[0].islower() or entry[0] == "S":
                return f"Unsafe index flag in {worktree_path} at {entry[2:]!r}."
        return None

    def _parse_ls_files_stage(
        self, worktree_path: Path
    ) -> tuple[dict[str, tuple[str, str]], dict[str, dict[int, tuple[str, str]]]]:
        proc = self._run_git(["ls-files", "--stage", "-z"], cwd=worktree_path, check=True)
        stage0: dict[str, tuple[str, str]] = {}
        unmerged: dict[str, dict[int, tuple[str, str]]] = {}
        for record in self._split_nul_paths(proc.stdout):
            meta, sep, raw_path = record.partition("\t")
            if not sep or not raw_path:
                raise WorkspaceError(f"Malformed git ls-files --stage record: {record!r}")
            parts = meta.split()
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git ls-files --stage metadata: {meta!r}")
            mode, oid, stage_str = parts
            stage = int(stage_str)
            if stage == 0:
                stage0[raw_path] = (mode, oid)
            else:
                unmerged.setdefault(raw_path, {})[stage] = (mode, oid)
        return stage0, unmerged

    def _read_blob_bytes(self, worktree_path: Path, oid: str) -> bytes | None:
        proc = self._run_git(
            ["cat-file", "blob", oid],
            cwd=worktree_path,
            check=False,
            filesystem_io=True,
        )
        if proc.returncode != 0:
            return None
        return os.fsencode(proc.stdout)

    def _read_tree_entry(
        self, worktree_path: Path, commit_sha: str, rel_path: str
    ) -> tuple[str, str] | None:
        proc = self._run_git(
            ["ls-tree", "-z", commit_sha, "--", rel_path],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None
        records = self._split_nul_paths(proc.stdout)
        if len(records) != 1:
            return None
        meta, sep, entry_path = records[0].partition("\t")
        if not sep or entry_path != rel_path:
            return None
        parts = meta.split()
        if len(parts) != 3 or parts[1] != "blob":
            return None
        return parts[0], parts[2]

    def _inspect_conflict_gitattributes(
        self, worktree_path: Path, paths: Sequence[str]
    ) -> tuple[dict[str, int] | None, str]:
        """Inspect `.gitattributes` on `paths`; return `(marker_widths_by_path, error)`."""
        attrs = (
            "binary",
            "diff",
            "merge",
            "text",
            "filter",
            "working-tree-encoding",
            "conflict-marker-size",
        )
        proc = self._run_git(
            ["check-attr", "-z", *attrs, "--", *paths],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None, f"git check-attr failed: {proc.stderr.strip() or proc.stdout.strip()}"
        tokens = proc.stdout.split("\x00")
        by_path: dict[str, dict[str, str]] = {}
        for idx in range(0, len(tokens) - 2, 3):
            p, attr_name, val = tokens[idx], tokens[idx + 1], tokens[idx + 2]
            if p:
                by_path.setdefault(p, {})[attr_name] = val

        marker_widths: dict[str, int] = {}
        for p in paths:
            p_attrs = by_path.get(p, {})
            if p_attrs.get("binary") == "set":
                return None, f"Conflict file {p!r} is marked binary in .gitattributes."
            if p_attrs.get("diff") == "unset":
                return None, f"Conflict file {p!r} has -diff attribute in .gitattributes."
            if p_attrs.get("text") == "unset":
                return None, f"Conflict file {p!r} has -text attribute in .gitattributes."
            merge_val = p_attrs.get("merge", "unspecified")
            if merge_val not in {"unspecified", "text"}:
                return None, (
                    f"Conflict file {p!r} has non-standard merge attribute "
                    f"({merge_val!r}) in .gitattributes."
                )
            filter_val = p_attrs.get("filter", "unspecified")
            if filter_val not in {"unspecified", "unset"}:
                return None, (
                    f"Conflict file {p!r} has filter attribute ({filter_val!r}) in .gitattributes."
                )
            enc_val = p_attrs.get("working-tree-encoding", "unspecified")
            if enc_val not in {"unspecified", "unset"}:
                return None, (
                    f"Conflict file {p!r} has working-tree-encoding ({enc_val!r}) "
                    "in .gitattributes."
                )
            raw_width = p_attrs.get("conflict-marker-size", "unspecified")
            if raw_width in {"unspecified", "unset", ""}:
                marker_widths[p] = 7
            else:
                try:
                    width = int(raw_width)
                except ValueError:
                    return None, (
                        f"Conflict file {p!r} has invalid conflict-marker-size={raw_width!r}."
                    )
                if width < 1 or width > 128:
                    return None, (
                        f"Conflict file {p!r} has out-of-range conflict-marker-size={width}."
                    )
                marker_widths[p] = width
        return marker_widths, ""

    def _has_rename_involving_paths(
        self,
        worktree_path: Path,
        merge_base_sha: str,
        tip_sha: str,
        conflict_set: set[str],
    ) -> bool:
        proc = self._run_git(
            ["diff", "--find-renames", "--name-status", "-z", merge_base_sha, tip_sha, "--"],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return True
        tokens = proc.stdout.split("\x00")
        i = 0
        n = len(tokens)
        while i < n:
            status = tokens[i]
            if not status:
                i += 1
                continue
            code = status[:1].upper()
            if code in {"R", "C"}:
                if i + 2 >= n:
                    return True
                src, dst = tokens[i + 1], tokens[i + 2]
                if src in conflict_set or dst in conflict_set:
                    return True
                i += 3
            else:
                i += 2
        return False

    def _is_regular_file_mode_matching(
        self, worktree_path: Path, rel_path: str, expected_mode: str
    ) -> tuple[bool, str]:
        """Verify no symlink along `rel_path`, regular file, and mode matches `expected_mode`."""
        cur = worktree_path
        for part in rel_path.split("/"):
            if not part or part in {".", ".."}:
                return False, f"Invalid conflict path segment in {rel_path!r}."
            cur = cur / part
            try:
                if cur.is_symlink():
                    return False, f"Conflict path {rel_path!r} traverses or is a symlink."
            except OSError as exc:
                return False, f"Cannot stat conflict path {rel_path!r}: {exc}"
        try:
            st = os.lstat(cur)
        except OSError as exc:
            return False, f"Conflict file {rel_path!r} missing on disk: {exc}"
        if not stat.S_ISREG(st.st_mode):
            return False, f"Conflict path {rel_path!r} is not a regular file."
        is_exec = bool(st.st_mode & stat.S_IXUSR)
        want_exec = expected_mode == "100755"
        if is_exec != want_exec:
            return False, (f"Conflict file {rel_path!r} mode mismatch (expected {expected_mode}).")
        return True, ""

    def _abort_owned_merge_if_matching(
        self, worktree_path: Path, *, expected_head_sha: str, expected_target_sha: str
    ) -> bool:
        """Abort an active merge ONLY if HEAD and MERGE_HEAD match our own merge."""
        try:
            cur_head = self.get_head_sha(worktree_path)
        except WorkspaceError:
            return False
        merge_head = self._read_merge_head(worktree_path)
        if cur_head != expected_head_sha or merge_head != expected_target_sha:
            return False
        proc = self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
        if proc.returncode == 0 and self._read_merge_head(worktree_path) is None:
            st = self._run_git(
                ["status", "--porcelain", "--untracked-files=no", "-z"],
                cwd=worktree_path,
                check=False,
            )
            if st.returncode == 0 and not st.stdout:
                return True
        # Exclusive ownership of a clean-started merge at `(expected_head_sha, expected_target_sha)`
        # is verified above; fall back to hard reset if runner modified auto-merged/tracked files.
        reset_proc = self._run_git(
            ["reset", "--hard", expected_head_sha],
            cwd=worktree_path,
            check=False,
        )
        if reset_proc.returncode != 0 or self._read_merge_head(worktree_path) is not None:
            return False
        post_st = self._run_git(
            ["status", "--porcelain", "--untracked-files=no", "-z"],
            cwd=worktree_path,
            check=False,
        )
        return post_st.returncode == 0 and not post_st.stdout

    def abort_conflict_merge(self, active_merge: ActiveConflictMerge) -> bool:
        """Abort ONLY our own in-progress conflict merge matching `(H, T)`."""
        return self._abort_owned_merge_if_matching(
            active_merge.worktree_path,
            expected_head_sha=active_merge.head_sha,
            expected_target_sha=active_merge.target_sha,
        )

    def begin_conflict_merge(
        self,
        worktree_path: Path,
        target_sha: str,
        expected_head_sha: str,
    ) -> ConflictMergeStartResult:
        """Start `git merge --no-commit --no-ff <T>` and strictly classify text-only conflicts."""
        clean_target = target_sha.strip()
        clean_head = expected_head_sha.strip()
        if (
            not clean_target
            or not clean_head
            or clean_target.startswith("-")
            or clean_head.startswith("-")
        ):
            return ConflictMergeStartResult(
                status="error", reason="Invalid target_sha or expected_head_sha."
            )

        wt_err = self._is_self_owned_clean_worktree(worktree_path)
        if wt_err is not None:
            return ConflictMergeStartResult(status="rejected", reason=wt_err)

        try:
            actual_head = self.get_head_sha(worktree_path)
        except WorkspaceError as exc:
            return ConflictMergeStartResult(status="error", reason=str(exc))
        if actual_head != clean_head:
            return ConflictMergeStartResult(
                status="rejected",
                reason=(
                    f"Worktree HEAD ({actual_head[:8]}) does not match pinned "
                    f"head_sha ({clean_head[:8]})."
                ),
            )

        chk_target = self._run_git(
            ["rev-parse", "--verify", f"{clean_target}^{{commit}}"],
            cwd=worktree_path,
            check=False,
        )
        if chk_target.returncode != 0:
            return ConflictMergeStartResult(
                status="error",
                reason=f"Target commit {clean_target!r} does not exist.",
            )

        anc = self._run_git(
            ["merge-base", "--is-ancestor", clean_target, clean_head],
            cwd=worktree_path,
            check=False,
        )
        if anc.returncode == 0:
            return ConflictMergeStartResult(
                status="clean", reason="Target commit is already an ancestor of HEAD."
            )

        mb_proc = self._run_git(
            ["merge-base", clean_head, clean_target], cwd=worktree_path, check=False
        )
        if mb_proc.returncode != 0 or not mb_proc.stdout.strip():
            return ConflictMergeStartResult(
                status="rejected",
                reason="Cannot determine unique merge-base between HEAD and target.",
            )
        merge_base_sha = mb_proc.stdout.strip()

        merge_proc = self._run_git(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "merge",
                "--no-commit",
                "--no-ff",
                clean_target,
            ],
            cwd=worktree_path,
            check=False,
        )

        def _reject(reason: str) -> ConflictMergeStartResult:
            self._abort_owned_merge_if_matching(
                worktree_path,
                expected_head_sha=clean_head,
                expected_target_sha=clean_target,
            )
            return ConflictMergeStartResult(status="rejected", reason=reason)

        if merge_proc.returncode == 0:
            self._abort_owned_merge_if_matching(
                worktree_path,
                expected_head_sha=clean_head,
                expected_target_sha=clean_target,
            )
            return ConflictMergeStartResult(
                status="clean",
                reason="git merge --no-commit --no-ff completed cleanly without conflicts.",
            )

        merge_head = self._read_merge_head(worktree_path)
        if merge_head != clean_target or self.get_head_sha(worktree_path) != clean_head:
            self._abort_owned_merge_if_matching(
                worktree_path,
                expected_head_sha=clean_head,
                expected_target_sha=clean_target,
            )
            detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
            return ConflictMergeStartResult(
                status="error",
                reason=f"Merge did not enter expected conflict state: {detail}",
            )

        merge_out = f"{merge_proc.stdout}\n{merge_proc.stderr}"
        for marker in _NON_CONTENT_MERGE_MARKERS:
            if marker in merge_out:
                return _reject(f"Unsupported non-content merge conflict ({marker}).")

        try:
            non_conflict_index, unmerged = self._parse_ls_files_stage(worktree_path)
        except WorkspaceError as exc:
            return _reject(str(exc))
        if not unmerged:
            return _reject("No unmerged entries found after conflicting merge.")

        # Verify porcelain status reports strictly `UU` for every unmerged path and no untracked.
        st_proc = self._run_git(
            ["status", "--porcelain=v1", "--untracked-files=all", "-z"],
            cwd=worktree_path,
            check=False,
        )
        if st_proc.returncode != 0:
            return _reject("Failed to inspect post-merge status.")
        st_tokens = st_proc.stdout.split("\x00")
        unmerged_status: dict[str, str] = {}
        i = 0
        while i < len(st_tokens):
            tok = st_tokens[i]
            if not tok:
                i += 1
                continue
            if len(tok) < 4:
                return _reject(f"Malformed git status entry: {tok!r}")
            xy = tok[:2]
            rel_p = tok[3:]
            if xy == "??":
                return _reject(f"Unexpected untracked path after merge: {rel_p!r}")
            if "U" in xy or xy in {"AA", "DD"}:
                if xy != "UU":
                    return _reject(
                        f"Unsupported conflict kind {xy!r} at {rel_p!r}; "
                        "only same-path modify/modify (UU) conflicts are supported."
                    )
                unmerged_status[rel_p] = xy
            if xy[0] in {"R", "C"} or xy[1] in {"R", "C"}:
                i += 2
            else:
                i += 1
        if set(unmerged_status) != set(unmerged):
            return _reject("Unmerged status entries do not match index unmerged stages.")

        conflict_paths = tuple(sorted(unmerged))
        conflict_set = set(conflict_paths)
        if self._has_rename_involving_paths(
            worktree_path, merge_base_sha, clean_head, conflict_set
        ) or self._has_rename_involving_paths(
            worktree_path, merge_base_sha, clean_target, conflict_set
        ):
            return _reject("Conflict involves a renamed file on one or both sides.")

        marker_widths, attr_err = self._inspect_conflict_gitattributes(
            worktree_path, conflict_paths
        )
        if marker_widths is None:
            return _reject(attr_err)

        conflict_modes: dict[str, str] = {}
        localizations: dict[str, FileConflictLocalization] = {}
        for rel_p in conflict_paths:
            if _ambiguous_path(rel_p) or _normalize_repo_rel_path(rel_p) != rel_p:
                return _reject(f"Ambiguous conflict path {rel_p!r}.")
            stages = unmerged[rel_p]
            if set(stages.keys()) != {1, 2, 3}:
                return _reject(
                    f"Conflict path {rel_p!r} does not have all 3 stages "
                    f"(found stages {sorted(stages)})."
                )
            (m1, oid1), (m2, oid2), (m3, oid3) = stages[1], stages[2], stages[3]
            if m1 not in {"100644", "100755"} or m1 != m2 or m2 != m3:
                return _reject(
                    f"Conflict path {rel_p!r} has unsupported or mismatched modes "
                    f"({m1}, {m2}, {m3})."
                )
            # Same-path 3-tree check catches any rename (including both-side renames).
            if self._read_tree_entry(worktree_path, merge_base_sha, rel_p) != (m1, oid1):
                return _reject(
                    f"Conflict path {rel_p!r} stage-1 blob does not match merge-base path "
                    "(possible rename)."
                )
            if self._read_tree_entry(worktree_path, clean_head, rel_p) != (m2, oid2):
                return _reject(f"Conflict path {rel_p!r} stage-2 blob does not match HEAD path.")
            if self._read_tree_entry(worktree_path, clean_target, rel_p) != (m3, oid3):
                return _reject(f"Conflict path {rel_p!r} stage-3 blob does not match target path.")

            # Git binary heuristic via --numstat on both sides.
            for tip in (clean_head, clean_target):
                num_proc = self._run_git(
                    ["diff", "--numstat", "--no-renames", "-z", merge_base_sha, tip, "--", rel_p],
                    cwd=worktree_path,
                    check=False,
                )
                if num_proc.returncode != 0:
                    return _reject(f"Failed numstat binary check on {rel_p!r}.")
                for rec in self._split_nul_paths(num_proc.stdout):
                    parts = rec.split("\t", 2)
                    if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
                        return _reject(f"Conflict file {rel_p!r} detected as binary by git diff.")

            mode_ok, mode_err = self._is_regular_file_mode_matching(worktree_path, rel_p, m1)
            if not mode_ok:
                return _reject(mode_err)

            decoded_stages: list[list[str]] = []
            for stage_num, oid in ((1, oid1), (2, oid2), (3, oid3)):
                raw_blob = self._read_blob_bytes(worktree_path, oid)
                if raw_blob is None:
                    return _reject(f"Failed to read stage {stage_num} blob for {rel_p!r}.")
                if b"\x00" in raw_blob:
                    return _reject(f"Binary NUL byte found in stage {stage_num} of {rel_p!r}.")
                try:
                    decoded_stages.append(_split_lf_lines(raw_blob.decode("utf-8")))
                except UnicodeDecodeError:
                    return _reject(f"Non-UTF-8 binary content in stage {stage_num} of {rel_p!r}.")

            try:
                disk_bytes = (worktree_path / rel_p).read_bytes()
            except OSError as exc:
                return _reject(f"Failed to read conflict file {rel_p!r} on disk: {exc}")
            if b"\x00" in disk_bytes:
                return _reject(f"Binary NUL byte found in working file {rel_p!r}.")
            try:
                merged_lines = _split_lf_lines(disk_bytes.decode("utf-8"))
            except UnicodeDecodeError:
                return _reject(f"Non-UTF-8 content in working conflict file {rel_p!r}.")

            loc = _localize_conflict_blocks(
                path=rel_p,
                mode=m1,
                marker_width=marker_widths[rel_p],
                target_sha=clean_target,
                base_lines=decoded_stages[0],
                ours_lines=decoded_stages[1],
                theirs_lines=decoded_stages[2],
                merged_lines=merged_lines,
            )
            if loc is None:
                return _reject(f"Could not safely localize conflict blocks in {rel_p!r}; pausing.")
            conflict_modes[rel_p] = m1
            localizations[rel_p] = loc

        return ConflictMergeStartResult(
            status="conflict",
            active_merge=ActiveConflictMerge(
                worktree_path=worktree_path,
                head_sha=clean_head,
                target_sha=clean_target,
                merge_base_sha=merge_base_sha,
                conflict_paths=conflict_paths,
                conflict_modes=conflict_modes,
                localizations=localizations,
                non_conflict_index=non_conflict_index,
            ),
        )

    def validate_and_stage_conflict_resolution(
        self,
        active_merge: ActiveConflictMerge,
        spec: SpecContract,
        *,
        grant: BoundaryApprovalGrant | None = None,
        spec_sha: str | None = None,
        active_spec_rel: str | None = None,
    ) -> ConflictStageResult:
        """Validate runner edits, stage ONLY original conflict paths, and check `T -> W`."""
        wt = active_merge.worktree_path
        if not spec.allowed_paths:
            return ConflictStageResult(
                ok=False,
                reason="Auto-resolution rejected: spec.allowed_paths is empty.",
            )

        try:
            cur_head = self.get_head_sha(wt)
        except WorkspaceError as exc:
            return ConflictStageResult(ok=False, reason=f"Cannot verify HEAD: {exc}")
        if cur_head != active_merge.head_sha:
            return ConflictStageResult(
                ok=False,
                reason=(
                    f"HEAD changed during conflict resolution "
                    f"({active_merge.head_sha[:8]} -> {cur_head[:8]}); "
                    "runner commits are forbidden."
                ),
            )
        merge_head = self._read_merge_head(wt)
        if merge_head != active_merge.target_sha:
            return ConflictStageResult(
                ok=False,
                reason="MERGE_HEAD missing or changed during conflict resolution.",
            )

        idx_flags = self._run_git(["ls-files", "-v", "-z"], cwd=wt, check=False)
        if idx_flags.returncode != 0:
            return ConflictStageResult(ok=False, reason="Failed to inspect index flags.")
        for entry in self._split_nul_paths(idx_flags.stdout):
            if entry[0].islower() or entry[0] == "S":
                return ConflictStageResult(
                    ok=False,
                    path_boundary_violation=True,
                    reason=f"Unsafe index flags introduced at {entry[2:]!r}.",
                )

        untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"], cwd=wt, check=True
            ).stdout
        )
        if untracked:
            untracked_boundary = evaluate_path_boundaries(
                changed_files=untracked,
                protected_paths=self.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
                file_statuses=[
                    ChangedFileStatus(path=p, change_kind=FileChangeKind.ADDED) for p in untracked
                ],
                boundary_policy=self.boundary_policy,
            )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=not untracked_boundary.passed,
                boundary_check=untracked_boundary if not untracked_boundary.passed else None,
                reason=(
                    f"Untracked file(s) created during conflict resolution: {', '.join(untracked)}"
                ),
            )

        hidden_gi = self._discover_hidden_gitignores(
            wt, active_merge.target_sha, list(active_merge.conflict_paths)
        )
        if hidden_gi:
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=True,
                reason=f"Hidden .gitignore file(s) introduced: {', '.join(hidden_gi)}",
            )

        try:
            cur_stage0, cur_unmerged = self._parse_ls_files_stage(wt)
        except WorkspaceError as exc:
            return ConflictStageResult(ok=False, reason=str(exc))

        conflict_set = set(active_merge.conflict_paths)
        cur_non_conflict_stage0 = {
            p: meta for p, meta in cur_stage0.items() if p not in conflict_set
        }
        expected_non_conflict = active_merge.non_conflict_index
        changed_index_paths = sorted(
            p
            for p in (set(cur_non_conflict_stage0) | set(expected_non_conflict))
            if cur_non_conflict_stage0.get(p) != expected_non_conflict.get(p)
        )
        extra_unmerged = sorted(set(cur_unmerged) - conflict_set)

        # Ensure no unstaged edits to non-conflict files.
        wt_diff_paths = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-renames", "--name-only", "-z", "--"], cwd=wt, check=True
            ).stdout
        )
        non_conflict_dirty = sorted(p for p in wt_diff_paths if p not in conflict_set)

        touched_non_conflict = sorted({*changed_index_paths, *extra_unmerged, *non_conflict_dirty})
        if touched_non_conflict:
            non_conflict_statuses: list[ChangedFileStatus] = []
            for p in touched_non_conflict:
                in_cur = p in cur_non_conflict_stage0
                in_exp = p in expected_non_conflict
                if in_cur and not in_exp:
                    kind = FileChangeKind.ADDED
                elif in_exp and not in_cur:
                    kind = FileChangeKind.DELETED
                else:
                    kind = FileChangeKind.MODIFIED
                non_conflict_statuses.append(ChangedFileStatus(path=p, change_kind=kind))
            boundary = evaluate_path_boundaries(
                changed_files=touched_non_conflict,
                protected_paths=self.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
                file_statuses=non_conflict_statuses,
                boundary_policy=self.boundary_policy,
            )
            reason_parts: list[str] = []
            if changed_index_paths:
                reason_parts.append(
                    "Non-conflict index entries were modified during conflict resolution: "
                    f"{', '.join(changed_index_paths)}"
                )
            if extra_unmerged:
                reason_parts.append(
                    f"Unexpected unmerged entries appeared: {', '.join(extra_unmerged)}"
                )
            if non_conflict_dirty:
                reason_parts.append(
                    "Runner modified non-conflict file(s) during conflict resolution: "
                    f"{', '.join(non_conflict_dirty)}"
                )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=not boundary.passed,
                boundary_check=boundary if not boundary.passed else None,
                reason="; ".join(reason_parts),
            )

        # Validate every conflict path on disk before controller-only staging.
        for rel_p in active_merge.conflict_paths:
            expected_mode = active_merge.conflict_modes[rel_p]
            mode_ok, mode_err = self._is_regular_file_mode_matching(wt, rel_p, expected_mode)
            if not mode_ok:
                return ConflictStageResult(ok=False, reason=mode_err)
            try:
                raw_bytes = (wt / rel_p).read_bytes()
            except OSError as exc:
                return ConflictStageResult(
                    ok=False, reason=f"Cannot read resolved conflict file {rel_p!r}: {exc}"
                )
            if b"\x00" in raw_bytes:
                return ConflictStageResult(
                    ok=False, reason=f"Binary NUL byte introduced in resolved file {rel_p!r}."
                )
            try:
                resolved_lines = _split_lf_lines(raw_bytes.decode("utf-8"))
            except UnicodeDecodeError:
                return ConflictStageResult(
                    ok=False, reason=f"Non-UTF-8 bytes introduced in resolved file {rel_p!r}."
                )

            loc = active_merge.localizations[rel_p]
            resolved_slices = _extract_resolved_block_slices(loc, resolved_lines)
            if resolved_slices is None:
                return ConflictStageResult(
                    ok=False,
                    reason=(
                        f"Non-conflict region(s) in {rel_p!r} were modified during "
                        "conflict resolution."
                    ),
                )
            for block_idx, r_slice in enumerate(resolved_slices):
                for ln in r_slice:
                    if _is_conflict_marker_line(ln, marker_width=loc.marker_width):
                        return ConflictStageResult(
                            ok=False,
                            reason=(
                                f"Unresolved or added conflict marker in {rel_p!r} "
                                f"(conflict block {block_idx + 1}): {_strip_line_eol(ln)!r}"
                            ),
                        )

        # Controller-only staging of the original conflict paths.
        self._run_git(["add", "--", *active_merge.conflict_paths], cwd=wt, check=True)

        post_stage0, post_unmerged = self._parse_ls_files_stage(wt)
        if post_unmerged:
            return ConflictStageResult(
                ok=False,
                reason=f"Unmerged entries remain after staging: {', '.join(sorted(post_unmerged))}",
            )
        post_non_conflict = {p: meta for p, meta in post_stage0.items() if p not in conflict_set}
        if post_non_conflict != active_merge.non_conflict_index:
            return ConflictStageResult(
                ok=False,
                reason="Non-conflict index entries changed unexpectedly after staging.",
            )
        for rel_p in active_merge.conflict_paths:
            staged_entry = post_stage0.get(rel_p)
            if staged_entry is None or staged_entry[0] != active_merge.conflict_modes[rel_p]:
                return ConflictStageResult(
                    ok=False,
                    reason=f"Staged mode mismatch on {rel_p!r} after controller staging.",
                )

        remaining_dirty = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-renames", "--name-only", "-z", "--"], cwd=wt, check=True
            ).stdout
        )
        if remaining_dirty:
            return ConflictStageResult(
                ok=False,
                reason=(
                    f"Working tree differs from staged index after staging: "
                    f"{', '.join(remaining_dirty)}"
                ),
            )

        tree_oid = self._run_git(["write-tree"], cwd=wt, check=True).stdout.strip()
        if not tree_oid:
            return ConflictStageResult(ok=False, reason="git write-tree returned empty tree OID.")

        # Two-sided `--raw --no-renames -z` boundary check for `T -> W`.
        raw_tree_diff = self._run_git(
            [
                "diff-tree",
                "-r",
                "--raw",
                "--no-renames",
                "--no-abbrev",
                "-z",
                active_merge.target_sha,
                tree_oid,
            ],
            cwd=wt,
            check=True,
        ).stdout
        t_to_w_records = _parse_raw_diff_z(raw_tree_diff)
        raw_t_to_w = [rec.raw_path for rec in t_to_w_records]
        t_to_w_statuses = [
            ChangedFileStatus(
                path=rec.raw_path,
                change_kind=_status_code_to_change_kind(rec.status_code),
            )
            for rec in t_to_w_records
        ]

        nonwaivable_conflict: set[BoundaryNonWaivableReason] = set()
        extra_prot_conflict: list[str] = []
        extra_out_conflict: list[str] = []
        extra_reasons_conflict: list[str] = []

        for rec in t_to_w_records:
            is_gitlink = rec.old_mode == "160000" or rec.new_mode == "160000"
            is_bad_status = rec.status_code not in {"A", "M", "D"}
            if is_gitlink or is_bad_status:
                nonwaivable_conflict.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
                extra_out_conflict.append(rec.raw_path)
                extra_reasons_conflict.append(
                    f"Unsupported Git entry (status={rec.status_code}, "
                    f"modes={rec.old_mode}->{rec.new_mode}) at {rec.display_path!r}"
                )

        eff_active_spec_rel = self._resolve_active_spec_target_rel(spec, active_spec_rel)
        if eff_active_spec_rel:
            norm_active = _normalize_repo_rel_path(eff_active_spec_rel).casefold()
            for raw_p in raw_t_to_w:
                if _normalize_repo_rel_path(raw_p).casefold() == norm_active:
                    nonwaivable_conflict.add(BoundaryNonWaivableReason.SPEC_TAMPERED)
                    extra_prot_conflict.append(raw_p)
                    extra_reasons_conflict.append(
                        f"Active Spec contract {eff_active_spec_rel!r} was modified in "
                        "candidate conflict tree."
                    )

        verified_literal_conflict: set[str] = set()
        if grant is not None:
            effective_spec_sha = spec_sha or compute_spec_sha(spec)
            policy_digest = compute_boundary_policy_digest(
                self.protected_paths, self.boundary_policy
            )
            verified_literal_conflict = self._verify_boundary_grant_against_tree(
                wt,
                active_merge.target_sha,
                active_merge.merge_base_sha,
                tree_oid,
                active_merge.head_sha,
                effective_spec_sha,
                policy_digest,
                grant,
                excluded_paths=frozenset(active_merge.conflict_paths),
            )

        boundary = evaluate_path_boundaries(
            changed_files=raw_t_to_w,
            protected_paths=self.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
            file_statuses=t_to_w_statuses,
            boundary_policy=self.boundary_policy,
            verified_literal_paths=verified_literal_conflict,
            nonwaivable_reasons=sorted(nonwaivable_conflict, key=lambda r: r.value),
        )
        sym_prot, sym_out, sym_reasons = self._validate_symlink_boundaries(wt, raw_t_to_w, spec)

        # Also inspect staged tree modes (`T -> W`) for masked Git symlinks.
        for rec in t_to_w_records:
            if rec.new_mode == "120000":
                target = wt / rec.raw_path
                if target.is_symlink():
                    blob = self._run_git(
                        ["cat-file", "blob", rec.new_oid], cwd=wt, filesystem_io=True
                    )
                    if blob.stdout == os.readlink(target):
                        continue
                sym_out.append(_display_path(rec.raw_path))
                sym_reasons.append(f"Masked Git symlink at {rec.raw_path!r}")

        if sym_prot or sym_out or sym_reasons:
            nonwaivable_conflict.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)

        if (
            not boundary.passed
            or sym_prot
            or sym_out
            or sym_reasons
            or extra_prot_conflict
            or extra_out_conflict
            or extra_reasons_conflict
        ):
            merged_prot = sorted(
                {*boundary.unauthorized_protected, *sym_prot, *extra_prot_conflict}
            )
            merged_out = sorted({*boundary.outside_allowed, *sym_out, *extra_out_conflict})
            merged_nw = sorted(
                {*boundary.nonwaivable_reasons, *nonwaivable_conflict},
                key=lambda r: r.value,
            )
            reasons = [
                r
                for r in (
                    boundary.reason,
                    *dict.fromkeys([*extra_reasons_conflict, *sym_reasons]),
                )
                if r
            ]
            full_boundary = PathBoundaryCheck(
                passed=False,
                changed_files=boundary.changed_files,
                unauthorized_protected=merged_prot,
                outside_allowed=merged_out,
                reason="; ".join(reasons),
                file_statuses=boundary.file_statuses,
                advisory_outside_allowed=boundary.advisory_outside_allowed,
                added_test_files=boundary.added_test_files,
                modified_or_deleted_test_files=boundary.modified_or_deleted_test_files,
                verification_control_files=boundary.verification_control_files,
                dot_typo_roots=boundary.dot_typo_roots,
                diff_stats=boundary.diff_stats,
                nonwaivable_reasons=merged_nw,
                verified_approved_paths=boundary.verified_approved_paths,
            )
            return ConflictStageResult(
                ok=False,
                tree_oid=tree_oid,
                path_boundary_violation=True,
                boundary_check=full_boundary,
                reason=full_boundary.reason,
            )

        return ConflictStageResult(ok=True, tree_oid=tree_oid, boundary_check=boundary)

    def _isolate_post_commit_candidate(
        self,
        worktree_path: Path,
        *,
        original_head_sha: str,
        bad_candidate_sha: str,
        branch_ref: str | None,
    ) -> None:
        """Detach worktree at `bad_candidate_sha` and restore `branch_ref` to original HEAD."""
        self._run_git(["checkout", "--detach", bad_candidate_sha], cwd=worktree_path, check=False)
        if branch_ref:
            self._run_git(
                ["update-ref", branch_ref, original_head_sha, bad_candidate_sha],
                cwd=worktree_path,
                check=False,
            )

    def commit_conflict_merge(
        self,
        active_merge: ActiveConflictMerge,
        *,
        expected_tree_oid: str,
        message: str,
    ) -> ConflictCommitResult:
        """Commit 2-parent merge commit and verify `tree == W` and `parents == [H, T]`."""
        wt = active_merge.worktree_path
        cur_head = self.get_head_sha(wt)
        merge_head = self._read_merge_head(wt)
        if cur_head != active_merge.head_sha or merge_head != active_merge.target_sha:
            return ConflictCommitResult(
                ok=False,
                reason="Merge state changed before committing conflict resolution.",
            )
        cur_tree = self._run_git(["write-tree"], cwd=wt, check=True).stdout.strip()
        if cur_tree != expected_tree_oid:
            return ConflictCommitResult(
                ok=False,
                reason=(
                    f"Staged tree OID ({cur_tree[:12]}) changed before commit "
                    f"(expected {expected_tree_oid[:12]})."
                ),
            )

        sym_proc = self._run_git(["symbolic-ref", "-q", "HEAD"], cwd=wt, check=False)
        branch_ref = sym_proc.stdout.strip() if sym_proc.returncode == 0 else None

        commit_proc = self._run_git(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "commit",
                "--no-edit",
                "-m",
                message,
            ],
            cwd=wt,
            check=False,
        )
        if commit_proc.returncode != 0:
            detail = commit_proc.stderr.strip() or commit_proc.stdout.strip()
            return ConflictCommitResult(
                ok=False,
                reason=f"Failed to commit 2-parent conflict merge: {detail}",
            )

        new_head = self.get_head_sha(wt)
        actual_tree = self.get_tree_oid(wt, new_head)
        parents_proc = self._run_git(
            ["rev-list", "--parents", "-n", "1", new_head], cwd=wt, check=True
        )
        tokens = parents_proc.stdout.strip().split()
        actual_parents = tuple(tokens[1:]) if len(tokens) > 1 else ()
        lingering_merge_head = self._read_merge_head(wt)

        expected_parents = (active_merge.head_sha, active_merge.target_sha)
        if (
            actual_tree != expected_tree_oid
            or actual_parents != expected_parents
            or lingering_merge_head is not None
        ):
            self._isolate_post_commit_candidate(
                wt,
                original_head_sha=active_merge.head_sha,
                bad_candidate_sha=new_head,
                branch_ref=branch_ref,
            )
            return ConflictCommitResult(
                ok=False,
                head_sha=new_head,
                tree_oid=actual_tree,
                parents=actual_parents,
                post_commit_invariant_failed=True,
                isolated_candidate_sha=new_head,
                reason=(
                    "Post-commit invariant failed for conflict merge commit "
                    f"{new_head[:8]}: expected tree={expected_tree_oid[:12]} and "
                    f"parents=[{active_merge.head_sha[:8]}, {active_merge.target_sha[:8]}], "
                    f"got tree={actual_tree[:12]} and parents={[p[:8] for p in actual_parents]}. "
                    "Candidate isolated; push forbidden."
                ),
            )

        return ConflictCommitResult(
            ok=True,
            head_sha=new_head,
            tree_oid=actual_tree,
            parents=actual_parents,
        )

    _BENIGN_TOOL_CACHE_DIRS: frozenset[str] = frozenset(
        {".pytest_cache", ".ruff_cache", ".mypy_cache"}
    )
    _PROVENANCE_CACHE_NAMES: frozenset[str] = frozenset({".venv", "node_modules", "dist", "build"})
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
        {
            ".py",
            ".pyi",
            ".pth",
            ".js",
            ".mjs",
            ".cjs",
            ".ts",
            ".mts",
            ".cts",
            ".jsx",
            ".tsx",
            ".sh",
            ".bash",
            ".zsh",
            ".so",
            ".dylib",
            ".dll",
            ".exe",
            ".bat",
            ".cmd",
            ".ps1",
            ".node",
            ".wasm",
            ".pl",
            ".rb",
            ".php",
        }
    )
    _VENV_PYTHON_NAME_RE: re.Pattern[str] = re.compile(
        r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE
    )
    _STRONG_EXECUTABLE_MAGIC_PREFIXES: tuple[bytes, ...] = (
        b"#!",
        b"\x7fELF",
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
    )
    _EXECUTABLE_MAGIC_PREFIXES: tuple[bytes, ...] = (
        *_STRONG_EXECUTABLE_MAGIC_PREFIXES,
        b"MZ",
    )
    _UNVERIFIED_SYMLINK_PROBE_LIMIT: int = 256

    @staticmethod
    def _split_nul_paths(raw: str) -> list[str]:
        return [item for item in raw.split("\x00") if item]

    @staticmethod
    def _is_gitignore_rel_path(raw_rel: str) -> bool:
        return raw_rel == ".gitignore" or raw_rel.endswith("/.gitignore")

    @classmethod
    def _is_executable_or_script_file(cls, fpath: Path, st: os.stat_result) -> bool:
        """Return True if a regular file is executable, a script/module suffix, or binary magic."""
        if (st.st_mode & 0o111) != 0:
            return True
        suffix = fpath.suffix.casefold()
        if suffix in cls._DISALLOWED_CACHE_SUFFIXES:
            return True
        if st.st_size >= 2:
            try:
                with open(fpath, "rb") as fh:
                    magic = fh.read(4)
            except OSError:
                return True
            prefixes = (
                cls._EXECUTABLE_MAGIC_PREFIXES
                if not suffix
                else cls._STRONG_EXECUTABLE_MAGIC_PREFIXES
            )
            if any(magic.startswith(prefix) for prefix in prefixes):
                return True
        return False

    def _trusted_cache_provenance_file(self, worktree_path: Path) -> Path | None:
        if self.state_dir is None:
            return None
        key = hashlib.sha256(str(worktree_path.resolve()).encode("utf-8")).hexdigest()[:32]
        return self.state_dir / "trusted_verify_caches" / f"{key}.json"

    def _load_trusted_verify_caches(self, worktree_path: Path) -> dict[str, str]:
        wt_key = str(worktree_path.resolve())
        with self._trusted_cache_lock:
            cached = self._trusted_verify_caches.get(wt_key)
            if cached is not None:
                return dict(cached)
            prov_file = self._trusted_cache_provenance_file(worktree_path)
            if prov_file is not None and prov_file.is_file() and not prov_file.is_symlink():
                try:
                    raw_data = json.loads(prov_file.read_text(encoding="utf-8"))
                    if isinstance(raw_data, dict):
                        loaded = {
                            str(k): str(v)
                            for k, v in raw_data.items()
                            if isinstance(k, str) and isinstance(v, str)
                        }
                        self._trusted_verify_caches[wt_key] = loaded
                        return dict(loaded)
                except (OSError, ValueError):
                    pass
            return {}

    def _save_trusted_verify_caches(self, worktree_path: Path, mapping: dict[str, str]) -> None:
        wt_key = str(worktree_path.resolve())
        with self._trusted_cache_lock:
            self._trusted_verify_caches[wt_key] = dict(mapping)
            prov_file = self._trusted_cache_provenance_file(worktree_path)
            if prov_file is not None:
                try:
                    prov_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp = prov_file.with_suffix(".tmp")
                    tmp.write_text(json.dumps(mapping, sort_keys=True), encoding="utf-8")
                    tmp.replace(prov_file)
                except OSError:
                    pass

    def _clear_trusted_verify_caches(self, worktree_path: Path) -> None:
        wt_key = str(worktree_path.resolve())
        with self._trusted_cache_lock:
            self._trusted_verify_caches.pop(wt_key, None)
            prov_file = self._trusted_cache_provenance_file(worktree_path)
            if prov_file is not None:
                with suppress(OSError):
                    prov_file.unlink()

    def _is_safe_provenance_symlink(
        self,
        resolved_root: Path,
        target_root: Path,
        entry_path: Path,
        rel_inside: str,
        *,
        cache_kind: str,
    ) -> bool:
        """Validate a symlink inside a control-plane provenance cache directory."""
        try:
            resolved_target = entry_path.resolve(strict=False)
        except (RuntimeError, OSError):
            return False

        if resolved_target.is_relative_to(resolved_root):
            target_rel = resolved_target.relative_to(resolved_root).as_posix()
            if target_rel in {"", "."}:
                return False
            target_cf = target_rel.casefold()
            if target_cf == ".git" or target_cf.startswith(".git/"):
                return False
            if resolved_target.is_relative_to(target_root):
                return True
            return not any(
                match_repo_path_rule(target_rel, rule, case_insensitive=True)
                or match_repo_path_rule(f"{target_rel}/", rule, case_insensitive=True)
                for rule in self.protected_paths
            )

        if cache_kind == ".venv":
            parts = [p for p in rel_inside.split("/") if p]
            if (
                len(parts) == 2
                and parts[0].casefold() in {"bin", "scripts"}
                and self._VENV_PYTHON_NAME_RE.fullmatch(parts[1])
                and self._VENV_PYTHON_NAME_RE.fullmatch(resolved_target.name)
            ):
                try:
                    return resolved_target.is_file() and os.access(resolved_target, os.X_OK)
                except OSError:
                    return False
        return False

    def _scan_provenance_cache_dir(
        self,
        worktree_path: Path,
        target: Path,
        *,
        cache_rel: str,
        cache_kind: str,
    ) -> tuple[str | None, bool]:
        """Fast `os.scandir` structural metadata digest + symlink safety validation."""
        resolved_root = worktree_path.resolve()
        resolved_target = target.resolve()
        hasher = hashlib.sha256()
        hasher.update(f"{cache_kind}\x00".encode())
        stack: list[tuple[str, str]] = [(str(target), "")]
        try:
            while stack:
                cur_dir, rel_prefix = stack.pop()
                with os.scandir(cur_dir) as it:
                    entries = sorted(it, key=lambda item: item.name)
                for entry in entries:
                    rel_inside = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                    full_rel = f"{cache_rel}/{rel_inside}"
                    if self.protected_paths and any(
                        match_repo_path_rule(full_rel, rule, case_insensitive=True)
                        or match_repo_path_rule(f"{full_rel}/", rule, case_insensitive=True)
                        for rule in self.protected_paths
                    ):
                        return None, False
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        ep = Path(entry.path)
                        if not self._is_safe_provenance_symlink(
                            resolved_root,
                            resolved_target,
                            ep,
                            rel_inside,
                            cache_kind=cache_kind,
                        ):
                            return None, True
                        link_raw = os.readlink(entry.path)
                        hasher.update(
                            f"L:{rel_inside}:{st.st_mode}:{st.st_mtime_ns}:"
                            f"{st.st_ctime_ns}:{link_raw}\x00".encode("utf-8", "surrogateescape")
                        )
                    elif stat.S_ISDIR(st.st_mode):
                        hasher.update(
                            f"D:{rel_inside}:{st.st_mode}:{st.st_ino}\x00".encode(
                                "utf-8", "surrogateescape"
                            )
                        )
                        stack.append((entry.path, rel_inside))
                    elif stat.S_ISREG(st.st_mode):
                        hasher.update(
                            f"F:{rel_inside}:{st.st_mode}:{st.st_size}:"
                            f"{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}\x00".encode(
                                "utf-8", "surrogateescape"
                            )
                        )
                    else:
                        return None, False
        except OSError:
            return None, False
        return hasher.hexdigest(), False

    def _probe_unverified_dir_for_escaping_symlink(
        self,
        worktree_path: Path,
        target: Path,
    ) -> bool:
        """Bounded fast probe to surface `SYMLINK_ESCAPE` on unverified ignored directories."""
        resolved_root = worktree_path.resolve()
        stack: list[str] = [str(target)]
        seen = 0
        try:
            while stack and seen < self._UNVERIFIED_SYMLINK_PROBE_LIMIT:
                cur_dir = stack.pop()
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        seen += 1
                        if seen > self._UNVERIFIED_SYMLINK_PROBE_LIMIT:
                            break
                        if entry.is_symlink():
                            try:
                                resolved = Path(entry.path).resolve(strict=False)
                            except (RuntimeError, OSError):
                                return True
                            if not resolved.is_relative_to(resolved_root):
                                return True
                            rel = resolved.relative_to(resolved_root).as_posix()
                            if (
                                rel in {"", "."}
                                or rel.casefold() == ".git"
                                or rel.casefold().startswith(".git/")
                            ):
                                return True
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
        except OSError:
            return False
        return False

    def _find_preexisting_untrusted_provenance_caches(self, worktree_path: Path) -> set[str]:
        """Return existing provenance cache roots lacking valid prior `run_verify` provenance."""
        try:
            ignored_paths = self._collect_ignored_porcelain_paths(worktree_path)
        except WorkspaceError:
            return set()
        if not ignored_paths:
            return set()
        provenance = self._load_trusted_verify_caches(worktree_path)
        untrusted: set[str] = set()
        checked: set[str] = set()
        for raw_ign in ignored_paths:
            rel = raw_ign.rstrip("/")
            if not rel or rel == "." or _is_unsafe_repo_path(rel):
                continue
            parts = [p for p in rel.split("/") if p not in {"", "."}]
            cache_idx = next(
                (idx for idx, part in enumerate(parts) if part in self._PROVENANCE_CACHE_NAMES),
                None,
            )
            if cache_idx is None:
                continue
            cache_kind = parts[cache_idx]
            cache_rel = "/".join(parts[: cache_idx + 1])
            if cache_rel in checked:
                continue
            checked.add(cache_rel)
            expected = provenance.get(cache_rel)
            if not expected:
                untrusted.add(cache_rel)
                continue
            cur = worktree_path
            parent_sym = False
            for part in parts[: cache_idx + 1]:
                cur = cur / part
                try:
                    if cur.is_symlink():
                        parent_sym = True
                        break
                except OSError:
                    parent_sym = True
                    break
            if parent_sym or not cur.is_dir():
                untrusted.add(cache_rel)
                continue
            live_digest, found_sym = self._scan_provenance_cache_dir(
                worktree_path, cur, cache_rel=cache_rel, cache_kind=cache_kind
            )
            if found_sym or live_digest != expected:
                untrusted.add(cache_rel)
        return untrusted

    def _record_post_verify_caches(
        self, worktree_path: Path, *, skip_cache_rels: set[str] | frozenset[str] = frozenset()
    ) -> None:
        """Record control-plane provenance for dependency/build caches populated by `run_verify`."""
        try:
            ignored_paths = self._collect_ignored_porcelain_paths(worktree_path)
        except WorkspaceError:
            return
        if not ignored_paths:
            return

        provenance = self._load_trusted_verify_caches(worktree_path)
        changed = False
        seen_roots: set[str] = set()
        for raw_ign in ignored_paths:
            rel = raw_ign.rstrip("/")
            if not rel or rel == "." or _is_unsafe_repo_path(rel):
                continue
            parts = [p for p in rel.split("/") if p not in {"", "."}]
            if not parts:
                continue
            cache_idx = next(
                (idx for idx, part in enumerate(parts) if part in self._PROVENANCE_CACHE_NAMES),
                None,
            )
            if cache_idx is None:
                continue
            cache_kind = parts[cache_idx]
            cache_rel = "/".join(parts[: cache_idx + 1])
            if cache_rel in seen_roots or cache_rel in skip_cache_rels:
                continue
            seen_roots.add(cache_rel)
            if any(
                match_repo_path_rule(cache_rel, rule, case_insensitive=True)
                or match_repo_path_rule(f"{cache_rel}/", rule, case_insensitive=True)
                for rule in self.protected_paths
            ):
                continue
            cur = worktree_path
            parent_sym = False
            for part in parts[: cache_idx + 1]:
                cur = cur / part
                try:
                    if cur.is_symlink():
                        parent_sym = True
                        break
                except OSError:
                    parent_sym = True
                    break
            if parent_sym or not cur.is_dir():
                continue
            digest, found_sym = self._scan_provenance_cache_dir(
                worktree_path, cur, cache_rel=cache_rel, cache_kind=cache_kind
            )
            if digest is not None and not found_sym and provenance.get(cache_rel) != digest:
                provenance[cache_rel] = digest
                changed = True
        if changed:
            self._save_trusted_verify_caches(worktree_path, provenance)

    def _is_clean_tool_cache_dir(
        self, worktree_path: Path, cache_rel: str, cache_name: str
    ) -> tuple[bool, bool]:
        """Validate a pure non-executable tool cache dir (`.pytest_cache`/`.ruff_cache`/`.mypy`)."""
        if cache_name not in self._BENIGN_TOOL_CACHE_DIRS:
            return False, False
        if any(
            match_repo_path_rule(cache_rel, rule, case_insensitive=True)
            or match_repo_path_rule(f"{cache_rel}/", rule, case_insensitive=True)
            or match_repo_path_rule(f"{cache_rel}/.gitignore", rule, case_insensitive=True)
            for rule in self.protected_paths
        ):
            return False, False

        parts = [p for p in cache_rel.split("/") if p not in {"", "."}]
        if not parts:
            return False, False
        cur = worktree_path
        for part in parts:
            cur = cur / part
            try:
                if cur.is_symlink():
                    return False, True
            except OSError:
                return False, False

        cache_dir = cur
        gi_path = cache_dir / ".gitignore"
        tag_path = cache_dir / "CACHEDIR.TAG"
        try:
            if not cache_dir.is_dir():
                return False, False
            if tag_path.is_symlink():
                return False, True
            if not tag_path.is_file():
                return False, False
            tag_st = os.lstat(tag_path)
            if (tag_st.st_mode & 0o111) != 0:
                return False, False
            tag_text = tag_path.read_text(encoding="utf-8", errors="ignore")
            if not tag_text.startswith(self._CACHEDIR_TAG_SIGNATURE):
                return False, False
            if os.path.lexists(gi_path):
                if gi_path.is_symlink():
                    return False, True
                if not gi_path.is_file():
                    return False, False
                gi_st = os.lstat(gi_path)
                if (gi_st.st_mode & 0o111) != 0:
                    return False, False
                gi_lines = [
                    line.strip()
                    for line in gi_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]
                if gi_lines != ["*"]:
                    return False, False

            gi_str = str(gi_path)
            clean = True
            stack: list[tuple[str, str]] = [(str(cache_dir), "")]
            while stack:
                cur_dir, rel_prefix = stack.pop()
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        rel_inside = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                        full_rel = f"{cache_rel}/{rel_inside}"
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISLNK(st.st_mode):
                            return False, True
                        if self.protected_paths and any(
                            match_repo_path_rule(full_rel, rule, case_insensitive=True)
                            or match_repo_path_rule(f"{full_rel}/", rule, case_insensitive=True)
                            for rule in self.protected_paths
                        ):
                            clean = False
                        if stat.S_ISDIR(st.st_mode):
                            stack.append((entry.path, rel_inside))
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            clean = False
                            continue
                        if entry.name == ".gitignore" and entry.path != gi_str:
                            clean = False
                            continue
                        if self._is_executable_or_script_file(Path(entry.path), st):
                            clean = False
        except OSError:
            return False, False
        return clean, False

    def _is_clean_tool_cache_gitignore(self, worktree_path: Path, raw_gi_rel: str) -> bool:
        """Return True for untouched pytest/ruff/mypy cache `.gitignore` dirs at any depth."""
        parts = [p for p in raw_gi_rel.split("/") if p not in {"", "."}]
        if len(parts) < 2 or parts[-1] != ".gitignore":
            return False
        cache_name = parts[-2]
        if cache_name not in self._BENIGN_TOOL_CACHE_DIRS:
            return False
        cache_rel = "/".join(parts[:-1])
        ok, _found_sym = self._is_clean_tool_cache_dir(worktree_path, cache_rel, cache_name)
        return ok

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
            (
                idx
                for idx, part in enumerate(parts)
                if part in self._CONTROLLED_CACHE_NAMES or part.startswith(".coverage.")
            ),
            None,
        )
        if matching_cache_idx is None:
            return False, False
        raw_cache_part = parts[matching_cache_idx]
        cache_kind = ".coverage" if raw_cache_part.startswith(".coverage.") else raw_cache_part
        cache_rel = "/".join(parts[: matching_cache_idx + 1])

        # Enforce protected_paths exclusion (allowing only clean Python bytecode __pycache__)
        if cache_kind != "__pycache__" and any(
            match_repo_path_rule(rel, rule, case_insensitive=True)
            or match_repo_path_rule(f"{rel}/", rule, case_insensitive=True)
            or match_repo_path_rule(cache_rel, rule, case_insensitive=True)
            or match_repo_path_rule(f"{cache_rel}/", rule, case_insensitive=True)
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

        # Pure non-executable tool caches (`.pytest_cache`, `.ruff_cache`, `.mypy_cache`)
        if cache_kind in self._BENIGN_TOOL_CACHE_DIRS:
            return self._is_clean_tool_cache_dir(worktree_path, cache_rel, cache_kind)

        # Coverage data files (`.coverage` / `.coverage.*`)
        if cache_kind == ".coverage":
            if not stat.S_ISREG(st.st_mode):
                return False, False
            return (not self._is_executable_or_script_file(target, st)), False

        # Python bytecode cache (`__pycache__`)
        if cache_kind == "__pycache__":
            if stat.S_ISREG(st.st_mode):
                return (
                    (st.st_mode & 0o111) == 0
                    and target.suffix.casefold() in self._PYCACHE_ALLOWED_SUFFIXES
                ), False
            if not stat.S_ISDIR(st.st_mode):
                return False, False
            clean = True
            stack: list[str] = [str(target)]
            try:
                while stack:
                    cur_dir = stack.pop()
                    with os.scandir(cur_dir) as it:
                        for entry in it:
                            est = entry.stat(follow_symlinks=False)
                            if stat.S_ISLNK(est.st_mode):
                                return False, True
                            if stat.S_ISDIR(est.st_mode):
                                stack.append(entry.path)
                                continue
                            if not stat.S_ISREG(est.st_mode):
                                clean = False
                                continue
                            if (est.st_mode & 0o111) != 0 or Path(
                                entry.path
                            ).suffix.casefold() not in self._PYCACHE_ALLOWED_SUFFIXES:
                                clean = False
            except OSError:
                return False, False
            return clean, False

        # Executable dependency & build directories (`.venv`, `node_modules`, `dist`, `build`)
        # MUST have control-plane `run_verify` provenance with matching structural digest.
        if cache_kind in self._PROVENANCE_CACHE_NAMES:
            cache_dir = worktree_path / cache_rel
            if not cache_dir.is_dir() or cache_dir.is_symlink():
                return False, cache_dir.is_symlink()
            provenance = self._load_trusted_verify_caches(worktree_path)
            expected_digest = provenance.get(cache_rel)
            if not expected_digest:
                found_escape = self._probe_unverified_dir_for_escaping_symlink(
                    worktree_path, cache_dir
                )
                return False, found_escape
            live_digest, found_sym = self._scan_provenance_cache_dir(
                worktree_path, cache_dir, cache_rel=cache_rel, cache_kind=cache_kind
            )
            if found_sym:
                return False, True
            return (live_digest is not None and live_digest == expected_digest), False

        return False, False

    def _collect_ignored_porcelain_paths(self, worktree_path: Path) -> list[str]:
        """Collect raw ignored paths via `git status --ignored=matching --porcelain -z`."""
        proc = self._run_git(
            ["status", "--ignored=matching", "--porcelain", "-z"],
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

    def _resolve_active_spec_target_rel(
        self, spec: SpecContract, active_spec_rel: str | None
    ) -> str | None:
        """Return target-repo-relative path of the active spec contract if it lives in this repo."""
        if active_spec_rel is not None:
            cleaned = active_spec_rel.strip()
            return cleaned or None
        raw_fp = (spec.file_path or "").strip()
        if not raw_fp or _is_unsafe_repo_path(raw_fp):
            return None
        try:
            resolved_repo = self.repo_root.resolve()
            candidate = (resolved_repo / raw_fp).resolve()
            if candidate.is_file() and candidate.is_relative_to(resolved_repo):
                return candidate.relative_to(resolved_repo).as_posix()
        except OSError:
            return None
        return None

    def _verify_boundary_grant_against_tree(
        self,
        worktree_path: Path,
        target_sha: str,
        merge_base_sha: str,
        tree_oid: str,
        head_sha: str,
        spec_sha: str,
        policy_digest: str,
        grant: BoundaryApprovalGrant,
        *,
        excluded_paths: frozenset[str] = frozenset(),
    ) -> set[str]:
        """Verify untouched approved blobs in `grant` against `(target_sha, tree_oid)`.

        During a merge conflict `active_merge.target_sha` cannot equal `grant.base_sha`
        (which lies on the common history at or before `active_merge.merge_base_sha`).
        We accept an entry only when:
        - `grant.base_sha` is an ancestor of `active_merge.merge_base_sha` (hence of both
          `head_sha` and `target_sha`),
        - `grant.head_sha` is an ancestor of `active_merge.head_sha`,
        - `literal_path` is NOT one of `active_merge.conflict_paths`,
        - `target_sha` still holds the exact approved `(base_blob_oid, base_mode)` (target
          did not modify the file since `grant.base_sha`), and
        - `tree_oid` still holds the exact approved `(head_blob_oid, head_mode)`.
        """
        cleaned_target = target_sha.strip()
        cleaned_merge_base = merge_base_sha.strip()
        cleaned_tree = tree_oid.strip()
        cleaned_head = head_sha.strip()
        cleaned_grant_base = grant.base_sha.strip()
        cleaned_grant_head = grant.head_sha.strip()
        if (
            not cleaned_target
            or cleaned_target.startswith("-")
            or not cleaned_merge_base
            or cleaned_merge_base.startswith("-")
            or not cleaned_tree
            or cleaned_tree.startswith("-")
            or not cleaned_head
            or cleaned_head.startswith("-")
            or not cleaned_grant_base
            or cleaned_grant_base.startswith("-")
            or not cleaned_grant_head
            or cleaned_grant_head.startswith("-")
            or not spec_sha.strip()
            or not policy_digest.strip()
            or grant.spec_sha != spec_sha.strip()
            or grant.policy_digest != policy_digest.strip()
        ):
            return set()
        if cleaned_grant_base != cleaned_merge_base:
            base_anc = self._run_git(
                ["merge-base", "--is-ancestor", cleaned_grant_base, cleaned_merge_base],
                cwd=worktree_path,
                check=False,
            )
            if base_anc.returncode != 0:
                return set()
        if cleaned_head != cleaned_grant_head:
            anc = self._run_git(
                ["merge-base", "--is-ancestor", cleaned_grant_head, cleaned_head],
                cwd=worktree_path,
                check=False,
            )
            if anc.returncode != 0:
                return set()
        verified: set[str] = set()
        for entry in grant.approved_entries:
            literal_path = entry.path
            if (
                literal_path in excluded_paths
                or _is_unsafe_repo_path(literal_path)
                or literal_path.endswith("/")
            ):
                continue
            if entry.base_blob_oid is None and entry.head_blob_oid is None:
                continue
            try:
                cur_target_oid, cur_target_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_target,
                    literal_path,
                    git_bin=self.git_bin,
                    timeout_sec=self.git_timeout_sec,
                )
                cur_tree_oid, cur_tree_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_tree,
                    literal_path,
                    git_bin=self.git_bin,
                    timeout_sec=self.git_timeout_sec,
                )
            except WorkspaceError:
                continue
            if (
                cur_target_oid == entry.base_blob_oid
                and cur_target_mode == entry.base_mode
                and cur_tree_oid == entry.head_blob_oid
                and cur_tree_mode == entry.head_mode
            ):
                verified.add(literal_path)
        return verified

    def check_path_boundaries(
        self,
        worktree_path: Path,
        base_sha: str,
        spec: SpecContract,
        *,
        grant: BoundaryApprovalGrant | None = None,
        spec_sha: str | None = None,
        active_spec_rel: str | None = None,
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
        dir_cache_memo: dict[str, tuple[bool, bool]] = {}
        memoizable_dir_caches = self._BENIGN_TOOL_CACHE_DIRS | self._PROVENANCE_CACHE_NAMES
        for raw_ign in ignored_porcelain:
            rel_key = raw_ign.rstrip("/")
            parts_key = [p for p in rel_key.split("/") if p not in {"", "."}]
            cache_idx = next(
                (
                    idx
                    for idx, part in enumerate(parts_key)
                    if part in self._CONTROLLED_CACHE_NAMES or part.startswith(".coverage.")
                ),
                None,
            )
            cache_kind = (
                ".coverage"
                if (cache_idx is not None and parts_key[cache_idx].startswith(".coverage."))
                else (parts_key[cache_idx] if cache_idx is not None else None)
            )
            memo_key = (
                "/".join(parts_key[: cache_idx + 1])
                if (cache_idx is not None and cache_kind in memoizable_dir_caches)
                else None
            )
            # Always evaluate per-`rel` protected_paths and unsafe-path checks outside
            # any directory-level memoization (allowing only clean `__pycache__` bytecode).
            per_rel_protected = (
                bool(rel_key)
                and cache_kind != "__pycache__"
                and any(
                    match_repo_path_rule(rel_key, rule, case_insensitive=True)
                    or match_repo_path_rule(f"{rel_key}/", rule, case_insensitive=True)
                    for rule in self.protected_paths
                )
            )
            if memo_key is not None and memo_key in dir_cache_memo:
                clean_cache, found_sym = dir_cache_memo[memo_key]
                if (
                    not rel_key
                    or rel_key == "."
                    or _is_unsafe_repo_path(rel_key)
                    or per_rel_protected
                ):
                    clean_cache = False
                if not found_sym and parts_key:
                    cur_check = worktree_path
                    for part in parts_key:
                        cur_check = cur_check / part
                        try:
                            if cur_check.is_symlink():
                                clean_cache, found_sym = False, True
                                break
                        except OSError:
                            clean_cache = False
                            break
            else:
                clean_cache, found_sym = self._is_clean_controlled_cache(worktree_path, raw_ign)
                if memo_key is not None and not per_rel_protected:
                    dir_cache_memo[memo_key] = (clean_cache, found_sym)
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

        # Build operation-aware status inventory preserving raw Git path identity,
        # detect unsupported Git entries (T/160000/U or untracked embedded git repos),
        # and reject edits to the active spec contract inside single-repo candidate trees.
        status_by_raw: dict[str, FileChangeKind] = {}
        for rec in working_records:
            status_by_raw[rec.raw_path] = _status_code_to_change_kind(rec.status_code)
        for rec in cached_records:
            status_by_raw.setdefault(rec.raw_path, _status_code_to_change_kind(rec.status_code))
        for raw_item in (*raw_untracked, *hidden_gitignores, *raw_newly_ignored):
            if raw_item and raw_item != ".":
                status_by_raw.setdefault(raw_item, FileChangeKind.ADDED)

        for raw_item in raw_untracked:
            if raw_item.endswith("/"):
                nested_git = worktree_path / raw_item.rstrip("/") / ".git"
                if os.path.lexists(nested_git):
                    nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
                    extra_outside.add(_display_path(raw_item))
                    extra_reasons.append(
                        f"Untracked embedded Git repository (gitlink candidate) at {raw_item!r}"
                    )

        for rec in (*working_records, *cached_records, *head_records):
            is_gitlink = rec.old_mode == "160000" or rec.new_mode == "160000"
            is_bad_status = rec.status_code not in {"A", "M", "D"}
            if is_gitlink or is_bad_status:
                nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
                extra_outside.add(_display_path(rec.raw_path))
                extra_reasons.append(
                    f"Unsupported Git entry (status={rec.status_code}, "
                    f"modes={rec.old_mode}->{rec.new_mode}) at {rec.display_path!r}"
                )

        eff_active_spec_rel = self._resolve_active_spec_target_rel(spec, active_spec_rel)
        if eff_active_spec_rel:
            norm_active_cf = _normalize_repo_rel_path(eff_active_spec_rel).casefold()
            candidate_paths = {
                *raw_changed,
                *(rec.raw_path for rec in (*working_records, *cached_records, *head_records)),
                *raw_untracked,
            }
            for cand in sorted(candidate_paths):
                if _normalize_repo_rel_path(cand).casefold() == norm_active_cf:
                    if spec.is_promotion:
                        try:
                            src_bytes = (self.repo_root / eff_active_spec_rel).read_bytes()
                            wt_cand = worktree_path / cand
                            if (
                                not wt_cand.is_symlink()
                                and wt_cand.is_file()
                                and wt_cand.read_bytes() == src_bytes
                            ):
                                continue
                        except OSError:
                            pass
                    nonwaivable.add(BoundaryNonWaivableReason.SPEC_TAMPERED)
                    extra_protected.add(_display_path(cand))
                    extra_reasons.append(
                        f"Active Spec contract {eff_active_spec_rel!r} was modified in "
                        "candidate worktree."
                    )

        file_statuses = [
            ChangedFileStatus(path=path, change_kind=kind)
            for path, kind in sorted(status_by_raw.items())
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
                        rec.raw_path
                        for rec in self._collect_raw_diff_records(worktree_path, ["HEAD"])
                    }
                    | {
                        rec.raw_path
                        for rec in self._collect_raw_diff_records(
                            worktree_path, ["--cached", "HEAD"]
                        )
                    }
                    | {p for p in raw_untracked if p}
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
            verified_approved_paths=base_check.verified_approved_paths,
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

    def get_symbolic_head_ref(self, worktree_path: Path) -> str | None:
        """Return symbolic `HEAD` ref (e.g. `refs/heads/<branch>`) in `worktree_path`, or None."""
        if not os.path.lexists(worktree_path / ".git"):
            return None
        proc = self._run_git(
            ["symbolic-ref", "--quiet", "HEAD"],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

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
        """Execute `verify_cmd` in `worktree_path` with sanitized env, cache isolation & retry."""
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

        pre_existing_untrusted_caches = self._find_preexisting_untrusted_provenance_caches(
            worktree_path
        )
        max_attempts = 1 + max(0, self.verify_transient_retries)
        start_mono = time.monotonic()
        budget_deadline: float | None = (
            start_mono + self.verify_total_budget_sec
            if self.verify_total_budget_sec is not None
            else None
        )
        total_duration_ms = 0
        last_transient: tuple[BoundedSubprocessResult, str, int] | None = None

        for attempt in range(1, max_attempts + 1):
            acquire_state = _acquire_semaphore_cancellable(
                self.verify_semaphore,
                stop_event=stop_event,
                deadline=budget_deadline,
            )
            if acquire_state == "cancelled":
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=143,
                    stdout=last_transient[0].stdout if last_transient is not None else "",
                    stderr="Verification cancelled by stop signal",
                    duration_ms=total_duration_ms,
                    attempts=last_transient[2] if last_transient is not None else 0,
                    max_attempts=max_attempts,
                    cancelled=True,
                )
            if acquire_state == "timed_out":
                if last_transient is not None:
                    prev_res, prev_reason, prev_attempts = last_transient
                    return _VerifyExecutionResult.create(
                        command=verify_cmd,
                        exit_code=prev_res.returncode,
                        stdout=prev_res.stdout,
                        stderr=prev_res.stderr,
                        duration_ms=total_duration_ms,
                        attempts=prev_attempts,
                        max_attempts=max_attempts,
                        transient_reason_code=prev_reason,
                        transient_exhausted=True,
                    )
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=124,
                    stdout="",
                    stderr=(
                        f"Verification timed out after total budget "
                        f"({self.verify_total_budget_sec}s)"
                    ),
                    duration_ms=total_duration_ms,
                    attempts=0,
                    max_attempts=max_attempts,
                    timed_out=True,
                )

            try:
                attempt_timeout: float = float(self.verify_timeout_sec)
                budget_capped = False
                if budget_deadline is not None:
                    remaining_budget = budget_deadline - time.monotonic()
                    if remaining_budget <= 0:
                        if last_transient is not None:
                            prev_res, prev_reason, prev_attempts = last_transient
                            return _VerifyExecutionResult.create(
                                command=verify_cmd,
                                exit_code=prev_res.returncode,
                                stdout=prev_res.stdout,
                                stderr=prev_res.stderr,
                                duration_ms=total_duration_ms,
                                attempts=prev_attempts,
                                max_attempts=max_attempts,
                                transient_reason_code=prev_reason,
                                transient_exhausted=True,
                            )
                        return _VerifyExecutionResult.create(
                            command=verify_cmd,
                            exit_code=124,
                            stdout="",
                            stderr=(
                                f"Verification timed out after total budget "
                                f"({self.verify_total_budget_sec}s)"
                            ),
                            duration_ms=total_duration_ms,
                            attempts=0,
                            max_attempts=max_attempts,
                            timed_out=True,
                        )
                    if remaining_budget < attempt_timeout:
                        attempt_timeout = remaining_budget
                        budget_capped = True

                with tempfile.TemporaryDirectory(prefix="fc-verify-home-") as isolated_home:
                    env = strip_host_toolchain_env(
                        build_sanitized_env(
                            base_env=strip_host_toolchain_env(os.environ),
                            include_engine_python=self.include_engine_python,
                            extra_env=extra_env,
                            isolated_home=isolated_home,
                            verify_env_allowlist=self.verify_env_allowlist,
                            verify_proxy_url=self.verify_proxy_url,
                            verify_cache_dir=self.verify_cache_dir,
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
                        timeout_sec=attempt_timeout,
                        stop_event=stop_event,
                    )
            finally:
                if self.verify_semaphore is not None:
                    self.verify_semaphore.release()

            if not res.cancelled:
                self._record_post_verify_caches(
                    worktree_path, skip_cache_rels=pre_existing_untrusted_caches
                )

            total_duration_ms += res.duration_ms
            if res.cancelled:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr="Verification cancelled by stop signal",
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    cancelled=True,
                )
            if res.timed_out:
                timeout_msg = (
                    f"Verification timed out after total budget ({self.verify_total_budget_sec}s)"
                    if budget_capped
                    else f"Verification timed out after {self.verify_timeout_sec}s"
                )
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=124,
                    stdout=res.stdout,
                    stderr=timeout_msg,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    timed_out=True,
                )
            if res.returncode == 0:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=0,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                )

            reason_code = _classify_transient_verify_failure(
                res.returncode,
                res.stdout,
                res.stderr,
                timed_out=res.timed_out,
                cancelled=res.cancelled,
            )
            if reason_code is None:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                )

            last_transient = (res, reason_code, attempt)
            if attempt >= max_attempts:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    transient_reason_code=reason_code,
                    transient_exhausted=True,
                )

            if stop_event is not None and stop_event.is_set():
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=143,
                    stdout=res.stdout,
                    stderr="Verification cancelled by stop signal",
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    cancelled=True,
                )

            backoff_sec = min(15.0, self.verify_retry_backoff_sec * (2 ** (attempt - 1)))
            if budget_deadline is not None:
                remaining_before_backoff = budget_deadline - time.monotonic()
                if remaining_before_backoff <= 0 or remaining_before_backoff <= backoff_sec:
                    return _VerifyExecutionResult.create(
                        command=verify_cmd,
                        exit_code=res.returncode,
                        stdout=res.stdout,
                        stderr=res.stderr,
                        duration_ms=total_duration_ms,
                        attempts=attempt,
                        max_attempts=max_attempts,
                        transient_reason_code=reason_code,
                        transient_exhausted=True,
                    )

            if backoff_sec > 0:
                if stop_event is not None:
                    if stop_event.wait(backoff_sec):
                        return _VerifyExecutionResult.create(
                            command=verify_cmd,
                            exit_code=143,
                            stdout=res.stdout,
                            stderr="Verification cancelled by stop signal",
                            duration_ms=total_duration_ms,
                            attempts=attempt,
                            max_attempts=max_attempts,
                            cancelled=True,
                        )
                else:
                    time.sleep(backoff_sec)

            if budget_deadline is not None and time.monotonic() >= budget_deadline:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    transient_reason_code=reason_code,
                    transient_exhausted=True,
                )

        assert last_transient is not None  # pragma: no cover - loop always returns
        prev_res, prev_reason, prev_attempts = last_transient
        return _VerifyExecutionResult.create(
            command=verify_cmd,
            exit_code=prev_res.returncode,
            stdout=prev_res.stdout,
            stderr=prev_res.stderr,
            duration_ms=total_duration_ms,
            attempts=prev_attempts,
            max_attempts=max_attempts,
            transient_reason_code=prev_reason,
            transient_exhausted=True,
        )

    def run_verify_with_cache(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        cache_dir: Path | None = None,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` in `worktree_path` with an isolated per-task `cache_dir`."""
        return self.run_verify(
            worktree_path,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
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
            self._clear_trusted_verify_caches(worktree_path)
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
