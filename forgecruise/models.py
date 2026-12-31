"""Canonical Pydantic domain models and enums for ForgeCruise."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forgecruise.research.models import DIGEST_RE, ResearchContract, ResearchSeedBinding

SPEC_ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]{2,8})?-\d{3,}$")
LESSON_ID_PATTERN = re.compile(r"^LES-\d{3,}$")

_BROAD_RESEARCH_LESSON_GLOBS: frozenset[str] = frozenset(
    {"**", "*", ".", "./", "/*", "/", "**/*", "*/**"}
)


def is_anchored_non_global_glob(raw_glob: str) -> bool:
    """Return True iff `raw_glob` is a repo-relative anchored non-global path glob.

    Rejects global/unanchored patterns such as `**`, `*`, `.`, `./`, `/*`, `**/*`,
    `*.py`, or paths containing `..` or starting with `/` or `~`.
    """
    raw = raw_glob.strip().replace("\\", "/")
    if not raw or raw in _BROAD_RESEARCH_LESSON_GLOBS:
        return False
    if raw.startswith(("/", "~", "./")) or ".." in Path(raw).parts:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    parts = [part for part in raw.split("/") if part]
    if not parts:
        return False
    first = parts[0]
    return not (first in {".", ".."} or any(ch in first for ch in "*?["))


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


_FORBIDDEN_REFNAME_CHARS = frozenset({"~", "^", ":", "?", "*", "[", "\\"})


def validate_git_branch_name(raw: str, *, field_name: str = "branch") -> str:
    """Validate and strip a Git branch name according to `git check-ref-format` rules."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    if cleaned.startswith("-"):
        raise ValueError(f"{field_name} cannot start with '-': {raw!r}")
    if cleaned == "@":
        raise ValueError(f"{field_name} cannot be '@': {raw!r}")
    if cleaned.startswith("/") or cleaned.endswith("/") or "//" in cleaned:
        raise ValueError(f"{field_name} cannot start/end with '/' or contain '//': {raw!r}")
    if ".." in cleaned or "@{" in cleaned:
        raise ValueError(f"{field_name} cannot contain '..' or '@{{': {raw!r}")
    for ch in cleaned:
        if ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch in _FORBIDDEN_REFNAME_CHARS:
            raise ValueError(f"{field_name} contains invalid Git refname character: {raw!r}")
    for segment in cleaned.split("/"):
        if not segment or segment.startswith(".") or segment.endswith("."):
            raise ValueError(
                f"{field_name} has invalid path component {segment!r} in Git refname: {raw!r}"
            )
        if segment.endswith(".lock"):
            raise ValueError(f"{field_name} component cannot end with '.lock': {raw!r}")
    return cleaned


class ReasoningEffort(StrEnum):
    """Runner-agnostic reasoning effort level for autonomous coding and review stages."""

    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class SpecKind(StrEnum):
    """Semantic classification of a unified Spec contract."""

    FEAT = "feat"
    FIX = "fix"
    REFACTOR = "refactor"
    PERF = "perf"
    SPIKE = "spike"


class DispatchMode(StrEnum):
    """Execution routing preference for a Spec across local and shared workers."""

    LOCAL = "local"
    SHARED = "shared"
    ANY = "any"


class MergeStrategy(StrEnum):
    """Git merge strategy used when landing a Pull Request into its target branch."""

    SQUASH = "squash"
    SQUASH_FF_ONLY = "squash_ff_only"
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
    """The five high-leverage human intervention gates."""

    SPEC_REVIEW_REQUIRED = "spec_review_required"
    PATH_BOUNDARY_VIOLATION = "path_boundary_violation"
    CIRCUIT_BREAKER_TRIPPED = "circuit_breaker_tripped"
    AWAITING_PR_APPROVAL = "awaiting_pr_approval"
    RESEARCH_DECISION_REQUIRED = "research_decision_required"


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
    RESEARCHING = "researching"
    HANDED_OFF = "handed_off"
    NEEDS_HUMAN = "needs_human"
    MERGED = "merged"
    RESEARCH_CLOSED = "research_closed"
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
            RunPhase.RESEARCHING,
        }


class ControlIntentKind(StrEnum):
    """Supported CLI-to-daemon control mutation intents persisted in SQLite WAL."""

    ABORT = "abort"
    RETRY = "retry"
    APPROVE_PR = "approve_pr"
    APPROVE_BOUNDARY = "approve_boundary"
    DRAIN = "drain"
    HOLD = "hold"
    UNHOLD = "unhold"
    SET_VERIFY_PROFILE = "set_verify_profile"
    RESEARCH_DECIDE = "research_decide"
    RESEARCH_CANCEL = "research_cancel"


class AllowedPathsMode(StrEnum):
    """Enforcement mode for Spec `allowed_paths` boundaries."""

    HARD = "hard"
    ADVISORY = "advisory"


class TestIntegrityMode(StrEnum):
    """Governance mode for ordinary test modifications and verification control files."""

    AUDIT = "audit"
    HARD = "hard"
    OFF = "off"


class FileChangeKind(StrEnum):
    """Operation-aware Git change classification for a diffed file."""

    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"


class BoundaryNonWaivableReason(StrEnum):
    """Typed security/integrity boundary failures that can never be human-waived."""

    SPEC_TAMPERED = "spec_tampered"
    SPEC_RESTORE_FAILED = "spec_restore_failed"
    SYMLINK_ESCAPE = "symlink_escape"
    UNSAFE_PATH = "unsafe_path"
    UNSUPPORTED_GIT_ENTRY = "unsupported_git_entry"
    UNCOMMITTED_OR_INCOMPLETE_TREE = "uncommitted_or_incomplete_tree"
    UNTRUSTED_IGNORED_INPUT = "untrusted_ignored_input"
    MISSING_BOUNDARY_EVIDENCE = "missing_boundary_evidence"
    WORKTREE_NOT_RETAINED = "worktree_not_retained"


class ControlIntentStatus(StrEnum):
    """Execution status of a persisted `ControlIntent`."""

    PENDING = "pending"
    APPLIED = "applied"
    FAILED = "failed"


