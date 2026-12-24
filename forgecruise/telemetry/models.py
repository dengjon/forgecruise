"""Strict Pydantic wire contracts, hub configuration, and read models for ForgeCruise telemetry."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from forgecruise.models import (
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    NeedsHumanGate,
    RunPhase,
    RunStage,
    StepKind,
    StepStatus,
    validate_git_branch_name,
)
from forgecruise.projections import parse_iso_utc

MAX_OUTPUT_EXCERPT_BYTES = 16384
MAX_DIFF_EXCERPT_BYTES = 16384
HEARTBEAT_INTERVAL_SEC = 30
DEFAULT_FLUSH_DEADLINE_SEC = 2.0
MAX_HUB_CHANGES = 2000


def telemetry_hub_db_path(workspace_root: Path) -> Path:
    """Return the canonical isolated SQLite telemetry hub path for `workspace_root`."""
    return workspace_root / ".forgecruise" / "state" / "telemetry_hub.db"


def make_run_uid(source_incarnation: str, source_run_id: str) -> str:
    """Return a deterministic composite run identifier for hub change notifications."""
    return f"{source_incarnation}:{source_run_id}"


def canonical_entity_hash(model: BaseModel) -> str:
    """Return a deterministic SHA-256 digest of a strict Pydantic telemetry DTO."""
    canonical = json.dumps(
        model.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_non_empty(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty or whitespace")
    return cleaned


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _validate_iso_timestamp(value: str, *, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned or parse_iso_utc(cleaned) is None:
        raise ValueError(f"{field_name} must be a valid ISO-8601 UTC timestamp")
    return cleaned


def _validate_optional_iso_timestamp(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if parse_iso_utc(cleaned) is None:
        raise ValueError(f"{field_name} must be a valid ISO-8601 UTC timestamp")
    return cleaned


def _validate_utf8_byte_limit(value: str, *, max_bytes: int, field_name: str) -> str:
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field_name} exceeds maximum length of {max_bytes} UTF-8 bytes")
    return value


class TelemetryEntityKind(StrEnum):
    """Supported telemetry entity categories replicated to the telemetry hub."""

    RUN = "run"
    STEP = "step"
    FINDING = "finding"


class ExportedRun(BaseModel):
    """Strict wire representation of a worker run exported to the telemetry hub.

    Untrusted authority fields (`suggested_cli`, `boundary_approval`, `owner`) are
    deliberately omitted and rejected by `extra="forbid"`.
    """

    model_config = ConfigDict(extra="forbid")

    source_run_id: str = Field(min_length=1)
    spec_id: str = Field(min_length=1)
    spec_sha: str | None = None
    phase: RunPhase
    stage: RunStage = Field(default=RunStage.FULL)
    branch_name: str = Field(min_length=1)
    target_branch: str = Field(min_length=1)
    base_sha: str | None = None
    head_sha: str | None = None
    merge_sha: str | None = None
    autofix_round: int = Field(default=0, ge=0)
    max_autofix_rounds: int = Field(default=2, ge=0)
    pr_number: int | None = Field(default=None, ge=1)
    pr_url: str | None = None
    pr_approved: bool = False
    needs_human_gate: NeedsHumanGate | None = None
    had_human_intervention: bool = False
    status_reason: str = ""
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
    parent_source_incarnation: str | None = None
    parent_run_id: str | None = None
    imported_coding_ms: int = Field(default=0, ge=0)
    imported_autofix_ms: int = Field(default=0, ge=0)
    started_at: str
    updated_at: str
    finished_at: str | None = None
    source_rev: int = Field(ge=0)

    @field_validator("source_run_id")
    @classmethod
    def _validate_source_run_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="source_run_id")

    @field_validator("spec_id")
    @classmethod
    def _validate_spec_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="spec_id").upper()

    @field_validator("branch_name")
    @classmethod
    def _validate_branch_name(cls, value: str) -> str:
        try:
            return validate_git_branch_name(value, field_name="branch_name")
        except ValueError as exc:
            raise ValueError("branch_name is not a valid Git branch name") from exc

    @field_validator("target_branch")
    @classmethod
    def _validate_target_branch(cls, value: str) -> str:
        try:
            return validate_git_branch_name(value, field_name="target_branch")
        except ValueError as exc:
            raise ValueError("target_branch is not a valid Git branch name") from exc

    @field_validator(
        "spec_sha",
        "base_sha",
        "head_sha",
        "merge_sha",
        "pr_url",
        "executor_host",
        "ade_provider",
        "ade_workspace_ref",
        "coding_session_ref",
        "parent_source_incarnation",
        "parent_run_id",
    )
    @classmethod
    def _validate_optional_strings(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @field_validator("started_at")
    @classmethod
    def _validate_started_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, field_name="started_at")

    @field_validator("updated_at")
    @classmethod
    def _validate_updated_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, field_name="updated_at")

    @field_validator("finished_at")
    @classmethod
    def _validate_finished_at(cls, value: str | None) -> str | None:
        return _validate_optional_iso_timestamp(value, field_name="finished_at")


class ExportedStep(BaseModel):
    """Strict wire representation of an ordered timeline step exported to the telemetry hub."""

    model_config = ConfigDict(extra="forbid")

    source_run_id: str = Field(min_length=1)
    step_id: str = Field(min_length=1)
    seq: int = Field(ge=0)
    round_num: int = Field(default=0, ge=0)
    kind: StepKind
    status: StepStatus
    detail: str = ""
    output_excerpt: str = ""
    duration_ms: int = Field(default=0, ge=0)
    started_at: str
    finished_at: str | None = None
    source_rev: int = Field(ge=0)

    @field_validator("source_run_id")
    @classmethod
    def _validate_source_run_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="source_run_id")

    @field_validator("step_id")
    @classmethod
    def _validate_step_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="step_id")

    @field_validator("output_excerpt")
    @classmethod
    def _validate_output_excerpt(cls, value: str) -> str:
        return _validate_utf8_byte_limit(
            value, max_bytes=MAX_OUTPUT_EXCERPT_BYTES, field_name="output_excerpt"
        )

    @field_validator("started_at")
    @classmethod
    def _validate_started_at(cls, value: str) -> str:
        return _validate_iso_timestamp(value, field_name="started_at")

    @field_validator("finished_at")
    @classmethod
    def _validate_finished_at(cls, value: str | None) -> str | None:
        return _validate_optional_iso_timestamp(value, field_name="finished_at")


class ExportedFinding(BaseModel):
    """Strict wire representation of an independent review finding exported to the telemetry hub."""

    model_config = ConfigDict(extra="forbid")

    source_run_id: str = Field(min_length=1)
    finding_id: str = Field(min_length=1)
    origin_finding_id: str | None = None
    round_num: int = Field(default=0, ge=0)
    severity: FindingSeverity
    category: str = Field(default="correctness", min_length=1)
    title: str = Field(min_length=1)
    file_path: str | None = None
    line: int | None = Field(default=None, ge=1)
    detail: str = ""
    evidence_trace: str = ""
    spec_clause: str | None = None
    disposition: FindingDisposition = Field(default=FindingDisposition.ACTIVE)
    disposition_reason: str = ""
    delta: FindingDelta | None = None
    diff_excerpt: str = ""
    source_rev: int = Field(ge=0)

    @field_validator("source_run_id")
    @classmethod
    def _validate_source_run_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="source_run_id")

    @field_validator("finding_id")
    @classmethod
    def _validate_finding_id(cls, value: str) -> str:
        return _require_non_empty(value, field_name="finding_id")

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str) -> str:
        return _require_non_empty(value, field_name="category")

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        return _require_non_empty(value, field_name="title")

    @field_validator("origin_finding_id", "file_path", "spec_clause")
    @classmethod
    def _validate_optional_strings(cls, value: str | None) -> str | None:
        return _strip_optional(value)

    @field_validator("diff_excerpt")
    @classmethod
    def _validate_diff_excerpt(cls, value: str) -> str:
        return _validate_utf8_byte_limit(
            value, max_bytes=MAX_DIFF_EXCERPT_BYTES, field_name="diff_excerpt"
        )


class TelemetryBatchRequest(BaseModel):
    """Strict atomic telemetry ingestion envelope posted to `POST /ingest/batch`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    workspace_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    source_incarnation: str = Field(min_length=1)
    source_host: str = Field(min_length=1)
    source_status_rev: int = Field(ge=0)
    coverage_gap: bool = False
    runs: list[ExportedRun] = Field(default_factory=list)
    steps: list[ExportedStep] = Field(default_factory=list)
    findings: list[ExportedFinding] = Field(default_factory=list)

    @field_validator("workspace_id", "project_id", "source_incarnation", "source_host")
    @classmethod
    def _validate_non_empty_ids(cls, value: str, info: object) -> str:
        field_name = getattr(info, "field_name", "field")
        return _require_non_empty(value, field_name=str(field_name))


