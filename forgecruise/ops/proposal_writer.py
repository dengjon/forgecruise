"""Shared locked, quota-clamped, pre-save graph-validated proposal materializer."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from forgecruise._safe_files import fsync_dir, replace_checked
from forgecruise._safe_files import validate_state_file_target as _validate_state_file_target
from forgecruise.config import SpecIdStrategy, WorkspaceContext
from forgecruise.harness.lessons import (
    LES_FILENAME_RE,
    LES_ID_RE,
    FilesystemLessonStore,
    LessonValidationError,
    _serialize_lesson_yaml,
    validate_lesson_id,
)
from forgecruise.models import (
    Lesson,
    LessonPriority,
    LessonStatus,
    SpecContract,
    SpecKind,
    SpecStatus,
    utc_now_iso,
    validate_git_branch_name,
    validate_relative_repo_path,
)
from forgecruise.projections import redact_text
from forgecruise.research.models import ResearchSeedBinding
from forgecruise.runners._protocol import (
    RunnerAvailabilityError,
    RunnerExecutionError,
    RunnerTimeoutError,
)
from forgecruise.scheduler import ProcessFileLock
from forgecruise.specs import (
    FilesystemSpecStore,
    SpecValidationError,
    parse_spec_markdown,
    render_spec_markdown,
    slugify,
)

DEFAULT_MAX_PENDING_PROPOSALS = 5
DEFAULT_MAX_NEW_SPECS_PER_EVAL = 2
DEFAULT_MAX_NEW_LESSONS_PER_EVAL = 3

_OVERLY_BROAD_PATHS: frozenset[str] = frozenset({"**", "*", ".", "./", "/"})
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")


class LessonProposal(BaseModel):
    """Structured proposal for a new `candidate` Lesson (never mutates existing active YAML)."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    applies_to_kinds: list[SpecKind] = Field(min_length=1)
    path_globs: list[str] = Field(min_length=1)
    cue: str = Field(min_length=1)
    guidance: str = Field(min_length=1)
    counterexample: str = Field(default="")
    source_run_id: str | None = Field(default=None)
    replaces_stale_lesson_id: str | None = Field(default=None)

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


