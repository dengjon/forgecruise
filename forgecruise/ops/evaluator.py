"""Ops-local 0-Lessons Harness evaluator adapter and guarded proposal materializer."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from forgecruise.config import RunnerKind, WorkspaceContext, state_dir_path
from forgecruise.detect import RunnerCapabilities, probe_runner_capabilities
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import (
    Lesson,
    LessonStatus,
    ReasoningEffort,
    SpecContract,
    SpecKind,
    SpecStatus,
    utc_now_iso,
    validate_git_branch_name,
    validate_relative_repo_path,
)
from forgecruise.ops.harness_brief import HarnessEvaluationBrief
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.runners._protocol import (
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    RunnerTimeoutError,
    SubprocessFn,
    _export_runner_json_schema,
    extract_final_json_object,
    format_timeout_partial_output,
    invocation_error,
)
from forgecruise.runners.antigravity import (
    AGY_EXTRA_ENV_KEYS,
    _encode_stream_json_prompt,
    _extract_agy_envelope,
    _is_agy_print_timeout,
)
from forgecruise.runners.codex import CODEX_EXTRA_ENV_KEYS, _extract_codex_text
from forgecruise.scheduler import ProcessFileLock, _validate_state_file_target
from forgecruise.specs import FilesystemSpecStore, SpecValidationError, slugify
from forgecruise.workspace import (
    build_sanitized_env,
    combine_stop_events,
    run_subprocess_bounded,
)

DEFAULT_EVAL_INTERVAL_SEC = 3600.0
DEFAULT_MIN_MERGES_FOR_EVAL = 1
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


class EvaluationDecision(BaseModel):
    """Strict structured JSON decision emitted by the 0-Lessons Harness evaluator."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    keep_items: list[str] = Field(default_factory=list)
    stale_lesson_notes: list[str] = Field(default_factory=list)
    lesson_proposals: list[LessonProposal] = Field(default_factory=list)
    spec_proposals: list[SpecProposal] = Field(default_factory=list)


class RejectedProposal(BaseModel):
    """Audit record for a Lesson or Spec proposal dropped by deterministic Python guardrails."""

    model_config = ConfigDict(extra="forbid")

    proposal_type: Literal["lesson", "spec"]
    title: str
    reason: str


class EvaluationRunResult(BaseModel):
    """Complete outcome of one guarded Harness evaluation and proposal materialization pass."""

    model_config = ConfigDict(extra="forbid")

    evaluated: bool = False
    skipped: bool = False
    skip_reason: str | None = None
    dry_run: bool = False
    decision: EvaluationDecision | None = None
    created_lesson_ids: list[str] = Field(default_factory=list)
    created_spec_ids: list[str] = Field(default_factory=list)
    planned_lessons: list[str] = Field(default_factory=list)
    planned_specs: list[str] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)
    report_path: str | None = None
    evaluated_at: str = Field(default_factory=utc_now_iso)


class HarnessEvaluatorAdapter(Protocol):
    """Ops-local injectable protocol for evaluating a read-only `HarnessEvaluationBrief`."""

    def evaluate(self, brief: HarnessEvaluationBrief) -> EvaluationDecision:
        """Return a structured `EvaluationDecision` with strictly 0 Lessons injected."""
        ...