class ControlIntent(BaseModel):
    """Durable CLI-to-daemon control mutation intent persisted in SQLite WAL."""

    model_config = ConfigDict(extra="forbid")

    id: int
    kind: ControlIntentKind
    spec_id: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    status: ControlIntentStatus = Field(default=ControlIntentStatus.PENDING)
    error: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    processed_at: str | None = None
    request_id: str | None = None
    actor: str | None = None

    @field_validator("spec_id")
    @classmethod
    def _normalize_spec_id(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("spec_id cannot be empty")
        return cleaned


class SpecControls(BaseModel):
    """Durable per-Spec orthogonal control state persisted in SQLite (`v8`)."""

    model_config = ConfigDict(extra="forbid")

    spec_id: str = Field(min_length=1)
    held: bool = False
    hold_reason: str | None = None
    held_by: str | None = None
    forced_verify_profile: str | None = None
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("spec_id")
    @classmethod
    def _normalize_spec_id(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("spec_id cannot be empty")
        return cleaned


class FindingDelta(StrEnum):
    """Backend lifecycle delta classification for a review finding across rounds."""

    NEW = "new"
    OPEN = "open"
    RECURRED = "recurred"
    FIXED = "fixed"
    ESCALATED = "escalated"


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

    DISCOVERY = "discovery"
    SKEPTIC_VERIFY = "skeptic_verify"
    # Legacy aliases retained only for backward compatibility with
    # external runners/tests; ForgeCruise's unified review loop dispatches `DISCOVERY`
    # and optional `SKEPTIC_VERIFY` only.
    FULL = "full"
    DELTA_VERIFY = "delta_verify"
    LEDGER_AUDIT = "ledger_audit"
    DELTA_ATTACK = "delta_attack"
    SHARD = "shard"
    FINAL_BLOCKER_AUDIT = "final_blocker_audit"


class FinalAuditStatus(StrEnum):
    """Durable lifecycle state of a run-scoped one-time `FINAL_BLOCKER_AUDIT`."""

    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"


class RunReviewAuditState(BaseModel):
    """Durable run-scoped review audit state persisted in SQLite (`v4`)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    final_audit_status: FinalAuditStatus = Field(default=FinalAuditStatus.NOT_REQUIRED)
    final_audit_head_sha: str | None = None
    final_audit_base_sha: str | None = None
    final_audit_policy_digest: str | None = None
    had_tier1_truncation: bool = False
    reviewed_tree_oids: dict[str, int] = Field(default_factory=dict)
    omitted_tier1_files: list[str] = Field(default_factory=list)
    omitted_tier1_intervals: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)
    claim_revision: int = Field(default=0, ge=0)
    updated_at: str = Field(default_factory=utc_now_iso)

    def matches_certificate(
        self,
        *,
        head_sha: str | None,
        base_sha: str | None,
        policy_digest: str | None,
    ) -> bool:
        """Return True iff `COMPLETED` matches the exact `(head_sha, base_sha, policy_digest)`."""
        return (
            self.final_audit_status == FinalAuditStatus.COMPLETED
            and bool(head_sha)
            and self.final_audit_head_sha == head_sha
            and self.final_audit_base_sha == base_sha
            and self.final_audit_policy_digest == policy_digest
        )


class ReviewCompletionStatus(StrEnum):
    """Explicit tri-state completion status for an independent review execution."""

    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    FAILED = "failed"


class ReviewScopePolicy(StrEnum):
    """Scope policy governing how subsequent review rounds evaluate changes."""

    FROZEN_DELTA = "frozen_delta"
    FULL = "full"


class FindingDisposition(StrEnum):
    """Control-plane disposition tracking for an independent review finding."""

    ACTIVE = "active"
    DOWNGRADED_OUT_OF_SCOPE = "downgraded_out_of_scope"
    REFUTED_BY_VERIFIER = "refuted_by_verifier"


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


class StepOutcomeCode(StrEnum):
    """Canonical machine-readable step outcome codes layered on top of `StepKind`."""

    PASSED = "passed"
    CODING_TIMEOUT = "coding_timeout"
    CODING_INTERRUPTED = "coding_interrupted"
    RUNNER_ERROR = "runner_error"
    BOUNDARY_VIOLATION = "boundary_violation"
    PR_SYNC_ERROR = "pr_sync_error"
    PR_MERGE_CONFLICT = "pr_merge_conflict"
    REVIEW_BLOCKED = "review_blocked"
    REVIEW_INCOMPLETE = "review_incomplete"
    REVIEW_TIMEOUT = "review_timeout"
    REVIEW_RUNNER_ERROR = "review_runner_error"
    REVIEW_INTERRUPTED = "review_interrupted"
    VERIFY_FAILED = "verify_failed"
    VERIFY_TIMEOUT = "verify_timeout"
    VERIFY_TRANSIENT_INFRA = "verify_transient_infra"
    MERGE_CANCELLED = "merge_cancelled"
    MERGE_ERROR = "merge_error"
    INTERRUPTED_RECOVERY = "interrupted_recovery"
    CONFLICT_RESOLVE_ABORTED = "conflict_resolve_aborted"
    CONFLICT_RESOLVE_FAILED = "conflict_resolve_failed"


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
    DEPRECATED = "deprecated"
    ARCHIVED = "archived"


class LessonPriority(StrEnum):
    """Injection priority tier for a Git-persisted engineering lesson."""

    CORE = "core"
    NORMAL = "normal"
    LOW = "low"


class LessonHealthFlag(StrEnum):
    """Read-only diagnostic health flags computed for engineering lessons."""

    GLOB_ZERO_MATCH = "glob_zero_match"
    GLOB_PARTIAL_MISS = "glob_partial_miss"
    HIGH_CODE_CHURN = "high_code_churn"
    DORMANT = "dormant"
    INEFFECTIVE = "ineffective"
    CANDIDATE_STALE = "candidate_stale"
    REVIEW_DUE = "review_due"
    GRADUATION_READY = "graduation_ready"
    DEPRECATED_REBOUND = "deprecated_rebound"
    DEPRECATED_SAFE_TO_ARCHIVE = "deprecated_safe_to_archive"


class SuggestionSeverity(StrEnum):
    """Advisory priority of a Harness improvement suggestion."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SpecFrontmatter(BaseModel):
    """Validated YAML frontmatter block for `specs/active/<ID>-<slug>/spec.md`."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str = Field(min_length=1)
    kind: SpecKind = Field(default=SpecKind.FEAT)
    status: SpecStatus = Field(default=SpecStatus.DRAFT)
    target_branch: str = Field(default="main", min_length=1)
    base_branch: str | None = Field(default=None)
    promote_from: str | None = Field(default=None)
    converted_from_spike_sha: str | None = None
    spike_converted_at: str | None = None
    wait_for_branch_specs: bool = Field(default=True)
    merge_strategy: MergeStrategy | None = Field(default=None)
    integration_review: bool = Field(default=True)
    base_sync_strategy: BaseSyncStrategy = Field(default=BaseSyncStrategy.TRIAL_MERGE)
    depends_on: list[str] = Field(default_factory=list)
    merge_after: list[str] = Field(default_factory=list)
    backport_targets: list[str] = Field(default_factory=list)
    backport_of: str | None = Field(default=None)
    spec_review: bool = Field(default=True)
    spec_approved: bool = Field(default=False)
    allowed_paths: list[str] = Field(default_factory=list)
    authorized_protected_paths: list[str] = Field(default_factory=list)
    verify_cmd: str | None = Field(default=None)
    fast_verify_cmd: str | None = Field(default=None)
    owner: str | None = Field(default=None)
    reviewers: list[str] = Field(default_factory=list)
    dispatch_mode: DispatchMode = Field(default=DispatchMode.ANY)
    coding_timeout_sec: int | None = Field(default=None, ge=30, le=86400)
    review_timeout_sec: int | None = Field(default=None, ge=30, le=86400)
    max_coding_continuations: int | None = Field(default=None, ge=0, le=5)
    coding_model: str | None = Field(default=None)
    coding_effort: ReasoningEffort | None = Field(default=None)
    review_model: str | None = Field(default=None)
    review_effort: ReasoningEffort | None = Field(default=None)
    research: ResearchContract | None = Field(default=None)
    provenance_from: str | None = Field(default=None)
    seed_binding: ResearchSeedBinding | None = Field(default=None)

    @property
    def is_promotion(self) -> bool:
        """Return True when this Spec promotes an integration branch into `target_branch`."""
        return bool(self.promote_from)

    @model_validator(mode="before")
    @classmethod
    def _apply_default_spec_review(cls, data: Any) -> Any:
        if isinstance(data, dict):
            copied = dict(data)
            raw_promote_from = copied.get("promote_from")
            has_promote_from = isinstance(raw_promote_from, str) and bool(raw_promote_from.strip())
            if copied.get("spec_review") is None:
                if has_promote_from:
                    copied["spec_review"] = False
                else:
                    raw_kind = copied.get("kind", SpecKind.FEAT)
                    copied["spec_review"] = str(raw_kind) == SpecKind.FEAT.value
            for list_field in (
                "depends_on",
                "merge_after",
                "backport_targets",
                "allowed_paths",
                "authorized_protected_paths",
                "reviewers",
            ):
                if list_field in copied and copied[list_field] is None:
                    copied[list_field] = []
            if copied.get("dispatch_mode") is None and "dispatch_mode" in copied:
                copied["dispatch_mode"] = DispatchMode.ANY
            if copied.get("wait_for_branch_specs") is None and "wait_for_branch_specs" in copied:
                copied["wait_for_branch_specs"] = True
            if copied.get("integration_review") is None and "integration_review" in copied:
                copied["integration_review"] = True
            if copied.get("base_sync_strategy") is None and "base_sync_strategy" in copied:
                copied["base_sync_strategy"] = BaseSyncStrategy.TRIAL_MERGE
            for effort_field in ("coding_effort", "review_effort"):
                raw_eff = copied.get(effort_field)
                if isinstance(raw_eff, str):
                    stripped_eff = raw_eff.strip().lower()
                    copied[effort_field] = stripped_eff or None
            return copied
        return data

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not SPEC_ID_PATTERN.match(cleaned):
            raise ValueError(
                "Spec ID must match '<PREFIX>[-<SCOPE>]-<NNN>' "
                f"(e.g. 'FEAT-001' or 'FEAT-DS-001'), got {value!r}"
            )
        return cleaned

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Spec title cannot be empty or whitespace")
        return cleaned

    @field_validator("target_branch")
    @classmethod
    def _validate_target_branch(cls, value: str) -> str:
        return validate_git_branch_name(value, field_name="target_branch")

    @field_validator("base_branch", "promote_from")
    @classmethod
    def _validate_optional_branch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        return validate_git_branch_name(cleaned, field_name="branch")

    @field_validator("depends_on")
    @classmethod
    def _validate_depends_on(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not SPEC_ID_PATTERN.match(cleaned):
                raise ValueError(f"Invalid dependency Spec ID: {item!r}")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("merge_after")
    @classmethod
    def _validate_merge_after(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip().upper()
            if not SPEC_ID_PATTERN.match(cleaned):
                raise ValueError(f"Invalid merge_after Spec ID: {item!r}")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("backport_targets")
    @classmethod
    def _validate_backport_targets(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = validate_git_branch_name(item, field_name="backport_targets")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("backport_of", "provenance_from")
    @classmethod
    def _validate_optional_spec_ref(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not cleaned:
            return None
        if not SPEC_ID_PATTERN.match(cleaned):
            raise ValueError(f"Invalid {info.field_name} Spec ID: {value!r}")
        return cleaned

    @field_validator("allowed_paths", "authorized_protected_paths")
    @classmethod
    def _validate_paths(cls, values: list[str]) -> list[str]:
        return [validate_relative_repo_path(item) for item in values]

    @field_validator("verify_cmd", "fast_verify_cmd", "owner", "coding_model", "review_model")
    @classmethod
    def _validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("reviewers")
    @classmethod
    def _validate_reviewers(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(cleaned)
        return normalized

    @model_validator(mode="after")
    def _check_no_self_dependency(self) -> SpecFrontmatter:
        if self.id in self.depends_on:
            raise ValueError(f"Spec {self.id} cannot depend on itself")
        if self.id in self.merge_after:
            raise ValueError(f"Spec {self.id} cannot include itself in merge_after")
        if self.backport_of is not None and self.backport_of == self.id:
            raise ValueError(f"Spec {self.id} cannot set backport_of to itself")
        if self.provenance_from is not None and self.provenance_from == self.id:
            raise ValueError(f"Spec {self.id} cannot set provenance_from to itself")
        if self.research is not None:
            if self.kind != SpecKind.SPIKE:
                raise ValueError(
                    f"Spec {self.id}: 'research' is only allowed when kind is 'spike' "
                    f"(got {self.kind.value!r})"
                )
            if not self.spec_review:
                raise ValueError(f"Spec {self.id}: 'research' requires explicit spec_review: true")
        if self.seed_binding is not None:
            if self.kind == SpecKind.SPIKE:
                raise ValueError(
                    f"Spec {self.id}: 'seed_binding' is only allowed on non-spike delivery Specs"
                )
            if (
                self.provenance_from is None
                or self.provenance_from != self.seed_binding.source_spec_id
            ):
                raise ValueError(
                    f"Spec {self.id}: 'seed_binding' requires provenance_from matching "
                    f"seed_binding.source_spec_id ({self.seed_binding.source_spec_id!r})"
                )
            if not self.allowed_paths:
                raise ValueError(f"Spec {self.id}: 'seed_binding' requires non-empty allowed_paths")
            if not self.spec_review:
                raise ValueError(
                    f"Spec {self.id}: 'seed_binding' requires explicit spec_review: true"
                )
        if self.promote_from is not None:
            if self.seed_binding is not None:
                raise ValueError(
                    f"Spec {self.id}: seed_binding cannot be combined with promote_from"
                )
            if self.kind == SpecKind.SPIKE:
                raise ValueError(
                    f"Spec {self.id}: kind 'spike' cannot be combined with "
                    f"promote_from ({self.promote_from!r})"
                )
            if self.promote_from == self.target_branch:
                raise ValueError(
                    f"Spec {self.id}: promote_from ({self.promote_from!r}) "
                    f"cannot equal target_branch ({self.target_branch!r})"
                )
            if self.base_branch is not None:
                raise ValueError(
                    f"Spec {self.id}: base_branch cannot be set when promote_from is configured"
                )
        if self.base_branch is not None and self.base_branch == self.target_branch:
            raise ValueError(
                f"Spec {self.id}: base_branch ({self.base_branch!r}) "
                f"cannot equal target_branch ({self.target_branch!r})"
            )
        return self

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Omit unset optional ordering/backport keys on pure `SpecFrontmatter` dumps."""
        dumped: dict[str, Any] = super().model_dump(*args, **kwargs)
        if type(self) is SpecFrontmatter:
            if self.converted_from_spike_sha is None:
                dumped.pop("converted_from_spike_sha", None)
            if self.spike_converted_at is None:
                dumped.pop("spike_converted_at", None)
            if not self.merge_after:
                dumped.pop("merge_after", None)
            if not self.backport_targets:
                dumped.pop("backport_targets", None)
            if self.backport_of is None:
                dumped.pop("backport_of", None)
            if self.research is None:
                dumped.pop("research", None)
            if self.provenance_from is None:
                dumped.pop("provenance_from", None)
            if self.seed_binding is None:
                dumped.pop("seed_binding", None)
        return dumped


class SpecContract(SpecFrontmatter):
    """Full parsed Spec contract combining frontmatter, markdown body, and location metadata."""

    slug: str = Field(default="")
    body_markdown: str = Field(default="")
    file_path: str = Field(default="")
    archived: bool = Field(default=False)

    def to_frontmatter(self) -> SpecFrontmatter:
        """Extract pure frontmatter fields for YAML serialization."""
        return SpecFrontmatter(
            id=self.id,
            title=self.title,
            kind=self.kind,
            status=self.status,
            target_branch=self.target_branch,
            base_branch=self.base_branch,
            promote_from=self.promote_from,
            converted_from_spike_sha=self.converted_from_spike_sha,
            spike_converted_at=self.spike_converted_at,
            wait_for_branch_specs=self.wait_for_branch_specs,
            merge_strategy=self.merge_strategy,
            integration_review=self.integration_review,
            base_sync_strategy=self.base_sync_strategy,
            depends_on=list(self.depends_on),
            merge_after=list(self.merge_after),
            backport_targets=list(self.backport_targets),
            backport_of=self.backport_of,
            spec_review=self.spec_review,
            spec_approved=self.spec_approved,
            allowed_paths=list(self.allowed_paths),
            authorized_protected_paths=list(self.authorized_protected_paths),
            verify_cmd=self.verify_cmd,
            fast_verify_cmd=self.fast_verify_cmd,
            owner=self.owner,
            reviewers=list(self.reviewers),
            dispatch_mode=self.dispatch_mode,
            coding_timeout_sec=self.coding_timeout_sec,
            review_timeout_sec=self.review_timeout_sec,
            max_coding_continuations=self.max_coding_continuations,
            coding_model=self.coding_model,
            coding_effort=self.coding_effort,
            review_model=self.review_model,
            review_effort=self.review_effort,
            research=self.research,
            provenance_from=self.provenance_from,
            seed_binding=self.seed_binding,
        )


def compute_spec_sha(spec: SpecContract) -> str:
    """Return a deterministic SHA-256 hex digest over normalized contract frontmatter + body."""
    exclude_keys = {
        key
        for key in (
            "fast_verify_cmd",
            "coding_model",
            "coding_effort",
            "review_model",
            "review_effort",
            "backport_of",
        )
        if getattr(spec, key) is None
    }
    for list_key in ("merge_after", "backport_targets"):
        if not getattr(spec, list_key):
            exclude_keys.add(list_key)
    payload = {
        "frontmatter": spec.to_frontmatter().model_dump(
            mode="json",
            exclude=exclude_keys,
        ),
        "body": spec.body_markdown.replace("\r\n", "\n").strip(),
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class HandoffEnvelope(BaseModel):
    """Platform-agnostic cross-machine coordination record persisted on `fc/state`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "v1"
    project_id: str
    spec_id: str = Field(min_length=1)
    spec_sha: str
    owner: str | None = None
    executor_host: str = Field(min_length=1)
    stage: HandoffStage
    state: HandoffState
    gate: NeedsHumanGate | None = None
    reason: str = ""
    error_excerpt: str = ""
    branch_name: str | None = None

    @field_validator("branch_name")
    @classmethod
    def _branch(cls, value: str | None) -> str | None:
        return validate_git_branch_name(value) if value else None

    pr_number: int | None = None
    pr_url: str | None = None
    head_sha: str | None = None
    reviewed_head_sha: str | None = None
    conversion_approval: str | None = None
    review_profile: str | None = None
    verify_profile: str | None = None
    dispatch_rounds: int = Field(default=0, ge=0)
    coding_ms: int = Field(default=0, ge=0)
    local_review_ms: int = Field(default=0, ge=0)
    lessons_used: list[str] = Field(default_factory=list)
    ade_provider: str | None = None
    ade_workspace_ref: str | None = None
    ade_session_ref: str | None = None
    updated_at: str = Field(default_factory=utc_now_iso)

    @field_validator("spec_id")
    @classmethod
    def _normalize_spec_id(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("spec_id cannot be empty")
        return cleaned

    @field_validator("executor_host")
    @classmethod
    def _strip_executor_host(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("executor_host cannot be empty")
        return cleaned

    @field_validator(
        "owner",
        "branch_name",
        "pr_url",
        "head_sha",
        "reviewed_head_sha",
        "review_profile",
        "verify_profile",
        "ade_provider",
        "ade_workspace_ref",
        "ade_session_ref",
    )
    @classmethod
    def _strip_optional_fields(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ChangedFileStatus(BaseModel):
    """Operation-aware status classification for one changed repository path."""

    model_config = ConfigDict(extra="forbid")

    path: str
    change_kind: FileChangeKind


class DiffBudgetStats(BaseModel):
    """Aggregate diff size telemetry compared against configured advisory warning thresholds."""

    model_config = ConfigDict(extra="forbid")

    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    binary_files: int = 0
    exceeds_budget: bool = False
    max_files_warning: int = 25
    max_lines_warning: int = 1200


class ApprovedPathBlob(BaseModel):
    """Content-addressed literal file snapshot binding a human boundary grant to exact Git blobs."""

    model_config = ConfigDict(extra="forbid")

    path: str
    base_blob_oid: str | None = None
    base_mode: str | None = None
    head_blob_oid: str | None = None
    head_mode: str | None = None


class BoundaryApprovalGrant(BaseModel):
    """Human boundary waiver pinned to exact commits, spec/policy digests, and literal blob OIDs."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    base_sha: str
    head_sha: str
    spec_sha: str
    policy_digest: str
    approved_at: str = Field(default_factory=utc_now_iso)
    approved_entries: list[ApprovedPathBlob] = Field(default_factory=list)


class BoundaryPauseSummary(BaseModel):
    """Bounded read-only summary of an active Gate #2 boundary pause projected on `SpecView`."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    head_sha: str | None = None
    executor_host: str | None = None
    remote_owned: bool = False
    waivable: bool
    nonwaivable_reasons: list[BoundaryNonWaivableReason] = Field(default_factory=list)
    offending_paths: list[str] = Field(default_factory=list)
    offending_count: int = 0
    has_active_approval: bool = False
    pause_digest: str | None = None


class ResearchDecisionSummary(BaseModel):
    """Bounded read-only research attempt & Gate #5 summary projected on `SpecView`."""

    model_config = ConfigDict(extra="forbid")

    attempt_id: str
    run_id: str
    mode: Literal["A", "B", "C"] | None = None
    backend: str
    substate: str
    trials_count: int = Field(default=0, ge=0)
    kept_count: int = Field(default=0, ge=0)
    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"] | None = None
    reusable_patch: bool = False
    active_revision: int = Field(default=0, ge=0)
    budget_utilization_ratio: float | None = Field(default=None, ge=0.0)
    has_vetoes: bool = False
    admissible_actions: list[str] = Field(default_factory=list)
    suggested_preview_cli: str | None = None


class ResearchContractSummary(BaseModel):
    """Redacted plain-language summary of a research SPIKE contract."""

    model_config = ConfigDict(extra="forbid")

    question: str
    backend: str
    mode: Literal["A", "B", "C"]
    stage_two: Literal["none", "external_attestation_required"] = "none"
    decision_blocked: str | None = None
    metric_name: str | None = None
    unit: str | None = None
    direction: Literal["maximize", "minimize"] | None = None
    min_effect: float | None = None
    baseline_h0: str | None = None
    intervention_h1: str | None = None
    falsifier: str | None = None


class ResearchTrialSummary(BaseModel):
    """Bounded read-only trial trajectory entry for a research attempt."""

    model_config = ConfigDict(extra="forbid")

    trial_id: str
    parent_trial_id: str | None = None
    seq: int = Field(ge=0)
    state: str
    claimed_score: float | None = None
    seed: int | None = None
    candidate_sha: str | None = None
    recorded_at: str | None = None


class ResearchReplaySummary(BaseModel):
    """Observed independent confirmation-replay metrics vs claimed candidate score."""

    model_config = ConfigDict(extra="forbid")

    metric_name: str | None = None
    unit: str | None = None
    direction: str | None = None
    baseline_mean: float | None = None
    candidate_mean: float | None = None
    effect: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    baseline_invocations: int = Field(default=0, ge=0)
    candidate_invocations: int = Field(default=0, ge=0)
    best_claimed_score: float | None = None
    critical_slice_regressions: list[str] = Field(default_factory=list)
    falsifiers_triggered: list[str] = Field(default_factory=list)


class ResearchAuditSummary(BaseModel):
    """Deterministic anti-cheat vetoes plus 0-Lessons Evidence Auditor & Skeptic notes."""

    model_config = ConfigDict(extra="forbid")

    finding: Literal["framed", "supported", "falsified", "inconclusive", "invalid"] | None = None
    rationale: str = ""
    reusable_patch: bool = False
    bundle_sha: str | None = None
    audit_sha: str | None = None
    auditor_report_sha: str | None = None
    skeptic_report_sha: str | None = None
    evidence_audit_complete: bool | None = None
    promote_blocked_by_stage_two: bool = False
    deterministic_vetoes: list[str] = Field(default_factory=list)
    auditor_summary: str | None = None
    auditor_verdict: str | None = None
    auditor_findings_count: int = Field(default=0, ge=0)
    skeptic_summary: str | None = None
    skeptic_agrees: bool | None = None
    skeptic_downgrade: str | None = None
    skeptic_challenges_count: int = Field(default=0, ge=0)
    outcome_tag: str | None = None
    admissible_actions: list[str] = Field(default_factory=list)


class ResearchBudgetDimensionSummary(BaseModel):
    """Multi-dimensional resource budget totals for a research attempt."""

    model_config = ConfigDict(extra="forbid")

    wall_seconds: int = Field(default=0, ge=0)
    cpu_seconds: int = Field(default=0, ge=0)
    gpu_seconds: int = Field(default=0, ge=0)
    tokens: int = Field(default=0, ge=0)
    trials: int = Field(default=0, ge=0)
    parallelism: int = Field(default=0, ge=0)
    output_bytes: int = Field(default=0, ge=0)


class ResearchBudgetLedgerSummary(BaseModel):
    """Reserved vs settled budget ledger accounting for one research attempt."""

    model_config = ConfigDict(extra="forbid")

    reserved: ResearchBudgetDimensionSummary = Field(default_factory=ResearchBudgetDimensionSummary)
    settled: ResearchBudgetDimensionSummary = Field(default_factory=ResearchBudgetDimensionSummary)
    peak_parallelism: int = Field(default=0, ge=0)
    retained_allocations_count: int = Field(default=0, ge=0)
    unknown_allocations_count: int = Field(default=0, ge=0)
    utilization_ratio: float | None = Field(default=None, ge=0.0)
    entries_count: int = Field(default=0, ge=0)


class ResearchDecisionRecord(BaseModel):
    """Immutable human synthesis decision entry from `research_decisions`."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    decision_sha: str
    action: str
    target_kind: str | None = None
    actor: str | None = None
    reason: str = ""
    status: str
    created_at: str
    applied_at: str | None = None


class ResearchDetailResponse(BaseModel):
    """Attempt-scoped read-only research detail served by `/api/specs/{spec_id}/research`."""

    model_config = ConfigDict(extra="forbid")

    project_id: str | None = None
    spec_id: str
    title: str
    run_id: str
    attempt_id: str
    epoch: int = Field(ge=1)
    backend: str
    substate: str
    run_phase: RunPhase | None = None
    needs_human_gate: NeedsHumanGate | None = None
    active_revision: int = Field(default=0, ge=0)
    base_oid: str
    policy_sha: str
    request_sha: str | None = None
    deadline_at: str | None = None
    created_at: str
    updated_at: str
    contract_summary: ResearchContractSummary | None = None
    trials: list[ResearchTrialSummary] = Field(default_factory=list)
    trials_total: int = Field(default=0, ge=0)
    trials_truncated: bool = False
    kept_count: int = Field(default=0, ge=0)
    observed_replay_summary: ResearchReplaySummary | None = None
    audit_summary: ResearchAuditSummary | None = None
    budget_ledger_summary: ResearchBudgetLedgerSummary | None = None
    decision_history: list[ResearchDecisionRecord] = Field(default_factory=list)
    report_excerpt: str = ""
    suggested_preview_cli: str | None = None
    suggested_decide_cli: str | None = None
    available_attempts: list[str] = Field(default_factory=list)


class ResearchPortfolioSummary(BaseModel):
    """Honest, non-gamed portfolio summary for research SPIKEs on `HarnessSnapshot`."""

    model_config = ConfigDict(extra="forbid")

    total_attempts: int = Field(default=0, ge=0)
    audited_decisions_count: int = Field(default=0, ge=0)
    claimed_wins_count: int = Field(default=0, ge=0)
    independently_confirmed_count: int = Field(default=0, ge=0)
    invalid_veto_count: int = Field(default=0, ge=0)
    falsified_count: int = Field(default=0, ge=0)
    inconclusive_count: int = Field(default=0, ge=0)
    budget_discrepancy_count: int = Field(default=0, ge=0)
    active_research_lessons_count: int = Field(default=0, ge=0)
    research_lesson_reversal_count: int = Field(default=0, ge=0)


class SpecView(SpecContract):
    """Enriched read-only Spec projection served to the CLI and Web Console."""

    project_id: str | None = None
    dependents: list[str] = Field(default_factory=list)
    unmet_dependencies: list[str] = Field(default_factory=list)
    pending_merge_after: list[str] = Field(default_factory=list)
    active_gate: NeedsHumanGate | None = None
    gate_reason: str = ""
    suggested_cli: str | None = None
    latest_run_id: str | None = None
    latest_run_phase: RunPhase | None = None
    autofix_round: int = 0
    pr_number: int | None = None
    pr_url: str | None = None
    updated_at: str | None = None
    runs_count: int = 0
    latest_run_started_at: str | None = None
    branch_member_ids: list[str] = Field(default_factory=list)
    branch_merged_count: int = 0
    branch_total_count: int = 0
    pending_branch_specs: list[str] = Field(default_factory=list)
    promotion_spec_id: str | None = None
    landed_on_default_branch: bool = False
    handoff_stage: HandoffStage | None = None
    handoff_state: HandoffState | None = None
    executor_host: str | None = None
    dispatch_error_excerpt: str | None = None
    handoff: HandoffEnvelope | None = None
    is_live: bool = Field(default_factory=lambda: False)
    needs_you: bool = Field(default_factory=lambda: False)
    project_default_branch: str | None = None
    boundary_pause: BoundaryPauseSummary | None = None
    held: bool = Field(default_factory=lambda: False)
    hold_reason: str | None = None
    held_by: str | None = None
    forced_verify_profile: str | None = None
    research_summary: ResearchDecisionSummary | None = None


class PendingBackport(BaseModel):
    """Read-only pending backport record computed from merged Git Spec contracts."""

    model_config = ConfigDict(extra="forbid")

    source_spec_id: str
    source_title: str
    source_kind: SpecKind
    source_branch: str
    target_branch: str
    in_progress_spec_ids: list[str] = Field(default_factory=list)


class PathBoundaryCheck(BaseModel):
    """Control-plane path boundary evaluation against `allowed_paths` and `protected_paths`."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    changed_files: list[str] = Field(default_factory=list)
    unauthorized_protected: list[str] = Field(default_factory=list)
    outside_allowed: list[str] = Field(default_factory=list)
    reason: str = ""
    file_statuses: list[ChangedFileStatus] = Field(default_factory=list)
    advisory_outside_allowed: list[str] = Field(default_factory=list)
    added_test_files: list[str] = Field(default_factory=list)
    modified_or_deleted_test_files: list[str] = Field(default_factory=list)
    verification_control_files: list[str] = Field(default_factory=list)
    diff_stats: DiffBudgetStats = Field(default_factory=DiffBudgetStats)
    nonwaivable_reasons: list[BoundaryNonWaivableReason] = Field(default_factory=list)
    waivable: bool = False
    audited_by_review: bool = False

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_dot_typo_roots(cls, data: Any) -> Any:
        if isinstance(data, dict) and "dot_typo_roots" in data:
            copied = dict(data)
            copied.pop("dot_typo_roots", None)
            return copied
        return data

    @model_validator(mode="after")
    def _compute_waivable(self) -> PathBoundaryCheck:
        self.waivable = bool(
            (not self.passed)
            and (not self.nonwaivable_reasons)
            and (self.unauthorized_protected or self.outside_allowed)
        )
        return self


class CommandExecutionResult(BaseModel):
    """Deterministic subprocess outcome captured by the control plane."""

    model_config = ConfigDict(extra="forbid")

    command: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0

    @property
    def succeeded(self) -> bool:
        """Return True when exit code is 0."""
        return self.exit_code == 0

    @property
    def combined_output(self) -> str:
        """Return combined stdout and stderr trimmed for diagnostics."""
        parts = [part.strip() for part in (self.stdout, self.stderr) if part.strip()]
        return "\n".join(parts)


class CodeAnchor(BaseModel):
    """Pinned code reference verified deterministically by the control plane."""

    model_config = ConfigDict(extra="forbid")

    side: Literal["head", "prev"]
    file_path: str = Field(min_length=1)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    quote: str = Field(min_length=1)

    @field_validator("file_path")
    @classmethod
    def _validate_anchor_path(cls, value: str) -> str:
        return validate_relative_repo_path(value)

    @field_validator("quote")
    @classmethod
    def _validate_anchor_quote(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("CodeAnchor quote cannot be blank")
        return value

    @model_validator(mode="after")
    def _validate_line_order(self) -> CodeAnchor:
        if self.end_line < self.start_line:
            raise ValueError(
                f"CodeAnchor end_line ({self.end_line}) must be >= start_line ({self.start_line})"
            )
        return self


class LedgerResolutionVerdict(BaseModel):
    """Structured closure verdict emitted by `LEDGER_AUDIT` for one frozen ledger finding."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1)
    status: Literal["resolved", "unresolved"]
    rationale: str = Field(default="")
    anchors: list[CodeAnchor] = Field(default_factory=list)
    still_blocking_detail: str | None = None

    @field_validator("finding_id")
    @classmethod
    def _strip_finding_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("finding_id cannot be empty")
        return cleaned


class ReviewFinding(BaseModel):
    """Structured finding emitted by the Independent Reviewer."""

    model_config = ConfigDict(extra="forbid")

    id: str
    run_id: str
    project_id: str | None = None
    round_num: int = Field(ge=0)
    severity: FindingSeverity
    category: str = Field(default="correctness", min_length=1)
    file_path: str | None = None
    line: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=1)
    detail: str = Field(default="")
    evidence_trace: str = Field(default="")
    spec_clause: str | None = None
    origin_finding_id: str | None = None
    changed_anchor: CodeAnchor | None = None
    impact_anchor: CodeAnchor | None = None
    original_severity: FindingSeverity | None = None
    disposition: FindingDisposition = Field(default=FindingDisposition.ACTIVE)
    disposition_reason: str = Field(default="")
    delta: FindingDelta | None = None
    previous_severity: FindingSeverity | None = None


class TimelineStep(BaseModel):
    """Ordered execution step within a Run's multi-round timeline."""

    model_config = ConfigDict(extra="forbid")

    id: str
    run_id: str
    seq: int = Field(default_factory=lambda: 0, ge=0)
    round_num: int = Field(default=0, ge=0)
    kind: StepKind
    status: StepStatus
    summary: str
    duration_ms: int = Field(default=0, ge=0)
    output_excerpt: str = ""
    diff_excerpt: str = ""
    lessons_injected: list[str] = Field(default_factory=list)
    started_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None
    outcome_code: str | None = None
    continuation_index: int | None = Field(default=None, ge=0)
    local_exit_code: int | None = None
    remote_checks_status: CheckStatus | None = None
    duration_measured: bool = Field(default_factory=lambda: True)


class RunRecord(BaseModel):
    """Durable runtime summary for a Spec execution attempt."""

    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str | None = None
    spec_id: str
    phase: RunPhase
    stage: RunStage = Field(default=RunStage.FULL)
    branch_name: str
    target_branch: str
    worktree_path: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    autofix_round: int = Field(default=0, ge=0)
    max_autofix_rounds: int = Field(default=2, ge=0)
    pr_number: int | None = None
    pr_url: str | None = None
    pr_approved: bool = False
    merge_sha: str | None = None
    needs_human_gate: NeedsHumanGate | None = None
    status_reason: str = ""
    suggested_cli: str | None = None
    executor_host: str | None = None
    ade_provider: str | None = None
    ade_workspace_ref: str | None = None
    coding_session_ref: str | None = None
    lessons_used: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    coding_ms: int = Field(default=0, ge=0)
    review_ms: int = Field(default=0, ge=0)
    autofix_ms: int = Field(default=0, ge=0)
    verify_ms: int = Field(default=0, ge=0)
    had_human_intervention: bool = Field(default_factory=lambda: False)
    boundary_check: PathBoundaryCheck | None = None
    boundary_approval: BoundaryApprovalGrant | None = None
    pause_revision: int = Field(default_factory=lambda: 0)
    lease_expires_at: str | None = None
    lease_owner_pid: int | None = None
    started_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None

    @property
    def is_live(self) -> bool:
        """Return True when this run is in an active transient execution phase."""
        return self.phase.is_transient


def compute_boundary_pause_digest(run: RunRecord | None) -> str | None:
    """Compute canonical `sha256:<64-hex>` digest over full unredacted Gate #2 pause evidence.

    Derived directly from SQLite `run.boundary_check` (never from the truncated 20-item display
    projection). Returns `None` when the run is not paused at a waivable Gate #2 violation or
    lacks complete `(id, pause_revision, base_sha, head_sha, offending_paths)` evidence.
    Works identically for both pre-PR and post-PR Gate #2 pauses.
    """
    if run is None:
        return None
    if (
        run.phase != RunPhase.NEEDS_HUMAN
        or run.needs_human_gate != NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    ):
        return None
    bc = run.boundary_check
    if bc is None or bc.passed or not bc.waivable or bool(bc.nonwaivable_reasons):
        return None
    base_sha = (run.base_sha or "").strip().lower()
    head_sha = (run.head_sha or "").strip().lower()
    if not run.id or not base_sha or not head_sha:
        return None
    all_offending = sorted({*bc.unauthorized_protected, *bc.outside_allowed})
    if not all_offending:
        return None
    payload = {
        "run_id": run.id,
        "pause_revision": int(run.pause_revision),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "offending_paths": all_offending,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


class RunDetail(RunRecord):
    """Full Run view including ordered timeline steps and review findings."""

    steps: list[TimelineStep] = Field(default_factory=list)
    findings: list[ReviewFinding] = Field(default_factory=list)


class RuntimeEvent(BaseModel):
    """Monotonic event ledger entry streamed over `/api/events` SSE."""

    model_config = ConfigDict(extra="forbid")

    id: int
    project_id: str | None = None
    event_type: str
    spec_id: str | None = None
    run_id: str | None = None
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class PullRequestInfo(BaseModel):
    """Normalized Pull Request snapshot returned by `GitHostAdapter`."""

    model_config = ConfigDict(extra="forbid")

    number: int
    url: str
    branch_name: str
    target_branch: str
    head_sha: str
    merge_sha: str | None = None
    state: PullRequestState = PullRequestState.OPEN
    approved: bool = False
    approval_time_floor: datetime | None = None
    checks_status: CheckStatus = CheckStatus.PASSED
    checks_summary: str = ""
    mergeable: bool = True


def _default_lesson_priority() -> LessonPriority:
    return LessonPriority.NORMAL


class Lesson(BaseModel):
    """Git-persisted engineering lesson stored in `specs/lessons/<LES-ID>.yaml`."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^LES-\d{3,}$")
    project_id: str | None = None
    title: str = Field(min_length=1)
    status: LessonStatus = LessonStatus.CANDIDATE
    applies_to_kinds: list[SpecKind] = Field(
        default_factory=lambda: [
            SpecKind.FEAT,
            SpecKind.FIX,
            SpecKind.REFACTOR,
            SpecKind.PERF,
        ]
    )
    path_globs: list[str] = Field(default_factory=lambda: ["**"])
    cue: str = Field(min_length=1)
    guidance: str = Field(min_length=1)
    counterexample: str = Field(default="")
    source_run_id: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    priority: LessonPriority = Field(default_factory=_default_lesson_priority)
    target_categories: list[str] = Field(default_factory=list)
    target_cluster_keys: list[str] = Field(default_factory=list)
    proposed_replaces: list[str] = Field(default_factory=list)
    superseded_by: str | None = None
    promotion_target: str | None = None
    updated_at: str | None = None
    deprecated_at: str | None = None
    last_validated_at: str | None = None
    review_after_days: int | None = Field(default=None, ge=1, le=3650)
    provenance_spec_id: str | None = None
    provenance_audit_sha: str | None = None
    applicability_condition: str | None = Field(default=None, max_length=512)

    @model_validator(mode="before")
    @classmethod
    def _normalize_optional_lesson_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        copied = dict(data)
        if "priority" in copied:
            raw_priority = copied["priority"]
            if raw_priority is None:
                copied["priority"] = LessonPriority.NORMAL
            elif isinstance(raw_priority, str):
                copied["priority"] = raw_priority.strip().lower()
        for list_field in ("target_categories", "target_cluster_keys", "proposed_replaces"):
            if list_field in copied and copied[list_field] is None:
                copied[list_field] = []
        return copied

    @field_validator("target_categories")
    @classmethod
    def _normalize_target_categories(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip().lower()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            normalized.append(cleaned)
        return normalized

    @field_validator("target_cluster_keys")
    @classmethod
    def _normalize_target_cluster_keys(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            normalized.append(cleaned)
        return normalized

    @field_validator("proposed_replaces")
    @classmethod
    def _validate_proposed_replaces(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip().upper()
            if not LESSON_ID_PATTERN.match(cleaned):
                raise ValueError(f"Invalid Lesson ID in proposed_replaces: {item!r}")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("superseded_by")
    @classmethod
    def _validate_superseded_by(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not cleaned:
            return None
        if not LESSON_ID_PATTERN.match(cleaned):
            raise ValueError(f"Invalid Lesson ID in superseded_by: {value!r}")
        return cleaned

    @field_validator("promotion_target")
    @classmethod
    def _validate_promotion_target(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("promotion_target cannot be empty or whitespace-only")
        return cleaned

    @field_validator("updated_at", "deprecated_at", "last_validated_at")
    @classmethod
    def _strip_optional_timestamps(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("provenance_spec_id")
    @classmethod
    def _validate_provenance_spec_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().upper()
        if not cleaned or not SPEC_ID_PATTERN.match(cleaned):
            raise ValueError(
                f"Invalid provenance_spec_id: {value!r}; expected '<PREFIX>[-<SCOPE>]-<NNN>'."
            )
        return cleaned

    @field_validator("provenance_audit_sha")
    @classmethod
    def _validate_provenance_audit_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not DIGEST_RE.fullmatch(cleaned):
            raise ValueError(
                f"Invalid provenance_audit_sha: {value!r}; expected 64-char lowercase SHA-256 hex."
            )
        return cleaned

    @field_validator("applicability_condition")
    @classmethod
    def _validate_applicability_condition(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value:
            raise ValueError("applicability_condition cannot contain NUL bytes")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("applicability_condition cannot be empty or whitespace-only")
        return cleaned

    @model_validator(mode="after")
    def _validate_no_self_lineage(self) -> Lesson:
        if self.id in self.proposed_replaces:
            raise ValueError(f"Lesson {self.id} cannot include itself in proposed_replaces")
        if self.superseded_by is not None and self.superseded_by == self.id:
            raise ValueError(f"Lesson {self.id} cannot set superseded_by to itself")
        prov_fields = (
            self.provenance_spec_id,
            self.provenance_audit_sha,
            self.applicability_condition,
        )
        if any(field is not None for field in prov_fields):
            if not all(field is not None for field in prov_fields):
                raise ValueError(
                    f"Lesson {self.id}: research provenance fields (provenance_spec_id, "
                    "provenance_audit_sha, applicability_condition) must be set all-or-none"
                )
            if self.review_after_days is None or self.review_after_days < 1:
                raise ValueError(
                    f"Lesson {self.id}: research-derived lessons require positive review_after_days"
                )
            if not self.path_globs or not all(
                is_anchored_non_global_glob(glob) for glob in self.path_globs
            ):
                raise ValueError(
                    f"Lesson {self.id}: research-derived lessons require non-empty anchored "
                    "non-global path_globs (rejecting **, *, ., ./, /*)"
                )
        return self


class LessonHealthSummary(BaseModel):
    """Pure read-only lifecycle and effectiveness health summary for a single Lesson."""

    model_config = ConfigDict(extra="forbid")

    lesson_id: str
    project_id: str | None = None
    status: LessonStatus
    attribution_mode: Literal["anchored", "unanchored"]
    evidence_scope: Literal["project", "owner_filtered", "unavailable"]
    inject_runs_count: int = 0
    reviewed_inject_runs_count: int = 0
    reviewed_without_recurrence_count: int | None = None
    recurrence_runs_count: int | None = None
    recurrence_rate: float | None = None
    post_deprecate_runs_count: int = 0
    post_deprecate_recurrences: int | None = None
    last_injected_at: str | None = None
    prompt_bytes: int = 0
    matched_files_count: int | None = None
    unmatched_globs: list[str] = Field(default_factory=list)
    churn_commits: int | None = None
    flags: list[LessonHealthFlag] = Field(default_factory=list)


class CodingRequest(BaseModel):
    """Input envelope for `AgentRunner.run_coding` (initial coding and Auto-Fix rounds)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    spec: SpecContract
    worktree_path: Path
    base_sha: str
    head_sha: str | None = Field(default=None)
    round_num: int = Field(default=0, ge=0)
    is_autofix: bool = False
    prior_findings: list[ReviewFinding] = Field(default_factory=list)
    verify_failure_output: str = ""
    verify_cmd: str | None = Field(default=None)
    fast_verify_cmd: str | None = Field(default=None)
    verify_log_path: Path | None = Field(default=None)
    session_ref: str | None = None
    timeout_sec: int | None = Field(default=None, ge=30, le=86400)
    continuation_attempt: int = Field(default=0, ge=0)
    continuation_context: str = Field(default="")
    model: str | None = Field(default=None)
    effort: ReasoningEffort | None = Field(default=None)
    allowed_paths_mode: AllowedPathsMode = Field(default=AllowedPathsMode.HARD)
    protected_paths: list[str] = Field(default_factory=list)
    drift_context: str = Field(default="")


class CodingResult(BaseModel):
    """Result envelope returned by `AgentRunner.run_coding`."""

    model_config = ConfigDict(extra="forbid")

    summary: str
    output_log: str = ""
    duration_ms: int = Field(default=0, ge=0)
    session_ref: str | None = None


class DiffManifestEntry(BaseModel):
    """Pinned hook-disabled Git diff inventory entry for a single changed path."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    change_kind: str = Field(min_length=1)
    old_mode: str = Field(default="000000")
    new_mode: str = Field(default="000000")
    byte_size: int = Field(default=0, ge=0)
    is_binary: bool = Field(default=False)
    added_lines: int | None = Field(default=None, ge=0)
    deleted_lines: int | None = Field(default=None, ge=0)


class EffectiveRunnerIdentity(BaseModel):
    """Canonical resolved `(runner_kind, requested_model, identity_certainty, source)`."""

    model_config = ConfigDict(extra="forbid")

    runner_kind: str = Field(min_length=1)
    requested_model: str | None = None
    identity_certainty: Literal["known", "unknown"] = "unknown"
    source: str = Field(default="default", min_length=1)


class SkepticBatchSummary(BaseModel):
    """Per-binding Judge/Skeptic batch execution telemetry."""

    model_config = ConfigDict(extra="forbid")

    verifier_identity: EffectiveRunnerIdentity
    relation: (
        Literal[
            "same_model",
            "heterogeneous_model",
            "heterogeneous_runner",
            "unknown_default",
        ]
        | None
    ) = None
    submitted_finding_ids: list[str] = Field(default_factory=list)
    completed: bool = False
    unchanged_confirmed_count: int = Field(default=0, ge=0)
    severity_reduced_count: int = Field(default=0, ge=0)
    refuted_count: int = Field(default=0, ge=0)
    unadjudicated_count: int = Field(default=0, ge=0)
    error: str | None = None


class SkepticExecutionSummary(BaseModel):
    """Structured telemetry capturing whether Skeptic verification ran or was skipped."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "off", "blocking_only", "all"]
    invoked: bool = False
    completed: bool = False
    candidate_count: int = Field(default=0, ge=0)
    confirmed_count: int = Field(default=0, ge=0)
    refuted_count: int = Field(default=0, ge=0)
    unchanged_confirmed_count: int = Field(default=0, ge=0)
    severity_reduced_count: int = Field(default=0, ge=0)
    unadjudicated_count: int = Field(default=0, ge=0)
    skip_reason: str | None = None
    relation: (
        Literal[
            "same_model",
            "heterogeneous_model",
            "heterogeneous_runner",
            "unknown_default",
        ]
        | None
    ) = None
    reviewer_identity: EffectiveRunnerIdentity | None = None
    verifier_identity: EffectiveRunnerIdentity | None = None
    batches: list[SkepticBatchSummary] = Field(default_factory=list)
    unadjudicated_finding_ids: list[str] = Field(default_factory=list)
    unadjudicated_reasons: dict[str, str] = Field(default_factory=dict)
    verdict_rationales: dict[str, str] = Field(default_factory=dict)


class FindingVerificationVerdict(BaseModel):
    """Structured verdict emitted by the independent Skeptic Verifier for one finding."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str = Field(min_length=1)
    confirmed: bool
    adjusted_severity: FindingSeverity | None = None
    rationale: str = Field(default="")


class ReviewRequest(BaseModel):
    """Epistemically isolated input envelope for `AgentRunner.run_review` (zero lessons)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    spec: SpecContract
    worktree_path: Path
    base_sha: str
    head_sha: str
    round_num: int = Field(default=0, ge=0)
    diff_text: str = Field(default="")
    changed_files: list[str] = Field(default_factory=list)
    diff_manifest: list[DiffManifestEntry] = Field(default_factory=list)
    delta_diff_manifest: list[DiffManifestEntry] = Field(default_factory=list)
    include_working_tree: bool = Field(default=False)
    untracked_files: list[str] = Field(default_factory=list)
    target_branch: str | None = Field(default=None)
    review_mode: ReviewMode = Field(default=ReviewMode.DISCOVERY)
    scoped_followup: bool = Field(default=False)
    stage: str | None = Field(default=None)
    prev_head_sha: str | None = None
    delta_diff_text: str = Field(default="")
    delta_changed_files: list[str] = Field(default_factory=list)
    prior_findings: list[ReviewFinding] = Field(default_factory=list)
    omitted_tier1_files: list[str] = Field(default_factory=list)
    timeout_sec: int | None = Field(default=None, ge=30, le=86400)
    model: str | None = Field(default=None)
    effort: ReasoningEffort | None = Field(default=None)
    boundary_check: PathBoundaryCheck | None = Field(default=None)
    test_integrity_mode: TestIntegrityMode = Field(default=TestIntegrityMode.AUDIT)


class ReviewResult(BaseModel):
    """Independent review verdict and structured findings."""

    model_config = ConfigDict(extra="forbid")

    summary: str
    findings: list[ReviewFinding] = Field(default_factory=list)
    resolved_finding_ids: list[str] = Field(default_factory=list)
    verdicts: list[FindingVerificationVerdict] = Field(default_factory=list)
    ledger_resolutions: list[LedgerResolutionVerdict] = Field(default_factory=list)
    completion_status: ReviewCompletionStatus = Field(default=ReviewCompletionStatus.COMPLETE)
    incomplete_reason: str | None = None
    output_log: str = ""
    duration_ms: int = Field(default=0, ge=0)
    wall_duration_ms: int | None = Field(default=None, ge=0)
    diff_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    tier1_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    truncated_bytes: int = Field(default=0, ge=0)
    tier1_truncated_bytes: int = Field(default=0, ge=0)
    truncated_files: list[str] = Field(default_factory=list)
    omitted_tier1_intervals: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)
    skeptic_summary: SkepticExecutionSummary | None = None
    session_ref: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _propagate_parsed_resolved_finding_ids(cls, data: Any) -> Any:
        """Preserve `resolved_finding_ids` parsed by `findings_from_structured` into the result."""
        if isinstance(data, dict) and "resolved_finding_ids" not in data:
            raw_findings = data.get("findings")
            parsed_ids = getattr(raw_findings, "resolved_finding_ids", None)
            if parsed_ids is not None:
                copied = dict(data)
                copied["resolved_finding_ids"] = list(parsed_ids)
                return copied
        return data

    @property
    def passed(self) -> bool:
        """Return True iff completion_status is COMPLETE and zero active blockers exist."""
        if self.completion_status != ReviewCompletionStatus.COMPLETE:
            return False
        return not any(
            finding.disposition == FindingDisposition.ACTIVE and finding.severity.blocks_merge
            for finding in self.findings
        )


class StageLatencyStats(BaseModel):
    """P50 and P95 latency percentiles in milliseconds."""

    model_config = ConfigDict(extra="forbid")

    p50_ms: int = 0
    p95_ms: int = 0


class TelemetryReport(BaseModel):
    """Aggregated Harness execution KPIs and stage latency distribution."""

    model_config = ConfigDict(extra="forbid")

    total_runs: int = 0
    merged_runs: int = 0
    active_runs: int = 0
    needs_human_runs: int = 0
    aborted_runs: int = 0
    reviewed_runs_count: int = 0
    human_intervened_runs_count: int = 0
    blocking_findings_evaluated_count: int = 0
    scope_downgraded_findings_count: int = 0
    first_pass_review_rate: float = 0.0
    avg_autofix_rounds: float = 0.0
    human_intervention_rate: float = 0.0
    findings_refuted_count: int = 0
    false_positive_filter_rate: float = 0.0
    skeptic_invoked_findings: int = Field(default_factory=lambda: 0)
    skeptic_confirmed: int = Field(default_factory=lambda: 0)
    skeptic_refuted: int = Field(default_factory=lambda: 0)
    skeptic_skipped_same_model: int = Field(default_factory=lambda: 0)
    skeptic_skipped_unknown_model: int = Field(default_factory=lambda: 0)
    coding_latency: StageLatencyStats = Field(default_factory=StageLatencyStats)
    review_latency: StageLatencyStats = Field(default_factory=StageLatencyStats)
    autofix_latency: StageLatencyStats = Field(default_factory=StageLatencyStats)
    verify_latency: StageLatencyStats = Field(default_factory=StageLatencyStats)


class ClusterEvidence(BaseModel):
    """Bounded read-only evidence item linked to a `FailureCluster`."""

    model_config = ConfigDict(extra="forbid")

    project_id: str | None = None
    spec_id: str
    run_id: str
    step_id: str | None = None
    step_kind: StepKind | None = None
    outcome_code: str | None = None
    round_num: int | None = None
    summary: str = Field(default_factory=lambda: "")
    excerpt: str = Field(default_factory=lambda: "")
    duration_ms: int | None = Field(default=None, ge=0)
    duration_measured: bool = Field(default_factory=lambda: False)
    occurred_at: str | None = None


class FailureCluster(BaseModel):
    """Cluster of recurring failures or bottlenecks identified by Harness diagnostics."""

    model_config = ConfigDict(extra="forbid")

    cluster_key: str
    project_id: str | None = None
    category: str
    count: int
    affected_specs: list[str] = Field(default_factory=list)
    sample_title: str = ""
    sample_reason: str
    occurrence_count: int = Field(default_factory=lambda: 0, ge=0)
    affected_attempts: int = Field(default_factory=lambda: 0, ge=0)
    affected_deliveries: int = Field(default_factory=lambda: 0, ge=0)
    merged_deliveries: int = Field(default_factory=lambda: 0, ge=0)
    measured_ms: int = Field(default_factory=lambda: 0, ge=0)
    measured_count: int = Field(default_factory=lambda: 0, ge=0)
    latest_evidence: list[ClusterEvidence] = Field(default_factory=list)


class Suggestion(BaseModel):
    """Deterministic read-only improvement suggestion produced by Harness diagnostics."""

    model_config = ConfigDict(extra="forbid")

    id: str
    category: str
    severity: SuggestionSeverity
    title: str
    evidence: str
    action_hint: str
    cli_command: str
    resolved: bool = False


class HarnessSnapshot(BaseModel):
    """Combined read-only Harness payload for CLI and `/api/harness`."""

    model_config = ConfigDict(extra="forbid")

    telemetry: TelemetryReport
    clusters: list[FailureCluster] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    lessons: list[Lesson] = Field(default_factory=list)
    lesson_health: list[LessonHealthSummary] = Field(default_factory=list)
    research_portfolio: ResearchPortfolioSummary | None = None


class ProjectSummary(BaseModel):
    """Per-project telemetry summary served by `GET /api/projects`."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    project_name: str
    host: str
    runner: str
    default_branch: str
    specs_count: int = 0
    needs_you_count: int = 0
    active_runs_count: int = 0
    repo_url: str | None = None
    runtime_status: str = "ok"
    runtime_error: str | None = None


def _default_allowed_paths_mode() -> Literal["hard", "advisory", "mixed"]:
    return "hard"


def _default_test_integrity_mode() -> Literal["audit", "hard", "off", "mixed"]:
    return "audit"


class OverviewResponse(BaseModel):
    """Top-level project summary served by `/api/overview`."""

    model_config = ConfigDict(extra="forbid")

    project_name: str
    workspace_mode: str = "single_repo"
    repo_url: str | None = None
    default_branch: str
    protected_branches: list[str]
    protected_paths: list[str]
    runner: str
    host: str
    worker_role: str = "all"
    handoff_mode: str = "none"
    pr_creation_mode: str = "local_bot"
    default_dispatch_mode: str = "any"
    max_concurrent_runs: int
    max_autofix_rounds: int
    counts_by_status: dict[str, int]
    needs_you_count: int
    active_runs_count: int
    active_lessons_count: int
    latest_event_id: int
    event_epoch: str | None = None
    runtime_status: str = "ok"
    runtime_warnings: list[str] = Field(default_factory=list)
    handoff_snapshot_at: str | None = None
    handoff_freshness: str | None = None
    allowed_paths_mode: Literal["hard", "advisory", "mixed"] = Field(
        default_factory=_default_allowed_paths_mode
    )
    test_integrity_mode: Literal["audit", "hard", "off", "mixed"] = Field(
        default_factory=_default_test_integrity_mode
    )