class CandidateLessonDraft(BaseModel):
    """Rich candidate Lesson draft supporting `proposed_replaces` and causal anchor fields."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    applies_to_kinds: list[SpecKind] = Field(min_length=1)
    path_globs: list[str] = Field(min_length=1)
    cue: str = Field(min_length=1)
    guidance: str = Field(min_length=1)
    counterexample: str = Field(default="")
    source_run_id: str | None = Field(default=None)
    replaces_stale_lesson_id: str | None = Field(default=None)
    proposed_replaces: list[str] = Field(default_factory=list)
    priority: LessonPriority = Field(default=LessonPriority.NORMAL)
    target_categories: list[str] = Field(default_factory=list)
    target_cluster_keys: list[str] = Field(default_factory=list)
    review_after_days: int | None = Field(default=None, ge=1, le=3650)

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

    @field_validator("proposed_replaces")
    @classmethod
    def _clean_proposed_replaces(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            if not raw or not raw.strip():
                continue
            norm = validate_lesson_id(raw)
            if norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        return cleaned


class SpecProposal(BaseModel):
    """Structured proposal for a Human-Gated Spec (`review_required`, `spec_approved: false`)."""

    model_config = ConfigDict(extra="forbid")

    kind: SpecKind = Field(default=SpecKind.FIX)
    slug: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=160)
    target_branch: str | None = Field(default=None)
    base_branch: str | None = Field(default=None)
    depends_on: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(min_length=1)
    goal: str = Field(min_length=1)
    in_scope: list[str] = Field(min_length=1)
    out_of_scope: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(min_length=1)
    rationale: str = Field(default="")

    @field_validator("title", "goal", "slug")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace")
        return cleaned


class RejectedProposal(BaseModel):
    """Audit record for a Lesson or Spec proposal dropped by deterministic Python guardrails."""

    model_config = ConfigDict(extra="forbid")

    proposal_type: Literal["lesson", "spec"]
    title: str
    reason: str


class LessonMaterializationResult(BaseModel):
    """Outcome of guarded candidate Lesson materialization."""

    model_config = ConfigDict(extra="forbid")

    created_lesson_ids: list[str] = Field(default_factory=list)
    planned_lessons: list[str] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)


class SpecMaterializationResult(BaseModel):
    """Outcome of guarded `review_required` Spec materialization."""

    model_config = ConfigDict(extra="forbid")

    created_spec_ids: list[str] = Field(default_factory=list)
    planned_specs: list[str] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)


def _redact_runner_error(exc: RunnerExecutionError) -> RunnerExecutionError:
    """Return a copy of `exc` with secret-bearing message and partial output redacted."""
    msg = redact_text(str(exc))
    if isinstance(exc, RunnerTimeoutError):
        return RunnerTimeoutError(
            msg,
            timeout_sec=exc.timeout_sec,
            elapsed_ms=exc.elapsed_ms,
            partial_output=redact_text(exc.partial_output),
        )
    if isinstance(exc, RunnerAvailabilityError):
        return type(exc)(msg, reason_code=exc.reason_code)
    return type(exc)(msg)


def _normalize_dedupe_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _word_tokens(text: str) -> set[str]:
    return set(_WORD_TOKEN_RE.findall(text.lower()))


def _is_duplicate_lesson(
    proposal: LessonProposal | CandidateLessonDraft,
    existing: list[Lesson],
) -> str | None:
    prop_title_key = _normalize_dedupe_key(proposal.title)
    prop_cue_key = _normalize_dedupe_key(proposal.cue)
    prop_guidance_key = _normalize_dedupe_key(proposal.guidance)
    prop_counter_key = _normalize_dedupe_key(proposal.counterexample)
    prop_globs = sorted(proposal.path_globs)
    proposed_replaces = (
        set(proposal.proposed_replaces) if isinstance(proposal, CandidateLessonDraft) else set()
    )

    for lesson in existing:
        lesson_globs = sorted(g.strip() for g in lesson.path_globs if g.strip())
        if lesson.id in proposed_replaces:
            # Allow refined edit/merge candidates targeting `lesson.id`, rejecting only no-ops.
            if (
                _normalize_dedupe_key(lesson.title) == prop_title_key
                and _normalize_dedupe_key(lesson.cue) == prop_cue_key
                and _normalize_dedupe_key(lesson.guidance) == prop_guidance_key
                and _normalize_dedupe_key(lesson.counterexample) == prop_counter_key
                and lesson_globs == prop_globs
            ):
                return f"No-op replacement identical to existing lesson {lesson.id}"
            continue

        if _normalize_dedupe_key(lesson.title) == prop_title_key:
            return f"Duplicates existing lesson {lesson.id} title"
        if (
            proposal.source_run_id
            and lesson.source_run_id
            and proposal.source_run_id.strip() == lesson.source_run_id.strip()
        ):
            return f"Duplicates existing lesson {lesson.id} source_run_id"
        if _normalize_dedupe_key(lesson.cue) == prop_cue_key and lesson_globs == prop_globs:
            return f"Duplicates existing lesson {lesson.id} cue and path_globs"
        if (
            proposed_replaces
            and lesson.status == LessonStatus.CANDIDATE
            and set(lesson.proposed_replaces) == proposed_replaces
            and (
                _normalize_dedupe_key(lesson.cue) == prop_cue_key
                or _normalize_dedupe_key(lesson.guidance) == prop_guidance_key
            )
        ):
            return (
                f"Duplicates existing candidate replacement {lesson.id} "
                f"for {', '.join(sorted(proposed_replaces))}"
            )
    return None


def _is_duplicate_spec(
    proposal: SpecProposal,
    clean_slug: str,
    normalized_paths: list[str],
    existing_active: list[SpecContract],
    *,
    exclude_spec_id: str | None = None,
) -> str | None:
    prop_title_key = _normalize_dedupe_key(proposal.title)
    prop_tokens = _word_tokens(f"{proposal.title} {proposal.goal}")
    path_set = set(normalized_paths)
    clean_exclude = exclude_spec_id.strip().upper() if exclude_spec_id else None

    for spec in existing_active:
        if spec.status == SpecStatus.CLOSED:
            continue
        if clean_exclude is not None and spec.id == clean_exclude:
            continue
        if spec.slug and spec.slug.strip().lower() == clean_slug:
            return f"Duplicates existing active Spec {spec.id} slug ({clean_slug!r})"
        if _normalize_dedupe_key(spec.title) == prop_title_key:
            return f"Duplicates existing active Spec {spec.id} title"
        spec_paths = set(spec.allowed_paths)
        if path_set and spec_paths and path_set == spec_paths:
            spec_tokens = _word_tokens(spec.title)
            if spec_tokens and prop_tokens:
                overlap = len(spec_tokens & prop_tokens) / max(
                    1, min(len(spec_tokens), len(prop_tokens))
                )
                if overlap >= 0.6:
                    return f"Overlaps existing active Spec {spec.id} focus and allowed_paths"
    return None


def _validate_narrow_allowed_paths(raw_paths: list[str]) -> list[str]:
    if not raw_paths:
        raise ValueError("allowed_paths must be non-empty")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        cleaned = validate_relative_repo_path(item)
        if cleaned in _OVERLY_BROAD_PATHS or cleaned.startswith("*"):
            raise ValueError(f"allowed_paths entry {item!r} is overly broad")
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    if not normalized:
        raise ValueError("allowed_paths must be non-empty")
    return normalized


def _render_proposal_spec_body(
    proposal: SpecProposal,
    *,
    rationale_heading: str = "## Evaluator Rationale",
    hardening_checklist: Sequence[str] = (),
) -> str:
    in_scope_lines = [
        f"- {redact_text(item.strip())}" for item in proposal.in_scope if item.strip()
    ]
    out_scope_lines = [
        f"- {redact_text(item.strip())}" for item in proposal.out_of_scope if item.strip()
    ] or ["- Unrelated refactors outside `allowed_paths`."]
    ac_lines = [
        f"- [ ] {redact_text(item.strip())}"
        for item in proposal.acceptance_criteria
        if item.strip()
    ]
    lines = [
        "## Goal",
        redact_text(proposal.goal.strip()),
        "",
        "## Scope & Non-Goals",
        "### In Scope",
        *in_scope_lines,
        "",
        "### Out of Scope",
        *out_scope_lines,
        "",
        "## Acceptance Criteria",
        *ac_lines,
    ]
    checklist_lines = [
        f"- [ ] {redact_text(item.strip())}" for item in hardening_checklist if item.strip()
    ]
    if checklist_lines:
        lines.extend(["", "## Hardening Checklist", *checklist_lines])
    if proposal.rationale.strip():
        lines.extend(["", rationale_heading, redact_text(proposal.rationale.strip())])
    return "\n".join(lines) + "\n"


def _resolve_proposal_branches(
    proposal: SpecProposal,
    *,
    clean_slug: str,
    watch_branch: str,
    default_target_branch: str | None,
) -> tuple[str, str | None]:
    """Resolve `(target_branch, base_branch)` defaulting `base_branch` to `watch_branch`."""
    clean_watch = validate_git_branch_name(watch_branch, field_name="watch_branch")
    raw_target = proposal.target_branch.strip() if proposal.target_branch else ""
    raw_base = proposal.base_branch.strip() if proposal.base_branch else ""

    if raw_target:
        target = validate_git_branch_name(raw_target, field_name="target_branch")
    elif default_target_branch and default_target_branch.strip():
        target = validate_git_branch_name(default_target_branch, field_name="target_branch")
    else:
        target = validate_git_branch_name(f"feat/{clean_slug}", field_name="target_branch")

    if raw_base:
        base: str | None = validate_git_branch_name(raw_base, field_name="base_branch")
    elif target != clean_watch:
        base = clean_watch
    else:
        base = None

    if base == target:
        base = None

    return target, base


def _cleanup_created_spec_file(dest_file: Path, *, created_dir: bool) -> None:
    """Remove ONLY the exact `spec.md` file created by this call and its empty parent dir."""
    with suppress(OSError):
        if dest_file.is_file() and not dest_file.is_symlink():
            dest_file.unlink()
    if created_dir:
        with suppress(OSError):
            dest_file.parent.rmdir()


def _atomic_write_markdown_report(
    report_dir: Path,
    *,
    filename: str,
    content: str,
) -> Path:
    """Atomically write a redacted Markdown report strictly inside `report_dir` (no symlinks)."""
    safe_dir = Path(report_dir).expanduser()
    if safe_dir.is_symlink():
        raise ValueError(f"Refusing to write evaluation report into symlink directory: {safe_dir}")
    safe_dir.mkdir(parents=True, exist_ok=True)
    target = _validate_state_file_target(safe_dir / filename, state_dir=safe_dir)
    sanitized = redact_text(content)
    replace_checked(target.parent, Path(target.name), sanitized.encode("utf-8"), fsync=True)
    return target


def _next_batch_spec_id(
    spec_store: FilesystemSpecStore,
    kind: SpecKind,
    occupied_ids: set[str],
    *,
    strategy: SpecIdStrategy = SpecIdStrategy.SEQUENTIAL,
) -> str:
    """Allocate the next Spec ID avoiding both on-disk and in-batch IDs."""
    prefix = kind.value.upper()
    if strategy == SpecIdStrategy.SCOPED:
        prefix = f"{prefix}-AUTO"
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    max_num = 0
    for sid in occupied_ids:
        match = pattern.match(sid)
        if match:
            max_num = max(max_num, int(match.group(1)))
    candidate_id = f"{prefix}-{max_num + 1:03d}"
    if not occupied_ids:
        candidate_id = spec_store._next_spec_id(
            kind,
            strategy=strategy,
            spec_scope="AUTO" if strategy == SpecIdStrategy.SCOPED else None,
        )
    return candidate_id


def _next_simulated_lesson_id(seen_lessons: Sequence[Lesson]) -> str:
    max_num = 0
    for item in seen_lessons:
        match = LES_ID_RE.match(item.id)
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"LES-{max_num + 1:03d}"


def materialize_candidate_lessons(
    ctx: WorkspaceContext,
    proposals: Sequence[LessonProposal | CandidateLessonDraft],
    *,
    max_new_lessons: int = DEFAULT_MAX_NEW_LESSONS_PER_EVAL,
    dry_run: bool = False,
    lock_mode: str = "self_evolve_lessons",
) -> LessonMaterializationResult:
    """Acquire `lessons.lock`, deduplicate, clamp quota, and write strictly new candidate Lessons.

    Never overwrites or mutates any existing or active Lesson YAML file.
    """
    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
    lesson_cap = max(0, max_new_lessons)
    created_lesson_ids: list[str] = []
    planned_lessons: list[str] = []
    rejected: list[RejectedProposal] = []

    def _reject(title: str, reason: str) -> None:
        rejected.append(
            RejectedProposal(
                proposal_type="lesson",
                title=redact_text(title),
                reason=redact_text(reason),
            )
        )

    def _process() -> None:
        existing_lessons = lesson_store.list_lessons(strict=False)
        active_lesson_ids = {
            item.id for item in existing_lessons if item.status == LessonStatus.ACTIVE
        }
        seen_lessons = list(existing_lessons)
        accepted_count = 0

        for proposal in proposals:
            if accepted_count >= lesson_cap:
                _reject(
                    proposal.title,
                    f"Exceeded max_new_lessons_per_eval ({lesson_cap})",
                )
                continue
            if (dup_reason := _is_duplicate_lesson(proposal, seen_lessons)) is not None:
                _reject(proposal.title, dup_reason)
                continue

            redacted_title = redact_text(proposal.title)[:160]
            redacted_cue = redact_text(proposal.cue)
            guidance_text = redact_text(proposal.guidance)
            redacted_counter = redact_text(proposal.counterexample)

            if proposal.replaces_stale_lesson_id:
                stale_ref = proposal.replaces_stale_lesson_id.strip().upper()
                guidance_text = (
                    f"[Human review note: proposed replacement for stale lesson {stale_ref}; "
                    f"archive {stale_ref} manually if superseded.] {guidance_text}"
                )

            proposed_replaces: list[str] = []
            priority = LessonPriority.NORMAL
            target_categories: list[str] = []
            target_cluster_keys: list[str] = []
            review_after_days: int | None = None
            if isinstance(proposal, CandidateLessonDraft):
                proposed_replaces = list(proposal.proposed_replaces)
                priority = proposal.priority
                target_categories = list(proposal.target_categories)
                target_cluster_keys = list(proposal.target_cluster_keys)
                review_after_days = proposal.review_after_days

            new_id = (
                _next_simulated_lesson_id(seen_lessons)
                if dry_run
                else lesson_store.next_lesson_id()
            )
            dest_path = ctx.lessons_dir / f"{new_id}.yaml"
            if not dry_run:
                if new_id in active_lesson_ids or os.path.lexists(dest_path):
                    _reject(proposal.title, f"Refused to overwrite existing lesson {new_id}")
                    continue
                try:
                    _validate_state_file_target(dest_path, state_dir=ctx.lessons_dir)
                except ValueError as exc:
                    _reject(proposal.title, f"Unsafe lesson destination: {exc}")
                    continue

            try:
                lesson = Lesson(
                    id=new_id,
                    title=redacted_title,
                    status=LessonStatus.CANDIDATE,
                    applies_to_kinds=list(proposal.applies_to_kinds),
                    path_globs=list(proposal.path_globs),
                    cue=redacted_cue,
                    guidance=guidance_text,
                    counterexample=redacted_counter,
                    source_run_id=proposal.source_run_id,
                    created_at=utc_now_iso(),
                    priority=priority,
                    target_categories=target_categories,
                    target_cluster_keys=target_cluster_keys,
                    proposed_replaces=proposed_replaces,
                    review_after_days=review_after_days,
                )
            except ValidationError as exc:
                _reject(proposal.title, f"Lesson validation failed: {exc}")
                continue

            if dry_run:
                planned_lessons.append(redacted_title)
                seen_lessons.append(lesson)
            else:
                try:
                    saved_lesson = lesson_store.save_lesson(lesson)
                except (LessonValidationError, ValueError, OSError) as exc:
                    _reject(proposal.title, f"Lesson persistence failed: {exc}")
                    continue
                created_lesson_ids.append(saved_lesson.id)
                seen_lessons.append(saved_lesson)
            accepted_count += 1

    if dry_run:
        _process()
    else:
        with ProcessFileLock(ctx.state_dir / "lessons.lock", mode=lock_mode):
            _process()

    return LessonMaterializationResult(
        created_lesson_ids=created_lesson_ids,
        planned_lessons=planned_lessons,
        rejected=rejected,
    )


def materialize_review_required_specs(
    ctx: WorkspaceContext,
    proposals: Sequence[SpecProposal],
    *,
    watch_branch: str,
    max_pending_proposals: int = DEFAULT_MAX_PENDING_PROPOSALS,
    max_new_specs: int = DEFAULT_MAX_NEW_SPECS_PER_EVAL,
    dry_run: bool = False,
    default_target_branch: str | None = None,
    lock_mode: str = "self_evolve_specs",
    rationale_heading: str = "## Evaluator Rationale",
    body_sanitizer: Callable[[str], str] | None = None,
) -> SpecMaterializationResult:
    """Acquire `specs.lock`, clamp shared pending quota, validate DAG, and write gated Specs."""
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    created_spec_ids: list[str] = []
    planned_specs: list[str] = []
    rejected: list[RejectedProposal] = []

    def _reject(title: str, reason: str) -> None:
        rejected.append(
            RejectedProposal(
                proposal_type="spec",
                title=redact_text(title),
                reason=redact_text(reason),
            )
        )

    def _process() -> None:
        all_specs = spec_store.list_specs(include_archived=True)
        active_specs = [s for s in all_specs if not s.archived]
        current_pending = sum(
            1 for s in active_specs if s.status in {SpecStatus.DRAFT, SpecStatus.REVIEW_REQUIRED}
        )
        remaining_quota = max(
            0,
            min(max(0, max_new_specs), max(0, max_pending_proposals - current_pending)),
        )

        batch_all_specs = list(all_specs)
        batch_active_specs = list(active_specs)
        occupied_ids = {s.id for s in all_specs}
        accepted_count = 0

        for proposal in proposals:
            if accepted_count >= remaining_quota:
                _reject(
                    proposal.title,
                    f"Quota clamped under lock (pending={current_pending}, "
                    f"max_pending={max_pending_proposals}, "
                    f"max_per_eval={max_new_specs})",
                )
                continue

            try:
                clean_slug = slugify(proposal.slug)
                narrow_paths = _validate_narrow_allowed_paths(proposal.allowed_paths)
                target_branch, base_branch = _resolve_proposal_branches(
                    proposal,
                    clean_slug=clean_slug,
                    watch_branch=watch_branch,
                    default_target_branch=default_target_branch,
                )
            except (SpecValidationError, ValueError) as exc:
                _reject(proposal.title, f"Invalid Spec proposal fields: {redact_text(str(exc))}")
                continue

            if (
                dup_reason := _is_duplicate_spec(
                    proposal, clean_slug, narrow_paths, batch_active_specs
                )
            ) is not None:
                _reject(proposal.title, dup_reason)
                continue

            candidate_id = _next_batch_spec_id(
                spec_store,
                proposal.kind,
                occupied_ids,
                strategy=ctx.config.spec_id_strategy,
            )
            depends_on = [dep.strip().upper() for dep in proposal.depends_on if dep.strip()]
            rendered_body = _render_proposal_spec_body(
                proposal, rationale_heading=rationale_heading
            )
            if body_sanitizer is not None:
                rendered_body = body_sanitizer(rendered_body)
            rendered_title = redact_text(proposal.title)[:160]
            if body_sanitizer is not None:
                rendered_title = body_sanitizer(rendered_title).strip()[:160]
                if not rendered_title:
                    _reject(
                        proposal.title,
                        "Spec title became empty after removing forbidden lesson guidance text",
                    )
                    continue

            try:
                candidate = SpecContract(
                    id=candidate_id,
                    slug=clean_slug,
                    title=rendered_title,
                    kind=proposal.kind,
                    status=SpecStatus.REVIEW_REQUIRED,
                    target_branch=target_branch,
                    base_branch=base_branch,
                    depends_on=depends_on,
                    spec_review=True,
                    spec_approved=False,
                    allowed_paths=narrow_paths,
                    body_markdown=rendered_body,
                    archived=False,
                )
            except ValidationError as exc:
                _reject(
                    proposal.title,
                    f"SpecContract validation failed: {redact_text(str(exc))}",
                )
                continue

            # Validate dependency graph INCLUDING archived specs and earlier batch entries pre-save.
            if graph_errors := spec_store.validate_dependency_graph(
                specs=[*batch_all_specs, candidate]
            ):
                _reject(
                    proposal.title,
                    "Pre-save dependency graph validation failed: "
                    + redact_text("; ".join(graph_errors)),
                )
                continue

            if dry_run:
                planned_specs.append(f"{candidate.id}: {candidate.title}")
                saved = candidate
            else:
                dest_file = spec_store._canonical_spec_file_for(candidate)
                if os.path.lexists(dest_file):
                    _reject(
                        proposal.title,
                        f"Refused to overwrite existing spec file {dest_file.name}",
                    )
                    continue
                try:
                    _validate_state_file_target(dest_file, state_dir=ctx.specs_root)
                except ValueError as exc:
                    _reject(proposal.title, f"Unsafe spec destination: {exc}")
                    continue
                created_dir = not dest_file.parent.exists()
                wrote_file = False
                try:
                    saved = spec_store.save_spec(candidate)
                    wrote_file = True
                    if post_issues := spec_store.check_spec(saved.id):
                        raise SpecValidationError("; ".join(post_issues))
                except Exception as exc:
                    if wrote_file or dest_file.is_file():
                        _cleanup_created_spec_file(dest_file, created_dir=created_dir)
                    elif created_dir:
                        with suppress(OSError):
                            dest_file.parent.rmdir()
                    _reject(
                        proposal.title,
                        f"Spec persistence failed: {redact_text(str(exc))}",
                    )
                    continue
                created_spec_ids.append(saved.id)

            batch_all_specs.append(saved)
            batch_active_specs.append(saved)
            occupied_ids.add(saved.id)
            accepted_count += 1

    if dry_run:
        _process()
    else:
        with ProcessFileLock(ctx.state_dir / "specs.lock", mode=lock_mode):
            _process()

    return SpecMaterializationResult(
        created_spec_ids=created_spec_ids,
        planned_specs=planned_specs,
        rejected=rejected,
    )


class SpecProposalConflictError(RuntimeError):
    """Raised when create-only materialization hits a pre-existing file with different bytes."""


@dataclass(frozen=True)
class PreparedSpecProposal:
    """Deterministically prepared, validated, non-mutating `review_required` Spec proposal."""

    spec: SpecContract
    dest_file: Path
    rendered_bytes: bytes
    digest: str


def _assert_no_symlink_ancestors(path: Path, *, label: str) -> None:
    """Reject any symlink component along `path` (existing or missing tail) BEFORE `mkdir`."""
    raw = Path(path).expanduser()
    abs_raw = raw if raw.is_absolute() else (Path.cwd() / raw)
    # Walk normalized lexical parts (rejecting '..' traversal explicitly).
    if ".." in abs_raw.parts:
        raise SpecProposalConflictError(f"Path traversal forbidden in {label}: {path}")
    cur = Path(abs_raw.anchor)
    for part in abs_raw.parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise SpecProposalConflictError(
                f"Unable to inspect {label} component {cur}: {exc}"
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise SpecProposalConflictError(f"Refusing symlink component in {label}: {cur}")


def _read_regular_file_nofollow(path: Path) -> bytes:
    """Read an existing regular file with `O_NOFOLLOW` on both parent directory and leaf."""
    _assert_no_symlink_ancestors(path, label="create-only file")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        parent_fd = os.open(path.parent, dir_flags)
    except OSError as exc:
        raise SpecProposalConflictError(
            f"Refusing unsafe parent directory for {path}: {exc}"
        ) from exc
    file_fd = -1
    try:
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            file_fd = os.open(path.name, file_flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SpecProposalConflictError(f"Refusing symlink file: {path}") from exc
            raise SpecProposalConflictError(f"Unable to open existing file {path}: {exc}") from exc
        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise SpecProposalConflictError(f"Destination exists and is not a regular file: {path}")
        with os.fdopen(file_fd, "rb") as stream:
            file_fd = -1
            return stream.read()
    finally:
        if file_fd >= 0:
            with suppress(OSError):
                os.close(file_fd)
        with suppress(OSError):
            os.close(parent_fd)


def _write_file_create_only(
    dest: Path,
    *,
    content_bytes: bytes,
    expected_digest: str,
) -> bool:
    """Atomic create-only write via `O_CREAT|O_EXCL` temp + `os.link`; adopt exact digest match."""
    _assert_no_symlink_ancestors(dest, label="create-only destination")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        parent_fd = os.open(dest.parent, dir_flags)
    except OSError as exc:
        raise SpecProposalConflictError(
            f"Refusing unsafe destination directory {dest.parent}: {exc}"
        ) from exc

    tmp_name = f".fc-create-{secrets.token_hex(12)}"
    tmp_created = False
    try:
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o644,
            dir_fd=parent_fd,
        )
        tmp_created = True
        with os.fdopen(tmp_fd, "wb") as stream:
            stream.write(content_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp_name, dest.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except FileExistsError:
            existing_bytes = _read_regular_file_nofollow(dest)
            existing_digest = hashlib.sha256(existing_bytes).hexdigest()
            if existing_digest == expected_digest:
                return False
            raise SpecProposalConflictError(
                f"File {dest} already exists with conflicting digest "
                f"({existing_digest} != {expected_digest})."
            ) from None
        except OSError as exc:
            raise SpecProposalConflictError(
                f"Create-only placement failed for {dest}: {exc}"
            ) from exc
        fsync_dir(dest.parent)
        return True
    finally:
        if tmp_created:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=parent_fd)
        with suppress(OSError):
            os.close(parent_fd)


def prepare_reserved_spec_proposal(
    spec_store: FilesystemSpecStore,
    proposal: SpecProposal,
    *,
    watch_branch: str,
    reserved_spec_id: str | None = None,
    provenance_from: str | None = None,
    seed_binding: ResearchSeedBinding | None = None,
    hardening_checklist: Sequence[str] = (),
    extra_occupied_ids: Collection[str] = (),
    default_target_branch: str | None = None,
    max_pending_proposals: int | None = None,
    rationale_heading: str = "## Research Provenance & Rationale",
    body_sanitizer: Callable[[str], str] | None = None,
) -> PreparedSpecProposal:
    """Deterministically validate & render a create-only `review_required` Spec without writing."""
    all_specs = spec_store.list_specs(include_archived=True)
    active_specs = [s for s in all_specs if not s.archived]
    if max_pending_proposals is not None:
        current_pending = sum(
            1 for s in active_specs if s.status in {SpecStatus.DRAFT, SpecStatus.REVIEW_REQUIRED}
        )
        if current_pending >= max_pending_proposals:
            raise SpecValidationError(
                f"Pending Spec proposal quota exceeded (pending={current_pending}, "
                f"max_pending={max_pending_proposals})."
            )

    clean_provenance = (
        provenance_from.strip().upper()
        if isinstance(provenance_from, str) and provenance_from.strip()
        else None
    )
    clean_slug = slugify(proposal.slug)
    narrow_paths = _validate_narrow_allowed_paths(proposal.allowed_paths)
    target_branch, base_branch = _resolve_proposal_branches(
        proposal,
        clean_slug=clean_slug,
        watch_branch=watch_branch,
        default_target_branch=default_target_branch,
    )
    if (
        dup_reason := _is_duplicate_spec(
            proposal,
            clean_slug,
            narrow_paths,
            active_specs,
            exclude_spec_id=clean_provenance,
        )
    ) is not None:
        raise SpecValidationError(dup_reason)

    occupied_ids = {s.id for s in all_specs} | {
        sid.strip().upper() for sid in extra_occupied_ids if sid and sid.strip()
    }
    if reserved_spec_id is not None:
        candidate_id = reserved_spec_id.strip().upper()
        if candidate_id in occupied_ids:
            raise SpecValidationError(f"Reserved Spec ID {candidate_id!r} is already occupied.")
    else:
        candidate_id = _next_batch_spec_id(spec_store, proposal.kind, occupied_ids)

    depends_on = [dep.strip().upper() for dep in proposal.depends_on if dep.strip()]
    rendered_body = _render_proposal_spec_body(
        proposal,
        rationale_heading=rationale_heading,
        hardening_checklist=hardening_checklist,
    )
    if body_sanitizer is not None:
        rendered_body = body_sanitizer(rendered_body)
    rendered_title = redact_text(proposal.title)[:160]
    if body_sanitizer is not None:
        rendered_title = body_sanitizer(rendered_title).strip()[:160]
        if not rendered_title:
            raise SpecValidationError(
                "Spec title became empty after removing forbidden guidance text."
            )

    try:
        candidate = SpecContract(
            id=candidate_id,
            slug=clean_slug,
            title=rendered_title,
            kind=proposal.kind,
            status=SpecStatus.REVIEW_REQUIRED,
            target_branch=target_branch,
            base_branch=base_branch,
            depends_on=depends_on,
            spec_review=True,
            spec_approved=False,
            allowed_paths=narrow_paths,
            provenance_from=clean_provenance,
            seed_binding=seed_binding,
            body_markdown=rendered_body,
            archived=False,
        )
    except ValidationError as exc:
        raise SpecValidationError(
            f"SpecContract validation failed: {redact_text(str(exc))}"
        ) from exc

    if graph_errors := spec_store.validate_dependency_graph(specs=[*all_specs, candidate]):
        raise SpecValidationError(
            "Pre-save dependency graph validation failed: " + redact_text("; ".join(graph_errors))
        )

    dest_file = spec_store._canonical_spec_file_for(candidate)
    _validate_state_file_target(dest_file, state_dir=spec_store.specs_root)
    rendered_text = render_spec_markdown(candidate)
    rendered_bytes = rendered_text.encode("utf-8")
    digest = hashlib.sha256(rendered_bytes).hexdigest()
    return PreparedSpecProposal(
        spec=candidate,
        dest_file=dest_file,
        rendered_bytes=rendered_bytes,
        digest=digest,
    )


def apply_reserved_spec_proposal(
    spec_store: FilesystemSpecStore,
    *,
    state_dir: Path,
    reserved_spec_id: str,
    dest_file: Path,
    rendered_bytes: bytes,
    expected_digest: str,
    expected_provenance_from: str | None = None,
    expected_seed_binding: ResearchSeedBinding | None = None,
    lock_mode: str = "research_proposal",
    validate_source: Callable[[], None] | None = None,
) -> tuple[Path, bool]:
    """Create-only locked materializer adopting exact digest matches and halting on conflicts."""
    actual_digest = hashlib.sha256(rendered_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise SpecProposalConflictError(
            f"Rendered spec bytes digest mismatch for {reserved_spec_id}: "
            f"expected {expected_digest}, got {actual_digest}."
        )

    with ProcessFileLock(state_dir / "specs.lock", mode=lock_mode), spec_store.locked():
        if validate_source is not None:
            validate_source()
        _assert_no_symlink_ancestors(spec_store.specs_root, label="specs root")
        _assert_no_symlink_ancestors(dest_file, label="spec destination")
        validated_dest = _validate_state_file_target(dest_file, state_dir=spec_store.specs_root)
        if os.path.lexists(validated_dest):
            existing_bytes = _read_regular_file_nofollow(validated_dest)
            existing_digest = hashlib.sha256(existing_bytes).hexdigest()
            if existing_digest == expected_digest:
                return validated_dest, False
            raise SpecProposalConflictError(
                f"Spec file {validated_dest} already exists with conflicting digest "
                f"({existing_digest} != {expected_digest})."
            )

        # Parse and validate before writing to disk.
        slug_part = validated_dest.parent.name
        parsed = parse_spec_markdown(
            rendered_bytes.decode("utf-8"),
            slug=slug_part,
            file_path=str(validated_dest),
        )
        if parsed.id != reserved_spec_id.strip().upper():
            raise SpecValidationError(
                f"Parsed Spec ID {parsed.id!r} != reserved_spec_id {reserved_spec_id!r}."
            )
        if parsed.status != SpecStatus.REVIEW_REQUIRED or parsed.spec_approved:
            raise SpecValidationError(
                f"Materialized Spec {parsed.id} must be review_required with spec_approved=false."
            )
        if (
            expected_provenance_from is not None
            and parsed.provenance_from != expected_provenance_from.strip().upper()
        ):
            raise SpecValidationError(
                f"Materialized Spec {parsed.id} provenance_from mismatch: "
                f"expected {expected_provenance_from!r}, got {parsed.provenance_from!r}."
            )
        if expected_seed_binding is not None:
            if parsed.seed_binding != expected_seed_binding:
                raise SpecValidationError(
                    f"Materialized Spec {parsed.id} seed_binding mismatch against reservation."
                )
            if not parsed.spec_review:
                raise SpecValidationError(
                    f"Materialized seeded Spec {parsed.id} must enforce spec_review=true."
                )

        all_specs = spec_store.list_specs(include_archived=True)
        if any(s.id == parsed.id for s in all_specs):
            raise SpecProposalConflictError(
                f"Spec ID {parsed.id} already exists in {spec_store.specs_root} at another path."
            )
        if graph_errors := spec_store.validate_dependency_graph(specs=[*all_specs, parsed]):
            raise SpecValidationError(
                "Pre-save dependency graph validation failed: "
                + redact_text("; ".join(graph_errors))
            )

        created_dir = not validated_dest.parent.exists()
        wrote_file = False
        try:
            _assert_no_symlink_ancestors(validated_dest.parent, label="spec parent directory")
            validated_dest.parent.mkdir(parents=True, exist_ok=True)
            created = _write_file_create_only(
                validated_dest,
                content_bytes=rendered_bytes,
                expected_digest=expected_digest,
            )
            wrote_file = created
            if created and (post_issues := spec_store.check_spec(parsed.id)):
                raise SpecValidationError("; ".join(post_issues))
        except Exception:
            if wrote_file:
                _cleanup_created_spec_file(validated_dest, created_dir=created_dir)
            elif created_dir:
                with suppress(OSError):
                    validated_dest.parent.rmdir()
            raise
        return validated_dest, created


def write_create_only_markdown_artifact(
    root_dir: Path,
    *,
    filename: str,
    content_bytes: bytes,
    expected_digest: str,
) -> tuple[Path, bool]:
    """Create-only symlink-safe writer adopting exact digest matches and halting on conflict."""
    actual_digest = hashlib.sha256(content_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise SpecProposalConflictError(
            f"Rendered artifact digest mismatch for {filename!r}: "
            f"expected {expected_digest}, got {actual_digest}."
        )
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or ".." in Path(filename).parts
    ):
        raise SpecProposalConflictError(f"Invalid artifact filename: {filename!r}")
    safe_dir = Path(root_dir).expanduser()
    _assert_no_symlink_ancestors(safe_dir, label="artifact directory")
    safe_dir.mkdir(parents=True, exist_ok=True)
    target = _validate_state_file_target(safe_dir / filename, state_dir=safe_dir)
    _assert_no_symlink_ancestors(target, label="artifact target")
    if os.path.lexists(target):
        existing_bytes = _read_regular_file_nofollow(target)
        existing_digest = hashlib.sha256(existing_bytes).hexdigest()
        if existing_digest == expected_digest:
            return target, False
        raise SpecProposalConflictError(
            f"Artifact {target} already exists with conflicting digest "
            f"({existing_digest} != {expected_digest})."
        )
    created = _write_file_create_only(
        target,
        content_bytes=content_bytes,
        expected_digest=expected_digest,
    )
    return target, created


@dataclass(frozen=True)
class PreparedCandidateLesson:
    """Deterministically prepared, validated, non-mutating create-only `candidate` Lesson."""

    lesson: Lesson
    dest_file: Path
    rendered_bytes: bytes
    digest: str


def _next_reserved_lesson_id(
    lessons_dir: Path,
    *,
    extra_occupied_ids: Collection[str] = (),
) -> str:
    """Allocate next sequential `LES-NNN` avoiding on-disk files and outbox reservations."""
    max_num = 0
    if lessons_dir.is_dir() and not lessons_dir.is_symlink():
        for path in lessons_dir.glob("*.yaml"):
            match = LES_FILENAME_RE.match(path.name)
            if match:
                max_num = max(max_num, int(match.group(1)))
    for raw_id in extra_occupied_ids:
        if not raw_id:
            continue
        match = LES_ID_RE.match(raw_id.strip().upper())
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"LES-{max_num + 1:03d}"


def prepare_reserved_candidate_lesson(
    lessons_dir: Path,
    *,
    title: str,
    applies_to_kinds: Sequence[SpecKind],
    path_globs: Sequence[str],
    cue: str,
    guidance: str,
    counterexample: str,
    provenance_spec_id: str,
    provenance_audit_sha: str,
    applicability_condition: str,
    created_at: str,
    review_after_days: int = 90,
    source_run_id: str | None = None,
    reserved_lesson_id: str | None = None,
    extra_occupied_ids: Collection[str] = (),
) -> PreparedCandidateLesson:
    """Deterministically validate & render a create-only research `candidate` Lesson."""
    _assert_no_symlink_ancestors(lessons_dir, label="lessons directory")
    occupied = {lid.strip().upper() for lid in extra_occupied_ids if lid and lid.strip()}
    if lessons_dir.is_dir() and not lessons_dir.is_symlink():
        for path in lessons_dir.glob("*.yaml"):
            match = LES_FILENAME_RE.match(path.name)
            if match:
                occupied.add(f"LES-{int(match.group(1)):03d}")
                occupied.add(path.stem.upper())

    if reserved_lesson_id is not None:
        candidate_id = validate_lesson_id(reserved_lesson_id)
        if candidate_id in occupied:
            raise LessonValidationError(f"Reserved Lesson ID {candidate_id!r} is already occupied.")
    else:
        candidate_id = _next_reserved_lesson_id(lessons_dir, extra_occupied_ids=occupied)

    lesson = Lesson(
        id=candidate_id,
        title=redact_text(title).strip()[:160],
        status=LessonStatus.CANDIDATE,
        applies_to_kinds=list(applies_to_kinds),
        path_globs=[redact_text(g).strip() for g in path_globs if g and g.strip()],
        cue=redact_text(cue).strip(),
        guidance=redact_text(guidance).strip(),
        counterexample=redact_text(counterexample).strip(),
        source_run_id=source_run_id,
        created_at=created_at.strip(),
        review_after_days=int(review_after_days),
        provenance_spec_id=provenance_spec_id.strip().upper(),
        provenance_audit_sha=provenance_audit_sha.strip().lower(),
        applicability_condition=redact_text(applicability_condition).strip()[:512],
    )
    dest_file = lessons_dir / f"{lesson.id}.yaml"
    _validate_state_file_target(dest_file, state_dir=lessons_dir)
    rendered_bytes = _serialize_lesson_yaml(lesson).encode("utf-8")
    digest = hashlib.sha256(rendered_bytes).hexdigest()
    return PreparedCandidateLesson(
        lesson=lesson,
        dest_file=dest_file,
        rendered_bytes=rendered_bytes,
        digest=digest,
    )


def apply_reserved_candidate_lesson(
    lessons_dir: Path,
    *,
    state_dir: Path,
    reserved_lesson_id: str,
    dest_file: Path,
    rendered_bytes: bytes,
    expected_digest: str,
    lock_mode: str = "research_outbox_lesson",
) -> tuple[Path, bool]:
    """Create-only locked candidate Lesson materializer (never overwrites/auto-activates)."""
    norm_id = validate_lesson_id(reserved_lesson_id)
    actual_digest = hashlib.sha256(rendered_bytes).hexdigest()
    if actual_digest != expected_digest:
        raise SpecProposalConflictError(
            f"Rendered lesson bytes digest mismatch for {norm_id}: "
            f"expected {expected_digest}, got {actual_digest}."
        )

    # Writer setup creates directories and recovers journals before yielding.
    _assert_no_symlink_ancestors(lessons_dir, label="lessons directory")
    _assert_no_symlink_ancestors(dest_file, label="lesson destination")
    lesson_store = FilesystemLessonStore(lessons_dir, tx_dir=state_dir)
    with (
        ProcessFileLock(state_dir / "lessons.lock", mode=lock_mode),
        lesson_store._locked_writer(),
    ):
        _assert_no_symlink_ancestors(lessons_dir, label="lessons directory")
        _assert_no_symlink_ancestors(dest_file, label="lesson destination")
        validated_dest = _validate_state_file_target(dest_file, state_dir=lessons_dir)
        if validated_dest.name != f"{norm_id}.yaml":
            raise SpecProposalConflictError(
                f"Lesson destination filename {validated_dest.name!r} != {norm_id}.yaml"
            )
        if os.path.lexists(validated_dest):
            existing_bytes = _read_regular_file_nofollow(validated_dest)
            existing_digest = hashlib.sha256(existing_bytes).hexdigest()
            if existing_digest == expected_digest:
                return validated_dest, False
            raise SpecProposalConflictError(
                f"Lesson file {validated_dest} already exists with conflicting digest "
                f"({existing_digest} != {expected_digest})."
            )

        try:
            raw_parsed = yaml.safe_load(rendered_bytes.decode("utf-8"))
            parsed = Lesson.model_validate(raw_parsed)
        except (yaml.YAMLError, UnicodeDecodeError, ValidationError) as exc:
            raise LessonValidationError(
                f"Invalid rendered research lesson {norm_id}: {exc}"
            ) from exc

        if parsed.id != norm_id:
            raise LessonValidationError(
                f"Parsed lesson ID {parsed.id!r} != reserved_lesson_id {norm_id!r}."
            )
        if parsed.status != LessonStatus.CANDIDATE:
            raise LessonValidationError(
                f"Research-distilled lesson {parsed.id} must remain status='candidate', "
                f"got {parsed.status.value!r}."
            )

        created = _write_file_create_only(
            validated_dest,
            content_bytes=rendered_bytes,
            expected_digest=expected_digest,
        )
        return validated_dest, created
