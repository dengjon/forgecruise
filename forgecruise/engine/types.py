"""Shared engine error types, internal DTOs, and formatting/excerpt helpers."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from forgecruise.config import WorkerRole
from forgecruise.harness.evidence import smart_excerpt
from forgecruise.models import (
    CheckStatus,
    CommandExecutionResult,
    HandoffEnvelope,
    Lesson,
    PathBoundaryCheck,
    PullRequestInfo,
    RunRecord,
    SpecContract,
)
from forgecruise.workspace import WorkspaceError

LessonProvider = Callable[[SpecContract], list[Lesson]]

DEFAULT_CLAIM_STALE_AFTER_SEC = 7200


class PathBoundaryViolationError(WorkspaceError):
    """Raised when `handoff_worktree` detects unauthorized or out-of-scope edits."""

    def __init__(self, boundary: PathBoundaryCheck) -> None:
        super().__init__(boundary.reason or "Path boundary violation")
        self.boundary = boundary


@dataclass(frozen=True)
class _DispatchOutcome:
    run: RunRecord
    envelope: HandoffEnvelope | None = None
    pr: PullRequestInfo | None = None
    worktree_path: Path | None = None
    base_sha: str | None = None
    reviewed_head_sha: str | None = None


@dataclass(frozen=True)
class _PendingWorkItem:
    spec: SpecContract
    action: str
    stage: str
    reason: str
    latest_run: RunRecord | None = None
    pr: PullRequestInfo | None = None
    handoff: HandoffEnvelope | None = None
    head_sha: str | None = None


def _step_id() -> str:
    return f"step-{uuid4().hex[:10]}"


def _excerpt(text: str, *, limit: int = 2400) -> str:
    if limit <= 0:
        return ""
    if limit == 2400:
        return smart_excerpt(text, head_chars=600, tail_chars=1800)
    head_chars = min(600, max(limit // 4, 1))
    tail_chars = max(limit - head_chars, 0)
    return smart_excerpt(text, head_chars=head_chars, tail_chars=tail_chars)


_VERIFY_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_VERIFY_TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_VERIFY_HEAD_SHA_RE = re.compile(r"\bhead=[0-9a-fA-F]{7,40}\b")
_VERIFY_ACTIONS_URL_RE = re.compile(r"actions/runs/\d+(?:/job/\d+)?", re.IGNORECASE)
_VERIFY_ACTIONS_RUN_HEADER_RE = re.compile(r"github actions run \d+", re.IGNORECASE)
_VERIFY_TMP_PATH_RE = re.compile(r"(?:/private)?/(?:tmp|var/folders)/[^\s:'\"<>|]+")
_VERIFY_PYTEST_TMP_RE = re.compile(r"pytest-of-[^\s/]+/pytest-\d+")
_VERIFY_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{6,}")
_VERIFY_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min)\b")


def _format_verify_failure(
    cmd_res: CommandExecutionResult,
    refreshed_pr: PullRequestInfo,
    *,
    remote_ci_log: str = "",
) -> str:
    """Assemble local verify_cmd and remote CI failure diagnostics without short-circuiting."""
    sections: list[str] = []
    if not cmd_res.succeeded:
        local_header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
        local_body = cmd_res.combined_output.strip()
        sections.append(f"{local_header}\n{local_body}" if local_body else local_header)

    if refreshed_pr.checks_status == CheckStatus.FAILED:
        head_label = refreshed_pr.head_sha.strip() or "unknown"
        remote_lines = [f"[Remote CI checks failed (PR #{refreshed_pr.number}, head={head_label})]"]
        summary = refreshed_pr.checks_summary.strip()
        if summary:
            remote_lines.append(summary)
        log_text = remote_ci_log.strip()
        if log_text:
            remote_lines.append(log_text)
        sections.append("\n".join(remote_lines))

    if not sections:
        return cmd_res.combined_output.strip() or refreshed_pr.checks_summary.strip()
    return "\n\n".join(sections)


def _format_local_verify_failure(cmd_res: CommandExecutionResult) -> str:
    """Assemble local verify_cmd failure diagnostics before a PR exists."""
    local_header = f"[Local verify_cmd failed (exit={cmd_res.exit_code})]"
    local_body = cmd_res.combined_output.strip()
    return f"{local_header}\n{local_body}" if local_body else local_header


def _normalize_verify_failure_fingerprint(failure_output: str) -> str:
    """Return a deterministic SHA-256 fingerprint stripping volatile timestamps/durations/paths."""
    text = failure_output.strip()
    if not text:
        return ""
    text = _VERIFY_ISO_TS_RE.sub("<ts>", text)
    text = _VERIFY_TIME_RE.sub("<time>", text)
    text = _VERIFY_HEAD_SHA_RE.sub("head=<sha>", text)
    text = _VERIFY_ACTIONS_URL_RE.sub("actions/runs/<id>", text)
    text = _VERIFY_ACTIONS_RUN_HEADER_RE.sub("github actions run <id>", text)
    text = _VERIFY_TMP_PATH_RE.sub("<tmp>", text)
    text = _VERIFY_PYTEST_TMP_RE.sub("<pytest-tmp>", text)
    text = _VERIFY_HEX_ADDR_RE.sub("<addr>", text)
    text = _VERIFY_DURATION_RE.sub("<dur>", text)
    normalized = re.sub(r"\s+", " ", text).strip().lower()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _normalize_worker_role(
    worker_role: WorkerRole | str | None,
    default: WorkerRole,
) -> WorkerRole:
    if worker_role is None:
        return default
    if isinstance(worker_role, WorkerRole):
        return worker_role
    return WorkerRole(worker_role.strip().lower())


def _matches_owner(spec: SpecContract, owner_filter: str | None) -> bool:
    if owner_filter is None or not owner_filter.strip():
        return True
    if spec.owner is None or not spec.owner.strip():
        return False
    return spec.owner.strip().lower() == owner_filter.strip().lower()