def build_strict_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Generate a self-contained strict OpenAI/Codex-compatible JSON Schema for `model_cls`."""
    parsed = json.loads(_export_runner_json_schema(model_cls, openai_strict=True))
    if not isinstance(parsed, dict):
        raise ValueError("Expected object root JSON Schema")
    return parsed


def build_evaluator_prompt(brief: HarnessEvaluationBrief) -> str:
    """Build a 0-Lessons evaluation prompt from the whitelisted `HarnessEvaluationBrief`."""
    brief_json = json.dumps(
        brief.model_dump(mode="json"),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    )
    lines = [
        "# ForgeCruise Harness Value Evaluator (Read-Only, 0-Lessons Isolated)",
        "You are an independent read-only engineering operations evaluator.",
        "Zero existing Lesson guidance texts have been injected into this prompt.",
        "",
        "## Mandate",
        "- Evaluate what is currently working well (`keep_items`) versus real recurring blockers.",
        "- Ignore active in-flight retries (`active_runs`) and transient interruptions "
        "(`transient_interruptions`) when deciding whether a systemic fix is warranted.",
        "- Prioritize proposing new `candidate` Lessons (`lesson_proposals`) before new Specs "
        "(`spec_proposals`) whenever a recurring review pattern can be prevented by guidance.",
        "- Never propose duplicating an existing Spec listed in `active_specs`.",
        "- Never propose overwriting an existing `active` Lesson; if `stale_active_lesson_ids` "
        "or `partially_stale_active_lesson_ids` contains stale or partially unmatched globs, "
        "record human-actionable advice in `stale_lesson_notes` and/or propose a new candidate "
        "Lesson referencing `replaces_stale_lesson_id`.",
        "- Keep every Spec proposal tightly scoped with concrete, narrow, non-empty "
        "`allowed_paths` (never `**` or `*`).",
        "- Emit strictly one valid JSON object matching the EvaluationDecision schema.",
        "",
        "## Read-Only Harness Evaluation Brief (JSON)",
        "```json",
        brief_json,
        "```",
    ]
    return "\n".join(lines)


class SubprocessHarnessEvaluator:
    """Headless stdin subprocess evaluator running in an isolated read-only temp cwd (0 Lessons)."""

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
        if capabilities is not None:
            if capabilities.runner.strip().lower() != self.runner_kind:
                raise ValueError(
                    f"Expected {self.runner_kind} RunnerCapabilities, got {capabilities.runner!r}"
                )
            self._capabilities: RunnerCapabilities | None = capabilities.model_copy(deep=True)
        else:
            self._capabilities = None
        self._probe_capabilities_fn = probe_capabilities_fn
        self.last_cwd: Path | None = None

    def probe_capabilities(self, *, bypass_cache: bool = False) -> RunnerCapabilities:
        """Return probed `RunnerCapabilities` for this evaluator's Codex CLI binary."""
        if self._capabilities is not None and not bypass_cache:
            return self._capabilities.model_copy(deep=True)
        if self._probe_capabilities_fn is not None:
            return self._probe_capabilities_fn()
        if self._runner_fn is not None:
            return RunnerCapabilities(
                runner=RunnerKind.CODEX.value,
                binary=self.binary,
                available=True,
                coding_flags=["--sandbox", "workspace-write", "--approve-for-me", "--ephemeral"],
                review_flags=["--sandbox", "read-only", "--ephemeral", "--ignore-rules"],
                supports_readonly_review=True,
                requires_explicit_consent=False,
                error=None,
            )
        return probe_runner_capabilities(
            RunnerKind.CODEX,
            binary=self.binary,
            bypass_cache=bypass_cache,
        )

    def _codex_review_flags(self) -> list[str]:
        caps = self.probe_capabilities()
        if not caps.supports_readonly_review or not caps.review_flags:
            detail = caps.error or (
                f"Codex binary {self.binary!r} does not advertise `--sandbox read-only` "
                "for read-only evaluation."
            )
            raise RunnerExecutionError(
                f"Codex read-only evaluation unavailable for {self.binary!r}: {detail}"
            )
        return list(caps.review_flags)

    def _run_process(
        self,
        argv: list[str],
        *,
        stdin_payload: str,
        cwd: Path,
        env: dict[str, str],
        timeout_sec: int,
        stop_event: threading.Event | None = None,
    ) -> tuple[int, str, str, int]:
        effective_stop = combine_stop_events(self._stop_event, stop_event)
        if self._runner_fn is not None:
            if effective_stop is not None and effective_stop.is_set():
                raise RunnerExecutionError(f"{self.runner_kind} evaluator cancelled by stop_event")
            start = time.monotonic()
            try:
                proc = self._runner_fn(
                    argv,
                    cwd=cwd,
                    env=env,
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                partial = format_timeout_partial_output(exc.stdout, exc.stderr)
                raise RunnerTimeoutError(
                    f"{self.runner_kind} evaluator timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                ) from exc
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return proc.returncode, proc.stdout, proc.stderr, elapsed_ms

        bounded = run_subprocess_bounded(
            argv,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            stop_event=effective_stop,
            stdin_text=stdin_payload,
        )
        if bounded.timed_out:
            partial = format_timeout_partial_output(bounded.stdout, bounded.stderr)
            raise RunnerTimeoutError(
                f"{self.runner_kind} evaluator timed out after {timeout_sec}s",
                timeout_sec=timeout_sec,
                elapsed_ms=bounded.duration_ms,
                partial_output=partial,
            )
        if bounded.cancelled:
            raise RunnerExecutionError(f"{self.runner_kind} evaluator cancelled by stop_event")
        return bounded.returncode, bounded.stdout, bounded.stderr, bounded.duration_ms

    def evaluate(
        self,
        brief: HarnessEvaluationBrief,
        *,
        stop_event: threading.Event | None = None,
    ) -> EvaluationDecision:
        """Execute the evaluator in a fresh isolated read-only temp cwd with 0 Lessons."""
        prompt = build_evaluator_prompt(brief)
        schema_json = _export_runner_json_schema(
            EvaluationDecision,
            openai_strict=(self.runner_kind == "codex"),
        )

        with tempfile.TemporaryDirectory(prefix="fc-harness-eval-") as raw_tmp:
            tmp_root = Path(raw_tmp)
            ro_cwd = tmp_root / "ro_cwd"
            ro_cwd.mkdir(mode=0o700)
            os.chmod(ro_cwd, 0o555)
            self.last_cwd = ro_cwd
            try:
                if self.runner_kind == "codex":
                    review_flags = self._codex_review_flags()
                    schema_path = tmp_root / "decision_schema.json"
                    schema_path.write_text(schema_json, encoding="utf-8")
                    argv = [
                        self.binary,
                        "exec",
                        "--json",
                        "--skip-git-repo-check",
                        *review_flags,
                        "--output-schema",
                        str(schema_path),
                    ]
                    if self.model:
                        argv.extend(["-m", self.model])
                    if self.effort is not None:
                        argv.extend(["-c", f"model_reasoning_effort={self.effort.value}"])
                    argv.extend(["--", "-"])

                    env = build_sanitized_env(extra_allow=set(CODEX_EXTRA_ENV_KEYS))
                    returncode, stdout, stderr, _elapsed = self._run_process(
                        argv,
                        stdin_payload=prompt,
                        cwd=ro_cwd,
                        env=env,
                        timeout_sec=self.timeout_sec,
                        stop_event=stop_event,
                    )
                    if returncode != 0:
                        detail = redact_text(
                            stderr.strip() or stdout.strip() or f"exit {returncode}"
                        )
                        raise invocation_error(f"codex evaluator failed: {detail}")
                    text = _extract_codex_text(stdout, final_only=True)
                    parsed = extract_final_json_object(
                        text,
                        expected_key="summary",
                        error_label="valid EvaluationDecision JSON",
                    )
                else:
                    argv = [
                        self.binary,
                        "--input-format",
                        "stream-json",
                        "--output-format",
                        "stream-json",
                        "--disable-slash-commands",
                        "--print-timeout",
                        f"{self.timeout_sec}s",
                    ]
                    if self.model:
                        argv.extend(["--model", self.model])
                    if self.effort is not None:
                        argv.extend(["--effort", self.effort.value])
                    argv.extend(["--sandbox", "--json-schema", schema_json])

                    env = build_sanitized_env(extra_allow=set(AGY_EXTRA_ENV_KEYS))
                    returncode, stdout, stderr, elapsed = self._run_process(
                        argv,
                        stdin_payload=_encode_stream_json_prompt(prompt),
                        cwd=ro_cwd,
                        env=env,
                        timeout_sec=self.timeout_sec + 30,
                        stop_event=stop_event,
                    )
                    envelope = _extract_agy_envelope(stdout)
                    if returncode != 0:
                        err_msg = (
                            str(envelope.get("error") or "")
                            if envelope and isinstance(envelope.get("error"), str)
                            else ""
                        )
                        detail = redact_text(
                            err_msg or stderr.strip() or stdout.strip() or f"exit {returncode}"
                        )
                        if _is_agy_print_timeout(detail, envelope):
                            raise RunnerTimeoutError(
                                f"agy evaluator timed out: {detail}",
                                timeout_sec=self.timeout_sec,
                                elapsed_ms=elapsed,
                                partial_output=format_timeout_partial_output(stdout, stderr),
                            )
                        raise invocation_error(f"agy evaluator failed: {detail}")
                    if envelope is None:
                        detail = redact_text(stderr.strip() or stdout.strip() or "no result event")
                        raise RunnerExecutionError(
                            f"agy evaluator exited without a terminal result event: {detail}"
                        )
                    status_val = str(envelope.get("status") or "").strip().upper()
                    if status_val and status_val != "SUCCESS":
                        detail = redact_text(str(envelope.get("error") or status_val))
                        raise invocation_error(f"agy evaluator returned {status_val}: {detail}")

                    structured = envelope.get("structured_output")
                    if isinstance(structured, dict):
                        parsed = structured
                    else:
                        text = str(envelope.get("response") or "").strip() or stdout.strip()
                        parsed = extract_final_json_object(
                            text,
                            expected_key="summary",
                            error_label="valid EvaluationDecision JSON",
                        )
            finally:
                with suppress(OSError):
                    os.chmod(ro_cwd, 0o700)

        try:
            return EvaluationDecision.model_validate(parsed)
        except ValidationError as exc:
            raise RunnerExecutionError(
                f"Evaluator output failed EvaluationDecision schema validation: {exc}"
            ) from exc


def _normalize_dedupe_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _word_tokens(text: str) -> set[str]:
    return set(_WORD_TOKEN_RE.findall(text.lower()))


def _is_duplicate_lesson(proposal: LessonProposal, existing: list[Lesson]) -> str | None:
    prop_title_key = _normalize_dedupe_key(proposal.title)
    prop_cue_key = _normalize_dedupe_key(proposal.cue)
    prop_globs = sorted(proposal.path_globs)
    for lesson in existing:
        if _normalize_dedupe_key(lesson.title) == prop_title_key:
            return f"Duplicates existing lesson {lesson.id} title"
        if (
            proposal.source_run_id
            and lesson.source_run_id
            and proposal.source_run_id.strip() == lesson.source_run_id.strip()
        ):
            return f"Duplicates existing lesson {lesson.id} source_run_id"
        if (
            _normalize_dedupe_key(lesson.cue) == prop_cue_key
            and sorted(g.strip() for g in lesson.path_globs if g.strip()) == prop_globs
        ):
            return f"Duplicates existing lesson {lesson.id} cue and path_globs"
    return None


def _is_duplicate_spec(
    proposal: SpecProposal,
    clean_slug: str,
    normalized_paths: list[str],
    existing_active: list[SpecContract],
) -> str | None:
    prop_title_key = _normalize_dedupe_key(proposal.title)
    prop_tokens = _word_tokens(f"{proposal.title} {proposal.goal}")
    path_set = set(normalized_paths)

    for spec in existing_active:
        if spec.status == SpecStatus.CLOSED:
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


def _render_proposal_spec_body(proposal: SpecProposal) -> str:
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
    if proposal.rationale.strip():
        lines.extend(["", "## Evaluator Rationale", redact_text(proposal.rationale.strip())])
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

    encoded = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        if target.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink report file: {target}")
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def _render_evaluation_report(
    brief: HarnessEvaluationBrief,
    result: EvaluationRunResult,
) -> str:
    """Render a concise, strictly redacted Markdown evaluation report."""
    lines = [
        f"# ForgeCruise Harness Evaluation Report ({result.evaluated_at})",
        "",
        f"- **Project**: `{brief.project_id}`",
        f"- **Runs**: total={brief.telemetry.total_runs}, merged={brief.merged_runs_count}, "
        f"active={len(brief.active_runs)}, transient_interruptions="
        f"{len(brief.transient_interruptions)}, convergence_failures="
        f"{len(brief.convergence_failures)}",
        f"- **Engine Drift**: scope=`{brief.engine_drift.restart_scope.value}`, "
        f"remote=`{brief.engine_drift.remote_ref}` ({brief.engine_drift.remote_head_sha or '-'})",
    ]
    if brief.stale_active_lesson_ids:
        lines.append(
            f"- **Stale Active Lessons (Human Action Needed)**: "
            f"{', '.join(brief.stale_active_lesson_ids)}"
        )
    if brief.partially_stale_active_lesson_ids:
        lines.append(
            f"- **Partially Stale Active Lessons (Human Review Advised)**: "
            f"{', '.join(brief.partially_stale_active_lesson_ids)}"
        )

    if result.decision is not None:
        lines.extend(
            [
                "",
                "## Evaluator Summary",
                redact_text(result.decision.summary),
            ]
        )
        if result.decision.keep_items:
            lines.extend(["", "## Keep Items"])
            lines.extend(f"- {redact_text(item)}" for item in result.decision.keep_items)
        if result.decision.stale_lesson_notes:
            lines.extend(["", "## Stale Active Lesson Advisory Notes"])
            lines.extend(f"- {redact_text(note)}" for note in result.decision.stale_lesson_notes)

    lines.extend(["", "## Materialized Proposals"])
    lines.append(
        f"- **Created Candidate Lessons**: "
        f"{', '.join(result.created_lesson_ids) if result.created_lesson_ids else '(none)'}"
    )
    lines.append(
        f"- **Created Review-Required Specs**: "
        f"{', '.join(result.created_spec_ids) if result.created_spec_ids else '(none)'}"
    )

    if result.rejected:
        lines.extend(["", "## Rejected Proposals"])
        for rej in result.rejected:
            lines.append(
                f"- [{rej.proposal_type}] {redact_text(rej.title)}: {redact_text(rej.reason)}"
            )

    return redact_text("\n".join(lines).rstrip() + "\n")


def _check_cooldown(
    *,
    brief: HarnessEvaluationBrief,
    last_evaluated_at: str | None,
    last_merged_count: int,
    eval_interval_sec: float,
    min_merges_for_eval: int,
    force_eval: bool,
    now_utc: datetime,
) -> str | None:
    if force_eval:
        return None
    if last_evaluated_at and eval_interval_sec > 0:
        prev_dt = parse_iso_utc(last_evaluated_at)
        if prev_dt is not None:
            elapsed = (now_utc - prev_dt).total_seconds()
            if elapsed < eval_interval_sec:
                return f"eval_interval_cooldown ({elapsed:.0f}s < {eval_interval_sec:.0f}s)"
    if min_merges_for_eval > 0:
        delta_merges = brief.merged_runs_count - last_merged_count
        if delta_merges < min_merges_for_eval:
            return f"min_merges_not_reached ({delta_merges} < {min_merges_for_eval})"
    return None


def _next_batch_spec_id(
    spec_store: FilesystemSpecStore,
    kind: SpecKind,
    occupied_ids: set[str],
) -> str:
    """Allocate the next sequential Spec ID avoiding both on-disk and in-batch IDs."""
    prefix = kind.value.upper()
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    max_num = 0
    for sid in occupied_ids:
        match = pattern.match(sid)
        if match:
            max_num = max(max_num, int(match.group(1)))
    candidate_id = f"{prefix}-{max_num + 1:03d}"
    # Double check against store helper when no IDs occupied yet
    if not occupied_ids:
        candidate_id = spec_store._next_spec_id(kind)
    return candidate_id


def evaluate_and_materialize_proposals(
    ctx: WorkspaceContext,
    brief: HarnessEvaluationBrief,
    evaluator: HarnessEvaluatorAdapter,
    *,
    watch_branch: str,
    last_evaluated_at: str | None = None,
    last_merged_count: int = 0,
    eval_interval_sec: float = DEFAULT_EVAL_INTERVAL_SEC,
    min_merges_for_eval: int = DEFAULT_MIN_MERGES_FOR_EVAL,
    max_pending_proposals: int = DEFAULT_MAX_PENDING_PROPOSALS,
    max_new_specs_per_eval: int = DEFAULT_MAX_NEW_SPECS_PER_EVAL,
    max_new_lessons_per_eval: int = DEFAULT_MAX_NEW_LESSONS_PER_EVAL,
    force_eval: bool = False,
    auto_propose: bool = True,
    dry_run: bool = False,
    report_dir: Path | None = None,
    default_target_branch: str | None = None,
    now_utc: datetime | None = None,
) -> EvaluationRunResult:
    """Evaluate `brief` via `evaluator` and materialize gated candidate Lessons & Specs safely."""
    now = now_utc or datetime.now(UTC)
    cooldown_reason = _check_cooldown(
        brief=brief,
        last_evaluated_at=last_evaluated_at,
        last_merged_count=last_merged_count,
        eval_interval_sec=eval_interval_sec,
        min_merges_for_eval=min_merges_for_eval,
        force_eval=force_eval,
        now_utc=now,
    )
    if cooldown_reason is not None:
        return EvaluationRunResult(
            evaluated=False,
            skipped=True,
            skip_reason=cooldown_reason,
            dry_run=dry_run,
            evaluated_at=now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    decision = evaluator.evaluate(brief)
    rejected: list[RejectedProposal] = []
    created_lesson_ids: list[str] = []
    created_spec_ids: list[str] = []
    planned_lessons: list[str] = []
    planned_specs: list[str] = []

    if auto_propose:
        # 1. Lessons FIRST (prioritized before Specs; NEVER overwrite active Lessons).
        lesson_store = FilesystemLessonStore(ctx.lessons_dir)
        lesson_cap = max(0, max_new_lessons_per_eval)

        def _process_lessons() -> None:
            existing_lessons = lesson_store.list_lessons(strict=False)
            active_lesson_ids = {
                item.id for item in existing_lessons if item.status == LessonStatus.ACTIVE
            }
            seen_lessons = list(existing_lessons)
            accepted_count = 0

            for proposal in decision.lesson_proposals:
                if accepted_count >= lesson_cap:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="lesson",
                            title=redact_text(proposal.title),
                            reason=f"Exceeded max_new_lessons_per_eval ({lesson_cap})",
                        )
                    )
                    continue

                dup_reason = _is_duplicate_lesson(proposal, seen_lessons)
                if dup_reason is not None:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="lesson",
                            title=redact_text(proposal.title),
                            reason=dup_reason,
                        )
                    )
                    continue

                guidance_text = redact_text(proposal.guidance)
                if proposal.replaces_stale_lesson_id:
                    stale_ref = proposal.replaces_stale_lesson_id.strip().upper()
                    guidance_text = (
                        f"[Human review note: proposed replacement for stale lesson {stale_ref}; "
                        f"archive {stale_ref} manually if superseded.] {guidance_text}"
                    )

                if dry_run:
                    planned_lessons.append(redact_text(proposal.title))
                    placeholder_id = f"LES-{len(seen_lessons) + 1:03d}"
                    seen_lessons.append(
                        Lesson(
                            id=placeholder_id,
                            title=redact_text(proposal.title),
                            status=LessonStatus.CANDIDATE,
                            applies_to_kinds=list(proposal.applies_to_kinds),
                            path_globs=list(proposal.path_globs),
                            cue=redact_text(proposal.cue),
                            guidance=guidance_text,
                            counterexample=redact_text(proposal.counterexample),
                            source_run_id=proposal.source_run_id,
                            created_at=utc_now_iso(),
                        )
                    )
                    accepted_count += 1
                    continue

                new_id = lesson_store.next_lesson_id()
                dest_yaml = ctx.lessons_dir / f"{new_id}.yaml"
                if new_id in active_lesson_ids or os.path.lexists(dest_yaml):
                    rejected.append(
                        RejectedProposal(
                            proposal_type="lesson",
                            title=redact_text(proposal.title),
                            reason=f"Refused to overwrite existing lesson {new_id}",
                        )
                    )
                    continue

                lesson = Lesson(
                    id=new_id,
                    title=redact_text(proposal.title)[:160],
                    status=LessonStatus.CANDIDATE,
                    applies_to_kinds=list(proposal.applies_to_kinds),
                    path_globs=list(proposal.path_globs),
                    cue=redact_text(proposal.cue),
                    guidance=guidance_text,
                    counterexample=redact_text(proposal.counterexample),
                    source_run_id=proposal.source_run_id,
                    created_at=utc_now_iso(),
                )
                saved_lesson = lesson_store.save_lesson(lesson)
                created_lesson_ids.append(saved_lesson.id)
                seen_lessons.append(saved_lesson)
                accepted_count += 1

        if dry_run:
            _process_lessons()
        else:
            with ProcessFileLock(ctx.state_dir / "lessons.lock", mode="self_evolve_lessons"):
                _process_lessons()

        # 2. Specs SECOND (quota clamped under specs.lock; pre-save dependency graph validation).
        spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)

        def _process_specs() -> None:
            all_specs = spec_store.list_specs(include_archived=True)
            active_specs = [s for s in all_specs if not s.archived]
            current_pending = sum(
                1
                for s in active_specs
                if s.status in {SpecStatus.DRAFT, SpecStatus.REVIEW_REQUIRED}
            )
            remaining_quota = max(
                0,
                min(
                    max(0, max_new_specs_per_eval), max(0, max_pending_proposals - current_pending)
                ),
            )

            batch_all_specs = list(all_specs)
            batch_active_specs = list(active_specs)
            occupied_ids = {s.id for s in all_specs}
            accepted_count = 0

            for proposal in decision.spec_proposals:
                if accepted_count >= remaining_quota:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=(
                                f"Quota clamped under lock "
                                f"(pending={current_pending}, max_pending={max_pending_proposals}, "
                                f"max_per_eval={max_new_specs_per_eval})"
                            ),
                        )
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
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=f"Invalid Spec proposal fields: {redact_text(str(exc))}",
                        )
                    )
                    continue

                dup_reason = _is_duplicate_spec(
                    proposal, clean_slug, narrow_paths, batch_active_specs
                )
                if dup_reason is not None:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=dup_reason,
                        )
                    )
                    continue

                candidate_id = _next_batch_spec_id(spec_store, proposal.kind, occupied_ids)
                depends_on = [dep.strip().upper() for dep in proposal.depends_on if dep.strip()]
                try:
                    candidate = SpecContract(
                        id=candidate_id,
                        slug=clean_slug,
                        title=redact_text(proposal.title)[:160],
                        kind=proposal.kind,
                        status=SpecStatus.REVIEW_REQUIRED,
                        target_branch=target_branch,
                        base_branch=base_branch,
                        depends_on=depends_on,
                        spec_review=True,
                        spec_approved=False,
                        allowed_paths=narrow_paths,
                        body_markdown=_render_proposal_spec_body(proposal),
                        archived=False,
                    )
                except ValidationError as exc:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=f"SpecContract validation failed: {redact_text(str(exc))}",
                        )
                    )
                    continue

                # Validate dependency graph INCLUDING archived specs BEFORE touching disk.
                graph_errors = spec_store.validate_dependency_graph(
                    specs=[*batch_all_specs, candidate]
                )
                if graph_errors:
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=(
                                "Pre-save dependency graph validation failed: "
                                + redact_text("; ".join(graph_errors))
                            ),
                        )
                    )
                    continue

                if dry_run:
                    planned_specs.append(f"{candidate.id}: {candidate.title}")
                    batch_all_specs.append(candidate)
                    batch_active_specs.append(candidate)
                    occupied_ids.add(candidate.id)
                    accepted_count += 1
                    continue

                dest_file = spec_store._canonical_spec_file_for(candidate)
                if os.path.lexists(dest_file):
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=f"Refused to overwrite existing spec file {dest_file.name}",
                        )
                    )
                    continue

                created_dir = not dest_file.parent.exists()
                wrote_file = False
                try:
                    saved = spec_store.save_spec(candidate)
                    wrote_file = True
                    # Post-save integrity confirmation (cleanup exact owned file if it fails).
                    post_issues = spec_store.check_spec(saved.id)
                    if post_issues:
                        raise SpecValidationError("; ".join(post_issues))
                except Exception as exc:
                    if wrote_file or dest_file.is_file():
                        _cleanup_created_spec_file(dest_file, created_dir=created_dir)
                    elif created_dir:
                        with suppress(OSError):
                            dest_file.parent.rmdir()
                    rejected.append(
                        RejectedProposal(
                            proposal_type="spec",
                            title=redact_text(proposal.title),
                            reason=f"Spec persistence failed: {redact_text(str(exc))}",
                        )
                    )
                    continue

                created_spec_ids.append(saved.id)
                batch_all_specs.append(saved)
                batch_active_specs.append(saved)
                occupied_ids.add(saved.id)
                accepted_count += 1

        if dry_run:
            _process_specs()
        else:
            with ProcessFileLock(ctx.state_dir / "specs.lock", mode="self_evolve_specs"):
                _process_specs()

    evaluated_iso = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = EvaluationRunResult(
        evaluated=True,
        skipped=False,
        dry_run=dry_run,
        decision=decision,
        created_lesson_ids=created_lesson_ids,
        created_spec_ids=created_spec_ids,
        planned_lessons=planned_lessons,
        planned_specs=planned_specs,
        rejected=rejected,
        evaluated_at=evaluated_iso,
    )

    if not dry_run:
        target_report_dir = (
            report_dir
            if report_dir is not None
            else state_dir_path(ctx.workspace_root) / "self_evolve" / "reports"
        )
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        report_name = f"eval-{brief.project_id}-{stamp}-{secrets.token_hex(3)}.md"
        # Ensure report filename is filesystem-safe
        safe_report_name = re.sub(r"[^A-Za-z0-9._-]+", "-", report_name)
        report_md = _render_evaluation_report(brief, result)
        written_path = _atomic_write_markdown_report(
            target_report_dir,
            filename=safe_report_name,
            content=report_md,
        )
        result = result.model_copy(update={"report_path": str(written_path)})

    return result
