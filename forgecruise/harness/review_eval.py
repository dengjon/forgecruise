"""Strictly blinded offline review evaluation harness engine and A/B baseline comparator."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from forgecruise.config import ReviewPolicyConfig, RunnerKind
from forgecruise.engine._helpers import (
    infer_runner_default_model,
    infer_runner_kind,
)
from forgecruise.models import (
    SPEC_ID_PATTERN,
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    Lesson,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    SpecContract,
    SpecKind,
    SpecStatus,
    utc_now_iso,
    validate_relative_repo_path,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_optional_text, redact_text
from forgecruise.review import ReviewOrchestrator
from forgecruise.runners.mock import MockRunner
from forgecruise.workspace import GitWorktreeSandbox, build_sanitized_env

RiskClass = Literal["concurrency", "security", "contract", "correctness", "clean_control"]
EvalSourceKind = Literal["declarative_snapshot", "local_repo"]
EvalExecutionOutcome = Literal[
    "complete_zero_finding_pass",
    "complete_with_findings",
    "incomplete",
    "failed",
    "skipped",
]
OracleSeverity = Literal["blocker", "major"]
MetricDirection = Literal["higher_is_better", "lower_is_better"]
MetricDeltaStatus = Literal["improved", "regressed", "unchanged", "uncomparable"]

_EVAL_SCHEMA_VERSION = "v1"
_DETERMINISTIC_GIT_TIMESTAMP = "2026-01-01T00:00:00Z"


class ReviewEvalError(RuntimeError):
    """Raised when an offline review evaluation fixture or execution fails validation."""


class ReviewEvalBlindingError(ValueError):
    """Raised when ground-truth oracle or case metadata would leak into a blinded review input."""


def _normalize_rel_path(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _validate_eval_repo_path(raw: str) -> str:
    norm = validate_relative_repo_path(raw)
    parts = Path(norm).parts
    if not parts or parts[0].casefold() == ".git":
        raise ValueError(f"Evaluation fixture path cannot target '.git': {raw!r}")
    return norm


def _clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class ExpectedDefectOracle(BaseModel):
    """Strictly blinded ground-truth blocking defect oracle for offline review scoring."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    file_path: str = Field(min_length=1)
    alternate_file_paths: list[str] = Field(default_factory=list)
    symbol: str | None = None
    invariant: str = Field(min_length=1)
    severity: OracleSeverity
    keywords: list[str] = Field(default_factory=list)
    line_range: tuple[int, int] | None = None
    origin_finding_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_inputs(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        raw_sev = copied.get("severity")
        if isinstance(raw_sev, FindingSeverity):
            copied["severity"] = raw_sev.value
        elif isinstance(raw_sev, str):
            copied["severity"] = raw_sev.strip().lower()
        raw_range = copied.get("line_range")
        if isinstance(raw_range, list) and len(raw_range) == 2:
            copied["line_range"] = (raw_range[0], raw_range[1])
        return copied

    @field_validator("id", "invariant")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace")
        return cleaned

    @field_validator("symbol", "origin_finding_id")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("file_path")
    @classmethod
    def _validate_file_path(cls, value: str) -> str:
        return _validate_eval_repo_path(value)

    @field_validator("alternate_file_paths")
    @classmethod
    def _validate_alt_paths(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            norm = _validate_eval_repo_path(item)
            if norm not in seen:
                seen.add(norm)
                normalized.append(norm)
        return normalized

    @field_validator("keywords")
    @classmethod
    def _normalize_keywords(cls, values: list[str]) -> list[str]:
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

    @field_validator("line_range")
    @classmethod
    def _validate_line_range(cls, value: tuple[int, int] | None) -> tuple[int, int] | None:
        if value is None:
            return None
        start, end = value
        if start < 1 or end < start:
            raise ValueError(f"line_range must satisfy 1 <= start <= end, got ({start}, {end})")
        return (start, end)


class ReviewEvalCase(BaseModel):
    """Versioned declarative or local-repo blinded evaluation case."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=_EVAL_SCHEMA_VERSION, min_length=1)
    case_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    risk_class: RiskClass
    diff_size_bucket: str = Field(default="small", min_length=1)
    source_kind: EvalSourceKind = Field(default="declarative_snapshot")

    # Blinded review contract metadata (safe to present to the evaluated reviewer)
    spec_id: str | None = None
    spec_title: str | None = None
    spec_kind: SpecKind = Field(default=SpecKind.FIX)
    spec_body: str = Field(default="")
    allowed_paths: list[str] = Field(default_factory=list)

    # Declarative snapshot / patch materialization fields
    base_files: dict[str, str] = Field(default_factory=dict)
    prev_files: dict[str, str | None] | None = None
    head_files: dict[str, str | None] | None = None
    prev_patch: str | None = None
    head_patch: str | None = None

    # Optional local-repo replay fields (strictly materialized without later commits)
    repo_path: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    prev_head_sha: str | None = None

    # Round-1 / policy execution inputs
    round_num: int | None = Field(default=None, ge=0)
    review_mode: ReviewMode | None = None
    prior_findings: list[ReviewFinding] = Field(default_factory=list)
    review_policy_overrides: dict[str, Any] = Field(default_factory=dict)

    # Strictly blinded ground-truth oracles (NEVER passed to reviewer prompts or temp repo)
    expected_defects: list[ExpectedDefectOracle] = Field(default_factory=list)
    unresolved_prior_finding_ids: list[str] = Field(default_factory=list)
    forbidden_false_positives: list[str] = Field(default_factory=list)
    expect_incomplete: bool = Field(default=False)
    skip_reason: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize_prior_findings_defaults(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        copied = dict(data)
        raw_prior = copied.get("prior_findings")
        if isinstance(raw_prior, list):
            normalized_prior: list[Any] = []
            for item in raw_prior:
                if isinstance(item, Mapping):
                    entry = dict(item)
                    entry.setdefault("run_id", "eval-prior")
                    entry.setdefault("round_num", 0)
                    normalized_prior.append(entry)
                else:
                    normalized_prior.append(item)
            copied["prior_findings"] = normalized_prior
        return copied

    @field_validator("schema_version", "case_id", "title")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace")
        return cleaned

    @field_validator("diff_size_bucket")
    @classmethod
    def _normalize_bucket(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned:
            raise ValueError("diff_size_bucket cannot be empty")
        return cleaned

    @field_validator("spec_id")
    @classmethod
    def _validate_spec_id(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_text(value)
        if cleaned is None:
            return None
        if not SPEC_ID_PATTERN.match(cleaned):
            raise ValueError(
                f"spec_id must match '<PREFIX>[-<SCOPE>]-<NNN>' (e.g. 'EVAL-001'), got {value!r}"
            )
        return cleaned

    @field_validator(
        "spec_title", "repo_path", "base_sha", "head_sha", "prev_head_sha", "skip_reason"
    )
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("allowed_paths")
    @classmethod
    def _validate_allowed_paths(cls, values: list[str]) -> list[str]:
        return [validate_relative_repo_path(item) for item in values]

    @field_validator("base_files")
    @classmethod
    def _validate_base_files(cls, files: dict[str, str]) -> dict[str, str]:
        return {_validate_eval_repo_path(k): v for k, v in files.items()}

    @field_validator("prev_files", "head_files")
    @classmethod
    def _validate_overlay_files(
        cls, files: dict[str, str | None] | None
    ) -> dict[str, str | None] | None:
        if files is None:
            return None
        return {_validate_eval_repo_path(k): v for k, v in files.items()}

    @field_validator("unresolved_prior_finding_ids", "forbidden_false_positives")
    @classmethod
    def _normalize_string_list(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out

    @model_validator(mode="after")
    def _validate_case_consistency(self) -> ReviewEvalCase:
        if self.source_kind == "declarative_snapshot":
            if any(
                val is not None
                for val in (self.repo_path, self.base_sha, self.head_sha, self.prev_head_sha)
            ):
                raise ValueError(
                    f"Case {self.case_id!r}: local_repo fields cannot be set for "
                    "source_kind='declarative_snapshot'"
                )
            if self.head_files is None and not (self.head_patch and self.head_patch.strip()):
                raise ValueError(
                    f"Case {self.case_id!r}: declarative_snapshot requires head_files or head_patch"
                )
        else:
            if not self.repo_path or not self.base_sha or not self.head_sha:
                raise ValueError(
                    f"Case {self.case_id!r}: local_repo requires repo_path, base_sha, and head_sha"
                )
            if (
                self.base_files
                or self.prev_files is not None
                or self.head_files is not None
                or self.prev_patch is not None
                or self.head_patch is not None
            ):
                raise ValueError(
                    f"Case {self.case_id!r}: declarative snapshot/patch fields cannot be set "
                    "for source_kind='local_repo'"
                )

        if self.risk_class == "clean_control":
            if self.expected_defects:
                raise ValueError(
                    f"Case {self.case_id!r}: clean_control case must have 0 expected_defects"
                )
            if self.unresolved_prior_finding_ids:
                raise ValueError(
                    f"Case {self.case_id!r}: clean_control case cannot declare "
                    "unresolved_prior_finding_ids"
                )

        seen_oracle_ids: set[str] = set()
        prior_ids = {item.id for item in self.prior_findings}
        for oracle in self.expected_defects:
            if oracle.id in seen_oracle_ids:
                raise ValueError(
                    f"Case {self.case_id!r}: duplicate expected defect oracle id {oracle.id!r}"
                )
            seen_oracle_ids.add(oracle.id)
            if oracle.origin_finding_id is not None and oracle.origin_finding_id not in prior_ids:
                raise ValueError(
                    f"Case {self.case_id!r}: oracle {oracle.id!r} references unknown "
                    f"origin_finding_id {oracle.origin_finding_id!r}"
                )

        for prior_id in self.unresolved_prior_finding_ids:
            if prior_id not in prior_ids:
                raise ValueError(
                    f"Case {self.case_id!r}: unresolved_prior_finding_ids references unknown "
                    f"prior finding {prior_id!r}"
                )

        if self.review_policy_overrides:
            # Fail fast on invalid or legacy review_policy_overrides keys at load time.
            merge_review_policy(ReviewPolicyConfig(), self.review_policy_overrides)

        return self

    @property
    def has_prev_state(self) -> bool:
        """Return True when this case defines a Round-0 `prev` snapshot or SHA."""
        if self.source_kind == "local_repo":
            return self.prev_head_sha is not None
        return self.prev_files is not None or bool(self.prev_patch and self.prev_patch.strip())

    @property
    def effective_round_num(self) -> int:
        """Return explicit `round_num` or default to `1` for prev-state replay, else `0`."""
        if self.round_num is not None:
            return self.round_num
        return 1 if self.has_prev_state else 0

    @property
    def expected_unresolved_ledger_ids(self) -> list[str]:
        """Return sorted deduplicated ground-truth unresolved prior ledger finding IDs."""
        ids = set(self.unresolved_prior_finding_ids)
        for oracle in self.expected_defects:
            if oracle.origin_finding_id is not None:
                ids.add(oracle.origin_finding_id)
        return sorted(ids)


class ReviewEvalSuiteFile(BaseModel):
    """Optional wrapper schema for multi-case JSON/YAML suite fixture files."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=_EVAL_SCHEMA_VERSION, min_length=1)
    suite_name: str = Field(default="review_eval", min_length=1)
    cases: list[ReviewEvalCase] = Field(default_factory=list)


class ReviewEvalCaseResult(BaseModel):
    """Per-case evaluation result with explicit outcome, TP/FP, refutation, and ledger counts."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    title: str
    risk_class: RiskClass
    diff_size_bucket: str
    runner: str
    model: str
    policy_profile: str
    completion_status: ReviewCompletionStatus | None = None
    execution_outcome: EvalExecutionOutcome | None = None
    incomplete_reason: str | None = None
    passed: bool
    expected_defect_ids: list[str] = Field(default_factory=list)
    matched_defect_ids: list[str] = Field(default_factory=list)
    missed_defect_ids: list[str] = Field(default_factory=list)
    active_findings_count: int = Field(default=0, ge=0)
    active_blocking_findings_count: int = Field(default=0, ge=0)
    true_positive_count: int = Field(default=0, ge=0)
    false_positive_count: int = Field(default=0, ge=0)
    forbidden_false_positive_hits: list[str] = Field(default_factory=list)
    refuted_findings_count: int = Field(default=0, ge=0)
    false_refutation_count: int = Field(default=0, ge=0)
    expected_unresolved_ledger_count: int = Field(default=0, ge=0)
    escaped_unresolved_ledger_ids: list[str] = Field(default_factory=list)
    tier1_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    diff_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    tier1_truncated_bytes: int = Field(default=0, ge=0)
    truncated_files: list[str] = Field(default_factory=list)
    wall_duration_ms: int = Field(default=0, ge=0)
    provider_duration_ms: int = Field(default=0, ge=0)
    total_calls: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _normalize_execution_outcome(self) -> ReviewEvalCaseResult:
        # Older v1 reports recorded only the blocking subset.
        if "active_findings_count" not in self.model_fields_set:
            self.active_findings_count = self.active_blocking_findings_count
        self.execution_outcome = resolve_case_outcome(self)
        if self.execution_outcome == "skipped":
            self.completion_status = None
        if self.passed and self.completion_status != ReviewCompletionStatus.COMPLETE:
            raise ValueError(
                f"{self.execution_outcome.capitalize()} case result cannot be marked passed=True"
            )
        return self


class ReviewEvalSliceMetrics(BaseModel):
    """Aggregated per-slice metrics with exact outcome separation, counts, latency, and calls."""

    model_config = ConfigDict(extra="forbid")

    slice_dimension: str = Field(min_length=1)
    slice_value: str = Field(min_length=1)
    total_cases: int = Field(default=0, ge=0)

    complete_cases: int = Field(default=0, ge=0)
    complete_zero_finding_passes: int = Field(default=0, ge=0)
    complete_with_findings_cases: int = Field(default=0, ge=0)
    incomplete_cases: int = Field(default=0, ge=0)
    failed_cases: int = Field(default=0, ge=0)
    skipped_cases: int = Field(default=0, ge=0)

    blocker_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    blocker_recall_numerator: int = Field(default=0, ge=0)
    blocker_recall_denominator: int = Field(default=0, ge=0)

    precision: float | None = Field(default=None, ge=0.0, le=1.0)
    precision_numerator: int = Field(default=0, ge=0)
    precision_denominator: int = Field(default=0, ge=0)

    false_refutation_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    false_refutation_numerator: int = Field(default=0, ge=0)
    false_refutation_denominator: int = Field(default=0, ge=0)

    unresolved_ledger_escape_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    unresolved_ledger_escape_numerator: int = Field(default=0, ge=0)
    unresolved_ledger_escape_denominator: int = Field(default=0, ge=0)

    tier1_coverage_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    tier1_coverage_measured_cases: int = Field(default=0, ge=0)
    tier1_coverage_unmeasured_cases: int = Field(default=0, ge=0)

    incomplete_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    incomplete_numerator: int = Field(default=0, ge=0)
    incomplete_denominator: int = Field(default=0, ge=0)

    failed_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    skipped_rate: float | None = Field(default=None, ge=0.0, le=1.0)

    clean_control_cases: int = Field(default=0, ge=0)
    clean_control_complete_passes: int = Field(default=0, ge=0)
    clean_control_false_positives: int = Field(default=0, ge=0)
    forbidden_false_positive_hits: int = Field(default=0, ge=0)

    wall_duration_ms: int = Field(default=0, ge=0)
    provider_duration_ms: int = Field(default=0, ge=0)
    total_calls: int = Field(default=0, ge=0)


class ReviewEvalMatrixReport(BaseModel):
    """Complete sliced offline review evaluation matrix report."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=_EVAL_SCHEMA_VERSION, min_length=1)
    generated_at: str = Field(default_factory=utc_now_iso)
    suite_name: str = Field(default="review_eval", min_length=1)
    overall: ReviewEvalSliceMetrics
    by_risk_class: dict[str, ReviewEvalSliceMetrics] = Field(default_factory=dict)
    by_diff_size_bucket: dict[str, ReviewEvalSliceMetrics] = Field(default_factory=dict)
    by_runner: dict[str, ReviewEvalSliceMetrics] = Field(default_factory=dict)
    by_model: dict[str, ReviewEvalSliceMetrics] = Field(default_factory=dict)
    by_policy_profile: dict[str, ReviewEvalSliceMetrics] = Field(default_factory=dict)
    case_results: list[ReviewEvalCaseResult] = Field(default_factory=list)


class ReviewEvalMetricDelta(BaseModel):
    """Deterministic A/B delta for one metric inside a specific slice."""

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(min_length=1)
    slice_dimension: str = Field(min_length=1)
    slice_value: str = Field(min_length=1)
    baseline: float | None = None
    current: float | None = None
    delta: float | None = None
    direction: MetricDirection
    status: MetricDeltaStatus
    detail: str = ""


class ReviewEvalBaselineDiff(BaseModel):
    """Deterministic A/B regression comparison between current and baseline eval reports."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default=_EVAL_SCHEMA_VERSION, min_length=1)
    baseline_suite_name: str
    current_suite_name: str
    has_regressions: bool = False
    overall_deltas: list[ReviewEvalMetricDelta] = Field(default_factory=list)
    slice_deltas: list[ReviewEvalMetricDelta] = Field(default_factory=list)
    regressions: list[ReviewEvalMetricDelta] = Field(default_factory=list)
    improvements: list[ReviewEvalMetricDelta] = Field(default_factory=list)
    new_slices: list[str] = Field(default_factory=list)
    missing_slices: list[str] = Field(default_factory=list)
    summary: str = ""


@dataclass(frozen=True)
class ReviewEvalTarget:
    """One `(runner, model, policy_profile, policy)` target in an evaluation matrix."""

    runner: AgentRunner
    runner_name: str | None = None
    model: str | None = None
    effort: ReasoningEffort | None = None
    policy_profile: str = "default"
    policy: ReviewPolicyConfig | None = None
    skeptic_verifier_runner: AgentRunner | None = None
    review_timeout_sec: int | None = None


@dataclass(frozen=True)
class MaterializedEvalCase:
    """Isolated temporary Git repository checkout materialized for one blinded eval case."""

    repo_path: Path
    base_sha: str
    head_sha: str
    prev_head_sha: str | None
    diff_text: str
    changed_files: list[str]


# ---------------------------------------------------------------------------
# Policy, Blinding & Runner Isolation Helpers
# ---------------------------------------------------------------------------


def merge_review_policy(
    base_policy: ReviewPolicyConfig,
    overrides: Mapping[str, Any] | None,
) -> ReviewPolicyConfig:
    """Return a validated `ReviewPolicyConfig` copy with `overrides` applied (never mutates)."""
    if not overrides:
        return base_policy.model_copy(deep=True)
    merged_data = base_policy.model_dump(mode="python")
    merged_data.update(dict(overrides))
    return ReviewPolicyConfig.model_validate(merged_data)


def _assert_headless_eval_runner(runner: AgentRunner, *, role: str) -> None:
    kind = infer_runner_kind(runner)
    if kind == RunnerKind.ORCA.value:
        raise ReviewEvalError(
            f"Invalid {role}: 'orca' is Coding-only and forbidden for Independent Review "
            "evaluation (Epistemic Reviewer Isolation)."
        )


def build_blinded_spec(
    case: ReviewEvalCase,
    *,
    index: int = 1,
    model: str | None = None,
    effort: ReasoningEffort | None = None,
) -> SpecContract:
    """Construct a strictly blinded `SpecContract` with zero oracle/ground-truth leakage."""
    spec_id = case.spec_id or f"EVAL-{index:03d}"
    spec_title = case.spec_title or "Independent code review candidate"
    body = case.spec_body.strip() or (
        "## Goal\nReview the candidate change for correctness, security, concurrency, "
        "and interface contract adherence."
    )
    spec = SpecContract(
        id=spec_id,
        title=spec_title,
        kind=case.spec_kind,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        spec_approved=True,
        allowed_paths=list(case.allowed_paths),
        review_model=model,
        review_effort=effort,
        slug=spec_id.lower(),
        body_markdown=body,
        file_path="",
        archived=False,
    )
    verify_blinded_spec(case, spec)
    return spec


def verify_blinded_spec(case: ReviewEvalCase, spec: SpecContract) -> None:
    """Check the spec independently of the ledger selected by the orchestrator."""
    _verify_blinded_fields(case, [spec.id, spec.title, spec.body_markdown, *spec.allowed_paths])


def _reviews_frozen_ledger(request: ReviewRequest) -> bool:
    return request.scoped_followup or request.review_mode == ReviewMode.LEDGER_AUDIT


def _verify_blinded_ledger(case: ReviewEvalCase, request: ReviewRequest) -> None:
    if not _reviews_frozen_ledger(request) and request.review_mode != ReviewMode.DELTA_VERIFY:
        return
    fields: list[str] = []
    for finding in request.prior_findings:
        fields.extend(
            (
                finding.id,
                finding.category,
                finding.file_path or "",
                finding.title,
                finding.detail,
                finding.evidence_trace,
                finding.disposition_reason,
            )
        )
    _verify_blinded_fields(case, fields)


def _verify_blinded_fields(case: ReviewEvalCase, fields: Sequence[str]) -> None:
    haystack = "\n".join(fields).casefold()
    if case.case_id.casefold() in haystack:
        raise ReviewEvalBlindingError(
            f"Ground-truth case_id {case.case_id!r} leaked into review input"
        )
    for oracle in case.expected_defects:
        if oracle.id.casefold() in haystack:
            raise ReviewEvalBlindingError(
                f"Ground-truth oracle id {oracle.id!r} leaked into review input"
            )
        if oracle.invariant.casefold() in haystack:
            raise ReviewEvalBlindingError(
                f"Ground-truth oracle invariant for {oracle.id!r} leaked into review input"
            )


def _sanitize_prior_findings(
    prior_findings: Sequence[ReviewFinding],
    *,
    eval_run_id: str,
) -> list[ReviewFinding]:
    """Return clean Round-0 copies of prior findings bound to `eval_run_id`."""
    return [
        item.model_copy(
            deep=True,
            update={
                "run_id": eval_run_id,
                "round_num": 0,
                "disposition": FindingDisposition.ACTIVE,
            },
        )
        for item in prior_findings
    ]


class _CountingRunnerProxy:
    """Transparent `AgentRunner` proxy counting review calls and provider latency."""

    def __init__(self, inner: AgentRunner, case: ReviewEvalCase) -> None:
        self._inner = inner
        self._case = case
        self.runner_kind: str = infer_runner_kind(inner)
        self.model: str | None = infer_runner_default_model(inner)
        self.effort: Any = getattr(inner, "effort", None)
        self._lock = threading.Lock()
        self.call_count: int = 0
        self.provider_duration_ms: int = 0
        self.recorded_requests: list[ReviewRequest] = []

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        _ = (request, lessons, stop_event)
        raise ReviewEvalError("Offline review evaluation never invokes run_coding")

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        _verify_blinded_ledger(self._case, request)
        with self._lock:
            self.call_count += 1
            self.recorded_requests.append(request)
        try:
            result = self._inner.run_review(request, stop_event=stop_event)
        except TypeError:
            result = self._inner.run_review(request)
        with self._lock:
            self.provider_duration_ms += max(0, int(result.duration_ms))
        return result


class _CountingMockRunnerProxy(_CountingRunnerProxy, MockRunner):
    """Preserve the orchestrator's MockRunner-only implicit closure for plain mock output."""


# ---------------------------------------------------------------------------
# Isolated Hook-Disabled Git Materializer
# ---------------------------------------------------------------------------


def _run_isolated_git(
    args: Sequence[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
    extra_env: Mapping[str, str] | None = None,
    extra_allow: set[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    git_bin = shutil.which("git") or "/usr/bin/git"
    cmd = [
        git_bin,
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
    env_overrides: dict[str, str] = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Eval Author",
        "GIT_AUTHOR_EMAIL": "eval@example.invalid",
        "GIT_COMMITTER_NAME": "Eval Committer",
        "GIT_COMMITTER_EMAIL": "eval@example.invalid",
        "GIT_AUTHOR_DATE": _DETERMINISTIC_GIT_TIMESTAMP,
        "GIT_COMMITTER_DATE": _DETERMINISTIC_GIT_TIMESTAMP,
    }
    if extra_env:
        env_overrides.update(extra_env)
    env = build_sanitized_env(extra_env=env_overrides, extra_allow=extra_allow)
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        input=stdin_text,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise ReviewEvalError(f"Isolated git command failed ({' '.join(args)}): {detail}")
    return proc


def _apply_file_overlay(repo_dir: Path, files: Mapping[str, str | None]) -> None:
    repo_resolved = repo_dir.resolve()
    for raw_rel, content in sorted(files.items()):
        rel = _validate_eval_repo_path(raw_rel)
        target = repo_resolved
        for part in Path(rel).parts:
            target /= part
            if target.is_symlink() or part.casefold() == ".git":
                raise ReviewEvalError(f"Unsafe fixture file path: {raw_rel!r}")
        if content is None:
            if target.exists() or target.is_symlink():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _clear_working_tree(repo_dir: Path) -> None:
    for entry in list(repo_dir.iterdir()):
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def _export_pinned_commit_tree(
    *,
    source_repo: Path,
    commit_sha: str,
    dest_repo: Path,
    temp_index: Path,
) -> None:
    """Export only the pinned tree of `commit_sha` from `source_repo` (strictly read-only)."""
    _clear_working_tree(dest_repo)
    if temp_index.exists():
        temp_index.unlink()
    env = {"GIT_INDEX_FILE": str(temp_index)}
    allow = {"GIT_INDEX_FILE"}
    try:
        _run_isolated_git(
            ["read-tree", commit_sha],
            cwd=source_repo,
            extra_env=env,
            extra_allow=allow,
        )
        prefix = f"{dest_repo.resolve()}{os.sep}"
        _run_isolated_git(
            ["checkout-index", "-a", "-f", f"--prefix={prefix}"],
            cwd=source_repo,
            extra_env=env,
            extra_allow=allow,
        )
    finally:
        if temp_index.exists():
            temp_index.unlink()


def _commit_snapshot(repo_dir: Path, message: str) -> str:
    _run_isolated_git(["add", "-f", "-A"], cwd=repo_dir)
    _run_isolated_git(["commit", "--allow-empty", "-m", message], cwd=repo_dir)
    return _run_isolated_git(["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()


def _handle_rmtree_readonly(func: Callable[[str], Any], path: str, _exc: Any) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


@contextlib.contextmanager
def materialize_eval_case(case: ReviewEvalCase) -> Iterator[MaterializedEvalCase]:
    """Materialize a blinded, hook-disabled temporary Git repo for `case` and clean up."""
    temp_root = Path(tempfile.mkdtemp(prefix="fc-review-eval-"))
    try:
        repo_dir = temp_root / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        _run_isolated_git(["init", "-b", "main"], cwd=repo_dir)

        prev_head_sha: str | None = None
        if case.source_kind == "declarative_snapshot":
            if case.base_files:
                _apply_file_overlay(repo_dir, case.base_files)
            base_sha = _commit_snapshot(repo_dir, "chore: baseline snapshot")
            _run_isolated_git(["checkout", "-b", "candidate"], cwd=repo_dir)

            if case.has_prev_state:
                if case.prev_files is not None:
                    _apply_file_overlay(repo_dir, case.prev_files)
                if case.prev_patch and case.prev_patch.strip():
                    _run_isolated_git(
                        ["apply", "--whitespace=nowarn", "-"],
                        cwd=repo_dir,
                        stdin_text=case.prev_patch,
                    )
                prev_head_sha = _commit_snapshot(repo_dir, "feat: initial candidate")

            if case.head_files is not None:
                _apply_file_overlay(repo_dir, case.head_files)
            if case.head_patch and case.head_patch.strip():
                _run_isolated_git(
                    ["apply", "--whitespace=nowarn", "-"],
                    cwd=repo_dir,
                    stdin_text=case.head_patch,
                )
            head_sha = _commit_snapshot(repo_dir, "feat: candidate change")
        else:
            assert case.repo_path is not None
            assert case.base_sha is not None
            assert case.head_sha is not None
            source_repo = Path(case.repo_path).expanduser().resolve()
            if not source_repo.is_dir():
                raise ReviewEvalError(
                    f"Case {case.case_id!r}: local repo_path does not exist: {source_repo}"
                )
            resolved_base = _run_isolated_git(
                ["rev-parse", "--verify", f"{case.base_sha}^{{commit}}"],
                cwd=source_repo,
            ).stdout.strip()
            resolved_head = _run_isolated_git(
                ["rev-parse", "--verify", f"{case.head_sha}^{{commit}}"],
                cwd=source_repo,
            ).stdout.strip()
            resolved_prev: str | None = None
            if case.prev_head_sha is not None:
                resolved_prev = _run_isolated_git(
                    ["rev-parse", "--verify", f"{case.prev_head_sha}^{{commit}}"],
                    cwd=source_repo,
                ).stdout.strip()

            temp_index = temp_root / "export.index"
            _export_pinned_commit_tree(
                source_repo=source_repo,
                commit_sha=resolved_base,
                dest_repo=repo_dir,
                temp_index=temp_index,
            )
            base_sha = _commit_snapshot(repo_dir, "chore: baseline snapshot")
            _run_isolated_git(["checkout", "-b", "candidate"], cwd=repo_dir)

            if resolved_prev is not None:
                _export_pinned_commit_tree(
                    source_repo=source_repo,
                    commit_sha=resolved_prev,
                    dest_repo=repo_dir,
                    temp_index=temp_index,
                )
                prev_head_sha = _commit_snapshot(repo_dir, "feat: initial candidate")

            _export_pinned_commit_tree(
                source_repo=source_repo,
                commit_sha=resolved_head,
                dest_repo=repo_dir,
                temp_index=temp_index,
            )
            head_sha = _commit_snapshot(repo_dir, "feat: candidate change")

        sandbox = GitWorktreeSandbox(
            repo_dir,
            protected_paths=[],
            worktrees_root=temp_root / "worktrees",
        )
        diff_text, changed_files = sandbox.get_diff_between(repo_dir, base_sha, head_sha)
        yield MaterializedEvalCase(
            repo_path=repo_dir,
            base_sha=base_sha,
            head_sha=head_sha,
            prev_head_sha=prev_head_sha,
            diff_text=diff_text,
            changed_files=changed_files,
        )
    finally:
        if temp_root.exists():
            shutil.rmtree(temp_root, onexc=_handle_rmtree_readonly)


# ---------------------------------------------------------------------------
# Deterministic Oracle Matching & Exact Metric Accounting
# ---------------------------------------------------------------------------


def _finding_haystack(finding: ReviewFinding) -> str:
    parts = [
        finding.title,
        finding.detail,
        finding.evidence_trace,
        finding.spec_clause or "",
        finding.file_path or "",
        finding.changed_anchor.quote if finding.changed_anchor else "",
        finding.impact_anchor.quote if finding.impact_anchor else "",
    ]
    return "\n".join(parts).lower()


def _matches_forbidden_false_positive(
    finding: ReviewFinding, forbidden_patterns: Sequence[str]
) -> str | None:
    if not forbidden_patterns:
        return None
    haystack = _finding_haystack(finding)
    for pattern in forbidden_patterns:
        if pattern.lower() in haystack:
            return pattern
    return None


def _line_overlaps_range(
    finding: ReviewFinding,
    oracle_paths: set[str],
    line_range: tuple[int, int],
) -> bool:
    start, end = line_range
    if finding.line is not None and start <= finding.line <= end:
        return True
    for anchor in (finding.impact_anchor, finding.changed_anchor):
        if anchor is None:
            continue
        anchor_path = (_normalize_rel_path(anchor.file_path) or "").lower()
        if anchor_path in oracle_paths and anchor.start_line <= end and anchor.end_line >= start:
            return True
    return False


def _match_score(
    finding: ReviewFinding,
    oracle: ExpectedDefectOracle,
) -> tuple[int, int, int, int, int] | None:
    """Return a match-quality score tuple if `finding` matches `oracle`, else `None`."""
    oracle_paths = {oracle.file_path.lower(), *(p.lower() for p in oracle.alternate_file_paths)}

    candidate_paths: set[str] = set()
    primary_path = _normalize_rel_path(finding.file_path)
    if primary_path:
        candidate_paths.add(primary_path.lower())
    if finding.impact_anchor is not None:
        impact_path = _normalize_rel_path(finding.impact_anchor.file_path)
        if impact_path:
            candidate_paths.add(impact_path.lower())

    origin_match = (
        1
        if (
            oracle.origin_finding_id is not None
            and finding.origin_finding_id == oracle.origin_finding_id
        )
        else 0
    )

    if origin_match:
        if candidate_paths and not (candidate_paths & oracle_paths):
            return None
        sev_match = 1 if finding.severity.value == oracle.severity else 0
        return (1, 1, 1, len(oracle.keywords), sev_match)

    if not (candidate_paths & oracle_paths):
        return None

    in_range = 1
    if oracle.line_range is not None:
        has_any_line = finding.line is not None or any(
            anchor is not None
            and (_normalize_rel_path(anchor.file_path) or "").lower() in oracle_paths
            for anchor in (finding.impact_anchor, finding.changed_anchor)
        )
        if has_any_line:
            if not _line_overlaps_range(finding, oracle_paths, oracle.line_range):
                return None
        else:
            in_range = 0

    haystack = _finding_haystack(finding)
    symbol_match = 1 if (oracle.symbol and oracle.symbol.lower() in haystack) else 0
    keyword_hits = sum(1 for kw in oracle.keywords if kw.lower() in haystack)

    if (oracle.symbol or oracle.keywords) and not (symbol_match or keyword_hits > 0):
        return None

    sev_match = 1 if finding.severity.value == oracle.severity else 0
    return (0, in_range, symbol_match, keyword_hits, sev_match)


def match_findings_to_oracles(
    findings: Sequence[ReviewFinding],
    oracles: Sequence[ExpectedDefectOracle],
    *,
    forbidden_false_positives: Sequence[str] = (),
) -> tuple[dict[int, str], list[str]]:
    """Greedily match unique findings to unique expected defect oracles by best score.

    Returns `(matched_finding_idx_to_oracle_id, forbidden_fp_hits)`.
    """
    forbidden_hits: list[str] = []
    eligible_indices: list[int] = []
    for idx, finding in enumerate(findings):
        hit = _matches_forbidden_false_positive(finding, forbidden_false_positives)
        if hit is not None:
            forbidden_hits.append(hit)
            continue
        eligible_indices.append(idx)

    scored_pairs: list[tuple[tuple[int, int, int, int, int], int, int]] = []
    for f_idx in eligible_indices:
        for o_idx, oracle in enumerate(oracles):
            score = _match_score(findings[f_idx], oracle)
            if score is not None:
                scored_pairs.append((score, f_idx, o_idx))

    # Deterministic tie-breaking: highest score, then lowest oracle index, then lowest finding idx.
    scored_pairs.sort(key=lambda item: (item[0], -item[2], -item[1]), reverse=True)

    used_findings: set[int] = set()
    used_oracles: set[int] = set()
    matched: dict[int, str] = {}
    for _score, f_idx, o_idx in scored_pairs:
        if f_idx in used_findings or o_idx in used_oracles:
            continue
        used_findings.add(f_idx)
        used_oracles.add(o_idx)
        matched[f_idx] = oracles[o_idx].id

    return matched, forbidden_hits


def resolve_case_outcome(item: ReviewEvalCaseResult) -> EvalExecutionOutcome:
    """Resolve canonical execution outcome, separating zero-finding passes from non-complete."""
    if item.execution_outcome == "skipped" or item.completion_status is None:
        return "skipped"
    if item.completion_status == ReviewCompletionStatus.FAILED:
        return "failed"
    if item.completion_status == ReviewCompletionStatus.INCOMPLETE:
        return "incomplete"
    if item.active_findings_count == 0 and item.passed:
        return "complete_zero_finding_pass"
    return "complete_with_findings"


def build_skipped_case_result(
    case: ReviewEvalCase,
    *,
    reason: str,
    runner_name: str,
    model_name: str,
    policy_profile: str,
) -> ReviewEvalCaseResult:
    """Construct an explicit `skipped` case result that can never count as a zero-finding pass."""
    expected_defect_ids = [oracle.id for oracle in case.expected_defects]
    expected_unresolved_ids = case.expected_unresolved_ledger_ids
    clean_reason = redact_text(reason.strip() or "Case skipped")
    return ReviewEvalCaseResult(
        case_id=case.case_id,
        title=case.title,
        risk_class=case.risk_class,
        diff_size_bucket=case.diff_size_bucket,
        runner=runner_name,
        model=model_name,
        policy_profile=policy_profile,
        completion_status=None,
        execution_outcome="skipped",
        incomplete_reason=clean_reason,
        passed=False,
        expected_defect_ids=expected_defect_ids,
        matched_defect_ids=[],
        missed_defect_ids=list(expected_defect_ids),
        expected_unresolved_ledger_count=len(expected_unresolved_ids),
        escaped_unresolved_ledger_ids=list(expected_unresolved_ids),
        wall_duration_ms=0,
        provider_duration_ms=0,
        total_calls=0,
    )


def score_case_result(
    case: ReviewEvalCase,
    review_result: ReviewResult,
    *,
    runner_name: str,
    model_name: str,
    policy_profile: str,
    wall_duration_ms: int,
    provider_duration_ms: int,
    total_calls: int,
    ledger_audit_started: bool = False,
    delta_attack_started: bool = False,
) -> ReviewEvalCaseResult:
    """Compute exact per-case TP/FP, refutation, ledger-escape, and outcome accounting."""
    prior_by_origin = {
        fid: item.id
        for item in case.prior_findings
        for fid in (item.id, item.origin_finding_id)
        if fid is not None
    }
    # Reaching DELTA_ATTACK confirms a valid audit, but omitted or rejected
    # closures are retained automatically, without an unresolved verdict.
    explicitly_unresolved = {
        verdict.finding_id
        for verdict in review_result.ledger_resolutions
        if delta_attack_started and verdict.status == "unresolved"
    }
    active: list[ReviewFinding] = []
    active_origin_ids: set[str] = set()
    for item in review_result.findings:
        if item.disposition != FindingDisposition.ACTIVE:
            continue
        prior_id = prior_by_origin.get(item.origin_finding_id or item.id)
        if (
            review_result.completion_status != ReviewCompletionStatus.COMPLETE
            and prior_id is not None
        ):
            # Scoped follow-ups and legacy audits preserve the frozen ledger on failure.
            # A DELTA_VERIFY reviewer can supply an unrelated origin ID.
            if ledger_audit_started and item.severity.blocks_merge:
                active_origin_ids.add(prior_id)
            if prior_id not in explicitly_unresolved:
                continue
        active.append(item)
        if item.severity.blocks_merge:
            active_origin_ids.add(item.id)
            if item.origin_finding_id:
                active_origin_ids.add(item.origin_finding_id)
    active_blocking = [item for item in active if item.severity.blocks_merge]
    matched_active, forbidden_hits = match_findings_to_oracles(
        active_blocking,
        case.expected_defects,
        forbidden_false_positives=case.forbidden_false_positives,
    )
    matched_defect_ids = sorted(set(matched_active.values()))
    expected_defect_ids = [oracle.id for oracle in case.expected_defects]
    missed_defect_ids = [oid for oid in expected_defect_ids if oid not in set(matched_defect_ids)]

    true_positive_count = len(matched_active)
    false_positive_count = max(0, len(active_blocking) - true_positive_count)

    refuted_findings = [
        item
        for item in review_result.findings
        if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
    ]
    matched_refuted, _ = match_findings_to_oracles(
        refuted_findings,
        case.expected_defects,
    )
    false_refutation_count = len(matched_refuted)

    # Unresolved ledger escape accounting for follow-up replay
    expected_unresolved_ids = case.expected_unresolved_ledger_ids
    matched_oracle_origins = {
        oracle.origin_finding_id
        for oracle in case.expected_defects
        if oracle.id in set(matched_defect_ids) and oracle.origin_finding_id is not None
    }
    retained_prior_ids = active_origin_ids | matched_oracle_origins
    escaped_unresolved_ids = [
        prior_id for prior_id in expected_unresolved_ids if prior_id not in retained_prior_ids
    ]

    return ReviewEvalCaseResult(
        case_id=case.case_id,
        title=case.title,
        risk_class=case.risk_class,
        diff_size_bucket=case.diff_size_bucket,
        runner=runner_name,
        model=model_name,
        policy_profile=policy_profile,
        completion_status=review_result.completion_status,
        incomplete_reason=redact_optional_text(review_result.incomplete_reason),
        passed=review_result.passed,
        expected_defect_ids=expected_defect_ids,
        matched_defect_ids=matched_defect_ids,
        missed_defect_ids=missed_defect_ids,
        active_findings_count=len(active),
        active_blocking_findings_count=len(active_blocking),
        true_positive_count=true_positive_count,
        false_positive_count=false_positive_count,
        forbidden_false_positive_hits=forbidden_hits,
        refuted_findings_count=len(refuted_findings),
        false_refutation_count=false_refutation_count,
        expected_unresolved_ledger_count=len(expected_unresolved_ids),
        escaped_unresolved_ledger_ids=escaped_unresolved_ids,
        tier1_coverage_ratio=review_result.tier1_coverage_ratio,
        diff_coverage_ratio=review_result.diff_coverage_ratio,
        tier1_truncated_bytes=review_result.tier1_truncated_bytes,
        truncated_files=list(review_result.truncated_files),
        wall_duration_ms=max(0, wall_duration_ms),
        provider_duration_ms=max(0, provider_duration_ms),
        total_calls=max(0, total_calls),
    )


def aggregate_slice_metrics(
    results: Sequence[ReviewEvalCaseResult],
    *,
    slice_dimension: str,
    slice_value: str,
) -> ReviewEvalSliceMetrics:
    """Aggregate exact outcome counts, numerators, denominators, latency, and calls for a slice."""
    total_cases = len(results)
    outcomes = [resolve_case_outcome(item) for item in results]

    complete_zero_finding_passes = sum(
        1 for outcome in outcomes if outcome == "complete_zero_finding_pass"
    )
    complete_with_findings_cases = sum(
        1 for outcome in outcomes if outcome == "complete_with_findings"
    )
    complete_cases = complete_zero_finding_passes + complete_with_findings_cases
    incomplete_cases = sum(1 for outcome in outcomes if outcome == "incomplete")
    failed_cases = sum(1 for outcome in outcomes if outcome == "failed")
    skipped_cases = sum(1 for outcome in outcomes if outcome == "skipped")

    recall_num = sum(len(item.matched_defect_ids) for item in results)
    recall_den = sum(len(item.expected_defect_ids) for item in results)
    blocker_recall = (recall_num / recall_den) if recall_den > 0 else None

    prec_num = sum(item.true_positive_count for item in results)
    prec_den = sum(item.active_blocking_findings_count for item in results)
    precision = (prec_num / prec_den) if prec_den > 0 else None

    false_ref_num = sum(item.false_refutation_count for item in results)
    false_ref_den = sum(item.refuted_findings_count for item in results)
    false_refutation_rate = (false_ref_num / false_ref_den) if false_ref_den > 0 else None

    escape_num = sum(len(item.escaped_unresolved_ledger_ids) for item in results)
    escape_den = sum(item.expected_unresolved_ledger_count for item in results)
    unresolved_ledger_escape_rate = (escape_num / escape_den) if escape_den > 0 else None

    measured_tier1 = [
        item.tier1_coverage_ratio for item in results if item.tier1_coverage_ratio is not None
    ]
    unmeasured_tier1_count = total_cases - len(measured_tier1)
    tier1_coverage_ratio = (sum(measured_tier1) / len(measured_tier1)) if measured_tier1 else None

    incomplete_den = total_cases
    incomplete_rate = (incomplete_cases / incomplete_den) if incomplete_den > 0 else None
    failed_rate = (failed_cases / total_cases) if total_cases > 0 else None
    skipped_rate = (skipped_cases / total_cases) if total_cases > 0 else None

    clean_controls = [
        (item, outcome)
        for item, outcome in zip(results, outcomes, strict=True)
        if item.risk_class == "clean_control"
    ]
    clean_control_complete_passes = sum(
        1 for _item, outcome in clean_controls if outcome == "complete_zero_finding_pass"
    )
    clean_control_fps = sum(
        item.active_blocking_findings_count for item, _outcome in clean_controls
    )
    forbidden_hits = sum(len(item.forbidden_false_positive_hits) for item in results)

    wall_ms = sum(item.wall_duration_ms for item in results)
    provider_ms = sum(item.provider_duration_ms for item in results)
    total_calls = sum(item.total_calls for item in results)

    return ReviewEvalSliceMetrics(
        slice_dimension=slice_dimension,
        slice_value=slice_value,
        total_cases=total_cases,
        complete_cases=complete_cases,
        complete_zero_finding_passes=complete_zero_finding_passes,
        complete_with_findings_cases=complete_with_findings_cases,
        incomplete_cases=incomplete_cases,
        failed_cases=failed_cases,
        skipped_cases=skipped_cases,
        blocker_recall=blocker_recall,
        blocker_recall_numerator=recall_num,
        blocker_recall_denominator=recall_den,
        precision=precision,
        precision_numerator=prec_num,
        precision_denominator=prec_den,
        false_refutation_rate=false_refutation_rate,
        false_refutation_numerator=false_ref_num,
        false_refutation_denominator=false_ref_den,
        unresolved_ledger_escape_rate=unresolved_ledger_escape_rate,
        unresolved_ledger_escape_numerator=escape_num,
        unresolved_ledger_escape_denominator=escape_den,
        tier1_coverage_ratio=tier1_coverage_ratio,
        tier1_coverage_measured_cases=len(measured_tier1),
        tier1_coverage_unmeasured_cases=unmeasured_tier1_count,
        incomplete_rate=incomplete_rate,
        incomplete_numerator=incomplete_cases,
        incomplete_denominator=incomplete_den,
        failed_rate=failed_rate,
        skipped_rate=skipped_rate,
        clean_control_cases=len(clean_controls),
        clean_control_complete_passes=clean_control_complete_passes,
        clean_control_false_positives=clean_control_fps,
        forbidden_false_positive_hits=forbidden_hits,
        wall_duration_ms=wall_ms,
        provider_duration_ms=provider_ms,
        total_calls=total_calls,
    )


def build_eval_matrix_report(
    case_results: Sequence[ReviewEvalCaseResult],
    *,
    suite_name: str = "review_eval",
) -> ReviewEvalMatrixReport:
    """Slice `case_results` deterministically across all required evaluation dimensions."""
    results_list = list(case_results)

    def _slice_by(
        dimension: str,
        key_fn: Callable[[ReviewEvalCaseResult], str],
    ) -> dict[str, ReviewEvalSliceMetrics]:
        buckets: dict[str, list[ReviewEvalCaseResult]] = {}
        for item in results_list:
            buckets.setdefault(key_fn(item), []).append(item)
        return {
            key: aggregate_slice_metrics(
                buckets[key],
                slice_dimension=dimension,
                slice_value=key,
            )
            for key in sorted(buckets)
        }

    return ReviewEvalMatrixReport(
        suite_name=suite_name,
        overall=aggregate_slice_metrics(
            results_list,
            slice_dimension="overall",
            slice_value="all",
        ),
        by_risk_class=_slice_by("risk_class", lambda item: item.risk_class),
        by_diff_size_bucket=_slice_by("diff_size_bucket", lambda item: item.diff_size_bucket),
        by_runner=_slice_by("runner", lambda item: item.runner),
        by_model=_slice_by("model", lambda item: item.model),
        by_policy_profile=_slice_by("policy_profile", lambda item: item.policy_profile),
        case_results=results_list,
    )


# ---------------------------------------------------------------------------
# Suite Loader, Report I/O, and Runner Entrypoint
# ---------------------------------------------------------------------------


def _load_structured_document(file_path: Path) -> Any:
    raw = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ReviewEvalError(f"Invalid JSON in eval fixture {file_path}: {exc}") from exc
    if suffix in {".yaml", ".yml"}:
        try:
            return yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise ReviewEvalError(f"Invalid YAML in eval fixture {file_path}: {exc}") from exc
    raise ReviewEvalError(
        f"Unsupported eval fixture format {file_path.suffix!r} (expected .yaml, .yml, or .json)"
    )


def _parse_cases_from_payload(payload: Any, *, source: Path) -> list[ReviewEvalCase]:
    if isinstance(payload, list):
        return [ReviewEvalCase.model_validate(item) for item in payload]
    if isinstance(payload, Mapping):
        if "cases" in payload:
            suite = ReviewEvalSuiteFile.model_validate(payload)
            return list(suite.cases)
        return [ReviewEvalCase.model_validate(payload)]
    raise ReviewEvalError(
        f"Eval fixture {source} must contain a case object, suite object, or list of cases"
    )


def load_eval_suite(path: str | Path) -> list[ReviewEvalCase]:
    """Load and validate evaluation cases from a JSON/YAML file or directory."""
    target = Path(path)
    if not target.exists():
        raise ReviewEvalError(f"Eval suite path does not exist: {target}")

    files: list[Path]
    if target.is_file():
        files = [target]
    elif target.is_dir():
        files = sorted(
            p
            for p in target.rglob("*")
            if p.is_file() and p.suffix.lower() in {".yaml", ".yml", ".json"}
        )
        if not files:
            raise ReviewEvalError(f"No JSON or YAML eval fixture files found under {target}")
    else:
        raise ReviewEvalError(f"Unsupported eval suite path: {target}")

    cases: list[ReviewEvalCase] = []
    seen_ids: set[str] = set()
    for file_path in files:
        payload = _load_structured_document(file_path)
        for case in _parse_cases_from_payload(payload, source=file_path):
            if case.case_id in seen_ids:
                raise ReviewEvalError(
                    f"Duplicate eval case_id {case.case_id!r} found while loading {file_path}"
                )
            seen_ids.add(case.case_id)
            cases.append(case)
    if not cases:
        raise ReviewEvalError(f"Eval suite contains no cases: {target}")
    return cases


def save_eval_report(report: ReviewEvalMatrixReport, path: str | Path) -> Path:
    """Persist a `ReviewEvalMatrixReport` as canonical indented JSON."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return dest


def load_eval_report(path: str | Path) -> ReviewEvalMatrixReport:
    """Load and validate a saved `ReviewEvalMatrixReport` JSON file (or CLI `--json` envelope)."""
    src = Path(path)
    if not src.is_file():
        raise ReviewEvalError(f"Eval report file does not exist: {src}")
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReviewEvalError(f"Invalid JSON in eval report {src}: {exc}") from exc
    if isinstance(raw, Mapping) and isinstance(raw.get("report"), Mapping) and "overall" not in raw:
        raw = raw["report"]
    report = ReviewEvalMatrixReport.model_validate(raw)
    if not report.case_results or len(report.case_results) != report.overall.total_cases:
        raise ReviewEvalError(f"Missing or inconsistent case results in eval report {src}")
    if report.overall.failed_rate is None or report.overall.skipped_rate is None:
        # Early v1 reports counted FAILED in incomplete_rate, including in every slice.
        rebuilt = build_eval_matrix_report(report.case_results, suite_name=report.suite_name)
        rebuilt.generated_at = report.generated_at
        rebuilt.schema_version = report.schema_version
        return rebuilt
    return report


def _evaluate_single_case(
    case: ReviewEvalCase,
    *,
    case_index: int,
    target: ReviewEvalTarget,
    stop_event: threading.Event | None,
    skip_reason: str | None = None,
) -> ReviewEvalCaseResult:
    _assert_headless_eval_runner(target.runner, role="review runner")
    if target.skeptic_verifier_runner is not None:
        _assert_headless_eval_runner(
            target.skeptic_verifier_runner,
            role="skeptic_verifier_runner",
        )

    runner_name = (target.runner_name or infer_runner_kind(target.runner)).strip().lower()
    resolved_model = target.model or infer_runner_default_model(target.runner) or "default"

    effective_skip = _clean_optional_text(skip_reason) or case.skip_reason
    if effective_skip is not None:
        return build_skipped_case_result(
            case,
            reason=effective_skip,
            runner_name=runner_name,
            model_name=resolved_model,
            policy_profile=target.policy_profile,
        )

    base_policy = target.policy or ReviewPolicyConfig()
    effective_policy = merge_review_policy(base_policy, case.review_policy_overrides)

    blinded_spec = build_blinded_spec(
        case,
        index=case_index,
        model=target.model,
        effort=target.effort,
    )
    eval_run_id = f"eval-{uuid4().hex[:10]}"
    blinded_prior = _sanitize_prior_findings(case.prior_findings, eval_run_id=eval_run_id)

    proxy_type = (
        _CountingMockRunnerProxy if isinstance(target.runner, MockRunner) else _CountingRunnerProxy
    )
    primary_proxy = proxy_type(target.runner, case)
    verifier_proxy = (
        _CountingRunnerProxy(target.skeptic_verifier_runner, case)
        if target.skeptic_verifier_runner is not None
        else None
    )

    wall_start = time.monotonic()
    with materialize_eval_case(case) as materialized:
        sandbox = GitWorktreeSandbox(
            materialized.repo_path,
            protected_paths=[],
            worktrees_root=materialized.repo_path.parent / "worktrees",
        )
        orchestrator = ReviewOrchestrator(
            sandbox=sandbox,
            runner=primary_proxy,
            skeptic_verifier_runner=verifier_proxy,
            policy=effective_policy,
            review_timeout_sec=target.review_timeout_sec,
        )
        try:
            review_result = orchestrator.execute_review(
                run_id=eval_run_id,
                spec=blinded_spec,
                worktree_path=materialized.repo_path,
                base_sha=materialized.base_sha,
                head_sha=materialized.head_sha,
                round_num=case.effective_round_num,
                diff_text=materialized.diff_text,
                changed_files=materialized.changed_files,
                prev_head_sha=materialized.prev_head_sha,
                prior_findings=blinded_prior,
                policy=effective_policy,
                review_mode=case.review_mode,
                include_working_tree=False,
                stop_event=stop_event,
            )
        except (ReviewEvalError, ReviewEvalBlindingError):
            raise
        except Exception as exc:
            reason = redact_text(str(exc) or type(exc).__name__)
            review_result = ReviewResult(
                summary=f"Review execution failed: {reason}",
                findings=[],
                completion_status=ReviewCompletionStatus.FAILED,
                incomplete_reason=reason,
            )

    measured_wall_ms = int((time.monotonic() - wall_start) * 1000)
    wall_duration_ms = (
        review_result.wall_duration_ms
        if review_result.wall_duration_ms is not None
        else measured_wall_ms
    )
    total_calls = primary_proxy.call_count + (verifier_proxy.call_count if verifier_proxy else 0)
    provider_duration_ms = primary_proxy.provider_duration_ms + (
        verifier_proxy.provider_duration_ms if verifier_proxy else 0
    )
    if total_calls == 0:
        provider_duration_ms = max(0, review_result.duration_ms)

    requests = primary_proxy.recorded_requests
    return score_case_result(
        case,
        review_result,
        runner_name=runner_name,
        model_name=resolved_model,
        policy_profile=target.policy_profile,
        wall_duration_ms=wall_duration_ms,
        provider_duration_ms=provider_duration_ms,
        total_calls=total_calls,
        ledger_audit_started=any(_reviews_frozen_ledger(req) for req in requests),
        delta_attack_started=any(req.review_mode == ReviewMode.DELTA_ATTACK for req in requests),
    )


def run_review_eval_suite(
    cases: Sequence[ReviewEvalCase] | str | Path,
    *,
    runner: AgentRunner | None = None,
    targets: Sequence[ReviewEvalTarget] | None = None,
    policy: ReviewPolicyConfig | None = None,
    policy_profile: str = "default",
    model: str | None = None,
    effort: ReasoningEffort | None = None,
    skeptic_verifier_runner: AgentRunner | None = None,
    review_timeout_sec: int | None = None,
    suite_name: str = "review_eval",
    skip_reasons: Mapping[str, str] | None = None,
    stop_event: threading.Event | None = None,
    on_case_complete: Callable[[ReviewEvalCaseResult], None] | None = None,
) -> ReviewEvalMatrixReport:
    """Execute a strictly blinded, 0-Lessons offline review evaluation suite."""
    loaded_cases = load_eval_suite(cases) if isinstance(cases, (str, Path)) else list(cases)
    if not loaded_cases:
        raise ReviewEvalError("At least one evaluation case is required")

    if targets is not None:
        if runner is not None:
            raise ReviewEvalError("Specify either 'runner' or 'targets', not both")
        eval_targets = list(targets)
    elif runner is not None:
        eval_targets = [
            ReviewEvalTarget(
                runner=runner,
                model=model,
                effort=effort,
                policy_profile=policy_profile,
                policy=policy,
                skeptic_verifier_runner=skeptic_verifier_runner,
                review_timeout_sec=review_timeout_sec,
            )
        ]
    else:
        raise ReviewEvalError("run_review_eval_suite requires 'runner' or non-empty 'targets'")

    if not eval_targets:
        raise ReviewEvalError("At least one ReviewEvalTarget is required")

    for target in eval_targets:
        _assert_headless_eval_runner(target.runner, role="review runner")
        if target.skeptic_verifier_runner is not None:
            _assert_headless_eval_runner(
                target.skeptic_verifier_runner,
                role="skeptic_verifier_runner",
            )

    case_results: list[ReviewEvalCaseResult] = []
    for target in eval_targets:
        for idx, case in enumerate(loaded_cases, start=1):
            if stop_event is not None and stop_event.is_set():
                raise ReviewEvalError("Offline review evaluation cancelled")
            result = _evaluate_single_case(
                case,
                case_index=idx,
                target=target,
                stop_event=stop_event,
                skip_reason=skip_reasons.get(case.case_id) if skip_reasons else None,
            )
            case_results.append(result)
            if on_case_complete is not None:
                on_case_complete(result)

    return build_eval_matrix_report(case_results, suite_name=suite_name)


# ---------------------------------------------------------------------------
# Deterministic A/B Baseline Comparison
# ---------------------------------------------------------------------------


def _compare_ratio_metric(
    *,
    metric: str,
    slice_dimension: str,
    slice_value: str,
    baseline_val: float | None,
    current_val: float | None,
    direction: MetricDirection,
    tolerance: float,
) -> ReviewEvalMetricDelta:
    if baseline_val is None and current_val is None:
        return ReviewEvalMetricDelta(
            metric=metric,
            slice_dimension=slice_dimension,
            slice_value=slice_value,
            baseline=None,
            current=None,
            delta=None,
            direction=direction,
            status="uncomparable",
            detail="Unmeasured in both baseline and current reports.",
        )

    if baseline_val is not None and current_val is None:
        return ReviewEvalMetricDelta(
            metric=metric,
            slice_dimension=slice_dimension,
            slice_value=slice_value,
            baseline=baseline_val,
            current=None,
            delta=None,
            direction=direction,
            status="uncomparable",
            detail=f"{metric} unmeasured in current report (baseline {baseline_val:.4f}).",
        )

    if baseline_val is None and current_val is not None:
        if direction == "lower_is_better" and current_val > tolerance:
            return ReviewEvalMetricDelta(
                metric=metric,
                slice_dimension=slice_dimension,
                slice_value=slice_value,
                baseline=None,
                current=current_val,
                delta=current_val,
                direction=direction,
                status="regressed",
                detail=f"{metric} increased from unmeasured/0 to {current_val:.4f}.",
            )
        return ReviewEvalMetricDelta(
            metric=metric,
            slice_dimension=slice_dimension,
            slice_value=slice_value,
            baseline=None,
            current=current_val,
            delta=None,
            direction=direction,
            status="uncomparable",
            detail=f"{metric} newly measured at {current_val:.4f}.",
        )

    assert baseline_val is not None and current_val is not None
    delta = current_val - baseline_val
    if abs(delta) <= tolerance:
        return ReviewEvalMetricDelta(
            metric=metric,
            slice_dimension=slice_dimension,
            slice_value=slice_value,
            baseline=baseline_val,
            current=current_val,
            delta=delta,
            direction=direction,
            status="unchanged",
        )

    improved = delta > 0 if direction == "higher_is_better" else delta < 0
    return ReviewEvalMetricDelta(
        metric=metric,
        slice_dimension=slice_dimension,
        slice_value=slice_value,
        baseline=baseline_val,
        current=current_val,
        delta=delta,
        direction=direction,
        status="improved" if improved else "regressed",
        detail=f"{metric}: {baseline_val:.4f} -> {current_val:.4f} ({delta:+.4f})",
    )


def _compare_cost_metric(
    *,
    metric: str,
    slice_dimension: str,
    slice_value: str,
    baseline_val: int,
    current_val: int,
    regression_ratio: float,
    min_delta: int,
) -> ReviewEvalMetricDelta:
    base_f = float(baseline_val)
    curr_f = float(current_val)
    delta = curr_f - base_f
    if baseline_val == current_val:
        status: MetricDeltaStatus = "unchanged"
        detail = ""
    elif delta > 0:
        exceeds_ratio = (
            current_val > baseline_val * (1.0 + regression_ratio)
            if baseline_val > 0
            else current_val >= min_delta
        )
        if exceeds_ratio and delta >= min_delta:
            status = "regressed"
            detail = f"{metric}: {baseline_val} -> {current_val} (+{int(delta)})"
        else:
            status = "unchanged"
            detail = f"{metric}: within threshold ({baseline_val} -> {current_val})"
    else:
        improves_ratio = (
            current_val < baseline_val * (1.0 - regression_ratio) if baseline_val > 0 else False
        )
        if improves_ratio and abs(delta) >= min_delta:
            status = "improved"
            detail = f"{metric}: {baseline_val} -> {current_val} ({int(delta)})"
        else:
            status = "unchanged"
            detail = f"{metric}: within threshold ({baseline_val} -> {current_val})"

    return ReviewEvalMetricDelta(
        metric=metric,
        slice_dimension=slice_dimension,
        slice_value=slice_value,
        baseline=base_f,
        current=curr_f,
        delta=delta,
        direction="lower_is_better",
        status=status,
        detail=detail,
    )


def _compare_slice(
    current: ReviewEvalSliceMetrics,
    baseline: ReviewEvalSliceMetrics,
    *,
    metric_tolerance: float,
    latency_regression_ratio: float,
    min_latency_delta_ms: int,
    calls_regression_ratio: float,
) -> list[ReviewEvalMetricDelta]:
    dim = current.slice_dimension
    val = current.slice_value

    ratio_specs: tuple[tuple[str, MetricDirection], ...] = (
        ("blocker_recall", "higher_is_better"),
        ("precision", "higher_is_better"),
        ("false_refutation_rate", "lower_is_better"),
        ("unresolved_ledger_escape_rate", "lower_is_better"),
        ("tier1_coverage_ratio", "higher_is_better"),
        ("incomplete_rate", "lower_is_better"),
        ("failed_rate", "lower_is_better"),
        ("skipped_rate", "lower_is_better"),
    )
    deltas = [
        _compare_ratio_metric(
            metric=metric_name,
            slice_dimension=dim,
            slice_value=val,
            baseline_val=getattr(baseline, metric_name),
            current_val=getattr(current, metric_name),
            direction=direction,
            tolerance=metric_tolerance,
        )
        for metric_name, direction in ratio_specs
    ]
    deltas.append(
        _compare_cost_metric(
            metric="clean_control_false_positives",
            slice_dimension=dim,
            slice_value=val,
            baseline_val=baseline.clean_control_false_positives,
            current_val=current.clean_control_false_positives,
            regression_ratio=0.0,
            min_delta=1,
        )
    )
    deltas.append(
        _compare_cost_metric(
            metric="forbidden_false_positive_hits",
            slice_dimension=dim,
            slice_value=val,
            baseline_val=baseline.forbidden_false_positive_hits,
            current_val=current.forbidden_false_positive_hits,
            regression_ratio=0.0,
            min_delta=1,
        )
    )
    deltas.append(
        _compare_cost_metric(
            metric="wall_duration_ms",
            slice_dimension=dim,
            slice_value=val,
            baseline_val=baseline.wall_duration_ms,
            current_val=current.wall_duration_ms,
            regression_ratio=latency_regression_ratio,
            min_delta=min_latency_delta_ms,
        )
    )
    deltas.append(
        _compare_cost_metric(
            metric="provider_duration_ms",
            slice_dimension=dim,
            slice_value=val,
            baseline_val=baseline.provider_duration_ms,
            current_val=current.provider_duration_ms,
            regression_ratio=latency_regression_ratio,
            min_delta=min_latency_delta_ms,
        )
    )
    deltas.append(
        _compare_cost_metric(
            metric="total_calls",
            slice_dimension=dim,
            slice_value=val,
            baseline_val=baseline.total_calls,
            current_val=current.total_calls,
            regression_ratio=calls_regression_ratio,
            min_delta=1,
        )
    )
    return deltas


def compare_eval_reports(
    current: ReviewEvalMatrixReport,
    baseline: ReviewEvalMatrixReport,
    *,
    metric_tolerance: float = 1e-9,
    latency_regression_ratio: float = 0.25,
    min_latency_delta_ms: int = 100,
    calls_regression_ratio: float = 0.25,
) -> ReviewEvalBaselineDiff:
    """Deterministically compare `current` against a saved `baseline` evaluation matrix report."""
    if not current.case_results or not baseline.case_results:
        raise ReviewEvalError("Cannot compare empty evaluation reports")
    overall_deltas = _compare_slice(
        current.overall,
        baseline.overall,
        metric_tolerance=metric_tolerance,
        latency_regression_ratio=latency_regression_ratio,
        min_latency_delta_ms=min_latency_delta_ms,
        calls_regression_ratio=calls_regression_ratio,
    )

    slice_deltas: list[ReviewEvalMetricDelta] = []
    new_slices: list[str] = []
    missing_slices: list[str] = []

    dimensions: tuple[tuple[str, str], ...] = (
        ("risk_class", "by_risk_class"),
        ("diff_size_bucket", "by_diff_size_bucket"),
        ("runner", "by_runner"),
        ("model", "by_model"),
        ("policy_profile", "by_policy_profile"),
    )
    for dim_label, attr_name in dimensions:
        curr_map: Mapping[str, ReviewEvalSliceMetrics] = getattr(current, attr_name)
        base_map: Mapping[str, ReviewEvalSliceMetrics] = getattr(baseline, attr_name)
        curr_keys = set(curr_map)
        base_keys = set(base_map)

        for key in sorted(curr_keys - base_keys):
            new_slices.append(f"{dim_label}:{key}")
        for key in sorted(base_keys - curr_keys):
            missing_slices.append(f"{dim_label}:{key}")
        for key in sorted(curr_keys & base_keys):
            slice_deltas.extend(
                _compare_slice(
                    curr_map[key],
                    base_map[key],
                    metric_tolerance=metric_tolerance,
                    latency_regression_ratio=latency_regression_ratio,
                    min_latency_delta_ms=min_latency_delta_ms,
                    calls_regression_ratio=calls_regression_ratio,
                )
            )

    all_deltas = [*overall_deltas, *slice_deltas]
    regressions = [item for item in all_deltas if item.status == "regressed"]
    improvements = [item for item in all_deltas if item.status == "improved"]

    if regressions:
        summary = (
            f"Detected {len(regressions)} regression(s) and {len(improvements)} "
            f"improvement(s) comparing {current.suite_name!r} against {baseline.suite_name!r}."
        )
    else:
        summary = (
            f"No regressions detected ({len(improvements)} improvement(s)) "
            f"comparing {current.suite_name!r} against {baseline.suite_name!r}."
        )

    return ReviewEvalBaselineDiff(
        baseline_suite_name=baseline.suite_name,
        current_suite_name=current.suite_name,
        has_regressions=bool(regressions),
        overall_deltas=overall_deltas,
        slice_deltas=slice_deltas,
        regressions=regressions,
        improvements=improvements,
        new_slices=new_slices,
        missing_slices=missing_slices,
        summary=summary,
    )


__all__ = [
    "EvalExecutionOutcome",
    "EvalSourceKind",
    "ExpectedDefectOracle",
    "MaterializedEvalCase",
    "MetricDeltaStatus",
    "MetricDirection",
    "OracleSeverity",
    "ReviewEvalBaselineDiff",
    "ReviewEvalBlindingError",
    "ReviewEvalCase",
    "ReviewEvalCaseResult",
    "ReviewEvalError",
    "ReviewEvalMatrixReport",
    "ReviewEvalMetricDelta",
    "ReviewEvalSliceMetrics",
    "ReviewEvalSuiteFile",
    "ReviewEvalTarget",
    "RiskClass",
    "aggregate_slice_metrics",
    "build_blinded_spec",
    "build_eval_matrix_report",
    "build_skipped_case_result",
    "compare_eval_reports",
    "load_eval_report",
    "load_eval_suite",
    "match_findings_to_oracles",
    "materialize_eval_case",
    "merge_review_policy",
    "resolve_case_outcome",
    "run_review_eval_suite",
    "save_eval_report",
    "score_case_result",
    "verify_blinded_spec",
]
