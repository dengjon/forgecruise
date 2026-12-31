"""Decoupled read-only LessonCurator gardening pass, brief compiler, and bounded checkpoint."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from forgecruise._safe_files import atomic_write_json_checked, read_json_nofollow
from forgecruise.config import WorkspaceContext, WorkspaceMode, state_dir_path
from forgecruise.detect import RunnerCapabilities
from forgecruise.harness.lesson_health import (
    LessonGitAuditResult,
    LessonHealthAttributionEvidence,
    collect_lesson_git_audit,
    compute_lesson_health_with_evidence,
    resolve_lesson_audit_ref,
)
from forgecruise.harness.lessons import FilesystemLessonStore, validate_lesson_id
from forgecruise.models import (
    FailureCluster,
    Lesson,
    LessonHealthFlag,
    LessonHealthSummary,
    LessonPriority,
    LessonStatus,
    ReasoningEffort,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    TimelineStep,
    utc_now_iso,
    validate_relative_repo_path,
)
from forgecruise.ops.evaluator import _format_safe_validation_error
from forgecruise.ops.harness_brief import (
    DEFAULT_MAX_BRIEF_BYTES,
    DEFAULT_MAX_EXCERPT_CHARS,
    ActiveSpecSummary,
    BriefInputError,
    _evict_in_order,
    _json_byte_len,
    _truncate_excerpt,
)
from forgecruise.ops.proposal_writer import (
    DEFAULT_MAX_NEW_LESSONS_PER_EVAL,
    DEFAULT_MAX_NEW_SPECS_PER_EVAL,
    DEFAULT_MAX_PENDING_PROPOSALS,
    CandidateLessonDraft,
    RejectedProposal,
    SpecProposal,
    _atomic_write_markdown_report,
    _redact_runner_error,
    materialize_candidate_lessons,
    materialize_review_required_specs,
)
from forgecruise.projections import (
    open_readonly_runtime_store,
    parse_iso_utc,
    query_project_harness_snapshot,
    redact_lesson,
    redact_lesson_health_summary,
    redact_text,
    resolve_lesson_evidence_scope,
)
from forgecruise.runners._protocol import (
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    SubprocessFn,
    _export_runner_json_schema,
    extract_final_json_object,
)
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner, _extract_codex_text
from forgecruise.specs import FilesystemSpecStore, SpecValidationError, slugify

DEFAULT_GARDEN_INTERVAL_SEC = 86400.0
DEFAULT_MIN_MERGES_FOR_GARDEN = 5
DEFAULT_MAX_NEW_LESSONS_PER_GARDEN = DEFAULT_MAX_NEW_LESSONS_PER_EVAL
DEFAULT_MAX_NEW_SPECS_PER_GARDEN = DEFAULT_MAX_NEW_SPECS_PER_EVAL
MAX_GARDEN_STATE_BYTES = 32 * 1024  # 32 KiB hard bound for garden_state.json
MAX_INEFFECTIVE_EXCERPTS = 20
MAX_REPORT_PATH_CHARS = 512
_MIN_LESSON_SNIPPET_CHARS = 6

GardenGitRunnerFn = Callable[[list[str], Path, float], subprocess.CompletedProcess[Any]]


class IneffectiveFindingExcerpt(BaseModel):
    """Bounded redacted finding excerpt linked to an ineffective or rebounded Lesson."""

    model_config = ConfigDict(extra="forbid")

    lesson_ids: list[str] = Field(min_length=1)
    run_id: str
    spec_id: str
    category: str
    severity: str
    file_path: str | None = None
    title: str
    excerpt: str = ""


class LessonGardenBrief(BaseModel):
    """Strictly read-only, redacted, byte-bounded input packet for `LessonCurator`."""

    model_config = ConfigDict(extra="forbid")

    generated_at: str = Field(default_factory=utc_now_iso)
    project_id: str
    merged_runs_count: int = Field(default=0, ge=0)
    evidence_scope: Literal["project", "owner_filtered", "unavailable"] = "project"
    active_lessons: list[Lesson] = Field(default_factory=list)
    candidate_lessons: list[Lesson] = Field(default_factory=list)
    deprecated_lessons: list[Lesson] = Field(default_factory=list)
    lesson_health: list[LessonHealthSummary] = Field(default_factory=list)
    failure_clusters: list[FailureCluster] = Field(default_factory=list)
    ineffective_finding_excerpts: list[IneffectiveFindingExcerpt] = Field(default_factory=list)
    active_specs: list[ActiveSpecSummary] = Field(default_factory=list)
    truncated: bool = False
    omitted_items_count: int = Field(default=0, ge=0)


class LessonEditProposal(BaseModel):
    """Proposal to refine an existing `active` Lesson via a new `candidate` replacement."""

    model_config = ConfigDict(extra="forbid")

    target_lesson_id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=160)
    applies_to_kinds: list[SpecKind] = Field(min_length=1)
    path_globs: list[str] = Field(min_length=1)
    cue: str = Field(min_length=1)
    guidance: str = Field(min_length=1)
    counterexample: str = Field(default="")
    priority: LessonPriority = Field(default=LessonPriority.NORMAL)
    target_categories: list[str] = Field(default_factory=list)
    target_cluster_keys: list[str] = Field(default_factory=list)
    rationale: str = Field(default="")

    @field_validator("target_lesson_id")
    @classmethod
    def _validate_target_id(cls, value: str) -> str:
        return validate_lesson_id(value)

    @field_validator("title", "cue", "guidance")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace")
        return cleaned

    @field_validator("path_globs")
    @classmethod
    def _clean_globs(cls, values: list[str]) -> list[str]:
        cleaned = [validate_relative_repo_path(v) for v in values if v and v.strip()]
        if not cleaned:
            raise ValueError("path_globs must contain at least one valid relative glob")
        return cleaned


class LessonMergeProposal(BaseModel):
    """Proposal to consolidate >= 2 overlapping Lessons into a new `candidate` Lesson."""

    model_config = ConfigDict(extra="forbid")

    source_lesson_ids: list[str] = Field(min_length=2)
    title: str = Field(min_length=1, max_length=160)
    applies_to_kinds: list[SpecKind] = Field(min_length=1)
    path_globs: list[str] = Field(min_length=1)
    cue: str = Field(min_length=1)
    guidance: str = Field(min_length=1)
    counterexample: str = Field(default="")
    priority: LessonPriority = Field(default=LessonPriority.NORMAL)
    target_categories: list[str] = Field(default_factory=list)
    target_cluster_keys: list[str] = Field(default_factory=list)
    rationale: str = Field(default="")

    @field_validator("source_lesson_ids")
    @classmethod
    def _validate_source_ids(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            norm = validate_lesson_id(raw)
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        if len(cleaned) < 2:
            raise ValueError("source_lesson_ids must contain at least 2 distinct Lesson IDs")
        return cleaned

    @field_validator("title", "cue", "guidance")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace")
        return cleaned

    @field_validator("path_globs")
    @classmethod
    def _clean_globs(cls, values: list[str]) -> list[str]:
        cleaned = [validate_relative_repo_path(v) for v in values if v and v.strip()]
        if not cleaned:
            raise ValueError("path_globs must contain at least one valid relative glob")
        return cleaned


class LessonDeprecateRecommendation(BaseModel):
    """Advisory-only deprecation recommendation (never auto-executed)."""

    model_config = ConfigDict(extra="forbid")

    lesson_id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)

    @field_validator("lesson_id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_lesson_id(value)

    @field_validator("rationale")
    @classmethod
    def _strip_rationale(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("rationale cannot be empty or whitespace")
        return cleaned


class LessonConflictNote(BaseModel):
    """Advisory-only note highlighting contradictory or conflicting Lessons."""

    model_config = ConfigDict(extra="forbid")

    lesson_ids: list[str] = Field(min_length=2)
    analysis: str = Field(min_length=1)

    @field_validator("lesson_ids")
    @classmethod
    def _validate_ids(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            norm = validate_lesson_id(raw)
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        if len(cleaned) < 2:
            raise ValueError("lesson_ids must contain at least 2 distinct Lesson IDs")
        return cleaned

    @field_validator("analysis")
    @classmethod
    def _strip_analysis(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("analysis cannot be empty or whitespace")
        return cleaned


class LessonMaintenanceDecision(BaseModel):
    """Strict structured JSON decision emitted by the read-only `LessonCurator`."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    edit_proposals: list[LessonEditProposal] = Field(default_factory=list)
    merge_proposals: list[LessonMergeProposal] = Field(default_factory=list)
    deprecate_recommendations: list[LessonDeprecateRecommendation] = Field(default_factory=list)
    conflict_notes: list[LessonConflictNote] = Field(default_factory=list)
    graduation_spec_proposals: list[SpecProposal] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _strip_summary(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("summary cannot be empty or whitespace")
        return cleaned


class ProjectGardenState(BaseModel):
    """Compact per-project Lesson gardening cooldown watermark."""

    model_config = ConfigDict(extra="forbid")

    last_gardened_at: str | None = None
    last_gardened_merged_count: int = Field(default=0, ge=0)
    last_report_path: str | None = None


class GardenState(BaseModel):
    """Independent bounded checkpoint at `.forgecruise/state/self_evolve/garden_state.json`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    projects: dict[str, ProjectGardenState] = Field(default_factory=dict)


class LessonGardenRunResult(BaseModel):
    """Complete outcome of one guarded LessonCurator gardening pass."""

    model_config = ConfigDict(extra="forbid")

    gardened: bool = False
    skipped: bool = False
    skip_reason: str | None = None
    dry_run: bool = False
    decision: LessonMaintenanceDecision | None = None
    created_lesson_ids: list[str] = Field(default_factory=list)
    created_spec_ids: list[str] = Field(default_factory=list)
    planned_lessons: list[str] = Field(default_factory=list)
    planned_specs: list[str] = Field(default_factory=list)
    deprecate_commands: list[str] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)
    report_path: str | None = None
    gardened_at: str = Field(default_factory=utc_now_iso)


class LessonCuratorAdapter(Protocol):
    """Injectable protocol for running a read-only Lesson gardening pass."""

    def curate(self, brief: LessonGardenBrief) -> LessonMaintenanceDecision:
        """Analyze `brief` and return a structured `LessonMaintenanceDecision`."""
        ...


def _serialized_garden_state_bytes(payload: dict[str, Any]) -> int:
    return len(
        (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    )


def load_garden_state(state_path: Path) -> GardenState:
    """Load `garden_state.json` safely with `O_NOFOLLOW` and `MAX_GARDEN_STATE_BYTES` cap."""
    data, exists, err = read_json_nofollow(state_path, max_bytes=MAX_GARDEN_STATE_BYTES)
    if not exists:
        return GardenState()
    if err is not None or data is None:
        raise ValueError(f"Cannot load garden state {state_path}: {redact_text(err or 'empty')}")
    try:
        return GardenState.model_validate(data)
    except ValidationError as exc:
        raise ValueError(
            f"Invalid garden state schema at {state_path}: {redact_text(str(exc))}"
        ) from exc


def save_garden_state(
    state_path: Path,
    state: GardenState,
    *,
    state_dir: Path | None = None,
) -> None:
    """Persist `garden_state.json` atomically with symlink checks and hard 32 KiB size cap."""
    bounded_projects: dict[str, ProjectGardenState] = {}
    for proj_id, entry in state.projects.items():
        clean_proj = redact_text(proj_id).strip()[:120]
        if not clean_proj:
            continue
        clean_report = (
            redact_text(entry.last_report_path).strip()[:MAX_REPORT_PATH_CHARS]
            if entry.last_report_path
            else None
        )
        bounded_projects[clean_proj] = ProjectGardenState(
            last_gardened_at=entry.last_gardened_at,
            last_gardened_merged_count=max(0, entry.last_gardened_merged_count),
            last_report_path=clean_report,
        )

    compacted = GardenState(schema_version=state.schema_version, projects=bounded_projects)
    payload = compacted.model_dump(mode="json")

    if _serialized_garden_state_bytes(payload) > MAX_GARDEN_STATE_BYTES:
        # Evict oldest project watermarks first until strictly within MAX_GARDEN_STATE_BYTES.
        ordered_keys = sorted(
            bounded_projects.keys(),
            key=lambda k: (bounded_projects[k].last_gardened_at or "", k),
        )
        for key in ordered_keys:
            if _serialized_garden_state_bytes(payload) <= MAX_GARDEN_STATE_BYTES:
                break
            del payload["projects"][key]

    if _serialized_garden_state_bytes(payload) > MAX_GARDEN_STATE_BYTES:
        raise ValueError(
            f"Compacted garden_state.json still exceeds {MAX_GARDEN_STATE_BYTES} bytes"
        )

    resolved_state_dir = state_dir if state_dir is not None else state_path.parent
    atomic_write_json_checked(state_path, payload, state_dir=resolved_state_dir)


def _adapt_git_runner_to_bytes(
    git_runner: GardenGitRunnerFn | None,
) -> Callable[[list[str], Path, float], subprocess.CompletedProcess[bytes]] | None:
    if git_runner is None:
        return None

    def _wrapped(
        argv: list[str], repo_dir: Path, timeout_sec: float
    ) -> subprocess.CompletedProcess[bytes]:
        proc = git_runner(argv, repo_dir, timeout_sec)
        stdout = (
            proc.stdout
            if isinstance(proc.stdout, bytes)
            else str(proc.stdout or "").encode("utf-8", errors="replace")
        )
        stderr = (
            proc.stderr
            if isinstance(proc.stderr, bytes)
            else str(proc.stderr or "").encode("utf-8", errors="replace")
        )
        return subprocess.CompletedProcess(
            args=proc.args,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )

    return _wrapped


def _collect_ineffective_finding_excerpts(
    *,
    lessons: Sequence[Lesson],
    health_summaries: Sequence[LessonHealthSummary],
    runs: Sequence[RunRecord],
    findings: Sequence[ReviewFinding],
    steps: Sequence[TimelineStep] = (),
    specs_by_id: Mapping[str, SpecContract] | Mapping[tuple[str, str], SpecContract] | None = None,
    project_id: str | None = None,
    attribution_evidence: Mapping[tuple[str, str], LessonHealthAttributionEvidence] | None = None,
    max_excerpts: int = MAX_INEFFECTIVE_EXCERPTS,
    max_excerpt_chars: int = DEFAULT_MAX_EXCERPT_CHARS,
) -> list[IneffectiveFindingExcerpt]:
    """Extract bounded whole-payload-redacted findings strictly from attributed health evidence."""
    ineffective_keys: set[tuple[str, str]] = set()
    rebound_keys: set[tuple[str, str]] = set()
    for summary in health_summaries:
        s_proj = (summary.project_id if summary.project_id is not None else project_id) or ""
        skey = (s_proj.strip(), summary.lesson_id)
        if LessonHealthFlag.INEFFECTIVE in summary.flags:
            ineffective_keys.add(skey)
        if LessonHealthFlag.DEPRECATED_REBOUND in summary.flags:
            rebound_keys.add(skey)

    if not ineffective_keys and not rebound_keys:
        return []

    evidence_map = attribution_evidence
    if evidence_map is None:
        _computed_summaries, evidence_map = compute_lesson_health_with_evidence(
            lessons=lessons,
            runs=runs,
            steps=steps,
            findings=findings,
            specs_by_id=specs_by_id,
            project_id=project_id,
        )

    finding_key_to_lessons: dict[tuple[str, str, int, str], list[str]] = {}
    for skey in sorted(ineffective_keys | rebound_keys):
        ev = evidence_map.get(skey)
        if ev is None:
            continue
        eligible_keys: set[tuple[str, str, int, str]] = set()
        if skey in ineffective_keys:
            eligible_keys.update(ev.recurrence_finding_keys)
        if skey in rebound_keys:
            eligible_keys.update(ev.rebound_finding_keys)
        for fkey in eligible_keys:
            linked = finding_key_to_lessons.setdefault(fkey, [])
            if ev.lesson_id not in linked:
                linked.append(ev.lesson_id)

    if not finding_key_to_lessons:
        return []

    runs_by_key: dict[tuple[str, str], RunRecord] = {}
    distinct_projects: set[str] = set()
    run_keys_by_id: dict[str, list[tuple[str, str]]] = {}
    for run in runs:
        eff_proj = (run.project_id or project_id or "").strip()
        rkey = (eff_proj, run.id)
        if rkey not in runs_by_key:
            runs_by_key[rkey] = run
            distinct_projects.add(eff_proj)
            run_keys_by_id.setdefault(run.id, []).append(rkey)
    single_proj = next(iter(distinct_projects)) if len(distinct_projects) == 1 else None

    excerpts: list[IneffectiveFindingExcerpt] = []
    excerpt_index_by_dedupe: dict[tuple[str, str, str], int] = {}
    for finding in findings:
        f_proj = (finding.project_id or "").strip()
        if f_proj:
            rkey_opt: tuple[str, str] | None = (f_proj, finding.run_id)
        elif single_proj is not None:
            rkey_opt = (single_proj, finding.run_id)
        else:
            matches = run_keys_by_id.get(finding.run_id, [])
            rkey_opt = matches[0] if len(matches) == 1 else None
        if rkey_opt is None:
            continue
        matched_run = runs_by_key.get(rkey_opt)
        if matched_run is None:
            continue
        fkey = (rkey_opt[0], finding.run_id, finding.round_num, finding.id)
        linked_lessons = finding_key_to_lessons.get(fkey)
        if not linked_lessons:
            continue

        dedupe_key = (
            rkey_opt[0],
            finding.run_id,
            (finding.origin_finding_id or finding.id).strip(),
        )
        existing_idx = excerpt_index_by_dedupe.get(dedupe_key)
        if existing_idx is not None:
            merged_ids = sorted(set(excerpts[existing_idx].lesson_ids) | set(linked_lessons))
            excerpts[existing_idx] = excerpts[existing_idx].model_copy(
                update={"lesson_ids": merged_ids}
            )
            continue
        if len(excerpts) >= max_excerpts:
            continue

        raw_excerpt = finding.detail.strip() or finding.evidence_trace.strip() or finding.title
        excerpt_index_by_dedupe[dedupe_key] = len(excerpts)
        excerpts.append(
            IneffectiveFindingExcerpt(
                lesson_ids=sorted(linked_lessons),
                run_id=finding.run_id,
                spec_id=matched_run.spec_id,
                category=finding.category.strip().lower(),
                severity=finding.severity.value,
                file_path=redact_text(finding.file_path) if finding.file_path else None,
                title=_truncate_excerpt(finding.title, max_excerpt_chars),
                excerpt=_truncate_excerpt(raw_excerpt, max_excerpt_chars),
            )
        )
    return excerpts


def _is_unactionable_health_entry(entry: Mapping[str, Any]) -> bool:
    """Return True for unflagged or churn-only (`high_code_churn`-only) health summaries."""
    raw_flags = entry.get("flags") or []
    return not raw_flags or set(raw_flags) <= {LessonHealthFlag.HIGH_CODE_CHURN.value}


def _enforce_garden_brief_byte_budget(
    brief: LessonGardenBrief,
    *,
    max_brief_bytes: int,
) -> LessonGardenBrief:
    """Enforce final UTF-8 JSON byte size by dropping whole low-priority items with counts.

    Evicts unflagged and churn-only unactionable `lesson_health` entries BEFORE dropping
    paired `ineffective_finding_excerpts` and `active_specs`.
    """
    if max_brief_bytes <= 0:
        return brief
    data = brief.model_dump(mode="json")
    if _json_byte_len(data) <= max_brief_bytes:
        return brief

    data["truncated"] = True
    omitted = 0

    def _drop_list(key: str, order: Sequence[int]) -> None:
        nonlocal omitted
        lst: list[Any] = data[key]
        if not lst or not order:
            return
        cur_size = _json_byte_len(data)
        if cur_size <= max_brief_bytes:
            return
        before_len = len(lst)
        _evict_in_order(lst, order, cur_size - max_brief_bytes)
        dropped = before_len - len(lst)
        if dropped > 0:
            omitted += dropped
            data["omitted_items_count"] = omitted

    # 1. lesson_health: unflagged then churn-only unactionable entries (before excerpts/specs)
    health_items: list[dict[str, Any]] = data["lesson_health"]
    unflagged_health = [
        i for i in range(len(health_items) - 1, -1, -1) if not health_items[i].get("flags")
    ]
    churn_only_health = [
        i
        for i in range(len(health_items) - 1, -1, -1)
        if health_items[i].get("flags")
        and set(health_items[i]["flags"]) <= {LessonHealthFlag.HIGH_CODE_CHURN.value}
    ]
    _drop_list("lesson_health", [*unflagged_health, *churn_only_health])

    # 2. ineffective_finding_excerpts (tail)
    _drop_list(
        "ineffective_finding_excerpts",
        range(len(data["ineffective_finding_excerpts"]) - 1, -1, -1),
    )
    # 3. active_specs (tail)
    _drop_list("active_specs", range(len(data["active_specs"]) - 1, -1, -1))
    # 4. failure_clusters (lowest occurrence_count first)
    clusters: list[dict[str, Any]] = data["failure_clusters"]
    cluster_order = sorted(
        range(len(clusters)),
        key=lambda i: (int(clusters[i].get("occurrence_count", 0)), -i),
    )
    _drop_list("failure_clusters", cluster_order)
    # 5. deprecated_lessons (tail)
    _drop_list("deprecated_lessons", range(len(data["deprecated_lessons"]) - 1, -1, -1))
    # 6. candidate_lessons (tail)
    _drop_list("candidate_lessons", range(len(data["candidate_lessons"]) - 1, -1, -1))
    # 7. Remaining actionable lesson_health (tail)
    _drop_list("lesson_health", range(len(data["lesson_health"]) - 1, -1, -1))
    # 8. active_lessons (tail)
    _drop_list("active_lessons", range(len(data["active_lessons"]) - 1, -1, -1))

    # Final exact check in case `omitted_items_count` digits pushed 1-2 bytes over the cap.
    while _json_byte_len(data) > max_brief_bytes:
        progressed = False
        # Still prefer dropping any remaining unflagged / churn-only health entry first.
        rem_health: list[dict[str, Any]] = data["lesson_health"]
        for idx in range(len(rem_health) - 1, -1, -1):
            if _is_unactionable_health_entry(rem_health[idx]):
                rem_health.pop(idx)
                omitted += 1
                data["omitted_items_count"] = omitted
                progressed = True
                break
        if progressed:
            continue
        for key in (
            "ineffective_finding_excerpts",
            "active_specs",
            "failure_clusters",
            "deprecated_lessons",
            "candidate_lessons",
            "lesson_health",
            "active_lessons",
        ):
            lst = data[key]
            if lst:
                lst.pop()
                omitted += 1
                data["omitted_items_count"] = omitted
                progressed = True
                break
        if not progressed:
            break

    data["omitted_items_count"] = omitted
    return LessonGardenBrief.model_validate(data)


def build_lesson_garden_brief(
    ctx: WorkspaceContext,
    *,
    watch_branch: str | None = None,
    pinned_ref: str | None = None,
    git_runner: GardenGitRunnerFn | None = None,
    max_brief_bytes: int = DEFAULT_MAX_BRIEF_BYTES,
    max_excerpt_chars: int = DEFAULT_MAX_EXCERPT_CHARS,
    now_utc: datetime | None = None,
) -> LessonGardenBrief:
    """Compile a strictly read-only, redacted, byte-bounded `LessonGardenBrief`.

    Reads SQLite strictly in `mode=ro`, loads Lessons via `O_NOFOLLOW`, collects opt-in
    Git glob/churn audit, redacts whole text payloads before clipping (`LES-012`), and
    bounds serialized JSON size by dropping whole low-priority items with omission counts.
    """
    store_res = open_readonly_runtime_store(ctx.runtime_db)
    if store_res.status in {"error", "migration_required"}:
        detail = redact_text(store_res.error or f"runtime store status={store_res.status}")
        raise BriefInputError(
            f"Cannot open runtime database read-only at {ctx.runtime_db}: {detail}"
        )

    runs: list[RunRecord] = []
    steps: list[TimelineStep] = []
    findings: list[ReviewFinding] = []
    clusters: list[FailureCluster] = []

    try:
        try:
            spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
            all_specs: list[SpecContract] = spec_store.list_specs(include_archived=True)
        except (OSError, ValueError) as exc:
            raise BriefInputError(
                f"Failed reading Spec contracts under {ctx.specs_root}: {redact_text(str(exc))}"
            ) from exc

        if store_res.status == "ok" and store_res.store is not None:
            store = store_res.store
            try:
                runs = store.list_runs()
                steps = store.list_all_steps()
                findings = store.list_all_findings()
                snapshot = query_project_harness_snapshot(
                    ctx,
                    specs=all_specs,
                    store=store,
                    redact=True,
                )
                clusters = list(snapshot.clusters)
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                raise BriefInputError(
                    f"Failed querying runtime database {ctx.runtime_db}: {redact_text(str(exc))}"
                ) from exc
    finally:
        if store_res.store is not None:
            store_res.store.close()

    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
    lessons, lesson_errors = lesson_store.list_lessons_with_errors()
    if lesson_errors:
        raise BriefInputError(
            f"Unreadable or invalid lesson YAML under {ctx.lessons_dir}: "
            f"{redact_text('; '.join(lesson_errors))}"
        )

    git_audit: dict[str, LessonGitAuditResult] = {}
    if ctx.target_repo.is_dir() and lessons:
        adapted_git_runner = _adapt_git_runner_to_bytes(git_runner)
        pinned_audit_ref = (
            pinned_ref
            if pinned_ref is not None
            else resolve_lesson_audit_ref(
                ctx.target_repo,
                watch_branch=watch_branch,
                default_branch=ctx.config.default_branch,
                git_runner=adapted_git_runner,
            )
        )
        git_audit = collect_lesson_git_audit(
            ctx.target_repo,
            lessons,
            policy=ctx.config.lesson_policy,
            git_runner=adapted_git_runner,
            pinned_ref=pinned_audit_ref,
        )

    evidence_scope = resolve_lesson_evidence_scope(
        runtime_status=store_res.status,
        owner=None,
    )
    specs_by_id = {spec.id.strip().upper(): spec for spec in all_specs}
    raw_health_summaries, attribution_evidence = compute_lesson_health_with_evidence(
        lessons=lessons,
        runs=runs,
        steps=steps,
        findings=findings,
        specs_by_id=specs_by_id,
        policy=ctx.config.lesson_policy,
        project_id=ctx.project_id,
        evidence_scope=evidence_scope,
        git_audit_by_lesson=git_audit,
        now=now_utc,
    )
    health_summaries = [redact_lesson_health_summary(item) for item in raw_health_summaries]

    redacted_lessons = [redact_lesson(item) for item in lessons]
    active_lessons = [item for item in redacted_lessons if item.status == LessonStatus.ACTIVE]
    candidate_lessons = [item for item in redacted_lessons if item.status == LessonStatus.CANDIDATE]
    deprecated_lessons = [
        item for item in redacted_lessons if item.status == LessonStatus.DEPRECATED
    ]

    bounded_clusters = [
        cluster.model_copy(
            update={
                "sample_title": _truncate_excerpt(cluster.sample_title, max_excerpt_chars),
                "sample_reason": _truncate_excerpt(cluster.sample_reason, max_excerpt_chars),
                "latest_evidence": [],
            }
        )
        for cluster in clusters
    ]

    ineffective_excerpts = _collect_ineffective_finding_excerpts(
        lessons=lessons,
        health_summaries=raw_health_summaries,
        runs=runs,
        findings=findings,
        steps=steps,
        specs_by_id=specs_by_id,
        project_id=ctx.project_id,
        attribution_evidence=attribution_evidence,
        max_excerpt_chars=max_excerpt_chars,
    )

    active_specs = [
        ActiveSpecSummary(
            id=spec.id,
            slug=spec.slug,
            status=spec.status,
            kind=spec.kind,
            title=redact_text(spec.title),
            target_branch=spec.target_branch,
            depends_on=list(spec.depends_on),
            allowed_paths=list(spec.allowed_paths),
            spec_approved=spec.spec_approved,
        )
        for spec in all_specs
        if not spec.archived
    ]

    merged_runs_count = sum(1 for run in runs if run.phase == RunPhase.MERGED)
    brief = LessonGardenBrief(
        project_id=ctx.project_id or ctx.config.project_name,
        merged_runs_count=merged_runs_count,
        evidence_scope=evidence_scope,
        active_lessons=active_lessons,
        candidate_lessons=candidate_lessons,
        deprecated_lessons=deprecated_lessons,
        lesson_health=health_summaries,
        failure_clusters=bounded_clusters,
        ineffective_finding_excerpts=ineffective_excerpts,
        active_specs=active_specs,
    )
    return _enforce_garden_brief_byte_budget(brief, max_brief_bytes=max_brief_bytes)


def build_curator_prompt(brief: LessonGardenBrief) -> str:
    """Build a strictly read-only LessonCurator prompt from `LessonGardenBrief`."""
    brief_json = json.dumps(
        brief.model_dump(mode="json"),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    lines = [
        "# ForgeCruise LessonCurator Gardening Pass (Read-Only)",
        "You are a decoupled read-only engineering knowledge curator.",
        "You NEVER directly edit, activate, deprecate, or archive existing Lesson files.",
        "",
        "## Mandate",
        "- Inspect active, candidate, and deprecated Lessons with health flags, Git glob/churn "
        "audits, recurring failure clusters, and ineffective/rebound finding excerpts.",
        "- Propose `edit_proposals` to refine ineffective, high-churn, or stale active Lessons "
        "(materialized strictly as NEW `candidate` Lessons with `proposed_replaces: [target_id]`).",
        "- Propose `merge_proposals` to consolidate >= 2 overlapping Lessons into one concise "
        "`candidate` Lesson with `proposed_replaces: [id1, id2, ...]`.",
        "- Emit advisory-only `deprecate_recommendations` and `conflict_notes` for human review.",
        "- Propose `graduation_spec_proposals` ONLY for high-frequency or recurring invariants "
        "suitable for deterministic lint/test/CI/boundary guardrails. NEVER copy or quote raw "
        "Lesson `cue`, `guidance`, or `counterexample` wording into graduation Spec bodies so "
        "downstream Independent Review remains epistemically isolated.",
        "- Never duplicate an existing Spec listed in `active_specs`; keep `allowed_paths` narrow.",
        "- Emit strictly one valid JSON object matching the LessonMaintenanceDecision schema.",
        "",
        "## Read-Only Lesson Garden Brief (JSON)",
        "```json",
        brief_json,
        "```",
    ]
    return "\n".join(lines)


class SubprocessLessonCurator:
    """Headless read-only stdin subprocess curator delegating to Codex/Antigravity runners."""

    def __init__(
        self,
        *,
        runner_kind: Literal["codex", "antigravity"] = "codex",
        binary: str | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        timeout_sec: int = DEFAULT_REVIEW_TIMEOUT_SEC,
        runner_fn: SubprocessFn | None = None,
        stop_event: threading.Event | None = None,
        capabilities: RunnerCapabilities | None = None,
        probe_capabilities_fn: Callable[[], RunnerCapabilities] | None = None,
    ) -> None:
        self.runner_kind: Literal["codex", "antigravity"] = runner_kind
        default_bin = "codex" if runner_kind == "codex" else "agy"
        chosen = binary or default_bin
        self.binary = shutil.which(chosen) or chosen
        self.model = model.strip() if isinstance(model, str) and model.strip() else None
        self.effort = effort
        self.timeout_sec = timeout_sec
        self._runner_fn = runner_fn
        self._stop_event = stop_event
        self._capabilities: RunnerCapabilities | None = (
            capabilities.model_copy(deep=True) if capabilities is not None else None
        )
        self._probe_capabilities_fn = probe_capabilities_fn
        self.last_cwd: Path | None = None

        self._codex_runner: CodexRunner | None = None
        self._agy_runner: AntigravityRunner | None = None
        if runner_kind == "codex":
            self._codex_runner = CodexRunner(
                codex_bin=chosen,
                model=self.model,
                effort=self.effort,
                timeout_sec=timeout_sec,
                runner_fn=runner_fn,
                stop_event=stop_event,
                capabilities=capabilities,
            )
            self.binary = self._codex_runner.codex_bin
        else:
            self._agy_runner = AntigravityRunner(
                agy_bin=chosen,
                model=self.model,
                effort=self.effort,
                timeout_sec=timeout_sec,
                runner_fn=runner_fn,
                stop_event=stop_event,
                capabilities=capabilities,
            )
            self.binary = self._agy_runner.agy_bin

    def probe_capabilities(self, *, bypass_cache: bool = False) -> RunnerCapabilities:
        """Return probed `RunnerCapabilities` delegating to the underlying core runner."""
        if self._capabilities is not None and not bypass_cache:
            return self._capabilities.model_copy(deep=True)
        if self._probe_capabilities_fn is not None:
            return self._probe_capabilities_fn()
        if self._codex_runner is not None:
            return self._codex_runner.probe_capabilities(bypass_cache=bypass_cache)
        assert self._agy_runner is not None
        return self._agy_runner.probe_capabilities(bypass_cache=bypass_cache)

    def _codex_review_flags(self) -> list[str]:
        caps = self.probe_capabilities()
        if not caps.supports_readonly_review or not caps.review_flags:
            detail = caps.error or (
                f"Codex binary {self.binary!r} does not advertise `--sandbox read-only` "
                "for read-only lesson curation."
            )
            raise RunnerExecutionError(
                f"Codex read-only lesson curation unavailable for {self.binary!r}: {detail}"
            )
        return list(caps.review_flags)

    def _antigravity_review_flags(self) -> list[str]:
        caps = self.probe_capabilities()
        if not caps.supports_readonly_review or not caps.review_flags:
            detail = caps.error or (
                f"Antigravity binary {self.binary!r} does not advertise `--sandbox` "
                "for read-only lesson curation."
            )
            raise RunnerExecutionError(
                f"Antigravity read-only lesson curation unavailable for {self.binary!r}: {detail}"
            )
        return list(caps.review_flags)

    def curate(
        self,
        brief: LessonGardenBrief,
        *,
        stop_event: threading.Event | None = None,
    ) -> LessonMaintenanceDecision:
        """Execute read-only curation in a `0o555` isolated temp cwd with zero write tools."""
        prompt = build_curator_prompt(brief)
        schema_json = _export_runner_json_schema(
            LessonMaintenanceDecision,
            openai_strict=(self.runner_kind == "codex"),
        )

        runner_error: RunnerExecutionError | None = None
        parsed: Any = None
        with tempfile.TemporaryDirectory(prefix="fc-lesson-garden-") as raw_tmp:
            tmp_root = Path(raw_tmp)
            ro_cwd = tmp_root / "ro_cwd"
            ro_cwd.mkdir(mode=0o700)
            os.chmod(ro_cwd, 0o555)
            self.last_cwd = ro_cwd
            try:
                if self._codex_runner is not None:
                    review_flags = self._codex_review_flags()
                    schema_path = tmp_root / "garden_decision_schema.json"
                    schema_path.write_text(schema_json, encoding="utf-8")
                    argv = [
                        self.binary,
                        "exec",
                        "--json",
                        "--skip-git-repo-check",
                        *review_flags,
                        "--output-schema",
                        str(schema_path),
                        *self._codex_runner._model_effort_flags(model=None, effort=None),
                        "--",
                        "-",
                    ]
                    stdout, _elapsed = self._codex_runner._invoke(
                        argv,
                        prompt=prompt,
                        cwd=ro_cwd,
                        timeout_sec=self.timeout_sec,
                        stop_event=stop_event,
                    )
                    text = _extract_codex_text(stdout, final_only=True)
                    parsed = extract_final_json_object(
                        text,
                        expected_key="summary",
                        error_label="valid LessonMaintenanceDecision JSON",
                    )
                else:
                    assert self._agy_runner is not None
                    review_flags = self._antigravity_review_flags()
                    argv = [
                        *self._agy_runner._base_flags(timeout_sec=self.timeout_sec),
                        *review_flags,
                        "--json-schema",
                        schema_json,
                    ]
                    envelope, stdout, _elapsed = self._agy_runner._invoke(
                        argv,
                        prompt=prompt,
                        cwd=ro_cwd,
                        timeout_sec=self.timeout_sec,
                        stop_event=stop_event,
                    )
                    structured = envelope.get("structured_output")
                    if isinstance(structured, dict):
                        parsed = structured
                    else:
                        text = str(envelope.get("response") or "").strip() or stdout.strip()
                        parsed = extract_final_json_object(
                            text,
                            expected_key="summary",
                            error_label="valid LessonMaintenanceDecision JSON",
                        )
            except RunnerExecutionError as exc:
                runner_error = _redact_runner_error(exc)
            finally:
                with suppress(OSError):
                    os.chmod(ro_cwd, 0o700)

        if runner_error is not None:
            raise runner_error

        validation_detail: str | None = None
        try:
            return LessonMaintenanceDecision.model_validate(parsed)
        except ValidationError as exc:
            validation_detail = _format_safe_validation_error(exc, LessonMaintenanceDecision)
        raise RunnerExecutionError(
            "Curator output failed LessonMaintenanceDecision schema validation: "
            f"{validation_detail}"
        )


def _collect_forbidden_lesson_snippets(lessons: Sequence[Lesson]) -> list[str]:
    """Collect raw and redacted `cue`/`guidance`/`counterexample` strings for scrubbing."""
    snippets: set[str] = set()
    for lesson in lessons:
        for raw_val in (lesson.cue, lesson.guidance, lesson.counterexample):
            for variant in (raw_val, redact_text(raw_val)):
                stripped = variant.strip()
                if stripped:
                    snippets.add(stripped)
                for line in stripped.splitlines():
                    line_clean = line.strip()
                    if len(line_clean) >= 8:
                        snippets.add(line_clean)
    return sorted(snippets, key=len, reverse=True)


def _identifier_variants(text: str, *, spec_field: bool = False) -> set[str]:
    """Match literal text and slug forms that preserve the lesson's words."""
    variants = {text.casefold()}
    # slugify drops non-ASCII characters after NFKD, sometimes leaving only "master"
    # or "pytest". Always check the actual normalized identifier on the Spec side.
    if not spec_field and not unicodedata.normalize("NFKD", text).isascii():
        return variants
    with suppress(SpecValidationError):  # Punctuation-only text has no slug.
        slug = slugify(text)
        if len(slug) >= _MIN_LESSON_SNIPPET_CHARS:
            variants.add(slug)
    return variants


def scrub_lesson_guidance_text(text: str, forbidden_snippets: Sequence[str]) -> str:
    """Redact whole payload and strip any raw Lesson `cue`/`guidance`/`counterexample` text."""
    cleaned = redact_text(text)
    for snippet in forbidden_snippets:
        if not snippet:
            continue
        tokens = snippet.split()
        if tokens:
            pattern = re.compile(r"\s+".join(map(re.escape, tokens)), re.IGNORECASE)
            cleaned = pattern.sub("[omitted lesson guidance]", cleaned)
    return cleaned


def _format_deprecate_command(ctx: WorkspaceContext, lesson_id: str) -> str:
    norm_id = validate_lesson_id(lesson_id)
    cmd = f"forgecruise lesson deprecate {shlex.quote(norm_id)}"
    if ctx.mode == WorkspaceMode.MULTI_PROJECT and ctx.project_id:
        cmd += f" --project {shlex.quote(ctx.project_id)}"
    return cmd


def _check_garden_cooldown(
    *,
    merged_runs_count: int,
    last_gardened_at: str | None,
    last_gardened_merged_count: int,
    garden_interval_sec: float,
    min_merges_for_garden: int,
    force_garden: bool,
    now_utc: datetime,
) -> str | None:
    if force_garden:
        return None
    if last_gardened_at and garden_interval_sec > 0:
        prev_dt = parse_iso_utc(last_gardened_at)
        if prev_dt is not None:
            elapsed = (now_utc - prev_dt).total_seconds()
            if elapsed < garden_interval_sec:
                return f"garden_interval_cooldown ({elapsed:.0f}s < {garden_interval_sec:.0f}s)"
    if min_merges_for_garden > 0:
        delta_merges = merged_runs_count - last_gardened_merged_count
        if delta_merges < min_merges_for_garden:
            return f"min_merges_for_garden_not_reached ({delta_merges} < {min_merges_for_garden})"
    return None


def _render_garden_report(
    brief: LessonGardenBrief,
    result: LessonGardenRunResult,
    ctx: WorkspaceContext,
) -> str:
    """Render a concise, strictly redacted Markdown Lesson gardening report."""
    lines = [
        f"# ForgeCruise LessonCurator Gardening Report ({result.gardened_at})",
        "",
        f"- **Project**: `{brief.project_id}`",
        f"- **Lessons Inspected**: active={len(brief.active_lessons)}, "
        f"candidate={len(brief.candidate_lessons)}, deprecated={len(brief.deprecated_lessons)}",
        f"- **Merged Runs**: {brief.merged_runs_count} (evidence_scope=`{brief.evidence_scope}`)",
    ]
    if brief.truncated:
        lines.append(
            f"- **Brief Truncated**: true (omitted_items_count={brief.omitted_items_count})"
        )

    if result.decision is not None:
        lines.extend(
            [
                "",
                "## Curator Summary",
                redact_text(result.decision.summary),
            ]
        )
        if result.decision.deprecate_recommendations:
            lines.extend(["", "## Deprecation Recommendations (Advisory Only)"])
            for rec in result.decision.deprecate_recommendations:
                cmd = _format_deprecate_command(ctx, rec.lesson_id)
                lines.append(f"- `{rec.lesson_id}`: {redact_text(rec.rationale)} — run: `{cmd}`")
        if result.decision.conflict_notes:
            lines.extend(["", "## Conflict Notes (Advisory Only)"])
            for note in result.decision.conflict_notes:
                ids_csv = ", ".join(note.lesson_ids)
                lines.append(f"- `{ids_csv}`: {redact_text(note.analysis)}")

    lines.extend(["", "## Materialized Proposals"])
    lines.append(
        f"- **Created Candidate Lessons**: "
        f"{', '.join(result.created_lesson_ids) if result.created_lesson_ids else '(none)'}"
    )
    lines.append(
        f"- **Created Graduation Specs (review_required)**: "
        f"{', '.join(result.created_spec_ids) if result.created_spec_ids else '(none)'}"
    )

    if result.rejected:
        lines.extend(["", "## Rejected Proposals"])
        for rej in result.rejected:
            lines.append(
                f"- [{rej.proposal_type}] {redact_text(rej.title)}: {redact_text(rej.reason)}"
            )

    return redact_text("\n".join(lines).rstrip() + "\n")


def garden_lessons_and_materialize(
    ctx: WorkspaceContext,
    brief: LessonGardenBrief,
    curator: LessonCuratorAdapter | None,
    *,
    watch_branch: str,
    last_gardened_at: str | None = None,
    last_gardened_merged_count: int = 0,
    garden_interval_sec: float = DEFAULT_GARDEN_INTERVAL_SEC,
    min_merges_for_garden: int = DEFAULT_MIN_MERGES_FOR_GARDEN,
    max_pending_proposals: int = DEFAULT_MAX_PENDING_PROPOSALS,
    max_new_specs_per_garden: int = DEFAULT_MAX_NEW_SPECS_PER_GARDEN,
    max_new_lessons_per_garden: int = DEFAULT_MAX_NEW_LESSONS_PER_GARDEN,
    force_garden: bool = False,
    auto_propose: bool = True,
    dry_run: bool = False,
    report_dir: Path | None = None,
    default_target_branch: str | None = None,
    now_utc: datetime | None = None,
) -> LessonGardenRunResult:
    """Run one guarded LessonCurator gardening pass with zero mutation on `--dry-run`.

    Never mutates existing/active Lesson YAML files and never auto-deprecates lessons.
    """
    now = now_utc or datetime.now(UTC)
    gardened_iso = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    cooldown_reason = _check_garden_cooldown(
        merged_runs_count=brief.merged_runs_count,
        last_gardened_at=last_gardened_at,
        last_gardened_merged_count=last_gardened_merged_count,
        garden_interval_sec=garden_interval_sec,
        min_merges_for_garden=min_merges_for_garden,
        force_garden=force_garden,
        now_utc=now,
    )
    if cooldown_reason is not None:
        return LessonGardenRunResult(
            gardened=False,
            skipped=True,
            skip_reason=cooldown_reason,
            dry_run=dry_run,
            gardened_at=gardened_iso,
        )

    if dry_run and curator is None:
        return LessonGardenRunResult(
            gardened=False,
            skipped=True,
            skip_reason="dry_run_curator_disabled",
            dry_run=True,
            decision=None,
            gardened_at=gardened_iso,
        )
    if curator is None:
        raise ValueError("curator must be provided when dry_run=False")

    decision = curator.curate(brief)

    # Load existing lessons read-only to validate edit/merge targets and build isolation guard.
    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
    all_existing_lessons = lesson_store.list_lessons(strict=False)
    existing_by_id = {item.id: item for item in all_existing_lessons}
    forbidden_snippets = _collect_forbidden_lesson_snippets(
        [
            *all_existing_lessons,
            *brief.active_lessons,
            *brief.candidate_lessons,
            *brief.deprecated_lessons,
        ]
    )

    rejected: list[RejectedProposal] = []
    created_lesson_ids: list[str] = []
    created_spec_ids: list[str] = []
    planned_lessons: list[str] = []
    planned_specs: list[str] = []
    deprecate_commands = [
        _format_deprecate_command(ctx, rec.lesson_id) for rec in decision.deprecate_recommendations
    ]

    def _reject(proposal_type: Literal["lesson", "spec"], title: str, reason: str) -> None:
        rejected.append(
            RejectedProposal(
                proposal_type=proposal_type,
                title=redact_text(title),
                reason=redact_text(reason),
            )
        )

    if auto_propose:
        forbidden_identifiers = {
            variant for snippet in forbidden_snippets for variant in _identifier_variants(snippet)
        }

        def contains_lesson_text(*fields: str | None) -> bool:
            return any(
                snippet in variant
                for field in fields
                if field
                for variant in _identifier_variants(field, spec_field=True)
                for snippet in forbidden_identifiers
            )

        drafts: list[CandidateLessonDraft] = []

        for edit_prop in decision.edit_proposals:
            target = existing_by_id.get(edit_prop.target_lesson_id)
            if target is None or target.status != LessonStatus.ACTIVE:
                _reject(
                    "lesson",
                    edit_prop.title,
                    f"Edit target {edit_prop.target_lesson_id} is not an existing active lesson",
                )
                continue
            drafts.append(
                CandidateLessonDraft(
                    title=edit_prop.title,
                    applies_to_kinds=list(edit_prop.applies_to_kinds),
                    path_globs=list(edit_prop.path_globs),
                    cue=edit_prop.cue,
                    guidance=edit_prop.guidance,
                    counterexample=edit_prop.counterexample,
                    proposed_replaces=[edit_prop.target_lesson_id],
                    priority=edit_prop.priority,
                    target_categories=list(edit_prop.target_categories),
                    target_cluster_keys=list(edit_prop.target_cluster_keys),
                )
            )

        for merge_prop in decision.merge_proposals:
            invalid_sources = [
                sid
                for sid in merge_prop.source_lesson_ids
                if sid not in existing_by_id or existing_by_id[sid].status == LessonStatus.ARCHIVED
            ]
            if invalid_sources:
                _reject(
                    "lesson",
                    merge_prop.title,
                    f"Merge source lesson(s) unavailable or archived: {', '.join(invalid_sources)}",
                )
                continue
            drafts.append(
                CandidateLessonDraft(
                    title=merge_prop.title,
                    applies_to_kinds=list(merge_prop.applies_to_kinds),
                    path_globs=list(merge_prop.path_globs),
                    cue=merge_prop.cue,
                    guidance=merge_prop.guidance,
                    counterexample=merge_prop.counterexample,
                    proposed_replaces=list(merge_prop.source_lesson_ids),
                    priority=merge_prop.priority,
                    target_categories=list(merge_prop.target_categories),
                    target_cluster_keys=list(merge_prop.target_cluster_keys),
                )
            )

        # Titles and globs are exposed to the evaluator, unlike the lesson bodies.
        safe_drafts = []
        for draft in drafts:
            if contains_lesson_text(draft.title, *draft.path_globs):
                _reject("lesson", draft.title, "Replacement title or path contains lesson text")
                continue
            safe_drafts.append(draft)

        if safe_drafts:
            lesson_res = materialize_candidate_lessons(
                ctx,
                safe_drafts,
                max_new_lessons=max_new_lessons_per_garden,
                dry_run=dry_run,
                lock_mode="self_evolve_lessons",
            )
            created_lesson_ids.extend(lesson_res.created_lesson_ids)
            planned_lessons.extend(lesson_res.planned_lessons)
            rejected.extend(lesson_res.rejected)

        # Scrub any raw Lesson cue/guidance/counterexample strings out of graduation Specs.
        sanitized_grad_specs: list[SpecProposal] = []
        for grad_prop in decision.graduation_spec_proposals:
            clean_title = scrub_lesson_guidance_text(grad_prop.title, forbidden_snippets).strip()
            if contains_lesson_text(
                clean_title,
                grad_prop.slug,
                grad_prop.target_branch,
                grad_prop.base_branch,
                *grad_prop.allowed_paths,
                *grad_prop.depends_on,
            ):
                _reject("spec", clean_title, "Graduation Spec metadata contains lesson text")
                continue
            clean_goal = scrub_lesson_guidance_text(grad_prop.goal, forbidden_snippets).strip()
            clean_in_scope = [
                scrub_lesson_guidance_text(item, forbidden_snippets).strip()
                for item in grad_prop.in_scope
                if scrub_lesson_guidance_text(item, forbidden_snippets).strip()
            ]
            clean_out_scope = [
                scrub_lesson_guidance_text(item, forbidden_snippets).strip()
                for item in grad_prop.out_of_scope
                if scrub_lesson_guidance_text(item, forbidden_snippets).strip()
            ]
            clean_ac = [
                scrub_lesson_guidance_text(item, forbidden_snippets).strip()
                for item in grad_prop.acceptance_criteria
                if scrub_lesson_guidance_text(item, forbidden_snippets).strip()
            ]
            clean_rationale = scrub_lesson_guidance_text(
                grad_prop.rationale, forbidden_snippets
            ).strip()
            if not clean_title or not clean_goal or not clean_in_scope or not clean_ac:
                _reject(
                    "spec",
                    grad_prop.title,
                    "Graduation Spec became incomplete after stripping forbidden lesson bodies",
                )
                continue
            sanitized_grad_specs.append(
                grad_prop.model_copy(
                    update={
                        "title": clean_title[:160],
                        "goal": clean_goal,
                        "in_scope": clean_in_scope,
                        "out_of_scope": clean_out_scope,
                        "acceptance_criteria": clean_ac,
                        "rationale": clean_rationale,
                    }
                )
            )

        if sanitized_grad_specs:
            spec_res = materialize_review_required_specs(
                ctx,
                sanitized_grad_specs,
                watch_branch=watch_branch,
                max_pending_proposals=max_pending_proposals,
                max_new_specs=max_new_specs_per_garden,
                dry_run=dry_run,
                default_target_branch=default_target_branch,
                lock_mode="self_evolve_specs",
                rationale_heading="## Graduation Rationale",
                body_sanitizer=lambda raw: scrub_lesson_guidance_text(raw, forbidden_snippets),
            )
            created_spec_ids.extend(spec_res.created_spec_ids)
            planned_specs.extend(spec_res.planned_specs)
            rejected.extend(spec_res.rejected)

    result = LessonGardenRunResult(
        gardened=True,
        skipped=False,
        dry_run=dry_run,
        decision=decision,
        created_lesson_ids=created_lesson_ids,
        created_spec_ids=created_spec_ids,
        planned_lessons=planned_lessons,
        planned_specs=planned_specs,
        deprecate_commands=deprecate_commands,
        rejected=rejected,
        gardened_at=gardened_iso,
    )

    if not dry_run:
        target_report_dir = (
            report_dir
            if report_dir is not None
            else state_dir_path(ctx.workspace_root) / "self_evolve" / "reports"
        )
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        report_name = f"garden-{brief.project_id}-{stamp}-{secrets.token_hex(3)}.md"
        safe_report_name = re.sub(r"[^A-Za-z0-9._-]+", "-", report_name)
        report_md = _render_garden_report(brief, result, ctx)
        written_path = _atomic_write_markdown_report(
            target_report_dir,
            filename=safe_report_name,
            content=report_md,
        )
        result = result.model_copy(update={"report_path": str(written_path)})

    return result
