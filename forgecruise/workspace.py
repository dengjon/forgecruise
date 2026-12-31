"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import posixpath
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from uuid import uuid4

from pydantic import PrivateAttr

from forgecruise._safe_files import atomic_write_bytes_nofollow, read_bytes_nofollow
from forgecruise.config import (
    DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
    DEFAULT_VERIFY_TIMEOUT_SEC,
    VERIFY_ENV_ALLOWED_KEYS,
    VERIFY_ENV_CASE_PAIRS,
    VERIFY_PROXY_ENV_KEYS,
    BoundaryPolicyConfig,
    SubmoduleMode,
    _has_control_chars,
    compute_boundary_policy_digest,
    validate_submodule_mirror_path,
    validate_submodule_mirrors,
    validate_submodule_rel_path,
    validate_verify_cache_dir,
    validate_verify_env_allowlist,
    validate_verify_env_passthrough,
    validate_verify_env_passthrough_value,
    validate_verify_env_value,
    validate_verify_proxy_url,
    worktrees_dir_path,
)
from forgecruise.config import (
    SENSITIVE_ENV_KEYS as SENSITIVE_ENV_KEYS,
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
    FindingDisposition,
    PathBoundaryCheck,
    ReviewFinding,
    SpecContract,
    TestIntegrityMode,
    compute_spec_sha,
)
from forgecruise.projections import redact_text
from forgecruise.verify_executors import (
    HostVerifyExecutor,
    VerifyExecutionRequest,
    VerifyExecutor,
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


class WorkspaceError(RuntimeError):
    """Raised when Git worktree management or verification setup fails."""


@dataclass(frozen=True)
class VerifyContext:
    """Control-plane launch context injected into `verify_cmd` subprocesses."""

    target_branch: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    spec_id: str | None = None
    spec_kind: str | None = None
    verify_stage: str | None = None
    verify_profile: str | None = None
    target_sha: str | None = None


_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def _clean_verify_context_field(field_name: str, raw_val: object) -> str | None:
    """Validate and strip an optional `VerifyContext` string field fail-closed."""
    if raw_val is None:
        return None
    if not isinstance(raw_val, str):
        raise WorkspaceError(f"Invalid verify context value type for {field_name!r}.")
    if _has_control_chars(raw_val):
        raise WorkspaceError(
            f"Invalid control character in verify context value for {field_name!r}."
        )
    cleaned = raw_val.strip()
    return cleaned or None


def _build_verify_context_env(verify_context: VerifyContext | None) -> dict[str, str]:
    """Validate and serialize populated `VerifyContext` fields into `FORGECRUISE_*` env vars."""
    if verify_context is None:
        return {}
    # Validate non-exported target_sha for type/control-character safety as well.
    _clean_verify_context_field("target_sha", verify_context.target_sha)
    out: dict[str, str] = {}
    fields = (
        ("FORGECRUISE_TARGET_BRANCH", verify_context.target_branch),
        ("FORGECRUISE_BASE_SHA", verify_context.base_sha),
        ("FORGECRUISE_HEAD_SHA", verify_context.head_sha),
        ("FORGECRUISE_SPEC_ID", verify_context.spec_id),
        ("FORGECRUISE_SPEC_KIND", verify_context.spec_kind),
        ("FORGECRUISE_VERIFY_STAGE", verify_context.verify_stage),
        ("FORGECRUISE_VERIFY_PROFILE", verify_context.verify_profile),
    )
    for env_key, raw_val in fields:
        cleaned = _clean_verify_context_field(env_key, raw_val)
        if cleaned is not None:
            out[env_key] = cleaned
    return out


def _parse_manifest_raw_diff_z(raw_stdout: str) -> list[dict[str, str]] | None:
    """Parse `git diff --raw --no-renames --ignore-submodules=none -z` fail-closed.

    Returns a deterministic path-sorted list of `{"path": ..., "change_kind": ...}` entries,
    or `None` on malformed records, unsupported Git statuses, duplicate paths, or invalid paths.
    """
    if not raw_stdout:
        return []
    tokens = raw_stdout.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2 != 0:
        return None
    status_map = {"A": "added", "M": "modified", "D": "deleted"}
    entries_by_path: dict[str, str] = {}
    for meta, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
        if not meta.startswith(":"):
            return None
        fields = meta[1:].split()
        if len(fields) != 5:
            return None
        _old_mode, _new_mode, _old_oid, _new_oid, status_raw = fields
        change_kind = status_map.get(status_raw)
        if change_kind is None:
            return None
        try:
            raw_path.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            return None
        if not raw_path or "\x00" in raw_path:
            return None
        clean_path = raw_path
        while clean_path.startswith("./"):
            clean_path = clean_path[2:]
        if not clean_path or clean_path == "." or clean_path.startswith("/"):
            return None
        if clean_path in entries_by_path:
            return None
        entries_by_path[clean_path] = change_kind
    return [
        {"path": path, "change_kind": entries_by_path[path]} for path in sorted(entries_by_path)
    ]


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
class MergeTreeWriteResult:
    """Classified outcome of line-oriented `git merge-tree --write-tree`."""

    status: Literal["clean", "conflict", "error"]
    tree_oid: str | None = None
    detail: str = ""
    unsupported_merge_base: bool = False


@dataclass(frozen=True)
class ActiveConflictMerge:
    """Pinned controller state for an in-progress `--no-commit --no-ff` conflict merge."""

    worktree_path: Path
    head_sha: str
    target_sha: str
    conflict_paths: tuple[str, ...]
    marker_widths: dict[str, int] = field(default_factory=dict)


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


def _count_conflict_marker_lines(text: str, *, marker_width: int = 7) -> Counter[str]:
    """Return counts of line-start conflict markers in `text` (EOL-stripped)."""
    counts: Counter[str] = Counter()
    for line in _split_lf_lines(text):
        if _is_conflict_marker_line(line, marker_width=marker_width):
            counts[_strip_line_eol(line)] += 1
    return counts


class _VerifyExecutionResult(CommandExecutionResult):
    """Internal verify result carrying control-plane-only transient retry metadata."""

    runtime_identity: str | None = None
    _attempts: int = PrivateAttr(default=1)
    _max_attempts: int = PrivateAttr(default=1)
    _transient_reason_code: str | None = PrivateAttr(default=None)
    _transient_exhausted: bool = PrivateAttr(default=False)
    _timed_out: bool = PrivateAttr(default=False)
    _timeout_reason: Literal["idle", "ceiling"] | None = PrivateAttr(default=None)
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
        runtime_identity: str | None = None,
        attempts: int = 1,
        max_attempts: int = 1,
        transient_reason_code: str | None = None,
        transient_exhausted: bool = False,
        timed_out: bool = False,
        timeout_reason: Literal["idle", "ceiling"] | None = None,
        cancelled: bool = False,
    ) -> _VerifyExecutionResult:
        obj = cls(
            command=command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
        )
        obj.runtime_identity = runtime_identity
        obj._attempts = attempts
        obj._max_attempts = max_attempts
        obj._transient_reason_code = transient_reason_code
        obj._transient_exhausted = transient_exhausted
        obj._timed_out = timed_out
        obj._timeout_reason = timeout_reason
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
    def timeout_reason(self) -> Literal["idle", "ceiling"] | None:
        return self._timeout_reason

    @property
    def cancelled(self) -> bool:
        return self._cancelled


def verify_infra_error(command: str, detail: str, duration_ms: int) -> CommandExecutionResult:
    """Route executor exceptions through the infrastructure pause path without retrying."""
    return _VerifyExecutionResult.create(
        command=command,
        exit_code=1,
        stderr=detail,
        duration_ms=duration_ms,
        transient_reason_code="verify_executor_error",
        transient_exhausted=True,
    )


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
    r"|cleanup unconfirmed\b"
    r"|detected container-created \.git\b"
    r"|checkout \.git integrity\b"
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


_WORKTREE_GITDIR_METADATA_KEYS: tuple[str, ...] = (
    "HEAD",
    "config",
    "config.worktree",
    "commondir",
    "gitdir",
    "hooks",
    "info",
    "refs",
    "objects",
)
_STANDALONE_GITDIR_METADATA_KEYS: tuple[str, ...] = (
    "HEAD",
    "config",
    "config.worktree",
    "hooks",
    "info",
    "objects/info/alternates",
)
_COMMON_GITDIR_METADATA_KEYS: tuple[str, ...] = (
    "config",
    "hooks",
    "info",
    "objects/info/alternates",
)
_GIT_METADATA_MAX_FILE_BYTES: int = 2 * 1024 * 1024
_COMMON_CONFIG_CANON_PREFIX: bytes = b"COMMON_CONFIG_CANON:"
_COMMON_CONFIG_RAW_PREFIX: bytes = b"COMMON_CONFIG_RAW:"

_GIT_CONFIG_SECTION_HEADER_RE = re.compile(
    r"^[ \t]*\[(?P<section>[A-Za-z][A-Za-z0-9-]*)"
    r'(?:(?P<dot_sub>\.[A-Za-z0-9.-]+)|[ \t]+"(?P<quoted_sub>[^"\\]*)")?'
    r"\][ \t]*$"
)
_GIT_CONFIG_KEY_RE = re.compile(r"^[ \t]*([A-Za-z][A-Za-z0-9-]*)(?:[ \t]*=|[ \t]*(?:[#;].*)?$)")
_LINKED_COMMON_BRANCH_HEADER_RE = re.compile(r'^\[branch "([A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)"\]$')
_LINKED_COMMON_BRANCH_BASE_RE = re.compile(
    r"^[ \t]*base[ \t]*=[ \t]*refs/(?:heads|remotes/origin)/([A-Za-z0-9._/-]+)$"
)


@dataclass
class _ParsedGitConfigSection:
    sec_name: str
    dot_sub: str | None
    quoted_sub: str | None
    header_line: str
    header_body: str
    body_entries: list[tuple[str, str, Literal["blank_or_comment", "entry"], str | None]] = field(
        default_factory=list
    )


def _is_safe_git_ref_segments(value: str) -> bool:
    """Return True iff `value` is a safe slash-separated Git ref/branch path without `..`."""
    if not value or ".." in value:
        return False
    for part in value.split("/"):
        if not part or part in {".", ".."}:
            return False
        if part.startswith(".") or part.endswith("."):
            return False
    return True


def _has_forbidden_config_chars(body: str) -> bool:
    """Return True if a config line body contains control chars or non-LF line separators."""
    for ch in body:
        code = ord(ch)
        if (code < 0x20 and ch != "\t") or code == 0x7F or ch in ("\x85", "\u2028", "\u2029"):
            return True
    return False


def _has_ambiguous_config_value_syntax(body: str) -> bool:
    """Return True if a config entry has unclosed quotes, continuations, or invalid escapes."""
    in_quote = False
    escaped = False
    for ch in body:
        if escaped:
            if ch not in ("\\", '"', "n", "t", "b"):
                return True
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            continue
        if not in_quote and ch in ("#", ";"):
            break
    return escaped or in_quote


def _digest_linked_common_git_config_bytes(raw_bytes: bytes) -> bytes:
    """Compute a fail-closed canonical digest for linked-worktree `git-common-dir/config`.

    Strips ONLY complete, simple two-line `[branch "<name>"]` +
    `base = refs/(heads|remotes/origin)/<ref>` stanzas immediately terminated by the next
    section header or EOF, preserving all other bytes and exact section/line order verbatim.
    Any syntactic ambiguity, non-UTF-8 content, or unexpected/multi-key `[branch "..."]`
    `base` stanza falls back to whole raw-byte hashing under a distinct digest mode prefix
    (`COMMON_CONFIG_RAW:` vs `COMMON_CONFIG_CANON:`).
    """
    raw_digest = _COMMON_CONFIG_RAW_PREFIX + hashlib.sha256(raw_bytes).digest()
    if b"\x00" in raw_bytes:
        return raw_digest
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_digest

    preamble: list[str] = []
    sections: list[_ParsedGitConfigSection] = []
    current_section: _ParsedGitConfigSection | None = None

    for raw_line in _split_lf_lines(text):
        if raw_line.endswith("\r\n"):
            body = raw_line[:-2]
        elif raw_line.endswith("\n"):
            body = raw_line[:-1]
        else:
            body = raw_line
        if _has_forbidden_config_chars(body):
            return raw_digest

        stripped = body.lstrip(" \t")
        if stripped == "" or stripped.startswith("#") or stripped.startswith(";"):
            if current_section is None:
                preamble.append(raw_line)
            else:
                current_section.body_entries.append((raw_line, body, "blank_or_comment", None))
            continue

        if stripped.startswith("["):
            sec_match = _GIT_CONFIG_SECTION_HEADER_RE.match(body)
            if sec_match is None:
                return raw_digest
            dot_sub = sec_match.group("dot_sub")
            if dot_sub is not None and (".." in dot_sub or dot_sub.endswith(".")):
                return raw_digest
            current_section = _ParsedGitConfigSection(
                sec_name=sec_match.group("section"),
                dot_sub=dot_sub,
                quoted_sub=sec_match.group("quoted_sub"),
                header_line=raw_line,
                header_body=body,
            )
            sections.append(current_section)
            continue

        if current_section is None:
            return raw_digest
        key_match = _GIT_CONFIG_KEY_RE.match(body)
        if key_match is None or _has_ambiguous_config_value_syntax(body):
            return raw_digest
        current_section.body_entries.append((raw_line, body, "entry", key_match.group(1).lower()))

    output: list[str] = list(preamble)
    for sec in sections:
        if sec.sec_name.lower() == "branch":
            if sec.dot_sub is not None:
                return raw_digest
            if sec.quoted_sub is None:
                if sec.sec_name != "branch":
                    return raw_digest
                output.append(sec.header_line)
                output.extend(raw_line for raw_line, _, _, _ in sec.body_entries)
                continue
            if sec.sec_name != "branch" or sec.quoted_sub == "":
                return raw_digest

            hdr_match = _LINKED_COMMON_BRANCH_HEADER_RE.match(sec.header_body)
            if (
                hdr_match is not None
                and _is_safe_git_ref_segments(hdr_match.group(1))
                and len(sec.body_entries) == 1
                and sec.body_entries[0][2] == "entry"
            ):
                base_match = _LINKED_COMMON_BRANCH_BASE_RE.match(sec.body_entries[0][1])
                if base_match is not None and _is_safe_git_ref_segments(base_match.group(1)):
                    continue

            if len(sec.body_entries) == 0 or any(
                key_lower == "base" for _, _, _, key_lower in sec.body_entries
            ):
                return raw_digest

            output.append(sec.header_line)
            output.extend(raw_line for raw_line, _, _, _ in sec.body_entries)
            continue

        output.append(sec.header_line)
        output.extend(raw_line for raw_line, _, _, _ in sec.body_entries)

    canonical_bytes = "".join(output).encode("utf-8")
    return _COMMON_CONFIG_CANON_PREFIX + hashlib.sha256(canonical_bytes).digest()


def _hash_linked_common_git_config_nofollow(
    path: Path,
    *,
    rel_label: str,
    symlink_violations: list[str],
    entry_errors: list[str],
    max_file_bytes: int = _GIT_METADATA_MAX_FILE_BYTES,
) -> bytes:
    """Hash linked-worktree `git-common-dir/config` fail-closed without following symlinks."""
    data, exists, err = read_bytes_nofollow(path, max_bytes=max_file_bytes)
    if err is not None:
        if "Refusing to follow symlink" in err:
            symlink_violations.append(rel_label)
            return b"SYMLINK"
        entry_errors.append(f"{rel_label}: {err}")
        return b"ERR"
    if not exists:
        return b"ABSENT"
    if data is None:
        entry_errors.append(f"{rel_label}: unreadable")
        return b"ERR"
    return _digest_linked_common_git_config_bytes(data)


_INFO_REFS_OID_RE = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")
_INFO_REFS_FORBIDDEN_REF_BYTES_RE = re.compile(rb"[\x00-\x20\x7f~^:?*\[\\]")


def _is_valid_git_info_refname(refname: bytes) -> bool:
    """Return True iff `refname` is a valid byte-oriented non-peeled Git `refs/...` name."""
    if not refname.startswith(b"refs/") or refname.endswith(b"/"):
        return False
    if b"//" in refname or b".." in refname or b"@{" in refname:
        return False
    if _INFO_REFS_FORBIDDEN_REF_BYTES_RE.search(refname) is not None:
        return False
    parts = refname.split(b"/")
    if len(parts) < 2:
        return False
    for part in parts:
        if not part or part.startswith(b".") or part.endswith(b".") or part.endswith(b".lock"):
            return False
    return True


def _validate_git_info_refs_bytes(data: bytes) -> str | None:
    """Strictly validate Git `update-server-info` (`info/refs`) payload bytes.

    Returns `None` when valid, or an explicit error description when malformed.
    """
    if data == b"":
        return None
    if not data.endswith(b"\n"):
        return "invalid info/refs format: missing trailing newline"

    expected_oid_len: int | None = None
    last_unpeeled_ref: bytes | None = None

    for line_no, line in enumerate(data[:-1].split(b"\n"), start=1):
        tab_idx = line.find(b"\t")
        if tab_idx <= 0:
            return f"invalid info/refs format at line {line_no}: expected '<oid>\\t<refname>'"
        oid = line[:tab_idx]
        refname = line[tab_idx + 1 :]
        if b"\t" in refname:
            return f"invalid info/refs format at line {line_no}: unexpected extra tab"
        if _INFO_REFS_OID_RE.fullmatch(oid) is None:
            return f"invalid info/refs format at line {line_no}: invalid OID"
        oid_len = len(oid)
        if expected_oid_len is None:
            expected_oid_len = oid_len
        elif oid_len != expected_oid_len:
            return f"invalid info/refs format at line {line_no}: mixed OID lengths"

        if refname.endswith(b"^{}"):
            if last_unpeeled_ref is None or refname[:-3] != last_unpeeled_ref:
                return f"invalid info/refs format at line {line_no}: invalid peeled-tag record"
            last_unpeeled_ref = None
            continue

        if not _is_valid_git_info_refname(refname):
            return f"invalid info/refs format at line {line_no}: invalid refname"
        last_unpeeled_ref = refname

    return None


def _validate_linked_common_info_refs_nofollow(
    path: Path,
    *,
    rel_label: str,
    symlink_violations: list[str],
    entry_errors: list[str],
    max_file_bytes: int = _GIT_METADATA_MAX_FILE_BYTES,
) -> bytes | None:
    """Validate linked-worktree `git-common-dir/info/refs` fail-closed without following symlinks.

    Returns `None` iff `info/refs` is absent or a valid regular `update-server-info` file
    (and may therefore be omitted from the `common_dir/info` hash). Otherwise records the
    violation in `symlink_violations` or `entry_errors` and returns an error sentinel digest.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        entry_errors.append(f"{rel_label}: {exc}")
        return b"ERR"

    if stat.S_ISLNK(st.st_mode):
        symlink_violations.append(rel_label)
        return b"SYMLINK"
    if not stat.S_ISREG(st.st_mode):
        entry_errors.append(f"{rel_label}: Path is not a regular file: {path}")
        return b"ERR"

    data, exists, err = read_bytes_nofollow(path, max_bytes=max_file_bytes)
    if err is not None:
        if "Refusing to follow symlink" in err:
            symlink_violations.append(rel_label)
            return b"SYMLINK"
        entry_errors.append(f"{rel_label}: {err}")
        return b"ERR"
    if not exists:
        return None
    if data is None:
        entry_errors.append(f"{rel_label}: unreadable")
        return b"ERR"

    payload_err = _validate_git_info_refs_bytes(data)
    if payload_err is not None:
        entry_errors.append(f"{rel_label}: {payload_err}")
        return b"INVALID_INFO_REFS"
    return None


def _hash_linked_common_git_info_nofollow(
    path: Path,
    *,
    rel_label: str,
    symlink_violations: list[str],
    entry_errors: list[str],
    max_file_bytes: int = _GIT_METADATA_MAX_FILE_BYTES,
) -> bytes:
    """Hash linked-worktree `git-common-dir/info` fail-closed, omitting valid `info/refs`.

    Trust boundary: ForgeCruise assumes a private, unserved linked-worktree repository.
    A strictly validated `common_dir/info/refs` written by `git update-server-info` (e.g.,
    triggered concurrently by `git gc --auto`) does not affect local hooks, excludes,
    attributes, grafts, or alternates; dumb-HTTP ref advertisement is out of scope. Only
    the direct child `common_dir/info/refs` is validated and omitted when valid. Sibling
    entries (`exclude`, `attributes`, `grafts`, `sparse-checkout`, unknown temporary files
    such as `info/refs_XXXXXX`, subdirectories, and nested `info/*/refs`) remain strictly
    raw-hashed.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return b"ABSENT"
    except OSError as exc:
        entry_errors.append(f"{rel_label}: {exc}")
        return b"UNREADABLE"

    if stat.S_ISLNK(st.st_mode):
        symlink_violations.append(rel_label)
        return b"SYMLINK"
    if not stat.S_ISDIR(st.st_mode):
        return _hash_git_metadata_entry_nofollow(
            path,
            rel_label=rel_label,
            symlink_violations=symlink_violations,
            max_file_bytes=max_file_bytes,
        )

    hasher = hashlib.sha256()
    hasher.update(b"DIR\0")
    try:
        with os.scandir(path) as entries:
            children = sorted(entries, key=lambda e: e.name)
    except OSError as exc:
        entry_errors.append(f"{rel_label}: {exc}")
        return b"UNREADABLE_DIR"

    for entry in children:
        child_rel = f"{rel_label}/{entry.name}"
        child_path = Path(entry.path)
        if entry.name == "refs":
            err_digest = _validate_linked_common_info_refs_nofollow(
                child_path,
                rel_label=child_rel,
                symlink_violations=symlink_violations,
                entry_errors=entry_errors,
                max_file_bytes=max_file_bytes,
            )
            if err_digest is None:
                continue
            hasher.update(entry.name.encode("utf-8", errors="surrogateescape"))
            hasher.update(b"\0")
            hasher.update(err_digest)
            hasher.update(b"\0")
            continue

        hasher.update(entry.name.encode("utf-8", errors="surrogateescape"))
        hasher.update(b"\0")
        hasher.update(
            _hash_git_metadata_entry_nofollow(
                child_path,
                rel_label=child_rel,
                symlink_violations=symlink_violations,
                max_file_bytes=max_file_bytes,
            )
        )
        hasher.update(b"\0")
    return b"DIR:" + hasher.digest()


