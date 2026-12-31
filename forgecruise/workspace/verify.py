"""Verification checkout snapshots, diff manifests, slot allocation, and trial-merge runners."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import PrivateAttr

from forgecruise._safe_files import atomic_write_bytes_nofollow, read_bytes_nofollow
from forgecruise.config import (
    SubmoduleMode,
    _has_control_chars,
    compute_boundary_policy_digest,
)
from forgecruise.models import CommandExecutionResult
from forgecruise.verify_executors import VerifyExecutionRequest
from forgecruise.workspace.boundaries import _PYTHON_CACHES
from forgecruise.workspace.processes import (
    _HEX40_RE,
    BoundedSubprocessResult,
    WorkspaceError,
    _acquire_semaphore_cancellable,
    _make_scratch_tree_writable,
    _split_lf_lines,
    _validate_pinned_rev,
    build_sanitized_env,
    resolve_verify_passthrough_env,
)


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


@dataclass(frozen=True)
class TransientVerifyFailure:
    """Safe control-plane metadata for an exhausted transient verification infra failure."""

    reason_code: str
    attempts: int
    max_attempts: int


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


_EPHEMERAL_VERIFY_HOME_SENTINEL = Path("/__forgecruise_ephemeral_verify_home__")


def has_non_benign_dirty_ignored_paths(
    sandbox: Any,
    worktree_path: Path,
    ignored_paths: Sequence[str] | None = None,
) -> bool:
    """Return True if any ignored path is outside benign Python tool caches."""
    paths = (
        sandbox._collect_ignored_porcelain_paths(worktree_path)
        if ignored_paths is None
        else ignored_paths
    )
    # Porcelain terminates directories with '/', unlike files and symlinks.
    return any(_PYTHON_CACHES.isdisjoint(p.split("/")[:-1]) for p in paths)


def run_verify(
    sandbox: Any,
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
        if sandbox.verify_executor.requires_clean_detached_checkout:
            raise WorkspaceError(
                f"Container verification ({sandbox.verify_executor.mode.value}) requires a "
                "clean committed Git checkout; refusing to verify non-Git directory "
                f"{root}."
            )
        if any((parent / ".git").exists() for parent in root.parents):
            raise WorkspaceError(
                "Refusing verification in a Git subdirectory. Use the worktree root."
            )
        return cast(
            CommandExecutionResult,
            sandbox._run_verify_command(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            ),
        )

    is_dirty, _untracked = sandbox.inspect_working_tree_changes(worktree_path)
    ignored_paths = sandbox._collect_ignored_porcelain_paths(worktree_path)
    has_ignored = bool(ignored_paths)
    if is_dirty:
        if sandbox.verify_executor.requires_clean_detached_checkout:
            raise WorkspaceError(
                f"Container verification ({sandbox.verify_executor.mode.value}) requires a "
                "clean committed Git checkout; commit or clean working tree changes before "
                "running container verification."
            )
        if sandbox._has_non_benign_dirty_ignored_paths(worktree_path, ignored_paths):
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
        sandbox._assert_checkout_symlinks_contained(worktree_path)
        return cast(
            CommandExecutionResult,
            sandbox._run_verify_command(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            ),
        )
    head_sha = sandbox.get_head_sha(worktree_path)
    if (
        not has_ignored
        and sandbox._is_ephemeral_verification_checkout(worktree_path)
        and sandbox.get_symbolic_head_ref(worktree_path) is None
    ):
        sandbox._assert_checkout_symlinks_contained(worktree_path)
        return cast(
            CommandExecutionResult,
            sandbox._verify_checkout(
                worktree_path,
                head_sha,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            ),
        )
    with sandbox._verification_checkout(head_sha) as clean:
        return cast(
            CommandExecutionResult,
            sandbox._verify_checkout(
                clean,
                head_sha,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                verify_context=verify_context,
                timeout_sec=timeout_sec,
            ),
        )


def capture_checkout_git_snapshot(sandbox: Any, checkout: Path) -> _CheckoutGitSnapshot | None:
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
        raise WorkspaceError(f"Refusing symlinked .git entry in verification checkout: {git_entry}")

    common_proc = sandbox._run_git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=sandbox.repo_root,
        check=False,
    )
    if common_proc.returncode == 0 and common_proc.stdout.strip():
        expected_common_dir = Path(common_proc.stdout.strip()).resolve(strict=True)
    else:
        expected_common_dir = (sandbox.repo_root / ".git").resolve()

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
            raise WorkspaceError(f"Malformed gitdir target in verification checkout {git_entry}")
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
            raise WorkspaceError(f"Unable to resolve worktree gitdir {gitdir_path}: {exc}") from exc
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
        common_metadata_digest, common_symlinks, common_errors = _compute_gitdir_metadata_digest(
            common_dir,
            keys=_COMMON_GITDIR_METADATA_KEYS,
            canonicalize_common_config=True,
            allow_valid_common_info_refs=True,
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
                f"Refusing symlinked .git metadata in {resolved_gitdir}: " + ", ".join(dir_symlinks)
            )
    else:
        raise WorkspaceError(f"Unsupported .git entry type in verification checkout: {git_entry}")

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

    ls_proc = sandbox._run_git(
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


def validate_checkout_git_snapshot(sandbox: Any, snapshot: _CheckoutGitSnapshot) -> str | None:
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
        cur_common_digest, cur_common_symlinks, cur_common_errors = _compute_gitdir_metadata_digest(
            snapshot.common_dir,
            keys=_COMMON_GITDIR_METADATA_KEYS,
            canonicalize_common_config=(snapshot.git_type == "file"),
            allow_valid_common_info_refs=(snapshot.git_type == "file"),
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
        ls_proc = sandbox._run_git(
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


def export_entry(path: Path) -> tuple[int, bytes]:
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        return mode, b""
    if stat.S_ISLNK(mode):
        return mode, os.fsencode(os.readlink(path))
    if stat.S_ISREG(mode):
        with path.open("rb") as stream:
            return mode, hashlib.file_digest(stream, "sha256").digest()
    raise WorkspaceError(f"Unexpected file in exported submodule: {path}")


def snapshot_exports(sandbox: Any, checkout: Path, head_sha: str) -> dict[Path, tuple[int, bytes]]:
    """Record source entries parent-first, allowing new untracked build outputs."""
    entries: dict[Path, tuple[int, bytes]] = {}

    def visit(path: Path) -> None:
        entries[path] = export_entry(path)
        if stat.S_ISDIR(entries[path][0]):
            for child in path.iterdir():
                visit(child)

    if sandbox.submodules != SubmoduleMode.NONE:
        for rel in sandbox._top_level_gitlink_paths(head_sha, cwd=checkout):
            root = checkout / rel
            for parent in reversed(root.relative_to(checkout).parents):
                if parent != Path("."):
                    entries[checkout / parent] = export_entry(checkout / parent)
            visit(root)
    return entries


def verify_checkout(
    sandbox: Any,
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
    git_snapshot = sandbox._capture_checkout_git_snapshot(checkout)
    if git_snapshot is None:
        raise WorkspaceError(
            f"Verification checkout requires a Git checkout containing .git: {checkout}"
        )
    exports = sandbox._snapshot_exports(checkout, head_sha)
    result: CommandExecutionResult = sandbox._run_verify_command(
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
    git_tamper = sandbox._validate_checkout_git_snapshot(git_snapshot)
    if git_tamper is not None:
        merged_stderr = (
            f"{result.stderr.rstrip()}\n{git_tamper}" if result.stderr.strip() else git_tamper
        )
        return result.model_copy(update={"exit_code": 1, "stderr": merged_stderr})

    if exports:
        try:
            changed = any(
                sandbox._export_entry(path) != original for path, original in exports.items()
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
    entries = sandbox._run_git(
        [*git_prefix, "ls-files", "-v", "-z"], cwd=git_snapshot.checkout_real
    ).stdout
    head_now = sandbox._run_git(
        [*git_prefix, "rev-parse", "HEAD"], cwd=git_snapshot.checkout_real
    ).stdout.strip()
    sym_proc = sandbox._run_git(
        [*git_prefix, "symbolic-ref", "--quiet", "HEAD"],
        cwd=git_snapshot.checkout_real,
        check=False,
    )
    sym_ref = sym_proc.stdout.strip() or None if sym_proc.returncode == 0 else None
    status_out = sandbox._run_git(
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


def build_verify_extra_env(
    sandbox: Any,
    worktree_path: Path,
    *,
    verify_context: VerifyContext | None = None,
) -> dict[str, str]:
    extra_env: dict[str, str] = {
        "FORGECRUISE_WORKTREE_DIR": str(worktree_path),
        "FORGECRUISE_REPO_DIR": str(sandbox.repo_root),
        **_build_verify_context_env(verify_context),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    if sandbox.state_dir is not None:
        extra_env["FORGECRUISE_STATE_DIR"] = str(sandbox.state_dir)
    if sandbox.project_id:
        extra_env["FORGECRUISE_PROJECT_ID"] = sandbox.project_id
    return extra_env


def build_verify_env(
    sandbox: Any,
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
        verify_env_passthrough=sandbox.verify_env_passthrough,
        forbidden_keys=sandbox.verify_env_forbidden_keys,
    )
    env = strip_host_toolchain_env(
        build_sanitized_env(
            base_env=host_env,
            include_engine_python=sandbox.include_engine_python,
            extra_env=sandbox._build_verify_extra_env(worktree_path, verify_context=verify_context),
            isolated_home=isolated_home,
            verify_env_allowlist=sandbox.verify_env_allowlist,
            verify_proxy_url=sandbox.verify_proxy_url,
            verify_cache_dir=sandbox.verify_cache_dir,
        )
    )
    if passthrough_env:
        for pt_key, pt_val in passthrough_env.items():
            env.setdefault(pt_key, pt_val)
    if cache_overrides:
        env.update(cache_overrides)
    if sandbox.prepend_worktree_pythonpath:
        existing_pp = env.get("PYTHONPATH", "").strip()
        env["PYTHONPATH"] = (
            f"{worktree_path}{os.pathsep}{existing_pp}" if existing_pp else str(worktree_path)
        )
    return env


def verify_env_equivalence_snapshot(
    sandbox: Any,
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
    env = sandbox._build_verify_env(
        resolved_wt,
        isolated_home=_EPHEMERAL_VERIFY_HOME_SENTINEL,
        base_env=base_env,
    )
    sentinel = str(_EPHEMERAL_VERIFY_HOME_SENTINEL)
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
        "sandbox_cls": f"{type(sandbox).__module__}.{type(sandbox).__qualname__}",
        "repo_root": str(sandbox.repo_root.resolve()),
        "worktree_path": str(resolved_wt),
        "state_dir": str(sandbox.state_dir.resolve()) if sandbox.state_dir is not None else None,
        "project_id": sandbox.project_id,
        "include_engine_python": bool(sandbox.include_engine_python),
        "prepend_worktree_pythonpath": bool(sandbox.prepend_worktree_pythonpath),
        "verify_env_allowlist": list(sandbox.verify_env_allowlist),
        "verify_env_passthrough": list(sandbox.verify_env_passthrough),
        "verify_proxy_url": sandbox.verify_proxy_url,
        "verify_cache_dir": sandbox.verify_cache_dir,
        "verify_timeout_sec": sandbox.verify_timeout_sec,
        "verify_idle_timeout_sec": sandbox.verify_idle_timeout_sec,
        "verify_total_budget_sec": sandbox.verify_total_budget_sec,
        "submodules": sandbox.submodules.value,
        "boundary_policy_digest": compute_boundary_policy_digest(
            sandbox.protected_paths, sandbox.boundary_policy
        ),
        "verify_executor_mode": sandbox.verify_executor.mode.value,
        "verify_executor_config_fingerprint": sandbox.verify_executor.config_fingerprint(),
        "verify_executor_runtime_identity": sandbox.verify_executor.runtime_identity(),
        "sys_executable": sys.executable,
        "env": stable_env,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_manifest_commit_oid(
    sandbox: Any,
    git_cwd: Path,
    git_prefix: Sequence[str],
    rev: str,
) -> str | None:
    """Resolve `rev^{commit}` to a lowercase 40-hex commit OID, or return `None`."""
    cleaned = rev.strip()
    if not cleaned or cleaned.startswith("-") or _has_control_chars(cleaned):
        return None
    proc = sandbox._run_git(
        [*git_prefix, "rev-parse", "--verify", f"{cleaned}^{{commit}}"],
        cwd=git_cwd,
        check=False,
    )
    if proc.returncode != 0:
        return None
    oid = proc.stdout.strip()
    return oid.lower() if _HEX40_RE.fullmatch(oid) else None


def resolve_manifest_target_sha(
    sandbox: Any,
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
        resolved = sandbox._resolve_manifest_commit_oid(git_cwd, git_prefix, ctx_target_sha)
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
            resolved = sandbox._resolve_manifest_commit_oid(git_cwd, git_prefix, ref)
            if resolved is not None:
                return resolved, True
    return None, False


def compute_manifest_diff_entries(
    sandbox: Any,
    git_cwd: Path,
    git_prefix: Sequence[str],
    from_oid: str,
    to_oid: str,
) -> list[dict[str, str]] | None:
    """Compute one hook-disabled NUL raw diff array or return `None` on any error."""
    if not (_HEX40_RE.fullmatch(from_oid) and _HEX40_RE.fullmatch(to_oid)):
        return None
    proc = sandbox._run_git(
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


def build_changed_files_manifest_payload(
    sandbox: Any,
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
        status_proc = sandbox._run_git(
            [*git_prefix, "status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=git_cwd,
            check=False,
        )
        is_dirty = status_proc.returncode != 0 or bool(status_proc.stdout)

    target_sha, target_commit_ok = sandbox._resolve_manifest_target_sha(
        git_cwd,
        git_prefix,
        ctx_target_sha=ctx_target_sha,
        target_branch=target_branch,
    )

    head_commit_ok = False
    if ctx_head_sha is not None:
        if _HEX40_RE.fullmatch(ctx_head_sha):
            resolved_head = sandbox._resolve_manifest_commit_oid(git_cwd, git_prefix, ctx_head_sha)
            if resolved_head is not None:
                head_sha = resolved_head
                head_commit_ok = True
            else:
                head_sha = None
        else:
            head_sha = None
    else:
        resolved_checkout_head = sandbox._resolve_manifest_commit_oid(git_cwd, git_prefix, "HEAD")
        if resolved_checkout_head is not None:
            head_sha = resolved_checkout_head
            head_commit_ok = True
        else:
            head_sha = None

    if target_commit_ok and head_commit_ok and target_sha is not None and head_sha is not None:
        mb_proc = sandbox._run_git(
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
        tree_proc = sandbox._run_git(
            [*git_prefix, "rev-parse", "--verify", "HEAD^{tree}"],
            cwd=git_cwd,
            check=False,
        )
        if tree_proc.returncode == 0:
            raw_tree = tree_proc.stdout.strip()
            if _HEX40_RE.fullmatch(raw_tree):
                tested_tree_oid = raw_tree.lower()

        if target_commit_ok and target_sha is not None and tested_tree_oid is not None:
            tested_tree_diff = sandbox._compute_manifest_diff_entries(
                git_cwd, git_prefix, target_sha, tested_tree_oid
            )

        if (
            merge_base_sha is not None
            and target_commit_ok
            and head_commit_ok
            and target_sha is not None
            and head_sha is not None
        ):
            source_changes = sandbox._compute_manifest_diff_entries(
                git_cwd, git_prefix, merge_base_sha, head_sha
            )
            target_drift = sandbox._compute_manifest_diff_entries(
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


def write_changed_files_manifest(payload: dict[str, object]) -> tuple[Path, Path]:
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


def run_verify_command(
    sandbox: Any,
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
    effective_timeout_sec = timeout_sec if timeout_sec is not None else sandbox.verify_timeout_sec
    if git_snapshot is None:
        git_snapshot = sandbox._capture_checkout_git_snapshot(worktree_path)
    manifest_payload = sandbox._build_changed_files_manifest_payload(
        verify_context,
        git_snapshot=git_snapshot,
        is_clean_detached=reset_checkout_sha is not None,
    )
    manifest_dir, manifest_path = sandbox._write_changed_files_manifest(manifest_payload)
    try:
        return cast(
            CommandExecutionResult,
            sandbox._run_verify_command_with_manifest(
                worktree_path,
                verify_cmd,
                stop_event=stop_event,
                cache_dir=cache_dir,
                reset_checkout_sha=reset_checkout_sha,
                verify_context=verify_context,
                effective_timeout_sec=effective_timeout_sec,
                git_snapshot=git_snapshot,
                manifest_path=manifest_path,
            ),
        )
    finally:
        with suppress(OSError):
            if manifest_path.exists():
                os.chmod(manifest_path, 0o600)
        shutil.rmtree(manifest_dir, ignore_errors=True)


def run_verify_command_with_manifest(
    sandbox: Any,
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

    max_attempts = 1 + max(0, sandbox.verify_transient_retries)
    start_mono = time.monotonic()
    budget_deadline: float | None = (
        start_mono + sandbox.verify_total_budget_sec
        if sandbox.verify_total_budget_sec is not None
        else None
    )
    total_duration_ms = 0
    last_transient: tuple[BoundedSubprocessResult, str, int] | None = None

    for attempt in range(1, max_attempts + 1):
        if attempt > 1 and (git_snapshot is not None or (worktree_path / ".git").exists()):
            if git_snapshot is not None:
                pre_retry_tamper = sandbox._validate_checkout_git_snapshot(git_snapshot)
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
                if sandbox._is_ephemeral_verification_checkout(worktree_path):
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
                sandbox._run_git(
                    [*retry_git_prefix, "checkout", "--detach", "--force", reset_checkout_sha],
                    cwd=worktree_path,
                    check=True,
                )
                sandbox._run_git(
                    [*retry_git_prefix, "clean", "-ffdx"],
                    cwd=worktree_path,
                    check=True,
                )
                if sandbox.submodules != SubmoduleMode.NONE:
                    sandbox._assemble_submodules_archive(worktree_path, reset_checkout_sha)
                sandbox._assert_checkout_symlinks_contained(worktree_path)
            else:
                if sandbox._has_non_benign_dirty_ignored_paths(worktree_path):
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
                sandbox._assert_checkout_symlinks_contained(worktree_path)
        acquire_state = _acquire_semaphore_cancellable(
            sandbox.verify_semaphore,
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
                    "Verification timed out after total budget "
                    f"({sandbox.verify_total_budget_sec}s)"
                ),
                duration_ms=total_duration_ms,
                attempts=0,
                max_attempts=max_attempts,
                timed_out=True,
                timeout_reason="ceiling",
            )

        slot_id: int | None = None
        try:
            slot_id = sandbox._verify_slot_allocator.acquire()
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
                            f"({sandbox.verify_total_budget_sec}s)"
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
                env = sandbox._build_verify_env(
                    worktree_path,
                    isolated_home=isolated_home,
                    cache_overrides=cache_overrides,
                    verify_context=verify_context,
                )
                effective_idle_timeout: float | None = (
                    float(sandbox.verify_idle_timeout_sec)
                    if sandbox.verify_idle_timeout_sec > 0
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
                    repo_root=sandbox.repo_root,
                    state_dir=sandbox.state_dir,
                    project_id=sandbox.project_id,
                    verify_cache_dir=sandbox.verify_cache_dir,
                    prepend_worktree_pythonpath=sandbox.prepend_worktree_pythonpath,
                    changed_files_manifest=manifest_path,
                    verify_scratch_root=sandbox.verify_scratch_root,
                    verify_slot_id=slot_id,
                )
                res = sandbox.verify_executor.execute(request)
        finally:
            if slot_id is not None:
                sandbox._verify_slot_allocator.release(slot_id)
            if sandbox.verify_semaphore is not None:
                sandbox.verify_semaphore.release()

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
            git_tamper = sandbox._validate_checkout_git_snapshot(git_snapshot)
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
                    f"Verification timed out after {sandbox.verify_idle_timeout_sec}s "
                    "of inactivity (idle watchdog)"
                )
            elif budget_capped:
                timeout_msg = (
                    "Verification timed out after total budget "
                    f"({sandbox.verify_total_budget_sec}s)"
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

        backoff_sec = min(15.0, sandbox.verify_retry_backoff_sec * (2 ** (attempt - 1)))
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


def invoke_run_verify(
    sandbox: Any,
    worktree_path: Path,
    verify_cmd: str,
    *,
    cache_dir: Path | None = None,
    stop_event: threading.Event | None = None,
    verify_context: VerifyContext | None = None,
    timeout_sec: int | None = None,
) -> CommandExecutionResult:
    """Call `sandbox.run_verify` forwarding only keyword arguments accepted by subclasses."""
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
        return cast(CommandExecutionResult, sandbox.run_verify(worktree_path, verify_cmd))

    supported: dict[str, object] = {}
    try:
        sig = inspect.signature(sandbox.run_verify)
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
    return cast(CommandExecutionResult, sandbox.run_verify(worktree_path, verify_cmd, **supported))


def run_detached_trial_merge_verify(
    sandbox: Any,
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
    clean_head = _validate_pinned_rev(head_sha, label="head_sha")
    clean_target = _validate_pinned_rev(target_sha, label="target_sha")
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
        anc = sandbox._run_git(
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
                    wt_dirty, _ = sandbox.inspect_working_tree_changes(worktree_path)
                    if not wt_dirty and sandbox.get_head_sha(worktree_path) == clean_head:
                        can_use_worktree = True
            if can_use_worktree:
                return cast(
                    CommandExecutionResult,
                    sandbox._invoke_run_verify(
                        worktree_path,
                        verify_cmd,
                        stop_event=stop_event,
                        verify_context=pinned_ctx,
                        timeout_sec=timeout_sec,
                    ),
                )
            with sandbox._verification_checkout(clean_head) as scratch_dir:
                return cast(
                    CommandExecutionResult,
                    sandbox._invoke_run_verify(
                        scratch_dir,
                        verify_cmd,
                        stop_event=stop_event,
                        verify_context=pinned_ctx,
                        timeout_sec=timeout_sec,
                    ),
                )

    with sandbox._verification_checkout(clean_head, materialize_submodules=False) as scratch_dir:
        merge_proc = sandbox._run_git(
            [
                "-c",
                f"user.name={sandbox.author_name}",
                "-c",
                f"user.email={sandbox.author_email}",
                "merge",
                "--no-ff",
                "--no-edit",
                clean_target,
            ],
            cwd=scratch_dir,
            check=False,
        )
        if merge_proc.returncode != 0:
            sandbox._run_git(["merge", "--abort"], cwd=scratch_dir, check=False)
            detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=1,
                stdout=merge_proc.stdout,
                stderr=f"Trial merge with {target_branch!r} failed: {detail}",
                duration_ms=0,
            )
        if sandbox.submodules != SubmoduleMode.NONE:
            sandbox._assemble_submodules_archive(scratch_dir, "HEAD")
        sandbox._assert_checkout_symlinks_contained(scratch_dir)
        return cast(
            CommandExecutionResult,
            sandbox._invoke_run_verify(
                scratch_dir,
                verify_cmd,
                stop_event=stop_event,
                verify_context=pinned_ctx,
                timeout_sec=timeout_sec,
            ),
        )


def run_verify_with_trial_merge(
    sandbox: Any,
    worktree_path: Path,
    target_branch: str,
    verify_cmd: str,
    *,
    stop_event: threading.Event | None = None,
    verify_context: VerifyContext | None = None,
    timeout_sec: int | None = None,
) -> CommandExecutionResult:
    """Run `verify_cmd` against an ephemeral detached trial-merge scratch worktree."""
    target_sha = sandbox._resolve_target_sha(target_branch)
    head_sha = sandbox.get_head_sha(worktree_path)
    return cast(
        CommandExecutionResult,
        sandbox.run_detached_trial_merge_verify(
            head_sha,
            target_sha,
            target_branch,
            verify_cmd,
            worktree_path=worktree_path,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        ),
    )


@contextmanager
def verification_checkout(
    sandbox: Any,
    head_sha: str,
    *,
    materialize_submodules: bool = True,
) -> Iterator[Path]:
    """Check out only committed inputs, never copying ignored dependencies from Coding."""
    submodule_plan = (
        sandbox._plan_submodules(head_sha)
        if materialize_submodules and sandbox.submodules != SubmoduleMode.NONE
        else []
    )
    scratch_root = sandbox.verify_scratch_root
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch_dir = scratch_root / uuid4().hex
    scratch_dev_ino: tuple[int, int] | None = None
    expected_git_bytes: bytes | None = None

    try:
        with sandbox.repo_locks.git_admin():
            sandbox._run_git(
                ["worktree", "add", "--detach", "--lock", "--", str(scratch_dir), head_sha],
                check=True,
            )
        scratch_st = os.lstat(scratch_dir)
        if not stat.S_ISLNK(scratch_st.st_mode) and stat.S_ISDIR(scratch_st.st_mode):
            scratch_dev_ino = (scratch_st.st_dev, scratch_st.st_ino)
        raw_git, git_ok, git_err = read_bytes_nofollow(scratch_dir / ".git", max_bytes=64 * 1024)
        if git_err is None and git_ok and raw_git is not None:
            expected_git_bytes = raw_git
        if submodule_plan:
            sandbox._assemble_submodules_archive(scratch_dir, head_sha, plan=submodule_plan)
        sandbox._assert_checkout_symlinks_contained(scratch_dir)
        yield scratch_dir
    finally:
        with sandbox.repo_locks.git_admin():
            sandbox._run_git(["worktree", "unlock", "--", str(scratch_dir)], check=False)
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
                and (scratch_dev_ino is None or (fin_st.st_dev, fin_st.st_ino) == scratch_dev_ino)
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
                    proc_rm = sandbox._run_git(
                        ["worktree", "remove", "--force", "--", str(scratch_dir)],
                        check=False,
                    )
                    if proc_rm.returncode != 0 and scratch_dir.exists():
                        _make_scratch_tree_writable(scratch_dir)
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                else:
                    shutil.rmtree(scratch_dir, ignore_errors=True)
            sandbox._run_git(["worktree", "prune"], check=False)