class TelemetryHeartbeatRequest(BaseModel):
    """Strict liveness heartbeat posted to `POST /ingest/heartbeat`."""

    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    source_incarnation: str = Field(min_length=1)
    source_host: str = Field(min_length=1)
    heartbeat_seq: int = Field(ge=0)
    active_run_ids: list[str] = Field(default_factory=list)

    @field_validator("workspace_id", "project_id", "source_incarnation", "source_host")
    @classmethod
    def _validate_non_empty_ids(cls, value: str, info: object) -> str:
        field_name = getattr(info, "field_name", "field")
        return _require_non_empty(value, field_name=str(field_name))

    @field_validator("active_run_ids")
    @classmethod
    def _validate_active_run_ids(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = _require_non_empty(item, field_name="active_run_ids[]")
            if cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized


class TelemetryHubConfig(BaseModel):
    """Lean hub collector and replica retention configuration."""

    model_config = ConfigDict(extra="forbid")

    token_env: str | None = None
    tokens_file: str | None = None
    max_batch_bytes: int = Field(default=1_048_576, ge=32768, le=10_485_760)
    stale_run_timeout_sec: int = Field(
        default=180,
        ge=95,
        le=86400,
    )
    retention_days: int = Field(default=90, ge=1, le=3650)

    @field_validator("token_env", "tokens_file")
    @classmethod
    def _strip_optional_paths(cls, value: str | None) -> str | None:
        return _strip_optional(value)


class RemoteRunRecord(ExportedRun):
    """Stored telemetry run record returned by read-only `SQLiteTelemetryHubStore` queries."""

    workspace_id: str
    project_id: str
    source_incarnation: str
    source_host: str
    run_uid: str
    last_heartbeat_at: str | None = None
    ingested_at: str


class RemoteStepRecord(ExportedStep):
    """Stored telemetry timeline step returned by read-only `SQLiteTelemetryHubStore` queries."""

    workspace_id: str
    project_id: str
    source_incarnation: str
    run_uid: str
    ingested_at: str


class RemoteFindingRecord(ExportedFinding):
    """Stored telemetry review finding returned by read-only `SQLiteTelemetryHubStore` queries."""

    workspace_id: str
    project_id: str
    source_incarnation: str
    run_uid: str
    ingested_at: str


class HubChangeRecord(BaseModel):
    """Bounded invalidation log entry stored in `hub_changes`."""

    model_config = ConfigDict(extra="forbid")

    seq: int
    project_id: str
    spec_id: str | None = None
    run_uid: str | None = None
    kind: str
    created_at: str


class SourceStatusRecord(BaseModel):
    """Monotonic source liveness and coverage status stored in `source_status`."""

    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    project_id: str
    source_incarnation: str
    source_host: str
    source_status_rev: int
    coverage_gap: bool
    last_heartbeat_seq: int | None = None
    last_heartbeat_at: str | None = None
    last_ingested_at: str


class TelemetryBatchResult(BaseModel):
    """Structured result returned by `ingest_batch` and `POST /ingest/batch`."""

    model_config = ConfigDict(extra="forbid")

    accepted_runs: int = 0
    ignored_runs: int = 0
    noop_runs: int = 0
    accepted_steps: int = 0
    ignored_steps: int = 0
    noop_steps: int = 0
    accepted_findings: int = 0
    ignored_findings: int = 0
    noop_findings: int = 0
    changes_recorded: int = 0


class TelemetryHeartbeatResult(BaseModel):
    """Structured result returned by `record_heartbeat` and `POST /ingest/heartbeat`."""

    model_config = ConfigDict(extra="forbid")

    applied: bool
    refreshed_runs: int
    heartbeat_seq: int


class TelemetryPruneResult(BaseModel):
    """Structured summary returned by `SQLiteTelemetryHubStore.prune_before`."""

    model_config = ConfigDict(extra="forbid")

    pruned_terminal_runs: int = 0
    pruned_abandoned_runs: int = 0
    pruned_steps: int = 0
    pruned_findings: int = 0
    tombstones_recorded: int = 0


class TelemetryHealthResponse(BaseModel):
    """Health response served by `GET /ingest/health`."""

    model_config = ConfigDict(extra="forbid")

    status: str
    version: str
    workspace_id: str
    sources_seen: int