@dataclass(frozen=True)
class _CheckoutGitSnapshot:
    """Trusted pre-verify `.git` identity and gitdir metadata snapshot."""

    checkout_real: Path
    checkout_dev_ino: tuple[int, int]
    git_type: Literal["file", "dir"]
    pointer_bytes: bytes | None
    resolved_gitdir: Path
    common_dir: Path | None
    gitdir_metadata_digest: str
    common_metadata_digest: str | None
    index_present: bool
    index_entries_digest: str | None


def _hash_git_metadata_entry_nofollow(
    path: Path,
    *,
    rel_label: str,
    symlink_violations: list[str],
    max_file_bytes: int = 2 * 1024 * 1024,
) -> bytes:
    """Deterministically hash a gitdir metadata file or directory without following symlinks."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return b"ABSENT"
    except OSError:
        return b"UNREADABLE"

    if stat.S_ISLNK(st.st_mode):
        symlink_violations.append(rel_label)
        return b"SYMLINK"
    if stat.S_ISREG(st.st_mode):
        data, exists, err = read_bytes_nofollow(path, max_bytes=max_file_bytes)
        if err is not None or not exists or data is None:
            return b"ERR"
        return b"REG:" + hashlib.sha256(data).digest()
    if stat.S_ISDIR(st.st_mode):
        hasher = hashlib.sha256()
        hasher.update(b"DIR\0")
        try:
            children = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            return b"UNREADABLE_DIR"
        for entry in children:
            child_rel = f"{rel_label}/{entry.name}"
            hasher.update(entry.name.encode("utf-8", errors="surrogateescape"))
            hasher.update(b"\0")
            hasher.update(
                _hash_git_metadata_entry_nofollow(
                    Path(entry.path),
                    rel_label=child_rel,
                    symlink_violations=symlink_violations,
                    max_file_bytes=max_file_bytes,
                )
            )
            hasher.update(b"\0")
        return b"DIR:" + hasher.digest()
    return b"SPECIAL"


def _compute_gitdir_metadata_digest(
    gitdir: Path,
    *,
    keys: tuple[str, ...],
    canonicalize_common_config: bool = False,
    allow_valid_common_info_refs: bool = False,
    max_file_bytes: int = _GIT_METADATA_MAX_FILE_BYTES,
) -> tuple[str, list[str], list[str]]:
    """Compute a deterministic nofollow digest over sensitive gitdir metadata entries."""
    hasher = hashlib.sha256()
    symlink_violations: list[str] = []
    entry_errors: list[str] = []
    for rel in keys:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        # Also reject symlinked intermediate components (e.g. `objects` or `objects/info`)
        parts = rel.split("/")
        cur = gitdir
        parent_symlink = False
        for idx, part in enumerate(parts[:-1]):
            cur = cur / part
            try:
                pst = os.lstat(cur)
            except FileNotFoundError:
                break
            except OSError:
                hasher.update(b"PARENT_ERR\0")
                parent_symlink = True
                break
            if stat.S_ISLNK(pst.st_mode):
                symlink_violations.append("/".join(parts[: idx + 1]))
                hasher.update(b"PARENT_SYMLINK\0")
                parent_symlink = True
                break
        if parent_symlink:
            continue
        if canonicalize_common_config and rel == "config":
            digest = _hash_linked_common_git_config_nofollow(
                gitdir / rel,
                rel_label=rel,
                symlink_violations=symlink_violations,
                entry_errors=entry_errors,
                max_file_bytes=max_file_bytes,
            )
        elif allow_valid_common_info_refs and rel == "info":
            digest = _hash_linked_common_git_info_nofollow(
                gitdir / rel,
                rel_label=rel,
                symlink_violations=symlink_violations,
                entry_errors=entry_errors,
                max_file_bytes=max_file_bytes,
            )
        else:
            digest = _hash_git_metadata_entry_nofollow(
                gitdir / rel,
                rel_label=rel,
                symlink_violations=symlink_violations,
                max_file_bytes=max_file_bytes,
            )
        hasher.update(digest)
        hasher.update(b"\0")
    return hasher.hexdigest(), symlink_violations, entry_errors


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
    return (
        path != path.strip()
        or "\\" in path
        or path != _display_path(path)
        or not unicodedata.is_normalized("NFC", path)
    )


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
    max_output_bytes: int | None = None,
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


def _lookup_pinned_blob(
    worktree_path: Path,
    ref: str,
    literal_path: str,
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> tuple[str | None, str | None]:
    """Return `(blob_oid, mode)` for exact `literal_path` at `ref`, or `(None, None)` if absent."""
    return _lookup_pinned_blobs_batch(
        worktree_path, ref, [literal_path], git_bin=git_bin, timeout_sec=timeout_sec
    )[literal_path]


def _lookup_pinned_blobs_batch(
    worktree_path: Path,
    ref: str,
    literal_paths: Sequence[str],
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
    allow_symlinks: bool = False,
) -> dict[str, tuple[str | None, str | None]]:
    """Batch-lookup `(blob_oid, mode)` for exact literal paths at `ref`."""
    cleaned_ref = ref.strip()
    if not cleaned_ref or cleaned_ref.startswith("-"):
        raise WorkspaceError(f"Invalid Git ref for blob lookup: {ref!r}")
    unique_paths = sorted(set(literal_paths))
    for literal_path in unique_paths:
        if _is_unsafe_repo_path(literal_path) or literal_path.endswith("/"):
            raise WorkspaceError(f"Unsafe literal path for boundary grant: {literal_path!r}")
    results: dict[str, tuple[str | None, str | None]] = {p: (None, None) for p in unique_paths}
    if not unique_paths:
        return results

    # ls-tree expands directory pathspecs when queried alongside descendants.
    # Separate depths so a file/directory replacement is always an exact lookup.
    by_depth: dict[int, list[str]] = {}
    for path in unique_paths:
        by_depth.setdefault(path.count("/"), []).append(path)
    chunks = (
        group[idx : idx + 500] for group in by_depth.values() for idx in range(0, len(group), 500)
    )
    for chunk in chunks:
        expected_chunk = set(chunk)
        proc = _run_git_hardened(
            ["ls-tree", "-z", cleaned_ref, "--", *chunk],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            filesystem_io=True,
            literal_pathspecs=True,
            check=True,
        )
        seen: set[str] = set()
        for rec in proc.stdout.split("\x00"):
            if not rec:
                continue
            if "\t" not in rec:
                raise WorkspaceError(f"Malformed ls-tree record at {cleaned_ref}: {rec!r}")
            meta, returned_path = rec.split("\t", 1)
            if returned_path not in expected_chunk or returned_path in seen:
                raise WorkspaceError(
                    f"Unexpected ls-tree path {returned_path!r} for literal batch at {cleaned_ref}"
                )
            parts = meta.split(" ", 2)
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed ls-tree metadata: {meta!r}")
            mode, obj_type, oid = parts
            seen.add(returned_path)
            if (mode, obj_type) == ("040000", "tree"):
                # No file here. Descendants are independent diff/grant entries.
                continue
            if obj_type != "blob" or mode == "160000" or (mode == "120000" and not allow_symlinks):
                raise WorkspaceError(
                    f"Unsupported Git entry for boundary grant at {returned_path!r} "
                    f"(type={obj_type!r}, mode={mode!r})"
                )
            results[returned_path] = (oid, mode)
    return results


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
    unique_paths = sorted(set(paths))
    base_map = _lookup_pinned_blobs_batch(
        worktree_path, base_sha, unique_paths, git_bin=git_bin, timeout_sec=timeout_sec
    )
    head_map = _lookup_pinned_blobs_batch(
        worktree_path, head_sha, unique_paths, git_bin=git_bin, timeout_sec=timeout_sec
    )
    entries: list[ApprovedPathBlob] = []
    for literal_path in unique_paths:
        base_oid, base_mode = base_map[literal_path]
        head_oid, head_mode = head_map[literal_path]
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

    eligible_entries = [
        entry
        for entry in grant.approved_entries
        if not (_is_unsafe_repo_path(entry.path) or entry.path.endswith("/"))
        and not (entry.base_blob_oid is None and entry.head_blob_oid is None)
    ]
    if not eligible_entries:
        return set()

    paths = [entry.path for entry in eligible_entries]
    try:
        base_map = _lookup_pinned_blobs_batch(
            worktree_path, cleaned_base, paths, git_bin=git_bin, timeout_sec=timeout_sec
        )
        head_map = _lookup_pinned_blobs_batch(
            worktree_path, cleaned_head, paths, git_bin=git_bin, timeout_sec=timeout_sec
        )
    except WorkspaceError:
        # Fall back to per-entry lookup so one invalid/non-blob path does not abort other entries.
        verified: set[str] = set()
        for entry in eligible_entries:
            try:
                cur_base_oid, cur_base_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_base,
                    entry.path,
                    git_bin=git_bin,
                    timeout_sec=timeout_sec,
                )
                cur_head_oid, cur_head_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_head,
                    entry.path,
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
                verified.add(entry.path)
        return verified

    verified = set()
    for entry in eligible_entries:
        cur_base_oid, cur_base_mode = base_map[entry.path]
        cur_head_oid, cur_head_mode = head_map[entry.path]
        if (
            cur_base_oid == entry.base_blob_oid
            and cur_base_mode == entry.base_mode
            and cur_head_oid == entry.head_blob_oid
            and cur_head_mode == entry.head_mode
        ):
            verified.add(entry.path)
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
    diff_stats: DiffBudgetStats | None = None,
    nonwaivable_reasons: list[BoundaryNonWaivableReason] | None = None,
    require_non_empty_allowed_paths: bool = False,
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

    effective_allowed_paths = [
        norm for raw_rule in allowed_paths if (norm := _normalize_repo_rel_path(raw_rule))
    ]
    empty_allowed_violation = require_non_empty_allowed_paths and not effective_allowed_paths
    if empty_allowed_violation:
        merged_nonwaivable.add(BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE)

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

        if empty_allowed_violation:
            if rel_file not in outside_allowed:
                outside_allowed.append(rel_file)
        elif effective_allowed_paths:
            in_allowed = any(
                match_repo_path_rule(rel_file, rule) for rule in effective_allowed_paths
            )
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
    if empty_allowed_violation:
        reasons.append("Empty allowed_paths is forbidden for reusable finalist evaluation")
    if BoundaryNonWaivableReason.SPEC_TAMPERED in merged_nonwaivable:
        reasons.append("Candidate modifies the active Spec contract")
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
        diff_stats=effective_stats,
        nonwaivable_reasons=ordered_nonwaivable,
    )


MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED = 200
MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS = 64
MAX_ANCHOR_CONFLICT_ITEMS = 10
MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES = 2048
MAX_ANCHOR_CONFLICT_SUMMARY_BYTES = 1024
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_GLOB_META_CHARS = frozenset("*?[]")


@dataclass(frozen=True)
class ReviewBoundaryAnchorConflictReport:
    """Bounded, redacted static boundary-anchor conflict diagnostic for blocking review findings."""

    has_conflicts: bool = False
    unauthorized_protected: tuple[str, ...] = ()
    outside_allowed: tuple[str, ...] = ()
    anchor_conflict_finding_ids: tuple[str, ...] = ()
    truncated: bool = False
    base_lookup_failed: bool = False
    summary: str = ""
    event_payload: dict[str, Any] = field(default_factory=dict)


def _is_valid_canonical_anchor_path(
    raw: Any,
    *,
    excluded_paths: frozenset[str],
) -> str | None:
    """Return canonical literal repo-relative anchor path, or None if invalid/excluded."""
    if not isinstance(raw, str) or not raw:
        return None
    if _has_control_chars(raw):
        return None
    if _DRIVE_PREFIX_RE.match(raw):
        return None
    if raw.endswith("/"):
        return None
    if any(ch in _GLOB_META_CHARS for ch in raw):
        return None
    if _is_unsafe_repo_path(raw) or _ambiguous_path(raw):
        return None
    norm = _normalize_repo_rel_path(raw)
    if not norm or norm == "." or raw != norm:
        return None
    if norm in excluded_paths:
        return None
    return norm


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate `text` cleanly to at most `max_bytes` UTF-8 bytes."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 3:
        return encoded[: max(0, max_bytes)].decode("utf-8", errors="ignore"), True
    clipped = encoded[: max_bytes - 3].decode("utf-8", errors="ignore")
    return f"{clipped}...", True


def _build_anchor_conflict_payload(
    unauthorized_protected: Sequence[str],
    outside_allowed: Sequence[str],
    finding_ids: Sequence[str],
    *,
    truncated: bool,
) -> dict[str, Any]:
    return {
        "boundary_anchor_conflicts": {
            "unauthorized_protected": list(unauthorized_protected),
            "outside_allowed": list(outside_allowed),
            "anchor_conflict_finding_ids": list(finding_ids),
            "truncated": truncated,
        }
    }


def _serialized_json_utf8_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _format_anchor_conflict_summary(
    unauthorized_protected: Sequence[str],
    outside_allowed: Sequence[str],
    *,
    truncated: bool,
    max_summary_bytes: int,
) -> tuple[str, bool]:
    prot_items = list(unauthorized_protected)
    out_items = list(outside_allowed)
    was_truncated = truncated

    def _render(p_items: Sequence[str], o_items: Sequence[str], is_trunc: bool) -> str:
        buckets: list[str] = []
        if p_items:
            buckets.append(f"protected/hard-integrity: {', '.join(p_items)}")
        if o_items:
            buckets.append(f"outside_allowed: {', '.join(o_items)}")
        detail = "; ".join(buckets) if buckets else "details truncated"
        if is_trunc:
            detail = f"{detail} (truncated)"
        return redact_text(
            "Static boundary-anchor diagnostic: blocking review finding anchors fall outside "
            f"the Spec's static hard boundary policy ({detail}). "
            "The actual fix may belong in an in-scope caller/callee, or Spec scope may need "
            "human review."
        )

    summary = _render(prot_items, out_items, was_truncated)
    while len(summary.encode("utf-8")) > max_summary_bytes and (prot_items or out_items):
        was_truncated = True
        if len(out_items) > 1 or (out_items and prot_items):
            out_items.pop()
        elif len(prot_items) > 1:
            prot_items.pop()
        elif out_items:
            out_items.pop()
        else:
            prot_items.pop()
        summary = _render(prot_items, out_items, was_truncated)

    if len(summary.encode("utf-8")) > max_summary_bytes:
        summary, _ = _truncate_utf8_bytes(summary, max_summary_bytes)
        was_truncated = True
    return summary, was_truncated


def analyze_review_boundary_anchor_conflicts(
    *,
    findings: Sequence[ReviewFinding],
    eval_spec: SpecContract,
    protected_paths: Sequence[str],
    boundary_policy: BoundaryPolicyConfig | None = None,
    worktree_path: Path | None = None,
    base_sha: str | None = None,
    excluded_paths: Sequence[str | Path] = (),
    git_bin: str = "git",
    timeout_sec: float = 30.0,
    max_findings_scanned: int = MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED,
    max_candidate_paths: int = MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS,
    max_items: int = MAX_ANCHOR_CONFLICT_ITEMS,
    max_payload_bytes: int = MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES,
    max_summary_bytes: int = MAX_ANCHOR_CONFLICT_SUMMARY_BYTES,
) -> ReviewBoundaryAnchorConflictReport:
    """Evaluate blocking review finding anchors against static hard boundaries of `eval_spec`."""
    if not findings:
        return ReviewBoundaryAnchorConflictReport()

    max_scan = max(1, max_findings_scanned)
    max_candidates = max(1, max_candidate_paths)
    max_items_cap = max(1, max_items)
    payload_budget = max(1, max_payload_bytes)
    summary_budget = max(1, min(max_summary_bytes, payload_budget))

    excluded_set: set[str] = set()
    for item in excluded_paths:
        raw_excl = item.as_posix() if isinstance(item, Path) else str(item)
        norm_excl = _normalize_repo_rel_path(raw_excl)
        if norm_excl and norm_excl != ".":
            excluded_set.add(norm_excl)
    frozen_excluded = frozenset(excluded_set)

    truncated = len(findings) > max_scan
    scanned_findings = findings[:max_scan]

    candidate_paths: list[str] = []
    candidate_set: set[str] = set()
    finding_ids_by_path: dict[str, list[str]] = {}
    for finding in scanned_findings:
        if not (finding.severity.blocks_merge and finding.disposition == FindingDisposition.ACTIVE):
            continue
        canonical = _is_valid_canonical_anchor_path(
            finding.file_path,
            excluded_paths=frozen_excluded,
        )
        if canonical is None:
            continue
        if canonical not in candidate_set:
            if len(candidate_paths) >= max_candidates:
                truncated = True
                continue
            candidate_set.add(canonical)
            candidate_paths.append(canonical)
            finding_ids_by_path[canonical] = []
        fid = finding.id.strip() if isinstance(finding.id, str) else ""
        if fid and fid not in finding_ids_by_path[canonical]:
            finding_ids_by_path[canonical].append(fid)

    if not candidate_paths:
        return ReviewBoundaryAnchorConflictReport()

    effective_policy = boundary_policy or BoundaryPolicyConfig()
    file_statuses: list[ChangedFileStatus] | None = None
    base_lookup_failed = False

    cleaned_base = (base_sha or "").strip()
    if worktree_path is not None and cleaned_base:
        try:
            blob_map = _lookup_pinned_blobs_batch(
                worktree_path,
                cleaned_base,
                candidate_paths,
                git_bin=git_bin,
                timeout_sec=timeout_sec,
            )
        except (WorkspaceError, OSError):
            base_lookup_failed = True
        else:
            file_statuses = [
                ChangedFileStatus(
                    path=path,
                    change_kind=(
                        FileChangeKind.MODIFIED
                        if blob_map.get(path, (None, None))[0] is not None
                        else FileChangeKind.ADDED
                    ),
                )
                for path in candidate_paths
            ]
    else:
        base_lookup_failed = True

    if base_lookup_failed:
        # evaluate_path_boundaries defaults missing statuses to FileChangeKind.MODIFIED;
        # suppress ONLY test_paths while keeping verification_control_paths & protected_paths HARD.
        effective_policy = effective_policy.model_copy(update={"test_paths": []})

    check = evaluate_path_boundaries(
        changed_files=candidate_paths,
        protected_paths=list(protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
        file_statuses=file_statuses,
        boundary_policy=effective_policy,
    )

    # Subtract unauthorized_protected from outside_allowed BEFORE truncation (disjoint buckets).
    raw_protected = list(check.unauthorized_protected)
    raw_protected_set = set(raw_protected)
    raw_outside = [path for path in check.outside_allowed if path not in raw_protected_set]

    if not raw_protected and not raw_outside:
        return ReviewBoundaryAnchorConflictReport(base_lookup_failed=base_lookup_failed)

    raw_finding_ids: list[str] = []
    seen_fids: set[str] = set()
    for path in (*raw_protected, *raw_outside):
        for fid in finding_ids_by_path.get(path, ()):
            if fid not in seen_fids:
                seen_fids.add(fid)
                raw_finding_ids.append(fid)

    # Redact all structured strings BEFORE measuring budgets or persisting to SQLite.
    redacted_protected = list(dict.fromkeys(redact_text(p) for p in raw_protected))
    redacted_protected_set = set(redacted_protected)
    redacted_outside = [
        p
        for p in dict.fromkeys(redact_text(p) for p in raw_outside)
        if p not in redacted_protected_set
    ]
    redacted_finding_ids = list(dict.fromkeys(redact_text(fid) for fid in raw_finding_ids))

    if (
        len(redacted_protected) > max_items_cap
        or len(redacted_outside) > max_items_cap
        or len(redacted_finding_ids) > max_items_cap
    ):
        truncated = True

    capped_protected = redacted_protected[:max_items_cap]
    capped_outside = redacted_outside[:max_items_cap]
    capped_finding_ids = redacted_finding_ids[:max_items_cap]

    max_item_bytes = min(256, max(24, payload_budget // 6))

    def _bound_items(items: list[str]) -> list[str]:
        nonlocal truncated
        bounded: list[str] = []
        for entry in items:
            clipped, was_cut = _truncate_utf8_bytes(entry, max_item_bytes)
            if was_cut:
                truncated = True
            if clipped not in bounded:
                bounded.append(clipped)
        return bounded

    capped_protected = _bound_items(capped_protected)
    capped_protected_set = set(capped_protected)
    capped_outside = [p for p in _bound_items(capped_outside) if p not in capped_protected_set]
    capped_finding_ids = _bound_items(capped_finding_ids)

    payload = _build_anchor_conflict_payload(
        capped_protected,
        capped_outside,
        capped_finding_ids,
        truncated=truncated,
    )
    while _serialized_json_utf8_bytes(payload) > payload_budget:
        truncated = True
        if capped_finding_ids:
            capped_finding_ids.pop()
        elif len(capped_outside) > 1 or (capped_outside and capped_protected):
            capped_outside.pop()
        elif len(capped_protected) > 1:
            capped_protected.pop()
        elif capped_outside:
            capped_outside.pop()
        elif capped_protected:
            capped_protected.pop()
        else:
            break
        payload = _build_anchor_conflict_payload(
            capped_protected,
            capped_outside,
            capped_finding_ids,
            truncated=truncated,
        )

    summary, summary_truncated = _format_anchor_conflict_summary(
        capped_protected,
        capped_outside,
        truncated=truncated,
        max_summary_bytes=summary_budget,
    )
    if summary_truncated and not truncated:
        truncated = True
        payload = _build_anchor_conflict_payload(
            capped_protected,
            capped_outside,
            capped_finding_ids,
            truncated=True,
        )

    return ReviewBoundaryAnchorConflictReport(
        has_conflicts=True,
        unauthorized_protected=tuple(capped_protected),
        outside_allowed=tuple(capped_outside),
        anchor_conflict_finding_ids=tuple(capped_finding_ids),
        truncated=truncated,
        base_lookup_failed=base_lookup_failed,
        summary=summary,
        event_payload=payload,
    )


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


_SUBMODULE_MAX_DEPTH = 4
_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_MAX_MERGE_TREE_CONFLICT_BYTES = 2000
_MAX_MERGE_TREE_ERROR_BYTES = 400
_UNSUPPORTED_MERGE_BASE_PATTERNS = (
    re.compile(
        r"(?:unknown|unrecognized|unsupported|invalid)\s+(?:option|flag|argument)"
        r"[^A-Za-z0-9_-]*(?:--)?merge-base(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:--)?merge-base(?![A-Za-z0-9_-])[^\n]*"
        r"(?:not\s+supported|unsupported|unknown\s+option|unrecognized)",
        re.IGNORECASE,
    ),
)
_UNSUPPORTED_MERGE_BASE_GUIDANCE = (
    " (requires Git 2.40+ for `git merge-tree --merge-base`; upgrade Git to 2.40+ "
    "or switch to another policy-permitted merge strategy such as 'squash' or 'merge')"
)


def _first_useful_output_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    for line in lines:
        if line.lower().startswith(("fatal:", "error:")):
            return line
    return lines[0]


def _indicates_unsupported_merge_base(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(pattern.search(stripped) for pattern in _UNSUPPORTED_MERGE_BASE_PATTERNS):
            return True
    return False


def classify_merge_tree_write_result(
    returncode: int,
    stdout: str,
    stderr: str,
) -> MergeTreeWriteResult:
    """Classify line-oriented `git merge-tree --write-tree` output into clean/conflict/error."""
    if returncode == 0:
        first_line = stdout.partition("\n")[0].strip()
        if _GIT_OID_RE.fullmatch(first_line):
            return MergeTreeWriteResult(status="clean", tree_oid=first_line)
        if not first_line:
            return MergeTreeWriteResult(
                status="error",
                detail="git merge-tree --write-tree exited 0 without producing a valid tree OID",
            )
        redacted_first = redact_text(first_line)
        clipped, _ = _truncate_utf8_bytes(redacted_first, _MAX_MERGE_TREE_ERROR_BYTES)
        return MergeTreeWriteResult(
            status="error",
            detail=f"git merge-tree --write-tree exited 0 with malformed tree OID: {clipped!r}",
        )

    redacted_stderr = redact_text(stderr)
    redacted_stdout = redact_text(stdout)

    if returncode == 1:
        first_line = stdout.partition("\n")[0].strip()
        tree_oid = first_line if _GIT_OID_RE.fullmatch(first_line) else None
        raw_conflict = redacted_stdout.strip() or redacted_stderr.strip()
        conflict_detail, _ = _truncate_utf8_bytes(raw_conflict, _MAX_MERGE_TREE_CONFLICT_BYTES)
        return MergeTreeWriteResult(
            status="conflict",
            tree_oid=tree_oid,
            detail=conflict_detail,
        )

    summary = _first_useful_output_line(redacted_stderr) or _first_useful_output_line(
        redacted_stdout
    )
    clipped_summary, _ = _truncate_utf8_bytes(summary, _MAX_MERGE_TREE_ERROR_BYTES)
    unsupported = _indicates_unsupported_merge_base(
        redacted_stderr
    ) or _indicates_unsupported_merge_base(redacted_stdout)

    base_detail = (
        f"git merge-tree --write-tree failed (exit {returncode}): {clipped_summary}"
        if clipped_summary
        else f"git merge-tree --write-tree failed (exit {returncode})"
    )
    if unsupported:
        base_detail += _UNSUPPORTED_MERGE_BASE_GUIDANCE
    return MergeTreeWriteResult(
        status="error",
        detail=base_detail,
        unsupported_merge_base=unsupported,
    )


@dataclass(frozen=True)
class _PlannedSubmodule:
    """Resolved pinned gitlink target mapped to a validated local Git mirror."""

    rel_path: str
    oid: str
    mirror_path: Path
    depth: int


def _parse_ls_tree_gitlinks(raw_stdout: str) -> list[tuple[str, str]]:
    """Parse `git ls-tree -r -z <rev>` output, returning sorted `(rel_path, oid)` for `160000`."""
    gitlinks: list[tuple[str, str]] = []
    for entry in raw_stdout.split("\x00"):
        if not entry:
            continue
        if "\t" not in entry:
            raise WorkspaceError(f"Malformed git ls-tree -z entry: {entry!r}")
        meta, raw_path = entry.split("\t", 1)
        fields = meta.split()
        if len(fields) != 3:
            raise WorkspaceError(f"Malformed git ls-tree metadata: {meta!r}")
        mode, obj_type, oid = fields
        if mode != "160000":
            continue
        if obj_type != "commit" or not _GIT_OID_RE.fullmatch(oid):
            raise WorkspaceError(
                f"Malformed gitlink entry at {raw_path!r}: type={obj_type!r}, oid={oid!r}"
            )
        rel_path = validate_submodule_rel_path(raw_path, key_name="gitlink", err_cls=WorkspaceError)
        if _is_unsafe_repo_path(rel_path):
            raise WorkspaceError(f"Unsafe gitlink path in repository tree: {raw_path!r}")
        gitlinks.append((rel_path, oid.lower()))
    gitlinks.sort(key=lambda item: item[0])
    return gitlinks


def _prepare_submodule_target_dir(checkout_path: Path, rel_path: str) -> Path:
    """Validate containment and reset `checkout_path / rel_path` to a fresh writable dir."""
    resolved_root = checkout_path.resolve(strict=True)
    cur = checkout_path
    for seg in rel_path.split("/"):
        cur = cur / seg
        try:
            if cur.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked submodule path component {cur} for {rel_path!r}."
                )
        except OSError as exc:
            raise WorkspaceError(
                f"Unable to inspect submodule path component {cur}: {exc}"
            ) from exc

    target_dir = checkout_path / rel_path
    if target_dir.exists():
        if not target_dir.is_dir():
            raise WorkspaceError(
                f"Submodule target path {rel_path!r} exists and is not a directory: {target_dir}"
            )
        resolved_target = target_dir.resolve(strict=True)
        if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
            raise WorkspaceError(
                f"Submodule target path {rel_path!r} escaped checkout {resolved_root}."
            )
        _make_scratch_tree_writable(target_dir)
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve(strict=True)
    if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
        raise WorkspaceError(
            f"Submodule target path {rel_path!r} escaped checkout {resolved_root}."
        )
    return target_dir


def _assert_dir_symlinks_contained(
    root_dir: Path,
    *,
    container_root: Path,
    rel_label: str,
    skip_git_dirs: bool = True,
) -> None:
    """Verify every symlink inside `root_dir` resolves within `root_dir` & `container_root`."""
    resolved_dir = root_dir.resolve(strict=True)
    resolved_container = container_root.resolve(strict=True)
    stack: list[Path] = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if skip_git_dirs and entry.name.casefold() == ".git":
                        continue
                    entry_path = Path(entry.path)
                    try:
                        is_sym = entry.is_symlink()
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Refusing verification: could not inspect entry in submodule "
                            f"{rel_label!r} ({exc})."
                        ) from exc
                    if is_sym:
                        try:
                            resolved_target = entry_path.resolve(strict=False)
                        except (RuntimeError, OSError) as exc:
                            raise WorkspaceError(
                                f"Refusing verification: symlink in submodule {rel_label!r} "
                                f"could not be resolved ({exc})."
                            ) from exc
                        if not resolved_target.is_relative_to(
                            resolved_dir
                        ) or not resolved_target.is_relative_to(resolved_container):
                            raise WorkspaceError(
                                f"Refusing verification: symlink inside submodule {rel_label!r} "
                                "escapes containment."
                            )
                        rel_to_container = resolved_target.relative_to(
                            resolved_container
                        ).as_posix()
                        if rel_to_container in {"", "."} or any(
                            seg.casefold() == ".git" for seg in rel_to_container.split("/")
                        ):
                            raise WorkspaceError(
                                f"Refusing verification: symlink inside submodule {rel_label!r} "
                                f"targets forbidden path {rel_to_container!r}."
                            )
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry_path)
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Refusing verification: could not traverse submodule "
                            f"{rel_label!r} ({exc})."
                        ) from exc
        except OSError as exc:
            raise WorkspaceError(
                f"Refusing verification: could not scan submodule {rel_label!r} ({exc})."
            ) from exc


def _extract_submodule_tar_safely(
    tar_path: Path,
    target_dir: Path,
    *,
    checkout_root: Path,
    rel_label: str,
) -> None:
    """Safely extract a `git archive --format=tar` archive into `target_dir` without `.git`."""
    target_real = target_dir.resolve(strict=True)
    created_symlinks: list[tuple[str, Path]] = []
    try:
        with tarfile.open(tar_path, mode="r:") as tf:
            for member in tf.getmembers():
                raw_name = member.name
                if raw_name in {"", ".", "./"}:
                    continue
                if raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if member.isdir() and raw_name.endswith("/"):
                    raw_name = raw_name[:-1]
                if not raw_name:
                    continue
                if _has_control_chars(raw_name) or "\\" in raw_name or raw_name.startswith("/"):
                    raise WorkspaceError(
                        f"Refusing unsafe tar path {member.name!r} in submodule {rel_label!r}."
                    )
                segments = raw_name.split("/")
                if any(seg in {"", ".", ".."} for seg in segments):
                    raise WorkspaceError(
                        f"Refusing traversal tar path {member.name!r} in submodule {rel_label!r}."
                    )
                if any(seg.casefold() == ".git" for seg in segments):
                    raise WorkspaceError(
                        f"Refusing forbidden '.git' entry {member.name!r} in submodule "
                        f"{rel_label!r}."
                    )

                cur = target_dir
                for seg in segments[:-1]:
                    cur = cur / seg
                    if cur.is_symlink():
                        raise WorkspaceError(
                            f"Refusing symlinked parent directory {cur} while extracting "
                            f"submodule {rel_label!r}."
                        )
                    if not cur.exists():
                        cur.mkdir(mode=0o755, exist_ok=True)
                    elif not cur.is_dir():
                        raise WorkspaceError(
                            f"Parent path {cur} is not a directory while extracting submodule "
                            f"{rel_label!r}."
                        )

                dest = target_dir / raw_name
                if member.isdir():
                    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
                        raise WorkspaceError(
                            f"Refusing non-directory conflict at {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    dest.mkdir(mode=0o755, exist_ok=True)
                elif member.isreg():
                    if dest.is_symlink() or dest.exists():
                        raise WorkspaceError(
                            f"Refusing duplicate or symlinked file {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    src = tf.extractfile(member)
                    if src is None:
                        raise WorkspaceError(
                            f"Failed to read tar member {raw_name!r} in submodule {rel_label!r}."
                        )
                    file_mode = 0o755 if (member.mode & 0o111) else 0o644
                    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(dest, open_flags, file_mode)
                    try:
                        with os.fdopen(fd, "wb") as out_fh:
                            shutil.copyfileobj(src, out_fh)
                    finally:
                        src.close()
                    os.chmod(dest, file_mode)
                elif member.issym():
                    linkname = member.linkname
                    if (
                        not linkname
                        or _has_control_chars(linkname)
                        or linkname.startswith("/")
                        or "\\" in linkname
                    ):
                        raise WorkspaceError(
                            f"Refusing unsafe symlink {raw_name!r} -> {linkname!r} in "
                            f"submodule {rel_label!r}."
                        )
                    parent_rel = posixpath.dirname(raw_name)
                    joined = posixpath.normpath(posixpath.join(parent_rel, linkname))
                    if (
                        joined in {"", ".", ".."}
                        or joined.startswith("../")
                        or any(seg.casefold() == ".git" for seg in joined.split("/"))
                    ):
                        raise WorkspaceError(
                            f"Refusing escaping symlink {raw_name!r} -> {linkname!r} in "
                            f"submodule {rel_label!r}."
                        )
                    if dest.is_symlink() or dest.exists():
                        raise WorkspaceError(
                            f"Refusing duplicate symlink target {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    os.symlink(linkname, dest)
                    created_symlinks.append((raw_name, dest))
                else:
                    raise WorkspaceError(
                        f"Refusing unsupported tar member type {member.type!r} at {raw_name!r} "
                        f"in submodule {rel_label!r}."
                    )
    except tarfile.TarError as exc:
        raise WorkspaceError(
            f"Failed to extract git archive for submodule {rel_label!r}: {exc}"
        ) from exc

    for raw_name, sym_path in created_symlinks:
        try:
            resolved_sym = sym_path.resolve(strict=False)
        except (RuntimeError, OSError) as exc:
            raise WorkspaceError(
                f"Refusing unresolvable symlink {raw_name!r} in submodule {rel_label!r}: {exc}"
            ) from exc
        if not resolved_sym.is_relative_to(target_real) or not resolved_sym.is_relative_to(
            checkout_root
        ):
            raise WorkspaceError(
                f"Refusing escaping symlink {raw_name!r} in submodule {rel_label!r}."
            )
        rel_to_checkout = resolved_sym.relative_to(checkout_root).as_posix()
        if rel_to_checkout in {"", "."} or any(
            seg.casefold() == ".git" for seg in rel_to_checkout.split("/")
        ):
            raise WorkspaceError(
                f"Refusing forbidden symlink target {rel_to_checkout!r} in submodule {rel_label!r}."
            )

    if (target_dir / ".git").exists() or (target_dir / ".git").is_symlink():
        raise WorkspaceError(
            f"Unexpected nested .git entry found in exported submodule {rel_label!r}."
        )


class _VerifySlotAllocator:
    """Thread-safe lowest-free non-negative verification slot allocator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_use: set[int] = set()

    def acquire(self) -> int:
        with self._lock:
            slot_id = 0
            while slot_id in self._in_use:
                slot_id += 1
            self._in_use.add(slot_id)
            return slot_id

    def release(self, slot_id: int) -> None:
        with self._lock:
            self._in_use.discard(slot_id)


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
        verify_scratch_root: Path | None = None,
        verify_executor: VerifyExecutor | None = None,
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        git_timeout_sec: int = 120,
        verify_timeout_sec: int = DEFAULT_VERIFY_TIMEOUT_SEC,
        verify_idle_timeout_sec: int = DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
        verify_env_allowlist: Sequence[str] | None = None,
        verify_env_passthrough: Sequence[str] | None = None,
        verify_env_forbidden_keys: Sequence[str] | None = None,
        verify_proxy_url: str | None = None,
        verify_cache_dir: str | None = None,
        verify_transient_retries: int = 0,
        verify_total_budget_sec: int | None = None,
        verify_retry_backoff_sec: float = 2.0,
        submodules: SubmoduleMode | str = SubmoduleMode.NONE,
        submodule_mirrors: Mapping[str, str] | None = None,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
        repo_locks: GitRepoLocks | None = None,
        verify_semaphore: threading.Semaphore | None = None,
    ) -> None:
        if isinstance(verify_transient_retries, bool) or not (0 <= verify_transient_retries <= 3):
            raise WorkspaceError("Invalid verify_transient_retries: expected integer in 0..3.")
        if (
            isinstance(verify_idle_timeout_sec, bool)
            or not isinstance(verify_idle_timeout_sec, int)
            or verify_idle_timeout_sec < 0
        ):
            raise WorkspaceError("Invalid verify_idle_timeout_sec: expected non-negative integer.")
        if verify_total_budget_sec is not None and (
            isinstance(verify_total_budget_sec, bool) or verify_total_budget_sec < 1
        ):
            raise WorkspaceError("Invalid verify_total_budget_sec: expected positive integer.")
        validated_allowlist = validate_verify_env_allowlist(
            verify_env_allowlist, err_cls=WorkspaceError
        )
        normalized_forbidden = tuple(
            dict.fromkeys(
                key.strip()
                for key in (verify_env_forbidden_keys or ())
                if isinstance(key, str) and key.strip()
            )
        )
        validated_passthrough = validate_verify_env_passthrough(
            verify_env_passthrough,
            extra_forbidden_keys=normalized_forbidden,
            err_cls=WorkspaceError,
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
        try:
            validated_submodules = (
                submodules
                if isinstance(submodules, SubmoduleMode)
                else SubmoduleMode(str(submodules).strip().lower())
            )
        except ValueError as exc:
            raise WorkspaceError(
                f"Invalid submodules mode {submodules!r}: expected 'none', 'init', or 'recursive'."
            ) from exc
        validated_mirrors = validate_submodule_mirrors(submodule_mirrors, err_cls=WorkspaceError)
        self.repo_root = repo_root
        self.protected_paths = list(protected_paths)
        self.boundary_policy = boundary_policy or BoundaryPolicyConfig()
        self.worktrees_root = worktrees_root or worktrees_dir_path(repo_root)
        self.state_dir = state_dir
        base_scratch_parent = state_dir or self.worktrees_root.parent
        self.verify_scratch_root = (
            verify_scratch_root
            if verify_scratch_root is not None
            else (base_scratch_parent / "trial-merge-scratch")
        )
        self.verify_executor: VerifyExecutor = (
            verify_executor if verify_executor is not None else HostVerifyExecutor()
        )
        self.project_id = project_id
        self.include_engine_python = include_engine_python
        self.prepend_worktree_pythonpath = prepend_worktree_pythonpath
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.git_timeout_sec = git_timeout_sec
        self.verify_timeout_sec = verify_timeout_sec
        self.verify_idle_timeout_sec = verify_idle_timeout_sec
        self.verify_env_allowlist: tuple[str, ...] = tuple(validated_allowlist)
        self.verify_env_passthrough: tuple[str, ...] = tuple(validated_passthrough)
        self.verify_env_forbidden_keys: tuple[str, ...] = normalized_forbidden
        self.verify_proxy_url = validated_proxy
        self.verify_cache_dir = validated_cache
        self.verify_transient_retries = verify_transient_retries
        self.verify_total_budget_sec = verify_total_budget_sec
        self.verify_retry_backoff_sec = max(0.0, float(verify_retry_backoff_sec))
        self.submodules: SubmoduleMode = validated_submodules
        self.submodule_mirrors: dict[str, str] = validated_mirrors
        self.author_name = author_name
        self.author_email = author_email
        self.repo_locks = repo_locks or GitRepoLocks()
        self.verify_semaphore = verify_semaphore
        self._verify_slot_allocator = _VerifySlotAllocator()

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

    def _validate_git_mirror_dir(self, raw_mirror: str, *, rel_path: str) -> Path:
        """Re-validate a configured local Git mirror path fail-closed at assembly time."""
        normalized = validate_submodule_mirror_path(
            raw_mirror,
            key_name=f"submodule_mirrors[{rel_path!r}]",
            err_cls=WorkspaceError,
        )
        mirror_path = Path(normalized)
        if not mirror_path.exists() or not mirror_path.is_dir():
            raise WorkspaceError(
                f"Configured submodule mirror for {rel_path!r} does not exist or is not a "
                f"directory: {mirror_path}"
            )
        try:
            mirror_real = mirror_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Unable to resolve submodule mirror for {rel_path!r} ({mirror_path}): {exc}"
            ) from exc
        if str(mirror_real) != normalized:
            raise WorkspaceError(
                f"Configured submodule mirror for {rel_path!r} resolved through a symlink "
                f"({mirror_path} -> {mirror_real}); symlinks are forbidden."
            )
        proc = self._run_git(["rev-parse", "--git-dir"], cwd=mirror_real, check=False)
        raw_git_dir = proc.stdout.strip()
        if proc.returncode != 0 or not raw_git_dir:
            detail = proc.stderr.strip() or raw_git_dir or f"exit {proc.returncode}"
            raise WorkspaceError(
                f"Configured submodule mirror for {rel_path!r} is not a valid Git repository "
                f"({mirror_real}): {detail}"
            )
        resolved_git_dir = (mirror_real / raw_git_dir).resolve()
        if resolved_git_dir not in {mirror_real, (mirror_real / ".git").resolve()}:
            raise WorkspaceError(
                f"Configured submodule mirror for {rel_path!r} is not a Git repository root "
                f"({mirror_real} resolved git-dir {resolved_git_dir})."
            )
        return mirror_real

    def _top_level_gitlink_paths(self, rev: str, *, cwd: Path | None = None) -> set[str]:
        """Return top-level `160000` gitlink paths present in `rev`."""
        ls_proc = self._run_git(["ls-tree", "-r", "-z", rev], cwd=cwd or self.repo_root, check=True)
        return {rel for rel, _oid in _parse_ls_tree_gitlinks(ls_proc.stdout)}

    def _index_stage0_gitlinks(self, worktree_path: Path) -> list[tuple[str, str]]:
        """Return sorted stage-0 `160000` `(rel_path, oid)` entries from the worktree index."""
        ls_proc = self._run_git(["ls-files", "-s", "-z"], cwd=worktree_path, check=True)
        gitlinks: list[tuple[str, str]] = []
        for entry in ls_proc.stdout.split("\x00"):
            if not entry or "\t" not in entry:
                continue
            meta, raw_path = entry.split("\t", 1)
            fields = meta.split()
            if len(fields) != 3:
                continue
            mode, oid, stage = fields
            if mode != "160000" or stage != "0":
                continue
            if not _GIT_OID_RE.fullmatch(oid):
                raise WorkspaceError(f"Malformed index gitlink OID at {raw_path!r}: {oid!r}")
            rel_path = validate_submodule_rel_path(
                raw_path, key_name="gitlink", err_cls=WorkspaceError
            )
            if _is_unsafe_repo_path(rel_path):
                raise WorkspaceError(f"Unsafe gitlink path in index: {raw_path!r}")
            gitlinks.append((rel_path, oid.lower()))
        gitlinks.sort(key=lambda item: item[0])
        return gitlinks

    def _plan_submodules_from_top_gitlinks(
        self,
        top_gitlinks: Sequence[tuple[str, str]],
        *,
        ancestor_oids: frozenset[str],
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        """Resolve mirrors/OIDs and recurse (up to `max_depth`) from top-level gitlinks."""
        if self.submodules == SubmoduleMode.NONE or not top_gitlinks:
            return []

        planned: list[_PlannedSubmodule] = []

        def _process_gitlinks(
            gitlinks: Sequence[tuple[str, str]],
            prefix: str,
            depth: int,
            seen_oids: frozenset[str],
        ) -> None:
            if not gitlinks:
                return
            if depth > max_depth:
                raise WorkspaceError(
                    f"Submodule recursion depth exceeded maximum ({max_depth}) at "
                    f"{prefix or '.'!r} (nested gitlink {gitlinks[0][0]!r})."
                )
            for sub_rel, oid in gitlinks:
                full_rel = f"{prefix}/{sub_rel}" if prefix else sub_rel
                validate_submodule_rel_path(
                    full_rel, key_name="submodule_path", err_cls=WorkspaceError
                )
                if oid in seen_oids:
                    raise WorkspaceError(
                        f"Submodule cycle detected at {full_rel!r}: commit OID {oid} already "
                        "appears in submodule ancestry."
                    )
                raw_mirror = self.submodule_mirrors.get(full_rel)
                if not raw_mirror:
                    raise WorkspaceError(
                        f"Missing trusted local mirror for submodule {full_rel!r} "
                        f"(pinned OID {oid}); configure `submodule_mirrors.{full_rel}` in "
                        "`.forgecruise/local.yaml` (remote `.gitmodules` URL fallback is disabled)."
                    )
                mirror_dir = self._validate_git_mirror_dir(raw_mirror, rel_path=full_rel)
                type_proc = self._run_git(["cat-file", "-t", oid], cwd=mirror_dir, check=False)
                if type_proc.returncode != 0 or type_proc.stdout.strip() != "commit":
                    detail = type_proc.stderr.strip() or type_proc.stdout.strip() or "missing"
                    raise WorkspaceError(
                        f"Pinned submodule commit OID {oid} for {full_rel!r} not found as a "
                        f"commit in local mirror {mirror_dir}: {detail}"
                    )
                planned.append(
                    _PlannedSubmodule(
                        rel_path=full_rel,
                        oid=oid,
                        mirror_path=mirror_dir,
                        depth=depth,
                    )
                )
                if self.submodules == SubmoduleMode.RECURSIVE:
                    ls_proc = self._run_git(
                        ["ls-tree", "-r", "-z", oid], cwd=mirror_dir, check=True
                    )
                    nested = _parse_ls_tree_gitlinks(ls_proc.stdout)
                    if nested:
                        _process_gitlinks(nested, full_rel, depth + 1, seen_oids | {oid})

        _process_gitlinks(top_gitlinks, "", 1, ancestor_oids)
        planned.sort(key=lambda item: (item.depth, item.rel_path))
        return planned

    def _plan_submodules(
        self,
        rev: str,
        *,
        cwd: Path | None = None,
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        """Discover `160000` gitlinks from `rev` and validate mirrors/pinned OIDs fail-closed."""
        if self.submodules == SubmoduleMode.NONE:
            return []
        root_cwd = cwd or self.repo_root
        root_proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
            cwd=root_cwd,
            check=False,
        )
        root_oid = root_proc.stdout.strip().lower()
        if root_proc.returncode != 0 or not _GIT_OID_RE.fullmatch(root_oid):
            detail = root_proc.stderr.strip() or root_proc.stdout.strip() or "invalid commit"
            raise WorkspaceError(
                f"Unable to resolve revision {rev!r} for submodule discovery: {detail}"
            )
        ls_proc = self._run_git(["ls-tree", "-r", "-z", root_oid], cwd=root_cwd, check=True)
        top_gitlinks = _parse_ls_tree_gitlinks(ls_proc.stdout)
        return self._plan_submodules_from_top_gitlinks(
            top_gitlinks,
            ancestor_oids=frozenset({root_oid}),
            max_depth=max_depth,
        )

    def _plan_index_submodules(
        self,
        worktree_path: Path,
        *,
        ancestor_oids: frozenset[str],
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        """Discover stage-0 `160000` gitlinks from `worktree_path` index and validate mirrors."""
        if self.submodules == SubmoduleMode.NONE:
            return []
        top_gitlinks = self._index_stage0_gitlinks(worktree_path)
        return self._plan_submodules_from_top_gitlinks(
            top_gitlinks,
            ancestor_oids=ancestor_oids,
            max_depth=max_depth,
        )

    def _prune_dropped_submodule_dirs(
        self,
        worktree_path: Path,
        *,
        prior_paths: Iterable[str],
        keep_paths: set[str],
    ) -> None:
        """Remove untracked leftover submodule directories dropped after a merge or reset."""
        if self.submodules == SubmoduleMode.NONE:
            return
        dropped = sorted(set(prior_paths) - keep_paths, reverse=True)
        if not dropped:
            return
        resolved_wt = worktree_path.resolve(strict=True)
        for rel_path in dropped:
            # Never remove paths that are still tracked in the index (e.g. replaced by files).
            tracked = self._run_git(
                ["ls-files", "-z", "--", rel_path], cwd=worktree_path, check=False
            )
            if tracked.returncode != 0 or tracked.stdout:
                continue
            cur = worktree_path
            symlink_found = False
            for seg in rel_path.split("/"):
                cur = cur / seg
                if cur.is_symlink():
                    symlink_found = True
                    break
            if symlink_found:
                continue
            target_dir = worktree_path / rel_path
            if not target_dir.exists() or not target_dir.is_dir():
                continue
            resolved_target = target_dir.resolve(strict=True)
            if resolved_target == resolved_wt or not resolved_target.is_relative_to(resolved_wt):
                continue
            _make_scratch_tree_writable(target_dir)
            shutil.rmtree(target_dir)
            parent = target_dir.parent
            while parent != worktree_path and parent.resolve(strict=False).is_relative_to(
                resolved_wt
            ):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    def _assemble_submodules_for_worktree(
        self,
        worktree_path: Path,
        rev: str,
        *,
        plan: Sequence[_PlannedSubmodule] | None = None,
    ) -> None:
        """Check out pinned submodule OIDs detached in a coding worktree (no `.git/modules`)."""
        if self.submodules == SubmoduleMode.NONE:
            return
        resolved_plan = (
            list(plan) if plan is not None else self._plan_submodules(rev, cwd=worktree_path)
        )
        if not resolved_plan:
            return
        resolved_wt = worktree_path.resolve(strict=True)
        for entry in resolved_plan:
            target_dir = _prepare_submodule_target_dir(worktree_path, entry.rel_path)
            self._run_git(["init", "--quiet"], cwd=target_dir, check=True)
            self._run_git(
                [
                    "-c",
                    "protocol.file.allow=always",
                    "fetch",
                    "--no-tags",
                    "--depth=1",
                    "--",
                    str(entry.mirror_path),
                    entry.oid,
                ],
                cwd=target_dir,
                check=True,
            )
            self._run_git(
                ["checkout", "--detach", "--force", entry.oid], cwd=target_dir, check=True
            )
            actual_oid = (
                self._run_git(["rev-parse", "--verify", "HEAD"], cwd=target_dir, check=True)
                .stdout.strip()
                .lower()
            )
            if actual_oid != entry.oid:
                raise WorkspaceError(
                    f"Assembled submodule {entry.rel_path!r} checked out {actual_oid}, "
                    f"expected pinned OID {entry.oid}."
                )
            _assert_dir_symlinks_contained(
                target_dir,
                container_root=resolved_wt,
                rel_label=entry.rel_path,
                skip_git_dirs=True,
            )

    def _assemble_submodules_archive(
        self,
        checkout_path: Path,
        rev: str,
        *,
        plan: Sequence[_PlannedSubmodule] | None = None,
    ) -> None:
        """Export pinned submodule trees via `git archive` (zero nested `.git`) for verification."""
        if self.submodules == SubmoduleMode.NONE:
            return
        resolved_plan = (
            list(plan) if plan is not None else self._plan_submodules(rev, cwd=checkout_path)
        )
        if not resolved_plan:
            return
        resolved_checkout = checkout_path.resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="fc-submod-archive-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            for idx, entry in enumerate(resolved_plan):
                target_dir = _prepare_submodule_target_dir(checkout_path, entry.rel_path)
                tar_path = tmp_root / f"sub-{idx}.tar"
                self._run_git(
                    ["archive", "--format=tar", "--output", str(tar_path), entry.oid],
                    cwd=entry.mirror_path,
                    check=True,
                )
                _extract_submodule_tar_safely(
                    tar_path,
                    target_dir,
                    checkout_root=resolved_checkout,
                    rel_label=entry.rel_path,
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
            submodule_plan = self._plan_submodules(base_sha)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            self._run_git(
                ["worktree", "add", "-B", branch_name, "--", str(worktree_path), base_sha],
                check=True,
            )
            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, base_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise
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
            submodule_plan = self._plan_submodules(branch_sha)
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

            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, branch_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise

            merge_base_sha = self.resolve_base_sha(worktree_path, target_branch)
            return worktree_path, merge_base_sha

    def resolve_commit_oid(self, worktree_path: Path, rev: str) -> str:
        """Resolve and pin any Git revision/ref to a full 40-hex commit OID."""
        cleaned = self._validate_pinned_rev(rev, label="base_sha")
        proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"],
            cwd=worktree_path,
            check=False,
        )
        oid = proc.stdout.strip()
        if (
            proc.returncode != 0
            or len(oid) != 40
            or any(c not in "0123456789abcdefABCDEF" for c in oid)
        ):
            raise WorkspaceError(f"Unable to resolve revision {rev!r} to a commit OID.")
        return oid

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
            submodule_plan = self._plan_submodules(source_sha)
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

            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, source_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise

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

        prior_submodule_paths = (
            self._top_level_gitlink_paths(head_sha, cwd=worktree_path)
            if self.submodules != SubmoduleMode.NONE
            else set()
        )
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
        if self.submodules != SubmoduleMode.NONE:
            try:
                plan = self._plan_submodules(new_head, cwd=worktree_path)
                self._prune_dropped_submodule_dirs(
                    worktree_path,
                    prior_paths=prior_submodule_paths,
                    keep_paths={entry.rel_path for entry in plan},
                )
                if plan:
                    self._assemble_submodules_for_worktree(worktree_path, new_head, plan=plan)
            except Exception:
                _make_scratch_tree_writable(worktree_path)
                self._run_git(["reset", "--hard", head_sha], cwd=worktree_path, check=False)
                self._run_git(["clean", "-ffd"], cwd=worktree_path, check=False)
                with suppress(Exception):
                    self._assemble_submodules_for_worktree(worktree_path, head_sha)
                raise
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

    def _read_tree_blob_oids(
        self, worktree_path: Path, commit_sha: str, paths: Sequence[str]
    ) -> dict[str, str]:
        """Return `{rel_path: blob_oid}` for exact paths present in `commit_sha`."""
        if not paths:
            return {}
        proc = self._run_git(
            ["ls-tree", "-r", "-z", commit_sha, "--", *paths],
            cwd=worktree_path,
            check=True,
        )
        oids: dict[str, str] = {}
        for record in self._split_nul_paths(proc.stdout):
            meta, sep, raw_path = record.partition("\t")
            if not sep or not raw_path:
                raise WorkspaceError(f"Malformed git ls-tree record: {record!r}")
            parts = meta.split()
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git ls-tree metadata: {meta!r}")
            _mode, obj_type, oid = parts
            if obj_type == "blob":
                oids[raw_path] = oid
        return oids

    def _list_unmerged_entries(self, worktree_path: Path) -> dict[str, dict[int, tuple[str, str]]]:
        """Parse `git ls-files -u -z` into `{path: {stage: (mode, oid)}}`."""
        proc = self._run_git(["ls-files", "-u", "-z"], cwd=worktree_path, check=True)
        unmerged: dict[str, dict[int, tuple[str, str]]] = {}
        for record in self._split_nul_paths(proc.stdout):
            meta, sep, raw_path = record.partition("\t")
            if not sep or not raw_path:
                raise WorkspaceError(f"Malformed git ls-files -u record: {record!r}")
            parts = meta.split()
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git ls-files -u metadata: {meta!r}")
            mode, oid, stage_str = parts
            unmerged.setdefault(raw_path, {})[int(stage_str)] = (mode, oid)
        return unmerged

    def _read_conflict_attrs(
        self, worktree_path: Path, paths: Sequence[str]
    ) -> tuple[dict[str, int] | None, str]:
        """Read `.gitattributes` binary/merge/filter/marker attributes for `paths`."""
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

        widths: dict[str, int] = {}
        for p in paths:
            p_attrs = by_path.get(p, {})
            if p_attrs.get("binary") == "set":
                return None, f"Conflict file {p!r} is marked binary in .gitattributes."
            if p_attrs.get("diff") == "unset":
                return None, f"Conflict file {p!r} has -diff attribute in .gitattributes."
            if p_attrs.get("text") == "unset":
                return None, f"Conflict file {p!r} has -text attribute in .gitattributes."
            merge_val = p_attrs.get("merge", "unspecified")
            if merge_val not in {"unspecified", "set", "text"}:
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
                widths[p] = 7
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
                widths[p] = width
        return widths, ""

    def _read_blob_bytes(self, worktree_path: Path, oid: str) -> bytes | None:
        """Read raw bytes of Git blob `oid`, returning `None` if unavailable."""
        proc = self._run_git(
            ["cat-file", "blob", oid],
            cwd=worktree_path,
            check=False,
            filesystem_io=True,
        )
        if proc.returncode != 0:
            return None
        return os.fsencode(proc.stdout)

    def _read_blob_text_at_rev(self, worktree_path: Path, rev: str, rel_path: str) -> str:
        """Read UTF-8 text of `rev:rel_path`, returning empty string if absent or binary."""
        proc = self._run_git(
            ["show", f"{rev}:{rel_path}"],
            cwd=worktree_path,
            check=False,
            filesystem_io=True,
        )
        if proc.returncode != 0:
            return ""
        raw = os.fsencode(proc.stdout)
        if b"\x00" in raw:
            return ""
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return ""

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
        tracked_clean = False
        if proc.returncode == 0 and self._read_merge_head(worktree_path) is None:
            st = self._run_git(
                ["status", "--porcelain", "--untracked-files=no", "-z"],
                cwd=worktree_path,
                check=False,
            )
            tracked_clean = st.returncode == 0 and not st.stdout
        if not tracked_clean:
            # Runner edits to tracked or auto-merged files can survive or prevent abort.
            reset = self._run_git(
                ["reset", "--hard", expected_head_sha], cwd=worktree_path, check=False
            )
            if reset.returncode != 0 or self._read_merge_head(worktree_path) is not None:
                return False
        # The owned merge started without untracked files. Preserve ignored inputs.
        if self.submodules != SubmoduleMode.NONE:
            _make_scratch_tree_writable(worktree_path)
            clean = self._run_git(["clean", "-ffd"], cwd=worktree_path, check=False)
            if clean.returncode != 0:
                return False
            try:
                self._assemble_submodules_for_worktree(worktree_path, expected_head_sha)
            except WorkspaceError:
                return False
            return self._is_self_owned_clean_worktree(worktree_path) is None
        clean = self._run_git(["clean", "-fd"], cwd=worktree_path, check=False)
        return clean.returncode == 0 and self._is_self_owned_clean_worktree(worktree_path) is None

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
        """Start `git merge --no-commit --no-ff <T>` in a clean worktree for bounded resolution."""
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

        prior_submodule_paths = (
            self._top_level_gitlink_paths(clean_head, cwd=worktree_path)
            if self.submodules != SubmoduleMode.NONE
            else set()
        )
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
        if "Cannot merge binary files" in merge_out or "CONFLICT (binary" in merge_out:
            return _reject("Unsupported binary merge conflict.")

        try:
            unmerged = self._list_unmerged_entries(worktree_path)
        except WorkspaceError as exc:
            return _reject(str(exc))
        if not unmerged:
            return _reject("No unmerged entries found after conflicting merge.")

        conflict_paths = tuple(sorted(unmerged))
        marker_widths, attr_err = self._read_conflict_attrs(worktree_path, conflict_paths)
        if marker_widths is None:
            return _reject(attr_err)

        try:
            head_blob_oids = self._read_tree_blob_oids(worktree_path, clean_head, conflict_paths)
            target_blob_oids = self._read_tree_blob_oids(
                worktree_path, clean_target, conflict_paths
            )
        except WorkspaceError as exc:
            return _reject(str(exc))

        for rel_p in conflict_paths:
            if _ambiguous_path(rel_p) or _normalize_repo_rel_path(rel_p) != rel_p:
                return _reject(f"Ambiguous conflict path {rel_p!r}.")
            stages = set(unmerged[rel_p])
            if stages != {1, 2, 3}:
                return _reject(
                    f"Unsupported structural merge conflict in {rel_p!r} "
                    "(expected 3-stage pure-text conflict {1, 2, 3}, "
                    f"got stages {sorted(stages)})."
                )
            if (
                head_blob_oids.get(rel_p) != unmerged[rel_p][2][1]
                or target_blob_oids.get(rel_p) != unmerged[rel_p][3][1]
            ):
                return _reject(
                    f"Unsupported rename/structural merge conflict in {rel_p!r}: "
                    "path does not match in-place blobs in both parent commits."
                )
            modes = {mode for mode, _oid in unmerged[rel_p].values()}
            if not modes.issubset({"100644", "100755"}):
                return _reject(
                    f"Conflict path {rel_p!r} involves unsupported Git entry mode(s): "
                    f"{sorted(modes)}."
                )
            for stage_num, (_mode, oid) in sorted(unmerged[rel_p].items()):
                raw_blob = self._read_blob_bytes(worktree_path, oid)
                if raw_blob is None:
                    return _reject(f"Failed to read stage {stage_num} blob for {rel_p!r}.")
                if b"\x00" in raw_blob:
                    return _reject(f"Binary NUL byte found in stage {stage_num} of {rel_p!r}.")
                try:
                    raw_blob.decode("utf-8")
                except UnicodeDecodeError:
                    return _reject(f"Non-UTF-8 binary content in stage {stage_num} of {rel_p!r}.")
            disk_path = worktree_path / rel_p
            if disk_path.is_symlink():
                return _reject(f"Conflict path {rel_p!r} is a symlink.")
            if disk_path.is_file():
                try:
                    raw = disk_path.read_bytes()
                except OSError as exc:
                    return _reject(f"Failed to read conflict file {rel_p!r}: {exc}")
                if b"\x00" in raw:
                    return _reject(f"Binary NUL byte found in conflict file {rel_p!r}.")
                try:
                    raw.decode("utf-8")
                except UnicodeDecodeError:
                    return _reject(f"Non-UTF-8 binary content in conflict file {rel_p!r}.")

        if self.submodules != SubmoduleMode.NONE:
            try:
                idx_plan = self._plan_index_submodules(
                    worktree_path, ancestor_oids=frozenset({clean_head, clean_target})
                )
                self._prune_dropped_submodule_dirs(
                    worktree_path,
                    prior_paths=prior_submodule_paths,
                    keep_paths={entry.rel_path for entry in idx_plan},
                )
                if idx_plan:
                    self._assemble_submodules_for_worktree(worktree_path, clean_head, plan=idx_plan)
            except WorkspaceError as exc:
                return _reject(str(exc))

        return ConflictMergeStartResult(
            status="conflict",
            active_merge=ActiveConflictMerge(
                worktree_path=worktree_path,
                head_sha=clean_head,
                target_sha=clean_target,
                conflict_paths=conflict_paths,
                marker_widths=marker_widths,
            ),
        )

    def _contract_violations(
        self, spec: SpecContract, paths: Sequence[str]
    ) -> list[BoundaryNonWaivableReason]:
        """An active contract cannot authorize its own replacement in a candidate tree."""
        if spec.file_path:
            contract = Path(spec.file_path)
            if contract.is_absolute():
                resolved_root = self.repo_root.resolve()
                resolved_contract = contract.resolve()
                if not resolved_contract.is_relative_to(resolved_root):
                    return []
                contract = resolved_contract.relative_to(resolved_root)
            contract_norm = _normalize_repo_rel_path(contract.as_posix())
            norm_paths = {
                norm for item in paths if (norm := _normalize_repo_rel_path(item)) and norm != "."
            }
            if contract_norm and contract_norm in norm_paths:
                return [BoundaryNonWaivableReason.SPEC_TAMPERED]
        return []

    def validate_and_stage_conflict_resolution(
        self,
        active_merge: ActiveConflictMerge,
        spec: SpecContract,
    ) -> ConflictStageResult:
        """Validate conflict-marker absence, stage resolved worktree, and check `T -> W`."""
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
        if self._read_merge_head(wt) != active_merge.target_sha:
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

        ignored = self._ignored_boundary_inputs(wt)
        if ignored:
            ignored_boundary = evaluate_path_boundaries(
                changed_files=ignored,
                boundary_policy=self.boundary_policy,
                nonwaivable_reasons=[
                    *self._contract_violations(spec, ignored),
                    BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT,
                ],
                protected_paths=self.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
            )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=True,
                boundary_check=ignored_boundary,
                reason=(
                    "Untrusted ignored file(s) created during conflict resolution: "
                    f"{', '.join(ignored)}"
                ),
            )

        try:
            cur_unmerged = self._list_unmerged_entries(wt)
        except WorkspaceError as exc:
            return ConflictStageResult(ok=False, reason=str(exc))

        conflict_set = set(active_merge.conflict_paths)
        extra_unmerged = sorted(set(cur_unmerged) - conflict_set)
        if extra_unmerged:
            extra_boundary = evaluate_path_boundaries(
                changed_files=extra_unmerged,
                boundary_policy=self.boundary_policy,
                nonwaivable_reasons=self._contract_violations(spec, extra_unmerged),
                protected_paths=self.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
            )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=not extra_boundary.passed,
                boundary_check=extra_boundary if not extra_boundary.passed else None,
                reason=f"Unexpected unmerged entries appeared: {', '.join(extra_unmerged)}",
            )

        untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"], cwd=wt, check=True
            ).stdout
        )
        if untracked:
            sym_prot, sym_out, sym_reasons = self._validate_symlink_boundaries(wt, untracked, spec)
            if sym_prot or sym_out or sym_reasons:
                sym_boundary = evaluate_path_boundaries(
                    changed_files=untracked,
                    boundary_policy=self.boundary_policy,
                    nonwaivable_reasons=[
                        *self._contract_violations(spec, untracked),
                        BoundaryNonWaivableReason.SYMLINK_ESCAPE,
                    ],
                    protected_paths=self.protected_paths,
                    allowed_paths=spec.allowed_paths,
                    authorized_protected_paths=spec.authorized_protected_paths,
                )
                return ConflictStageResult(
                    ok=False,
                    path_boundary_violation=True,
                    boundary_check=sym_boundary,
                    reason="; ".join(r for r in (sym_boundary.reason, *sym_reasons) if r),
                )

        wt_dirty = self._split_nul_paths(
            self._run_git(
                ["diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", "--"],
                cwd=wt,
                check=True,
            ).stdout
        )
        staged_dirty = self._split_nul_paths(
            self._run_git(
                [
                    "diff",
                    "--cached",
                    "--no-renames",
                    "--ignore-submodules=none",
                    "--name-only",
                    "-z",
                    "--",
                ],
                cwd=wt,
                check=True,
            ).stdout
        )
        paths_to_scan = sorted({*active_merge.conflict_paths, *wt_dirty, *staged_dirty, *untracked})

        # Verify zero leftover/added conflict markers on all touched and conflict files.
        merge_base = None
        for rel_p in paths_to_scan:
            disk_path = wt / rel_p
            if disk_path.is_symlink() or not disk_path.is_file():
                continue
            try:
                raw_bytes = disk_path.read_bytes()
            except OSError as exc:
                return ConflictStageResult(
                    ok=False, reason=f"Cannot read resolved file {rel_p!r}: {exc}"
                )
            if b"\x00" in raw_bytes:
                if rel_p in conflict_set:
                    return ConflictStageResult(
                        ok=False, reason=f"Binary NUL byte introduced in resolved file {rel_p!r}."
                    )
                continue
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                if rel_p in conflict_set:
                    return ConflictStageResult(
                        ok=False, reason=f"Non-UTF-8 bytes introduced in resolved file {rel_p!r}."
                    )
                continue
            marker_width = active_merge.marker_widths.get(rel_p, 7)
            resolved_counts = _count_conflict_marker_lines(text, marker_width=marker_width)
            if resolved_counts:
                ours_counts = _count_conflict_marker_lines(
                    self._read_blob_text_at_rev(wt, active_merge.head_sha, rel_p),
                    marker_width=marker_width,
                )
                theirs_counts = _count_conflict_marker_lines(
                    self._read_blob_text_at_rev(wt, active_merge.target_sha, rel_p),
                    marker_width=marker_width,
                )
                inherited = ours_counts | theirs_counts
                if not resolved_counts <= inherited:
                    # Both parents may independently add identical lines (e.g. RST headings).
                    # Count shared base lines only once, allowing either parent's version.
                    if merge_base is None:
                        merge_base = self._run_git(
                            ["merge-base", active_merge.head_sha, active_merge.target_sha], cwd=wt
                        ).stdout.strip()
                    base_counts = _count_conflict_marker_lines(
                        self._read_blob_text_at_rev(wt, merge_base, rel_p),
                        marker_width=marker_width,
                    )
                    inherited |= ours_counts + theirs_counts - base_counts
                for marker_line, cnt in resolved_counts.items():
                    if cnt > inherited[marker_line]:
                        return ConflictStageResult(
                            ok=False,
                            reason=(
                                f"Unresolved or added conflict marker in {rel_p!r}: {marker_line!r}"
                            ),
                        )

        # Block any agent modification to assembled submodules (dirty files or HEAD changes)
        # before `git add -A` (which does not stage dirty files inside a submodule worktree).
        wt_raw_diff = self._run_git(
            [
                "diff",
                "--raw",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-abbrev",
                "-z",
                "--",
            ],
            cwd=wt,
            check=True,
        ).stdout
        wt_gitlink_tamper = [
            rec
            for rec in _parse_raw_diff_z(wt_raw_diff)
            if "160000" in (rec.old_mode, rec.new_mode)
        ]
        if wt_gitlink_tamper:
            tamper_paths = [rec.raw_path for rec in wt_gitlink_tamper]
            tamper_boundary = evaluate_path_boundaries(
                changed_files=tamper_paths,
                file_statuses=[
                    ChangedFileStatus(
                        path=rec.raw_path,
                        change_kind=_status_code_to_change_kind(rec.status_code),
                    )
                    for rec in wt_gitlink_tamper
                ],
                boundary_policy=self.boundary_policy,
                nonwaivable_reasons=[
                    *self._contract_violations(spec, tamper_paths),
                    BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY,
                ],
                protected_paths=self.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
            )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=True,
                boundary_check=tamper_boundary,
                reason=(
                    f"Unsupported Git submodule modification during conflict resolution: "
                    f"{', '.join(tamper_paths)}"
                ),
            )

        # Stage all resolved changes and verify zero unmerged entries remain.
        self._run_git(["add", "-A"], cwd=wt, check=True)

        post_unmerged = self._list_unmerged_entries(wt)
        if post_unmerged:
            return ConflictStageResult(
                ok=False,
                reason=f"Unmerged entries remain after staging: {', '.join(sorted(post_unmerged))}",
            )

        tree_oid = self._run_git(["write-tree"], cwd=wt, check=True).stdout.strip()
        if not tree_oid:
            return ConflictStageResult(ok=False, reason="git write-tree returned empty tree OID.")

        # Two-sided `--no-renames -z` boundary check for `T -> W`.
        raw_tree_diff = self._run_git(
            [
                "diff-tree",
                "-r",
                "--raw",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-abbrev",
                "-z",
                active_merge.target_sha,
                tree_oid,
            ],
            cwd=wt,
            check=True,
        ).stdout
        records = _parse_raw_diff_z(raw_tree_diff)
        paths = [rec.raw_path for rec in records]
        violations = self._contract_violations(spec, paths)
        if any(
            rec.status_code not in {"A", "M", "D"} or "160000" in (rec.old_mode, rec.new_mode)
            for rec in records
        ):
            violations.append(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
        boundary = evaluate_path_boundaries(
            changed_files=paths,
            file_statuses=[
                ChangedFileStatus(
                    path=rec.raw_path, change_kind=_status_code_to_change_kind(rec.status_code)
                )
                for rec in records
            ],
            boundary_policy=self.boundary_policy,
            nonwaivable_reasons=violations,
            protected_paths=self.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )
        sym_prot, sym_out, sym_reasons = self._validate_symlink_boundaries(wt, paths, spec)
        for rec in records:
            if rec.new_mode == "120000":
                path = rec.raw_path
                target = wt / path
                if target.is_symlink():
                    blob = self._run_git(
                        ["cat-file", "blob", rec.new_oid], cwd=wt, filesystem_io=True
                    )
                    if blob.stdout == os.readlink(target):
                        continue
                sym_out.append(_display_path(path))
                sym_reasons.append(f"Masked Git symlink at {path!r}")

        if not boundary.passed or sym_prot or sym_out or sym_reasons:
            merged_prot = sorted({*boundary.unauthorized_protected, *sym_prot})
            merged_out = sorted({*boundary.outside_allowed, *sym_out})
            reasons = [r for r in (boundary.reason, *sym_reasons) if r]
            if sym_prot or sym_out or sym_reasons:
                violations.append(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
            merged_nonwaivable = sorted(
                set(boundary.nonwaivable_reasons + violations), key=lambda r: r.value
            )
            full_boundary = PathBoundaryCheck.model_validate(
                {
                    **boundary.model_dump(),
                    "passed": False,
                    "unauthorized_protected": merged_prot,
                    "outside_allowed": merged_out,
                    "nonwaivable_reasons": merged_nonwaivable,
                    "waivable": False if merged_nonwaivable else boundary.waivable,
                    "reason": "; ".join(reasons),
                }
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

    _MAX_UNTRACKED_LINECOUNT_BYTES: int = 2 * 1024 * 1024

    @staticmethod
    def _split_nul_paths(raw: str) -> list[str]:
        return [item for item in raw.split("\x00") if item]

    def _collect_raw_diff_records(
        self, worktree_path: Path, rev_args: list[str]
    ) -> list[_RawDiffRecord]:
        """Run ONE shared hook-disabled `--raw --no-renames --no-abbrev -z` inventory query."""
        validated_args: list[str] = []
        for idx, arg in enumerate(rev_args):
            if idx == 0 and arg == "--cached":
                validated_args.append(arg)
            else:
                validated_args.append(self._validate_pinned_rev(arg, label="diff revision"))
        raw_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--raw",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-abbrev",
                "-z",
                *validated_args,
                "--",
            ],
            cwd=worktree_path,
        )
        return _parse_raw_diff_z(raw_proc.stdout)

    _PYTHON_CACHES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})
    _BUILD_DIRS = _PYTHON_CACHES | {
        "node_modules",
        "dist",
        "build",
        ".venv",
        ".eggs",
        "htmlcov",
        "coverage",
    }

    def _ignored_boundary_inputs(self, worktree_path: Path) -> list[str]:
        """Include self-hidden ignore files and inputs without walking caches or parsing rules."""
        raw = self._run_git(
            ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"], cwd=worktree_path
        ).stdout

        def protected(path: str) -> bool:
            return any(
                match_repo_path_rule(path, rule, case_insensitive=True)
                for rule in self.protected_paths
            )

        inputs: set[str] = set()
        cache_ignores: set[str] = set()
        root = worktree_path.resolve()
        for path in self._split_nul_paths(raw):
            parts = path.split("/")
            build = next(
                (
                    i
                    for i, p in enumerate(parts[:-1])
                    if p in self._BUILD_DIRS or p.endswith(".egg-info")
                ),
                None,
            )
            file = root / path
            try:
                mode = file.lstat().st_mode
            except FileNotFoundError:
                # Git's ignored inventory may outlive a concurrently cleaned artifact.
                continue
            except OSError as exc:
                raise WorkspaceError(f"Cannot inspect ignored path {path!r}: {exc}") from exc
            # Running pytest in place writes bytecode even below protected tests/.
            if (
                file.parent.name == "__pycache__"
                and file.suffix in {".pyc", ".pyo"}
                and stat.S_ISREG(mode)
            ):
                continue
            if (
                stat.S_ISREG(mode)
                and not protected(path)
                and (
                    file.name == ".coverage"
                    or file.name.startswith(".coverage.")
                    or file.suffix == ".tsbuildinfo"
                )
            ):
                continue
            if build is None or protected(path):
                inputs.add(path)
                continue
            if stat.S_ISLNK(mode):
                # Only links internal to the same generated tree (e.g. .bin/vite) are artifacts.
                try:
                    target = file.resolve(strict=False)
                except (OSError, RuntimeError):
                    inputs.add(path)
                    continue
                if (
                    build is None
                    or not target.is_relative_to(root.joinpath(*parts[: build + 1]))
                    or protected(target.relative_to(root).as_posix())
                ):
                    inputs.add(path)
            elif file.name == ".gitignore" and file.parent.name in self._PYTHON_CACHES:
                cache_ignores.add(path)
            elif file.name == ".gitignore" or (
                build is not None
                and parts[build] in self._PYTHON_CACHES
                and file.suffix in {".py", ".pyi", ".pth", ".sh"}
            ):
                inputs.add(path)
        # Include a cache's own ignore file when it conceals a boundary input.
        parents = {p.rpartition("/")[0] + "/.gitignore" for p in inputs}
        return sorted(inputs | (cache_ignores & parents))

    def _collect_ignored_porcelain_paths(self, worktree_path: Path) -> list[str]:
        """Collect raw ignored paths via `git status --ignored=matching --untracked-files=all`."""
        proc = self._run_git(
            ["status", "--ignored=matching", "--untracked-files=all", "--porcelain", "-z"],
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
        """Collect raw NUL-delimited changed and untracked paths."""
        working_records = self._collect_raw_diff_records(worktree_path, [base_sha])
        cached_records = self._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
        head_records = self._collect_raw_diff_records(worktree_path, [base_sha, "HEAD"])
        untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )
        return sorted(
            {
                item
                for item in (
                    *(rec.raw_path for rec in head_records),
                    *(rec.raw_path for rec in working_records),
                    *(rec.raw_path for rec in cached_records),
                    *untracked,
                )
                if item and item != "."
            }
        )

    def _compute_diff_budget_stats(
        self,
        worktree_path: Path,
        base_sha: str,
        raw_untracked: list[str],
        files_changed: int,
    ) -> DiffBudgetStats:
        """Compute insertions, deletions, binary count, and warning threshold flags."""
        numstat_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-renames",
                "--ignore-submodules=none",
                "--numstat",
                "-z",
                base_sha,
                "--",
            ],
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
        plus NUL-delimited untracked file enumeration.
        """
        raw_changed = self._collect_raw_changed_files(worktree_path, base_sha)
        combined = {
            norm
            for item in raw_changed
            if item.strip() and (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
        return sorted(_display_path(path) for path in combined)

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

        policy = self.boundary_policy
        integrity_rules = (
            [*policy.test_paths, *policy.verification_control_paths]
            if policy.test_integrity_mode != TestIntegrityMode.OFF
            else []
        )

        def integrity_path(path: str) -> bool:
            return any(
                match_repo_path_rule(path, rule, case_insensitive=True)
                or match_repo_path_rule(f"{path}/", rule, case_insensitive=True)
                for rule in integrity_rules
            )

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
                link_rel = _normalize_repo_rel_path(cur.relative_to(worktree_path).as_posix())
                link_cf = link_rel.casefold()
                if link_cf == ".git" or link_cf.startswith(".git/"):
                    extra_protected.add(report_name)
                    reasons.append(f"Symlink {report_name!r} occupies forbidden '.git' path")
                    break
                if integrity_path(link_rel):
                    extra_protected.add(report_name)
                    reasons.append(
                        f"Symlink {report_name!r} occupies test or verification path {link_rel!r}"
                    )
                    break
                link_is_protected = bool(link_rel) and any(
                    match_repo_path_rule(link_rel, rule, case_insensitive=True)
                    or match_repo_path_rule(f"{link_rel}/", rule, case_insensitive=True)
                    for rule in self.protected_paths
                )
                link_is_authorized = bool(link_rel) and any(
                    match_repo_path_rule(link_rel, rule)
                    or match_repo_path_rule(f"{link_rel}/", rule)
                    for rule in spec.authorized_protected_paths
                )
                if link_is_protected and not link_is_authorized:
                    extra_protected.add(report_name)
                    reasons.append(
                        f"Symlink {report_name!r} occupies unauthorized protected path {link_rel!r}"
                    )
                    break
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
                if integrity_path(target_rel):
                    extra_protected.add(report_name)
                    reasons.append(
                        f"Symlink {report_name!r} targets test or verification path {target_rel!r}"
                    )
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
        expected_head_sha: str | None = None,
        require_non_empty_allowed_paths: bool = False,
    ) -> PathBoundaryCheck:
        """Inspect diff paths against layered boundary policy, security guards, and grants."""
        base_sha = self._validate_pinned_rev(base_sha, label="base_sha")
        working_records = self._collect_raw_diff_records(worktree_path, [base_sha])
        cached_records = self._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
        head_records = self._collect_raw_diff_records(worktree_path, [base_sha, "HEAD"])
        raw_untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )

        ignored = self._ignored_boundary_inputs(worktree_path)
        raw_changed = sorted(
            {
                item
                for item in (
                    *(rec.raw_path for rec in head_records),
                    *(rec.raw_path for rec in working_records),
                    *(rec.raw_path for rec in cached_records),
                    *raw_untracked,
                    *ignored,
                )
                if item and item != "."
            }
        )

        nonwaivable: set[BoundaryNonWaivableReason] = set()
        extra_protected: set[str] = set()
        extra_outside: set[str] = set()
        extra_reasons: list[str] = []

        if expected_head_sha is not None and (
            self.get_head_sha(worktree_path) != expected_head_sha
            or raw_untracked
            or ignored
            or self._collect_raw_diff_records(worktree_path, ["HEAD"])
            or self._collect_raw_diff_records(worktree_path, ["--cached", "HEAD"])
        ):
            nonwaivable.add(BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE)
            extra_reasons.append(
                "Candidate HEAD, index and worktree do not match the pinned commit"
            )
        nonwaivable.update(self._contract_violations(spec, raw_changed))
        if ignored:
            nonwaivable.add(BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT)
            extra_reasons.append(
                f"Untrusted ignored input in worktree: {_display_path(ignored[0])!r}"
            )

        # Build operation-aware status inventory and detect unsupported Git entries (T/160000/U)
        status_by_key: dict[str, FileChangeKind] = {}
        for rec in working_records:
            status_by_key[rec.display_path] = _status_code_to_change_kind(rec.status_code)
        for rec in (*cached_records, *head_records):
            status_by_key.setdefault(rec.display_path, _status_code_to_change_kind(rec.status_code))
        for raw_item in (*raw_untracked, *ignored):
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

        diff_stats = self._compute_diff_budget_stats(
            worktree_path, base_sha, raw_untracked, len(file_statuses)
        )

        symlink_candidates = sorted(
            {
                *raw_changed,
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
            diff_stats=diff_stats,
            nonwaivable_reasons=sorted(nonwaivable, key=lambda r: r.value),
            require_non_empty_allowed_paths=require_non_empty_allowed_paths,
        )
        # Literal grants support regular file blobs only, including on the deletion side.
        offending = (
            set(base_check.unauthorized_protected)
            | set(base_check.outside_allowed)
            | extra_protected
            | extra_outside
        )
        if offending and (
            any(
                rec.display_path in offending and "120000" in (rec.old_mode, rec.new_mode)
                for rec in (*working_records, *cached_records, *head_records)
            )
            or any(
                _display_path(_normalize_repo_rel_path(path) or path) in offending
                and (worktree_path / path).is_symlink()
                for path in raw_untracked
            )
        ):
            nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
            extra_reasons.append("Literal boundary approval does not support symlinks")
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
        base_sha = self._validate_pinned_rev(base_sha, label="base_sha")
        return self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=none",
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
        from_sha = self._validate_pinned_rev(from_sha, label="from_sha")
        to_sha = self._validate_pinned_rev(to_sha, label="to_sha")
        diff_text = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=none",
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
                "--ignore-submodules=none",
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
                "--ignore-submodules=none",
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

    def inspect_working_tree_changes(self, worktree_path: Path) -> tuple[bool, list[str]]:
        """Return `(is_dirty, untracked_files)` for `worktree_path` with hooks disabled."""
        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=worktree_path,
        ).stdout
        raw_untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )
        untracked_set = {
            cleaned
            for item in raw_untracked
            if (cleaned := item.removeprefix("./")) and cleaned != "."
        }
        return bool(status_out), sorted(untracked_set)

    def get_diff_manifest(
        self,
        worktree_path: Path,
        from_sha: str,
        to_sha: str | None = None,
    ) -> list[DiffManifestEntry]:
        """Return pinned hook-disabled `--no-renames -z` diff manifest entries.

        Supports both pinned SHA-to-SHA (`to_sha` set) and working-tree (`to_sha=None`) diffs,
        reconciling native `--raw -z` and `--numstat -z` inventories fail-closed.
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
            [
                "diff",
                "--no-color",
                "--numstat",
                "--no-renames",
                "--ignore-submodules=none",
                "-z",
                *rev_args,
                "--",
            ],
            cwd=worktree_path,
        )
        numstat_records = [rec for rec in numstat_proc.stdout.split("\x00") if rec]
        numstat_by_path: dict[str, tuple[bool, int | None, int | None]] = {}
        for record in numstat_records:
            parts = record.split("\t", 2)
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git diff --numstat -z record: {record!r}")
            added_str, deleted_str, raw_path = parts
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --numstat manifest: {raw_path!r}")
            if norm_path in numstat_by_path:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --numstat manifest: {norm_path!r}"
                )
            is_binary = added_str == "-" and deleted_str == "-"
            added_lines: int | None = None
            deleted_lines: int | None = None
            if not is_binary:
                try:
                    added_lines = int(added_str)
                    deleted_lines = int(deleted_str)
                except ValueError as exc:
                    raise WorkspaceError(
                        f"Malformed git diff --numstat counts for {norm_path!r}: {record!r}"
                    ) from exc
            numstat_by_path[norm_path] = (is_binary, added_lines, deleted_lines)

        if set(raw_entries) != set(numstat_by_path):
            missing_num = sorted(set(raw_entries) - set(numstat_by_path))
            extra_num = sorted(set(numstat_by_path) - set(raw_entries))
            raise WorkspaceError(
                "Unexplained diff manifest inventory mismatch between --raw and --numstat: "
                f"missing={missing_num}, extra={extra_num}"
            )

        return [
            DiffManifestEntry(
                path=path,
                change_kind=raw_entries[path][0],
                old_mode=raw_entries[path][1],
                new_mode=raw_entries[path][2],
                byte_size=0,
                is_binary=numstat_by_path[path][0],
                added_lines=numstat_by_path[path][1],
                deleted_lines=numstat_by_path[path][2],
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
                with target.open("rb") as fh:
                    while chunk := fh.read(65536):
                        hasher.update(chunk)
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

    def _is_ephemeral_verification_checkout(self, worktree_path: Path) -> bool:
        """Return True iff `worktree_path` is already an ephemeral scratch verification dir."""
        scratch_root = self.verify_scratch_root.resolve()
        try:
            resolved = worktree_path.resolve(strict=True)
        except OSError:
            return False
        return resolved.parent == scratch_root

    def is_registered_worktree(self, worktree_path: Path) -> bool:
        """Return True iff `worktree_path` is a registered linked worktree of `self.repo_root`."""
        if worktree_path.is_symlink():
            return False
        try:
            resolved_wt = worktree_path.expanduser().resolve()
            resolved_repo = self.repo_root.expanduser().resolve()
        except OSError:
            return False
        if resolved_wt == resolved_repo:
            return False
        for entry_path, _branch_ref in self._list_git_worktrees(check=False):
            try:
                resolved_entry = entry_path.expanduser().resolve()
            except OSError:
                continue
            if resolved_entry == resolved_wt and resolved_entry != resolved_repo:
                return True
        return False

    def _assert_checkout_symlinks_contained(self, checkout_path: Path) -> None:
        """Fail closed if any tracked, typechanged, or untracked symlink escapes `checkout_path`."""
        resolved_root = checkout_path.resolve(strict=True)
        index_proc = self._run_git(
            ["ls-files", "-s", "-z"],
            cwd=checkout_path,
        )
        symlink_paths: list[str] = []
        gitlink_paths: list[str] = []
        for entry in index_proc.stdout.split("\x00"):
            if not entry or "\t" not in entry:
                continue
            meta, raw_path = entry.split("\t", 1)
            fields = meta.split()
            if fields and fields[0] == "120000" and raw_path:
                symlink_paths.append(raw_path)
            elif fields and fields[0] == "160000" and raw_path:
                gitlink_paths.append(raw_path)

        # Catch tracked regular files replaced on disk by unstaged symlinks (typechange).
        wt_diff = self._run_git(
            [
                "diff",
                "--no-color",
                "--raw",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-abbrev",
                "-z",
                "--",
            ],
            cwd=checkout_path,
        )
        for rec in _parse_raw_diff_z(wt_diff.stdout):
            if rec.status_code == "T" or rec.new_mode == "120000":
                symlink_paths.append(rec.raw_path)
            else:
                try:
                    if (checkout_path / rec.raw_path).is_symlink():
                        symlink_paths.append(rec.raw_path)
                except OSError:
                    symlink_paths.append(rec.raw_path)

        # Omit --exclude-standard so dirty verification and retries also check ignored links.
        untracked_paths = self._split_nul_paths(
            self._run_git(["ls-files", "--others", "-z"], cwd=checkout_path).stdout
        )
        for raw_path in untracked_paths:
            if not raw_path:
                continue
            try:
                if (checkout_path / raw_path).is_symlink():
                    symlink_paths.append(raw_path)
            except OSError:
                symlink_paths.append(raw_path)

        for raw_rel in sorted(set(symlink_paths)):
            if _is_unsafe_repo_path(raw_rel):
                raise WorkspaceError(
                    f"Refusing verification: unsafe symlink path {raw_rel!r} in checkout."
                )
            parts = [part for part in raw_rel.split("/") if part not in {"", "."}]
            cur = checkout_path
            for part in parts:
                cur = cur / part
                try:
                    is_sym = cur.is_symlink()
                except OSError as exc:
                    raise WorkspaceError(
                        f"Refusing verification: could not inspect symlink {raw_rel!r} ({exc})."
                    ) from exc
                if not is_sym:
                    continue
                try:
                    resolved_target = cur.resolve(strict=False)
                except (RuntimeError, OSError) as exc:
                    raise WorkspaceError(
                        f"Refusing verification: symlink {raw_rel!r} could not be resolved ({exc})."
                    ) from exc
                if not resolved_target.is_relative_to(resolved_root):
                    raise WorkspaceError(
                        f"Refusing verification: symlink {raw_rel!r} escapes verification checkout."
                    )
                target_rel = resolved_target.relative_to(resolved_root).as_posix()
                target_cf = target_rel.casefold()
                if target_rel in {"", "."} or target_cf == ".git" or target_cf.startswith(".git/"):
                    raise WorkspaceError(
                        f"Refusing verification: symlink {raw_rel!r} targets forbidden path "
                        f"{target_rel!r}."
                    )

        if self.submodules != SubmoduleMode.NONE and gitlink_paths:
            for gl_rel in sorted(set(gitlink_paths)):
                if _is_unsafe_repo_path(gl_rel):
                    continue
                gl_dir = checkout_path / gl_rel
                if gl_dir.is_symlink():
                    raise WorkspaceError(
                        f"Refusing verification: symlinked submodule path {gl_rel!r}."
                    )
                if gl_dir.is_dir():
                    _assert_dir_symlinks_contained(
                        gl_dir,
                        container_root=resolved_root,
                        rel_label=gl_rel,
                        skip_git_dirs=True,
                    )

    def _has_non_benign_dirty_ignored_paths(
        self, worktree_path: Path, ignored_paths: Sequence[str] | None = None
    ) -> bool:
        """Return True if any ignored path is outside benign Python tool caches."""
        paths = (
            self._collect_ignored_porcelain_paths(worktree_path)
            if ignored_paths is None
            else ignored_paths
        )
        # Porcelain terminates directories with '/', unlike files and symlinks.
        return any(self._PYTHON_CACHES.isdisjoint(p.split("/")[:-1]) for p in paths)

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        cache_dir: Path | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` in `worktree_path` with sanitized env, cache isolation & retry."""
        # Isolate committed verification in a detached checkout so ignored coding inputs
        # never execute and verify outputs (venv/node_modules/build/coverage) never poison
        # the retained worktree across rounds.
        root = worktree_path.resolve(strict=True)
        if (root / ".git").is_symlink():
            raise WorkspaceError(
                f"Refusing symlinked .git entry in verification checkout: {root / '.git'}"
            )
        if not (root / ".git").exists():
            if self.verify_executor.requires_clean_detached_checkout:
                raise WorkspaceError(
                    f"Container verification ({self.verify_executor.mode.value}) requires a "
                    "clean committed Git checkout; refusing to verify non-Git directory "
                    f"{root}."
                )
            if any((parent / ".git").exists() for parent in root.parents):
                raise WorkspaceError(
                    "Refusing verification in a Git subdirectory. Use the worktree root."
                )
            return self._run_verify_command(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            )

        is_dirty, _untracked = self.inspect_working_tree_changes(worktree_path)
        ignored_paths = self._collect_ignored_porcelain_paths(worktree_path)
        has_ignored = bool(ignored_paths)
        if is_dirty:
            if self.verify_executor.requires_clean_detached_checkout:
                raise WorkspaceError(
                    f"Container verification ({self.verify_executor.mode.value}) requires a "
                    "clean committed Git checkout; commit or clean working tree changes before "
                    "running container verification."
                )
            if self._has_non_benign_dirty_ignored_paths(worktree_path, ignored_paths):
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=1,
                    stdout="",
                    stderr=(
                        "Refusing to run verify_cmd on dirty worktree containing ignored "
                        "inputs; commit or clean changes before verification."
                    ),
                    duration_ms=0,
                )
            self._assert_checkout_symlinks_contained(worktree_path)
            return self._run_verify_command(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            )
        head_sha = self.get_head_sha(worktree_path)
        if (
            not has_ignored
            and self._is_ephemeral_verification_checkout(worktree_path)
            and self.get_symbolic_head_ref(worktree_path) is None
        ):
            self._assert_checkout_symlinks_contained(worktree_path)
            return self._verify_checkout(
                worktree_path,
                head_sha,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            )
        with self._verification_checkout(head_sha) as clean:
            return self._verify_checkout(
                clean,
                head_sha,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            )

    def _capture_checkout_git_snapshot(self, checkout: Path) -> _CheckoutGitSnapshot | None:
        """Snapshot trusted pre-verify `.git` identity and gitdir metadata fail-closed."""
        if checkout.is_symlink():
            raise WorkspaceError(f"Refusing symlinked verification checkout path: {checkout}")
        try:
            checkout_real = checkout.resolve(strict=True)
            checkout_st = os.lstat(checkout_real)
        except OSError as exc:
            raise WorkspaceError(f"Verification checkout unavailable ({checkout}): {exc}") from exc
        if stat.S_ISLNK(checkout_st.st_mode) or not stat.S_ISDIR(checkout_st.st_mode):
            raise WorkspaceError(f"Verification checkout is not a directory: {checkout_real}")

        git_entry = checkout_real / ".git"
        try:
            git_st = os.lstat(git_entry)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkspaceError(f"Unable to inspect {git_entry}: {exc}") from exc
        if stat.S_ISLNK(git_st.st_mode):
            raise WorkspaceError(
                f"Refusing symlinked .git entry in verification checkout: {git_entry}"
            )

        common_proc = self._run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=self.repo_root,
            check=False,
        )
        if common_proc.returncode == 0 and common_proc.stdout.strip():
            expected_common_dir = Path(common_proc.stdout.strip()).resolve(strict=True)
        else:
            expected_common_dir = (self.repo_root / ".git").resolve()

        pointer_bytes: bytes | None = None
        common_dir: Path | None = None
        common_metadata_digest: str | None = None
        if stat.S_ISREG(git_st.st_mode):
            git_type: Literal["file", "dir"] = "file"
            raw_bytes, exists, read_err = read_bytes_nofollow(git_entry, max_bytes=64 * 1024)
            if read_err is not None or not exists or raw_bytes is None:
                raise WorkspaceError(
                    f"Unable to read verification checkout .git pointer {git_entry}: "
                    f"{read_err or 'missing'}"
                )
            pointer_bytes = raw_bytes
            try:
                raw_text = raw_bytes.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError as exc:
                raise WorkspaceError(
                    f"Non-UTF-8 .git pointer in verification checkout {git_entry}: {exc}"
                ) from exc
            if not raw_text.startswith("gitdir:"):
                raise WorkspaceError(
                    f"Malformed worktree .git pointer in verification checkout: {git_entry}"
                )
            raw_gitdir = raw_text[len("gitdir:") :].strip()
            if not raw_gitdir or "\n" in raw_gitdir or "\r" in raw_gitdir or "\x00" in raw_gitdir:
                raise WorkspaceError(
                    f"Malformed gitdir target in verification checkout {git_entry}"
                )
            gitdir_path = Path(raw_gitdir)
            if not gitdir_path.is_absolute():
                gitdir_path = checkout_real / gitdir_path
            if gitdir_path.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked worktree gitdir in verification checkout: {gitdir_path}"
                )
            try:
                resolved_gitdir = gitdir_path.resolve(strict=True)
                gitdir_st = os.lstat(resolved_gitdir)
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to resolve worktree gitdir {gitdir_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(gitdir_st.st_mode) or not stat.S_ISDIR(gitdir_st.st_mode):
                raise WorkspaceError(f"Resolved worktree gitdir is not a directory: {gitdir_path}")

            expected_wt_root = (expected_common_dir / "worktrees").resolve()
            if (
                not resolved_gitdir.is_relative_to(expected_wt_root)
                or resolved_gitdir == expected_wt_root
            ):
                raise WorkspaceError(
                    f"Refusing worktree .git pointer outside repo git-common-dir worktrees/ "
                    f"({resolved_gitdir} not under {expected_wt_root})."
                )
            gitdir_metadata_digest, wt_symlinks, _ = _compute_gitdir_metadata_digest(
                resolved_gitdir, keys=_WORKTREE_GITDIR_METADATA_KEYS
            )
            if wt_symlinks:
                raise WorkspaceError(
                    f"Refusing symlinked gitdir metadata in {resolved_gitdir}: "
                    + ", ".join(wt_symlinks)
                )
            common_dir = expected_common_dir
            common_metadata_digest, common_symlinks, common_errors = (
                _compute_gitdir_metadata_digest(
                    common_dir,
                    keys=_COMMON_GITDIR_METADATA_KEYS,
                    canonicalize_common_config=True,
                    allow_valid_common_info_refs=True,
                )
            )
            if common_symlinks:
                raise WorkspaceError(
                    f"Refusing symlinked git-common-dir metadata in {common_dir}: "
                    + ", ".join(common_symlinks)
                )
            if common_errors:
                raise WorkspaceError(
                    f"Unable to read git-common-dir metadata in {common_dir}: "
                    + "; ".join(common_errors)
                )
        elif stat.S_ISDIR(git_st.st_mode):
            git_type = "dir"
            resolved_gitdir = git_entry.resolve(strict=True)
            gitdir_metadata_digest, dir_symlinks, _ = _compute_gitdir_metadata_digest(
                resolved_gitdir, keys=_STANDALONE_GITDIR_METADATA_KEYS
            )
            if dir_symlinks:
                raise WorkspaceError(
                    f"Refusing symlinked .git metadata in {resolved_gitdir}: "
                    + ", ".join(dir_symlinks)
                )
        else:
            raise WorkspaceError(
                f"Unsupported .git entry type in verification checkout: {git_entry}"
            )

        index_path = resolved_gitdir / "index"
        try:
            idx_st = os.lstat(index_path)
            if stat.S_ISLNK(idx_st.st_mode):
                raise WorkspaceError(f"Refusing symlinked git index: {index_path}")
            if not stat.S_ISREG(idx_st.st_mode):
                raise WorkspaceError(f"Git index is not a regular file: {index_path}")
            index_present = True
        except FileNotFoundError:
            index_present = False
        except OSError as exc:
            raise WorkspaceError(f"Unable to inspect git index {index_path}: {exc}") from exc

        ls_proc = self._run_git(
            [
                "--git-dir",
                str(resolved_gitdir),
                "--work-tree",
                str(checkout_real),
                "ls-files",
                "--stage",
                "-v",
                "-z",
            ],
            cwd=checkout_real,
            check=True,
        )
        index_entries_digest = hashlib.sha256(
            ls_proc.stdout.encode("utf-8", errors="surrogateescape")
        ).hexdigest()

        return _CheckoutGitSnapshot(
            checkout_real=checkout_real,
            checkout_dev_ino=(checkout_st.st_dev, checkout_st.st_ino),
            git_type=git_type,
            pointer_bytes=pointer_bytes,
            resolved_gitdir=resolved_gitdir,
            common_dir=common_dir,
            gitdir_metadata_digest=gitdir_metadata_digest,
            common_metadata_digest=common_metadata_digest,
            index_present=index_present,
            index_entries_digest=index_entries_digest,
        )

    def _validate_checkout_git_snapshot(self, snapshot: _CheckoutGitSnapshot) -> str | None:
        """Validate `checkout/.git` and host gitdir metadata against pre-verify snapshot."""
        try:
            cur_st = os.lstat(snapshot.checkout_real)
        except OSError as exc:
            return f"Verification checkout .git integrity failure: checkout unavailable ({exc})."
        if (
            stat.S_ISLNK(cur_st.st_mode)
            or not stat.S_ISDIR(cur_st.st_mode)
            or (cur_st.st_dev, cur_st.st_ino) != snapshot.checkout_dev_ino
        ):
            return (
                "Verification checkout .git integrity failure: checkout directory was swapped "
                f"or replaced ({snapshot.checkout_real})."
            )

        git_entry = snapshot.checkout_real / ".git"
        try:
            git_st = os.lstat(git_entry)
        except FileNotFoundError:
            return (
                "Verification checkout .git integrity failure: .git entry was removed during "
                f"verify_cmd ({git_entry})."
            )
        except OSError as exc:
            return (
                "Verification checkout .git integrity failure: unable to inspect .git "
                f"({git_entry}): {exc}."
            )
        if stat.S_ISLNK(git_st.st_mode):
            return (
                "Verification checkout .git integrity failure: .git became a symlink during "
                f"verify_cmd ({git_entry})."
            )
        if snapshot.git_type == "file":
            if not stat.S_ISREG(git_st.st_mode):
                return (
                    "Verification checkout .git integrity failure: .git pointer file changed "
                    f"entry type during verify_cmd ({git_entry})."
                )
            cur_bytes, exists, read_err = read_bytes_nofollow(git_entry, max_bytes=64 * 1024)
            if read_err is not None or not exists or cur_bytes != snapshot.pointer_bytes:
                return (
                    "Verification checkout .git integrity failure: worktree .git pointer "
                    f"contents were modified during verify_cmd ({git_entry})."
                )
        else:
            if not stat.S_ISDIR(git_st.st_mode):
                return (
                    "Verification checkout .git integrity failure: .git directory changed "
                    f"entry type during verify_cmd ({git_entry})."
                )

        try:
            gd_st = os.lstat(snapshot.resolved_gitdir)
        except OSError as exc:
            return (
                "Verification checkout .git integrity failure: host gitdir unavailable "
                f"({snapshot.resolved_gitdir}): {exc}."
            )
        if stat.S_ISLNK(gd_st.st_mode) or not stat.S_ISDIR(gd_st.st_mode):
            return (
                "Verification checkout .git integrity failure: host gitdir replaced or "
                f"symlinked ({snapshot.resolved_gitdir})."
            )

        meta_keys = (
            _WORKTREE_GITDIR_METADATA_KEYS
            if snapshot.git_type == "file"
            else _STANDALONE_GITDIR_METADATA_KEYS
        )
        cur_digest, cur_symlinks, _ = _compute_gitdir_metadata_digest(
            snapshot.resolved_gitdir, keys=meta_keys
        )
        if cur_symlinks:
            return (
                "Verification checkout .git integrity failure: symlink introduced inside "
                f"gitdir ({snapshot.resolved_gitdir}): {', '.join(cur_symlinks)}."
            )
        if cur_digest != snapshot.gitdir_metadata_digest:
            return (
                "Verification checkout .git integrity failure: gitdir metadata (HEAD, config, "
                "hooks, info, or refs) was modified during verify_cmd "
                f"({snapshot.resolved_gitdir})."
            )

        if snapshot.common_dir is not None and snapshot.common_metadata_digest is not None:
            cur_common_digest, cur_common_symlinks, cur_common_errors = (
                _compute_gitdir_metadata_digest(
                    snapshot.common_dir,
                    keys=_COMMON_GITDIR_METADATA_KEYS,
                    canonicalize_common_config=(snapshot.git_type == "file"),
                    allow_valid_common_info_refs=(snapshot.git_type == "file"),
                )
            )
            if cur_common_symlinks:
                return (
                    "Verification checkout .git integrity failure: symlink introduced inside "
                    f"git-common-dir ({snapshot.common_dir}): {', '.join(cur_common_symlinks)}."
                )
            if cur_common_errors:
                return (
                    "Verification checkout .git integrity failure: git-common-dir metadata "
                    f"unavailable or invalid during verify_cmd ({snapshot.common_dir}): "
                    f"{'; '.join(cur_common_errors)}."
                )
            if cur_common_digest != snapshot.common_metadata_digest:
                return (
                    "Verification checkout .git integrity failure: git-common-dir metadata "
                    f"(config, hooks, or info) was modified during verify_cmd "
                    f"({snapshot.common_dir})."
                )

        index_path = snapshot.resolved_gitdir / "index"
        try:
            idx_st = os.lstat(index_path)
        except FileNotFoundError:
            if snapshot.index_present:
                return (
                    "Verification checkout .git integrity failure: git index was removed "
                    f"during verify_cmd ({index_path})."
                )
        except OSError as exc:
            return (
                "Verification checkout .git integrity failure: unable to inspect git index "
                f"({index_path}): {exc}."
            )
        else:
            if stat.S_ISLNK(idx_st.st_mode) or not stat.S_ISREG(idx_st.st_mode):
                return (
                    "Verification checkout .git integrity failure: git index became a symlink "
                    f"or non-regular file during verify_cmd ({index_path})."
                )
            if idx_st.st_size > 0:
                hdr, ok, err = read_bytes_nofollow(index_path, max_bytes=max(4, idx_st.st_size))
                if err is not None or not ok or hdr is None or not hdr.startswith(b"DIRC"):
                    return (
                        "Verification checkout .git integrity failure: git index was corrupted "
                        f"during verify_cmd ({index_path})."
                    )

        if snapshot.index_entries_digest is not None:
            ls_proc = self._run_git(
                [
                    "--git-dir",
                    str(snapshot.resolved_gitdir),
                    "--work-tree",
                    str(snapshot.checkout_real),
                    "ls-files",
                    "--stage",
                    "-v",
                    "-z",
                ],
                cwd=snapshot.checkout_real,
                check=False,
            )
            if ls_proc.returncode != 0:
                return (
                    "Verification checkout .git integrity failure: git ls-files failed on "
                    f"post-verify gitdir ({ls_proc.stderr.strip() or ls_proc.returncode})."
                )
            cur_idx_digest = hashlib.sha256(
                ls_proc.stdout.encode("utf-8", errors="surrogateescape")
            ).hexdigest()
            if cur_idx_digest != snapshot.index_entries_digest:
                return (
                    "Verification checkout .git integrity failure: git index entries or flags "
                    "were modified during verify_cmd."
                )
        return None

    @staticmethod
    def _export_entry(path: Path) -> tuple[int, bytes]:
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            return mode, b""
        if stat.S_ISLNK(mode):
            return mode, os.fsencode(os.readlink(path))
        if stat.S_ISREG(mode):
            with path.open("rb") as stream:
                return mode, hashlib.file_digest(stream, "sha256").digest()
        raise WorkspaceError(f"Unexpected file in exported submodule: {path}")

    def _snapshot_exports(self, checkout: Path, head_sha: str) -> dict[Path, tuple[int, bytes]]:
        """Record source entries parent-first, allowing new untracked build outputs."""
        entries: dict[Path, tuple[int, bytes]] = {}

        def visit(path: Path) -> None:
            entries[path] = self._export_entry(path)
            if stat.S_ISDIR(entries[path][0]):
                for child in path.iterdir():
                    visit(child)

        if self.submodules != SubmoduleMode.NONE:
            for rel in self._top_level_gitlink_paths(head_sha, cwd=checkout):
                root = checkout / rel
                for parent in reversed(root.relative_to(checkout).parents):
                    if parent != Path("."):
                        entries[checkout / parent] = self._export_entry(checkout / parent)
                visit(root)
        return entries

    def _verify_checkout(
        self,
        checkout: Path,
        head_sha: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Check the actual tested tree before the disposable checkout is removed."""
        git_snapshot = self._capture_checkout_git_snapshot(checkout)
        if git_snapshot is None:
            raise WorkspaceError(
                f"Verification checkout requires a Git checkout containing .git: {checkout}"
            )
        exports = self._snapshot_exports(checkout, head_sha)
        result = self._run_verify_command(
            checkout,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
            reset_checkout_sha=head_sha,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
            git_snapshot=git_snapshot,
        )
        if not result.succeeded:
            return result
        git_tamper = self._validate_checkout_git_snapshot(git_snapshot)
        if git_tamper is not None:
            merged_stderr = (
                f"{result.stderr.rstrip()}\n{git_tamper}" if result.stderr.strip() else git_tamper
            )
            return result.model_copy(update={"exit_code": 1, "stderr": merged_stderr})

        if exports:
            try:
                changed = any(
                    self._export_entry(path) != original for path, original in exports.items()
                )
            except (OSError, RuntimeError):
                changed = True
            if changed:
                return result.model_copy(
                    update={
                        "exit_code": 1,
                        "stderr": result.stderr + "\nverify_cmd changed exported submodule source.",
                    }
                )

        git_prefix = [
            "--git-dir",
            str(git_snapshot.resolved_gitdir),
            "--work-tree",
            str(git_snapshot.checkout_real),
        ]
        # Porcelain reports both staged and unstaged changes. Reject index flags
        # that could hide tracked changes from status (skip-worktree, assume-unchanged).
        entries = self._run_git(
            [*git_prefix, "ls-files", "-v", "-z"], cwd=git_snapshot.checkout_real
        ).stdout
        head_now = self._run_git(
            [*git_prefix, "rev-parse", "HEAD"], cwd=git_snapshot.checkout_real
        ).stdout.strip()
        sym_proc = self._run_git(
            [*git_prefix, "symbolic-ref", "--quiet", "HEAD"],
            cwd=git_snapshot.checkout_real,
            check=False,
        )
        sym_ref = sym_proc.stdout.strip() or None if sym_proc.returncode == 0 else None
        status_out = self._run_git(
            [
                *git_prefix,
                "status",
                "--porcelain",
                "-z",
                "--untracked-files=no",
                "--ignore-submodules=none",
            ],
            cwd=git_snapshot.checkout_real,
        ).stdout
        if (
            head_now != head_sha
            or sym_ref is not None
            or any(entry and not entry.startswith("H ") for entry in entries.split("\0"))
            or status_out
        ):
            return result.model_copy(
                update={
                    "exit_code": 1,
                    "stderr": result.stderr + "\nverify_cmd changed HEAD, index or tracked files.",
                }
            )
        return result

    _EPHEMERAL_VERIFY_HOME_SENTINEL = Path("/__forgecruise_ephemeral_verify_home__")

    def _build_verify_extra_env(
        self,
        worktree_path: Path,
        *,
        verify_context: VerifyContext | None = None,
    ) -> dict[str, str]:
        extra_env: dict[str, str] = {
            "FORGECRUISE_WORKTREE_DIR": str(worktree_path),
            "FORGECRUISE_REPO_DIR": str(self.repo_root),
            **_build_verify_context_env(verify_context),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if self.state_dir is not None:
            extra_env["FORGECRUISE_STATE_DIR"] = str(self.state_dir)
        if self.project_id:
            extra_env["FORGECRUISE_PROJECT_ID"] = self.project_id
        return extra_env

    def _build_verify_env(
        self,
        worktree_path: Path,
        *,
        isolated_home: Path | str,
        cache_overrides: Mapping[str, str] | None = None,
        base_env: Mapping[str, str] | None = None,
        verify_context: VerifyContext | None = None,
    ) -> dict[str, str]:
        from forgecruise.detect import strip_host_toolchain_env

        raw_env = os.environ if base_env is None else base_env
        host_env = strip_host_toolchain_env(raw_env)
        passthrough_env = resolve_verify_passthrough_env(
            host_env,
            verify_env_passthrough=self.verify_env_passthrough,
            forbidden_keys=self.verify_env_forbidden_keys,
        )
        env = strip_host_toolchain_env(
            build_sanitized_env(
                base_env=host_env,
                include_engine_python=self.include_engine_python,
                extra_env=self._build_verify_extra_env(
                    worktree_path, verify_context=verify_context
                ),
                isolated_home=isolated_home,
                verify_env_allowlist=self.verify_env_allowlist,
                verify_proxy_url=self.verify_proxy_url,
                verify_cache_dir=self.verify_cache_dir,
            )
        )
        if passthrough_env:
            for pt_key, pt_val in passthrough_env.items():
                env.setdefault(pt_key, pt_val)
        if cache_overrides:
            env.update(cache_overrides)
        if self.prepend_worktree_pythonpath:
            existing_pp = env.get("PYTHONPATH", "").strip()
            env["PYTHONPATH"] = (
                f"{worktree_path}{os.pathsep}{existing_pp}" if existing_pp else str(worktree_path)
            )
        return env

    def verify_env_equivalence_snapshot(
        self,
        worktree_path: Path,
        *,
        base_env: Mapping[str, str] | None = None,
    ) -> str:
        """Return a deterministic SHA-256 digest of stable sanitized verification env inputs.

        Excludes ephemeral per-invocation `isolated_home` tempdir names while capturing
        effective sanitized env vars, PYTHONPATH/engine-Python behavior, allowlisted verify
        env/proxy/cache overrides, and sandbox verification/boundary settings.
        """
        resolved_wt = worktree_path.resolve()
        env = self._build_verify_env(
            resolved_wt,
            isolated_home=self._EPHEMERAL_VERIFY_HOME_SENTINEL,
            base_env=base_env,
        )
        sentinel = str(self._EPHEMERAL_VERIFY_HOME_SENTINEL)
        stable_env = {
            k: v
            for k, v in sorted(env.items())
            if k not in {"FORGECRUISE_CHANGED_FILES_FILE", "FORGECRUISE_VERIFY_SLOT_ID"}
            and not (
                k in {"HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"}
                and (v == sentinel or v.startswith(f"{sentinel}/"))
            )
        }
        payload = {
            "sandbox_cls": f"{type(self).__module__}.{type(self).__qualname__}",
            "repo_root": str(self.repo_root.resolve()),
            "worktree_path": str(resolved_wt),
            "state_dir": str(self.state_dir.resolve()) if self.state_dir is not None else None,
            "project_id": self.project_id,
            "include_engine_python": bool(self.include_engine_python),
            "prepend_worktree_pythonpath": bool(self.prepend_worktree_pythonpath),
            "verify_env_allowlist": list(self.verify_env_allowlist),
            "verify_env_passthrough": list(self.verify_env_passthrough),
            "verify_proxy_url": self.verify_proxy_url,
            "verify_cache_dir": self.verify_cache_dir,
            "verify_timeout_sec": self.verify_timeout_sec,
            "verify_idle_timeout_sec": self.verify_idle_timeout_sec,
            "verify_total_budget_sec": self.verify_total_budget_sec,
            "submodules": self.submodules.value,
            "boundary_policy_digest": compute_boundary_policy_digest(
                self.protected_paths, self.boundary_policy
            ),
            "verify_executor_mode": self.verify_executor.mode.value,
            "verify_executor_config_fingerprint": self.verify_executor.config_fingerprint(),
            "verify_executor_runtime_identity": self.verify_executor.runtime_identity(),
            "sys_executable": sys.executable,
            "env": stable_env,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _resolve_manifest_commit_oid(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        rev: str,
    ) -> str | None:
        """Resolve `rev^{commit}` to a lowercase 40-hex commit OID, or return `None`."""
        cleaned = rev.strip()
        if not cleaned or cleaned.startswith("-") or _has_control_chars(cleaned):
            return None
        proc = self._run_git(
            [*git_prefix, "rev-parse", "--verify", f"{cleaned}^{{commit}}"],
            cwd=git_cwd,
            check=False,
        )
        if proc.returncode != 0:
            return None
        oid = proc.stdout.strip()
        return oid.lower() if _HEX40_RE.fullmatch(oid) else None

    def _resolve_manifest_target_sha(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        *,
        ctx_target_sha: str | None,
        target_branch: str | None,
    ) -> tuple[str | None, bool]:
        """Resolve pinned `target_sha` from context or `origin/<branch>` / `<branch>`."""
        if ctx_target_sha is not None:
            if not _HEX40_RE.fullmatch(ctx_target_sha):
                return None, False
            resolved = self._resolve_manifest_commit_oid(git_cwd, git_prefix, ctx_target_sha)
            if resolved is None:
                return None, False
            return resolved, True
        if target_branch is not None:
            if (
                not target_branch
                or target_branch.startswith("-")
                or _has_control_chars(target_branch)
                or any(ch.isspace() for ch in target_branch)
            ):
                return None, False
            for ref in (
                f"refs/remotes/origin/{target_branch}",
                f"refs/heads/{target_branch}",
            ):
                resolved = self._resolve_manifest_commit_oid(git_cwd, git_prefix, ref)
                if resolved is not None:
                    return resolved, True
        return None, False

    def _compute_manifest_diff_entries(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        from_oid: str,
        to_oid: str,
    ) -> list[dict[str, str]] | None:
        """Compute one hook-disabled NUL raw diff array or return `None` on any error."""
        if not (_HEX40_RE.fullmatch(from_oid) and _HEX40_RE.fullmatch(to_oid)):
            return None
        proc = self._run_git(
            [
                *git_prefix,
                "diff",
                "--no-color",
                "--raw",
                "--no-renames",
                "--ignore-submodules=none",
                "--no-abbrev",
                "-z",
                from_oid,
                to_oid,
                "--",
            ],
            cwd=git_cwd,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return _parse_manifest_raw_diff_z(proc.stdout)

    def _build_changed_files_manifest_payload(
        self,
        verify_context: VerifyContext | None,
        *,
        git_snapshot: _CheckoutGitSnapshot | None,
        is_clean_detached: bool,
    ) -> dict[str, object]:
        """Compute host-side schema v1 `FORGECRUISE_CHANGED_FILES_FILE` payload fail-closed."""
        verify_stage = (
            _clean_verify_context_field("FORGECRUISE_VERIFY_STAGE", verify_context.verify_stage)
            if verify_context is not None
            else None
        )
        verify_profile = (
            _clean_verify_context_field("FORGECRUISE_VERIFY_PROFILE", verify_context.verify_profile)
            if verify_context is not None
            else None
        )
        target_branch = (
            _clean_verify_context_field("FORGECRUISE_TARGET_BRANCH", verify_context.target_branch)
            if verify_context is not None
            else None
        )
        ctx_target_sha = (
            _clean_verify_context_field("target_sha", verify_context.target_sha)
            if verify_context is not None
            else None
        )
        ctx_head_sha = (
            _clean_verify_context_field("FORGECRUISE_HEAD_SHA", verify_context.head_sha)
            if verify_context is not None
            else None
        )

        merge_base_sha: str | None = None
        target_sha: str | None = (
            ctx_target_sha.lower()
            if ctx_target_sha is not None and _HEX40_RE.fullmatch(ctx_target_sha)
            else None
        )
        head_sha: str | None = (
            ctx_head_sha.lower()
            if ctx_head_sha is not None and _HEX40_RE.fullmatch(ctx_head_sha)
            else None
        )
        tested_tree_oid: str | None = None
        source_changes: list[dict[str, str]] | None = None
        target_drift: list[dict[str, str]] | None = None
        tested_tree_diff: list[dict[str, str]] | None = None
        complete = False

        if git_snapshot is None:
            return {
                "schema_version": 1,
                "complete": False,
                "verify_stage": verify_stage,
                "verify_profile": verify_profile,
                "target_branch": target_branch,
                "merge_base_sha": None,
                "target_sha": target_sha,
                "head_sha": head_sha,
                "tested_tree_oid": None,
                "source_changes": None,
                "target_drift": None,
                "tested_tree_diff": None,
            }

        git_cwd = git_snapshot.checkout_real
        git_prefix = [
            "--git-dir",
            str(git_snapshot.resolved_gitdir),
            "--work-tree",
            str(git_snapshot.checkout_real),
        ]

        if is_clean_detached:
            is_dirty = False
        else:
            status_proc = self._run_git(
                [*git_prefix, "status", "--porcelain", "--untracked-files=all", "-z"],
                cwd=git_cwd,
                check=False,
            )
            is_dirty = status_proc.returncode != 0 or bool(status_proc.stdout)

        target_sha, target_commit_ok = self._resolve_manifest_target_sha(
            git_cwd,
            git_prefix,
            ctx_target_sha=ctx_target_sha,
            target_branch=target_branch,
        )

        head_commit_ok = False
        if ctx_head_sha is not None:
            if _HEX40_RE.fullmatch(ctx_head_sha):
                resolved_head = self._resolve_manifest_commit_oid(git_cwd, git_prefix, ctx_head_sha)
                if resolved_head is not None:
                    head_sha = resolved_head
                    head_commit_ok = True
                else:
                    head_sha = None
            else:
                head_sha = None
        else:
            resolved_checkout_head = self._resolve_manifest_commit_oid(git_cwd, git_prefix, "HEAD")
            if resolved_checkout_head is not None:
                head_sha = resolved_checkout_head
                head_commit_ok = True
            else:
                head_sha = None

        if target_commit_ok and head_commit_ok and target_sha is not None and head_sha is not None:
            mb_proc = self._run_git(
                [*git_prefix, "merge-base", "--all", target_sha, head_sha],
                cwd=git_cwd,
                check=False,
            )
            if mb_proc.returncode == 0:
                mb_lines = [
                    line.strip().lower() for line in mb_proc.stdout.splitlines() if line.strip()
                ]
                if len(mb_lines) == 1 and _HEX40_RE.fullmatch(mb_lines[0]):
                    merge_base_sha = mb_lines[0]

        if not is_dirty:
            tree_proc = self._run_git(
                [*git_prefix, "rev-parse", "--verify", "HEAD^{tree}"],
                cwd=git_cwd,
                check=False,
            )
            if tree_proc.returncode == 0:
                raw_tree = tree_proc.stdout.strip()
                if _HEX40_RE.fullmatch(raw_tree):
                    tested_tree_oid = raw_tree.lower()

            if target_commit_ok and target_sha is not None and tested_tree_oid is not None:
                tested_tree_diff = self._compute_manifest_diff_entries(
                    git_cwd, git_prefix, target_sha, tested_tree_oid
                )

            if (
                merge_base_sha is not None
                and target_commit_ok
                and head_commit_ok
                and target_sha is not None
                and head_sha is not None
            ):
                source_changes = self._compute_manifest_diff_entries(
                    git_cwd, git_prefix, merge_base_sha, head_sha
                )
                target_drift = self._compute_manifest_diff_entries(
                    git_cwd, git_prefix, merge_base_sha, target_sha
                )

            complete = (
                target_commit_ok
                and head_commit_ok
                and target_sha is not None
                and head_sha is not None
                and merge_base_sha is not None
                and tested_tree_oid is not None
                and source_changes is not None
                and target_drift is not None
                and tested_tree_diff is not None
            )

        return {
            "schema_version": 1,
            "complete": complete,
            "verify_stage": verify_stage,
            "verify_profile": verify_profile,
            "target_branch": target_branch,
            "merge_base_sha": merge_base_sha,
            "target_sha": target_sha,
            "head_sha": head_sha,
            "tested_tree_oid": tested_tree_oid,
            "source_changes": source_changes,
            "target_drift": target_drift,
            "tested_tree_diff": tested_tree_diff,
        }

    def _write_changed_files_manifest(self, payload: dict[str, object]) -> tuple[Path, Path]:
        """Atomically write schema v1 manifest outside the tested checkout."""
        manifest_dir = Path(tempfile.mkdtemp(prefix="fc-verify-meta-"))
        try:
            os.chmod(manifest_dir, 0o700)
            manifest_path = manifest_dir / "changed-files.json"
            encoded = (
                json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            atomic_write_bytes_nofollow(
                manifest_path,
                encoded,
                state_dir=manifest_dir,
                file_mode=0o444,
                sync_dir=True,
            )
            return manifest_dir, manifest_path
        except BaseException:
            shutil.rmtree(manifest_dir, ignore_errors=True)
            raise

    def _run_verify_command(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        reset_checkout_sha: str | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
        git_snapshot: _CheckoutGitSnapshot | None = None,
    ) -> CommandExecutionResult:
        if timeout_sec is not None and (
            isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or timeout_sec < 1
        ):
            raise WorkspaceError("Invalid timeout_sec: expected positive integer.")
        effective_timeout_sec = timeout_sec if timeout_sec is not None else self.verify_timeout_sec
        if git_snapshot is None:
            git_snapshot = self._capture_checkout_git_snapshot(worktree_path)
        manifest_payload = self._build_changed_files_manifest_payload(
            verify_context,
            git_snapshot=git_snapshot,
            is_clean_detached=reset_checkout_sha is not None,
        )
        manifest_dir, manifest_path = self._write_changed_files_manifest(manifest_payload)
        try:
            return self._run_verify_command_with_manifest(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                reset_checkout_sha=reset_checkout_sha,
                verify_context=verify_context,
                effective_timeout_sec=effective_timeout_sec,
                git_snapshot=git_snapshot,
                manifest_path=manifest_path,
            )
        finally:
            with suppress(OSError):
                if manifest_path.exists():
                    os.chmod(manifest_path, 0o600)
            shutil.rmtree(manifest_dir, ignore_errors=True)

    def _run_verify_command_with_manifest(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        reset_checkout_sha: str | None,
        verify_context: VerifyContext | None,
        effective_timeout_sec: int,
        git_snapshot: _CheckoutGitSnapshot | None,
        manifest_path: Path,
    ) -> CommandExecutionResult:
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
            if attempt > 1 and (git_snapshot is not None or (worktree_path / ".git").exists()):
                if git_snapshot is not None:
                    pre_retry_tamper = self._validate_checkout_git_snapshot(git_snapshot)
                    if pre_retry_tamper is not None:
                        prev_out = last_transient[0].stdout if last_transient is not None else ""
                        prev_err = last_transient[0].stderr if last_transient is not None else ""
                        merged_err = (
                            f"{prev_err.rstrip()}\n{pre_retry_tamper}"
                            if prev_err.strip()
                            else pre_retry_tamper
                        )
                        return _VerifyExecutionResult.create(
                            command=verify_cmd,
                            exit_code=1,
                            stdout=prev_out,
                            stderr=merged_err,
                            duration_ms=total_duration_ms,
                            attempts=attempt - 1,
                            max_attempts=max_attempts,
                        )
                if reset_checkout_sha is not None:
                    if self._is_ephemeral_verification_checkout(worktree_path):
                        _make_scratch_tree_writable(worktree_path)
                    retry_git_prefix = (
                        [
                            "--git-dir",
                            str(git_snapshot.resolved_gitdir),
                            "--work-tree",
                            str(git_snapshot.checkout_real),
                        ]
                        if git_snapshot is not None
                        else []
                    )
                    self._run_git(
                        [*retry_git_prefix, "checkout", "--detach", "--force", reset_checkout_sha],
                        cwd=worktree_path,
                        check=True,
                    )
                    self._run_git(
                        [*retry_git_prefix, "clean", "-ffdx"],
                        cwd=worktree_path,
                        check=True,
                    )
                    if self.submodules != SubmoduleMode.NONE:
                        self._assemble_submodules_archive(worktree_path, reset_checkout_sha)
                    self._assert_checkout_symlinks_contained(worktree_path)
                else:
                    if self._has_non_benign_dirty_ignored_paths(worktree_path):
                        return _VerifyExecutionResult.create(
                            command=verify_cmd,
                            exit_code=1,
                            stdout=last_transient[0].stdout if last_transient is not None else "",
                            stderr=(
                                "Refusing to retry verify_cmd after failed attempt left ignored "
                                "inputs in dirty worktree."
                            ),
                            duration_ms=total_duration_ms,
                            attempts=attempt - 1,
                            max_attempts=max_attempts,
                        )
                    self._assert_checkout_symlinks_contained(worktree_path)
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
                    timeout_reason="ceiling",
                )

            slot_id: int | None = None
            try:
                slot_id = self._verify_slot_allocator.acquire()
                attempt_timeout: float = float(effective_timeout_sec)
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
                            timeout_reason="ceiling",
                        )
                    if remaining_budget < attempt_timeout:
                        attempt_timeout = remaining_budget
                        budget_capped = True

                with tempfile.TemporaryDirectory(prefix="fc-verify-home-") as isolated_home:
                    env = self._build_verify_env(
                        worktree_path,
                        isolated_home=isolated_home,
                        cache_overrides=cache_overrides,
                        verify_context=verify_context,
                    )
                    effective_idle_timeout: float | None = (
                        float(self.verify_idle_timeout_sec)
                        if self.verify_idle_timeout_sec > 0
                        else None
                    )
                    request = VerifyExecutionRequest(
                        checkout_path=worktree_path,
                        verify_cmd=verify_cmd,
                        env=MappingProxyType(dict(env)),
                        timeout_sec=attempt_timeout,
                        idle_timeout_sec=effective_idle_timeout,
                        stop_event=stop_event,
                        verify_context=verify_context,
                        cache_dir=cache_dir,
                        isolated_home=Path(isolated_home),
                        repo_root=self.repo_root,
                        state_dir=self.state_dir,
                        project_id=self.project_id,
                        verify_cache_dir=self.verify_cache_dir,
                        prepend_worktree_pythonpath=self.prepend_worktree_pythonpath,
                        changed_files_manifest=manifest_path,
                        verify_scratch_root=self.verify_scratch_root,
                        verify_slot_id=slot_id,
                    )
                    res = self.verify_executor.execute(request)
            finally:
                if slot_id is not None:
                    self._verify_slot_allocator.release(slot_id)
                if self.verify_semaphore is not None:
                    self.verify_semaphore.release()

            total_duration_ms += res.duration_ms
            if res.non_retryable:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode if res.returncode != 0 else 1,
                    stdout=res.stdout,
                    stderr=res.stderr,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    timed_out=res.timed_out,
                    timeout_reason=res.timeout_reason,
                    cancelled=res.cancelled,
                )
            if git_snapshot is not None:
                git_tamper = self._validate_checkout_git_snapshot(git_snapshot)
                if git_tamper is not None:
                    merged_err = (
                        f"{res.stderr.rstrip()}\n{git_tamper}" if res.stderr.strip() else git_tamper
                    )
                    return _VerifyExecutionResult.create(
                        command=verify_cmd,
                        exit_code=res.returncode if res.returncode != 0 else 1,
                        stdout=res.stdout,
                        stderr=merged_err,
                        duration_ms=total_duration_ms,
                        attempts=attempt,
                        max_attempts=max_attempts,
                        timed_out=res.timed_out,
                        timeout_reason=res.timeout_reason,
                        cancelled=res.cancelled,
                    )
            if res.cancelled:
                cancel_msg = "Verification cancelled by stop signal"
                if res.stderr.strip():
                    cancel_msg = f"{cancel_msg}\n{res.stderr.strip()}"
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=res.returncode,
                    stdout=res.stdout,
                    stderr=cancel_msg,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    cancelled=True,
                )
            if res.timed_out:
                reason: Literal["idle", "ceiling"] = res.timeout_reason or "ceiling"
                if reason == "idle":
                    timeout_msg = (
                        f"Verification timed out after {self.verify_idle_timeout_sec}s "
                        "of inactivity (idle watchdog)"
                    )
                elif budget_capped:
                    timeout_msg = (
                        f"Verification timed out after total budget "
                        f"({self.verify_total_budget_sec}s)"
                    )
                else:
                    timeout_msg = f"Verification timed out after {effective_timeout_sec}s"
                if res.stderr.strip():
                    timeout_msg = f"{timeout_msg}\n{res.stderr.strip()}"
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=124,
                    stdout=res.stdout,
                    stderr=timeout_msg,
                    duration_ms=total_duration_ms,
                    attempts=attempt,
                    max_attempts=max_attempts,
                    timed_out=True,
                    timeout_reason=reason,
                )
            if res.returncode == 0:
                return _VerifyExecutionResult.create(
                    command=verify_cmd,
                    exit_code=0,
                    runtime_identity=res.runtime_identity,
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
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` in `worktree_path` with an isolated per-task `cache_dir`."""
        return self._invoke_run_verify(
            worktree_path,
            verify_cmd,
            cache_dir=cache_dir,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def _invoke_run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        cache_dir: Path | None = None,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Call `self.run_verify` forwarding only keyword arguments accepted by subclasses."""
        candidates: dict[str, object] = {}
        if cache_dir is not None:
            candidates["cache_dir"] = cache_dir
        if stop_event is not None:
            candidates["stop_event"] = stop_event
        if verify_context is not None:
            candidates["verify_context"] = verify_context
        if timeout_sec is not None:
            candidates["timeout_sec"] = timeout_sec
        if not candidates:
            return self.run_verify(worktree_path, verify_cmd)

        supported: dict[str, object] = {}
        try:
            sig = inspect.signature(self.run_verify)
        except (TypeError, ValueError):
            sig = None
        if sig is not None:
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            for key, val in candidates.items():
                if accepts_var_kw or (
                    key in params
                    and params[key].kind
                    in (
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        inspect.Parameter.KEYWORD_ONLY,
                    )
                ):
                    supported[key] = val
        return self.run_verify(worktree_path, verify_cmd, **supported)  # type: ignore[arg-type]

    def run_detached_trial_merge_verify(
        self,
        head_sha: str,
        target_sha: str,
        target_branch: str,
        verify_cmd: str,
        *,
        worktree_path: Path | None = None,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against a detached trial-merge of `head_sha` + `target_sha`."""
        clean_head = self._validate_pinned_rev(head_sha, label="head_sha")
        clean_target = self._validate_pinned_rev(target_sha, label="target_sha")
        pinned_ctx = VerifyContext(
            target_branch=target_branch,
            base_sha=clean_target,
            head_sha=clean_head,
            target_sha=clean_target,
            spec_id=verify_context.spec_id if verify_context is not None else None,
            spec_kind=verify_context.spec_kind if verify_context is not None else None,
            verify_stage=(
                verify_context.verify_stage
                if verify_context is not None and verify_context.verify_stage is not None
                else "merge_trial"
            ),
            verify_profile=verify_context.verify_profile if verify_context is not None else None,
        )
        if worktree_path is not None:
            anc = self._run_git(
                ["merge-base", "--is-ancestor", clean_target, clean_head],
                cwd=worktree_path,
                check=False,
            )
            if anc.returncode == 0:
                can_use_worktree = False
                if (
                    not worktree_path.is_symlink()
                    and (worktree_path / ".git").exists()
                    and not (worktree_path / ".git").is_symlink()
                ):
                    with suppress(WorkspaceError, OSError):
                        wt_dirty, _ = self.inspect_working_tree_changes(worktree_path)
                        if not wt_dirty and self.get_head_sha(worktree_path) == clean_head:
                            can_use_worktree = True
                if can_use_worktree:
                    return self._invoke_run_verify(
                        worktree_path,
                        verify_cmd,
                        stop_event=stop_event,
                        verify_context=pinned_ctx,
                        timeout_sec=timeout_sec,
                    )
                with self._verification_checkout(clean_head) as scratch_dir:
                    return self._invoke_run_verify(
                        scratch_dir,
                        verify_cmd,
                        stop_event=stop_event,
                        verify_context=pinned_ctx,
                        timeout_sec=timeout_sec,
                    )

        with self._verification_checkout(clean_head, materialize_submodules=False) as scratch_dir:
            merge_proc = self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    clean_target,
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
            if self.submodules != SubmoduleMode.NONE:
                self._assemble_submodules_archive(scratch_dir, "HEAD")
            self._assert_checkout_symlinks_contained(scratch_dir)
            return self._invoke_run_verify(
                scratch_dir,
                verify_cmd,
                stop_event=stop_event,
                verify_context=pinned_ctx,
                timeout_sec=timeout_sec,
            )

    def run_verify_with_trial_merge(
        self,
        worktree_path: Path,
        target_branch: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against an ephemeral detached trial-merge scratch worktree."""
        target_sha = self._resolve_target_sha(target_branch)
        head_sha = self.get_head_sha(worktree_path)
        return self.run_detached_trial_merge_verify(
            head_sha,
            target_sha,
            target_branch,
            verify_cmd,
            worktree_path=worktree_path,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    @contextmanager
    def detached_checkout(self, rev: str, *, materialize_submodules: bool = True) -> Iterator[Path]:
        """Public context manager yielding a clean detached checkout at pinned `rev`."""
        pinned = self._validate_pinned_rev(rev, label="rev")
        with self._verification_checkout(
            pinned, materialize_submodules=materialize_submodules
        ) as checkout_dir:
            yield checkout_dir

    @contextmanager
    def _verification_checkout(
        self, head_sha: str, *, materialize_submodules: bool = True
    ) -> Iterator[Path]:
        """Check out only committed inputs, never copying ignored dependencies from Coding."""
        submodule_plan = (
            self._plan_submodules(head_sha)
            if materialize_submodules and self.submodules != SubmoduleMode.NONE
            else []
        )
        scratch_root = self.verify_scratch_root
        scratch_root.mkdir(parents=True, exist_ok=True)
        scratch_dir = scratch_root / uuid4().hex
        scratch_dev_ino: tuple[int, int] | None = None
        expected_git_bytes: bytes | None = None

        try:
            with self.repo_locks.git_admin():
                self._run_git(
                    ["worktree", "add", "--detach", "--lock", "--", str(scratch_dir), head_sha],
                    check=True,
                )
            scratch_st = os.lstat(scratch_dir)
            if not stat.S_ISLNK(scratch_st.st_mode) and stat.S_ISDIR(scratch_st.st_mode):
                scratch_dev_ino = (scratch_st.st_dev, scratch_st.st_ino)
            raw_git, git_ok, git_err = read_bytes_nofollow(
                scratch_dir / ".git", max_bytes=64 * 1024
            )
            if git_err is None and git_ok and raw_git is not None:
                expected_git_bytes = raw_git
            if submodule_plan:
                self._assemble_submodules_archive(scratch_dir, head_sha, plan=submodule_plan)
            self._assert_checkout_symlinks_contained(scratch_dir)
            yield scratch_dir
        finally:
            with self.repo_locks.git_admin():
                self._run_git(["worktree", "unlock", "--", str(scratch_dir)], check=False)
                fin_st: os.stat_result | None = None
                try:
                    fin_st = os.lstat(scratch_dir)
                except FileNotFoundError:
                    fin_st = None
                except OSError:
                    fin_st = None
                if (
                    fin_st is not None
                    and not stat.S_ISLNK(fin_st.st_mode)
                    and stat.S_ISDIR(fin_st.st_mode)
                    and (
                        scratch_dev_ino is None or (fin_st.st_dev, fin_st.st_ino) == scratch_dev_ino
                    )
                ):
                    git_pointer_intact = False
                    if expected_git_bytes is not None:
                        cur_git, cur_ok, cur_err = read_bytes_nofollow(
                            scratch_dir / ".git", max_bytes=64 * 1024
                        )
                        git_pointer_intact = (
                            cur_err is None and cur_ok and cur_git == expected_git_bytes
                        )
                    _make_scratch_tree_writable(scratch_dir)
                    if git_pointer_intact:
                        proc_rm = self._run_git(
                            ["worktree", "remove", "--force", "--", str(scratch_dir)],
                            check=False,
                        )
                        if proc_rm.returncode != 0 and scratch_dir.exists():
                            _make_scratch_tree_writable(scratch_dir)
                            shutil.rmtree(scratch_dir, ignore_errors=True)
                    else:
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                self._run_git(["worktree", "prune"], check=False)

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove a registered worktree cleanly; never destroy primary or unregistered paths."""
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")
        resolved_wt = worktree_path.expanduser().resolve()
        resolved_repo = self.repo_root.expanduser().resolve()
        if resolved_wt == resolved_repo:
            raise WorkspaceError("Refusing to remove primary checkout")
        with self.repo_locks.git_admin():
            if not self.is_registered_worktree(worktree_path):
                # Never fall back to destructive `shutil.rmtree` on unregistered paths;
                # preserve non-worktree directories safely without breaking lifecycle
                # callers (`record_external_merge`, `run_retry_spec`, `run_abort_spec`).
                self._run_git(["worktree", "prune"], check=False)
                return
            if worktree_path.exists():
                if self.submodules != SubmoduleMode.NONE:
                    _make_scratch_tree_writable(resolved_wt)
                proc = self._run_git(
                    ["worktree", "remove", "--force", "--", str(resolved_wt)],
                    check=False,
                )
                if proc.returncode != 0 and resolved_wt.exists():
                    proc = self._run_git(
                        ["worktree", "remove", "--force", "--force", "--", str(resolved_wt)],
                        check=False,
                    )
                if proc.returncode != 0 and resolved_wt.exists():
                    _make_scratch_tree_writable(resolved_wt)
                    shutil.rmtree(resolved_wt, ignore_errors=True)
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

    def delete_local_branch(
        self, branch_name: str, *, force: bool = False, expected_sha: str | None = None
    ) -> None:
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
            if expected_sha is not None:
                ref = f"refs/heads/{cleaned}"
                listing = self._run_git(["worktree", "list", "--porcelain"], check=True)
                if f"branch {ref}" in listing.stdout.splitlines():
                    raise WorkspaceError(f"Branch {cleaned} is still checked out")
                if not force:
                    self._run_git(["merge-base", "--is-ancestor", expected_sha, "HEAD"], check=True)
                self._run_git(["update-ref", "--no-deref", "-d", ref, expected_sha], check=True)
                return
            self._run_git(["branch", flag, "--", cleaned], check=True)
