"""Canonical ForgeCruise enums and shared primitive validation helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

SPEC_ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]{2,8})?-\d{3,}$")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`)."""
    return datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_relative_repo_path(raw: str) -> str:
    """Validate and normalize a repository-relative path or prefix."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise ValueError("Repository path entry cannot be empty")
    if cleaned.startswith("/") or ".." in Path(cleaned).parts:
        raise ValueError(f"Repository path must be relative and must not contain '..': {raw!r}")
    return cleaned


class SpecKind(StrEnum):
    """Semantic classification of a unified Spec contract."""

    FEAT = "feat"
    FIX = "fix"
    REFACTOR = "refactor"
    PERF = "perf"


class DispatchMode(StrEnum):
    """Execution routing preference for a Spec across local and shared workers."""

    LOCAL = "local"
    SHARED = "shared"
    ANY = "any"


class MergeStrategy(StrEnum):
    """Git merge strategy used when landing a Pull Request into its target branch."""

    SQUASH = "squash"
    MERGE = "merge"
    REBASE = "rebase"


class BaseSyncStrategy(StrEnum):
    """Strategy for keeping a Promotion branch validated against target branch drift."""

    TRIAL_MERGE = "trial_merge"
    MERGE_BASE = "merge_base"
    NONE = "none"


class SpecStatus(StrEnum):
    """Lifecycle status persisted in `spec.md` frontmatter."""

    DRAFT = "draft"
    REVIEW_REQUIRED = "review_required"
    READY = "ready"
    ACTIVE = "active"
    NEEDS_HUMAN = "needs_human"
    MERGED = "merged"
    CLOSED = "closed"


class NeedsHumanGate(StrEnum):
    """The four high-leverage human intervention gates."""

    SPEC_REVIEW_REQUIRED = "spec_review_required"
    PATH_BOUNDARY_VIOLATION = "path_boundary_violation"
    CIRCUIT_BREAKER_TRIPPED = "circuit_breaker_tripped"
    AWAITING_PR_APPROVAL = "awaiting_pr_approval"


class HandoffStage(StrEnum):
    """Cross-machine workflow stage recorded in `fc/state` handoff envelopes."""

    DISPATCH = "dispatch"
    HANDOFF = "handoff"
    CONVERGE = "converge"
    DONE = "done"


class HandoffState(StrEnum):
    """Cross-machine execution state recorded in `fc/state` handoff envelopes."""

    CLAIMING = "claiming"
    RUNNING = "running"
    READY_FOR_CONVERGE = "ready_for_converge"
    CONVERGING = "converging"
    NEEDS_HUMAN = "needs_human"
    MERGED = "merged"


class RunStage(StrEnum):
    """Execution loop stage recorded on a `RunRecord`."""

    DISPATCH = "dispatch"
    CONVERGE = "converge"
    FULL = "full"


class RunPhase(StrEnum):
    """Execution state machine phases for an autonomous run."""

    CODING = "coding"
    IN_REVIEW = "in_review"
    AUTO_FIXING = "auto_fixing"
    VERIFYING = "verifying"
    MERGING = "merging"
    NEEDS_HUMAN = "needs_human"
    MERGED = "merged"
    ABORTED = "aborted"

    @property
    def is_transient(self) -> bool:
        """Return True if the phase represents an active in-flight worker execution."""
        return self in {
            RunPhase.CODING,
            RunPhase.IN_REVIEW,
            RunPhase.AUTO_FIXING,
            RunPhase.VERIFYING,
            RunPhase.MERGING,
        }


class FindingSeverity(StrEnum):
    """Independent code review finding severity levels."""

    BLOCKER = "blocker"
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"

    @property
    def blocks_merge(self) -> bool:
        """Return True when finding severity requires Auto-Fix before merge."""
        return self in {FindingSeverity.BLOCKER, FindingSeverity.MAJOR}


class ReviewMode(StrEnum):
    """Execution mode for an independent review round."""

    FULL = "full"
    DELTA_VERIFY = "delta_verify"
    SHARD = "shard"
    SKEPTIC_VERIFY = "skeptic_verify"
    POC_GENERATION = "poc_generation"


class ReviewScopePolicy(StrEnum):
    """Scope policy governing how subsequent review rounds evaluate changes."""

    FROZEN_DELTA = "frozen_delta"
    FULL = "full"


class PocGateMode(StrEnum):
    """Execution mode for the ephemeral sandbox PoC verification gate."""

    OFF = "off"
    CORE_PATHS = "core_paths"
    BLOCKING_ONLY = "blocking_only"


class PocInconclusivePolicy(StrEnum):
    """Policy governing blocking findings whose PoC test result is inconclusive."""

    KEEP_BLOCKING = "keep_blocking"
    DOWNGRADE = "downgrade"


class FindingDisposition(StrEnum):
    """Control-plane disposition tracking for an independent review finding."""

    ACTIVE = "active"
    DOWNGRADED_OUT_OF_SCOPE = "downgraded_out_of_scope"
    REFUTED_BY_VERIFIER = "refuted_by_verifier"
    REFUTED_BY_POC = "refuted_by_poc"
    CONFIRMED_BY_POC = "confirmed_by_poc"


class StepKind(StrEnum):
    """Structured timeline step categories within a Run."""

    CODING = "coding"
    PATH_CHECK = "path_check"
    PR_SYNC = "pr_sync"
    REVIEW = "review"
    AUTOFIX = "autofix"
    VERIFY = "verify"
    MERGE = "merge"
    RECOVERY = "recovery"


class StepStatus(StrEnum):
    """Completion state of an individual timeline step."""

    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class PullRequestState(StrEnum):
    """Normalized Pull Request state across Local and GitHub hosts."""

    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


class CheckStatus(StrEnum):
    """Normalized CI check rollup status on a Pull Request."""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


class LessonStatus(StrEnum):
    """Lifecycle stage of a Git-persisted engineering lesson."""

    CANDIDATE = "candidate"
    ACTIVE = "active"
    ARCHIVED = "archived"


class SuggestionSeverity(StrEnum):
    """Advisory priority of a Harness improvement suggestion."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
