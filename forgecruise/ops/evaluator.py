"""Ops-local 0-Lessons Harness evaluator adapter delegating persistence to `proposal_writer`."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import types
from collections.abc import Callable, Collection, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from forgecruise.config import WorkspaceContext, state_dir_path
from forgecruise.detect import RunnerCapabilities
from forgecruise.models import ReasoningEffort, utc_now_iso
from forgecruise.ops.harness_brief import HarnessEvaluationBrief
from forgecruise.ops.proposal_writer import (
    DEFAULT_MAX_NEW_LESSONS_PER_EVAL,
    DEFAULT_MAX_NEW_SPECS_PER_EVAL,
    DEFAULT_MAX_PENDING_PROPOSALS,
    LessonProposal,
    RejectedProposal,
    SpecProposal,
    _atomic_write_markdown_report,
    _redact_runner_error,
    _resolve_proposal_branches,
    materialize_candidate_lessons,
    materialize_review_required_specs,
)
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.runners._protocol import (
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    SubprocessFn,
    _export_runner_json_schema,
    extract_final_json_object,
)
from forgecruise.runners.antigravity import AntigravityRunner
from forgecruise.runners.codex import CodexRunner, _extract_codex_text

DEFAULT_EVAL_INTERVAL_SEC = 3600.0
DEFAULT_MIN_MERGES_FOR_EVAL = 1
_SAFE_ERROR_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_VALIDATION_ERROR_ITEMS = 10


def _unwrap_annotation_types(annotation: Any) -> list[Any]:
    """Return candidate runtime types unwrapped from Optional/Union/Annotated wrappers."""
    if annotation is None:
        return []
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        return _unwrap_annotation_types(args[0]) if args else []
    if origin in (Union, types.UnionType):
        out: list[Any] = []
        for arg in get_args(annotation):
            if arg is not type(None):
                out.extend(_unwrap_annotation_types(arg))
        return out
    return [annotation]


def _unwrap_sequence_element_types(current_types: Sequence[Any]) -> list[Any]:
    """Return element annotations for sequence/list/tuple/set container types."""
    elem_types: list[Any] = []
    for tp in current_types:
        for unwrapped in _unwrap_annotation_types(tp):
            origin = get_origin(unwrapped)
            if origin in (list, set, frozenset, Sequence, Collection):
                args = get_args(unwrapped)
                if args:
                    elem_types.extend(_unwrap_annotation_types(args[0]))
            elif origin is tuple:
                for arg in get_args(unwrapped):
                    if arg is not Ellipsis:
                        elem_types.extend(_unwrap_annotation_types(arg))
    return elem_types


def _sanitize_validation_loc(
    loc: Sequence[Any],
    model_cls: type[BaseModel],
    *,
    error_type: str,
) -> str:
    """Format a Pydantic `loc` tuple using verified schema field names and integer indices only."""
    if not loc:
        return "<root>"
    current_types: list[Any] = [model_cls]
    safe_parts: list[str] = []
    for idx, part in enumerate(loc):
        if isinstance(part, int) and not isinstance(part, bool):
            safe_parts.append(str(part))
            current_types = _unwrap_sequence_element_types(current_types)
            continue
        if isinstance(part, str):
            next_types: list[Any] = []
            matched = False
            for tp in current_types:
                for unwrapped in _unwrap_annotation_types(tp):
                    if isinstance(unwrapped, type) and issubclass(unwrapped, BaseModel):
                        field_info = unwrapped.model_fields.get(part)
                        if field_info is None:
                            for candidate in unwrapped.model_fields.values():
                                if candidate.alias == part:
                                    field_info = candidate
                                    break
                        if field_info is not None:
                            matched = True
                            next_types.extend(_unwrap_annotation_types(field_info.annotation))
            if matched:
                safe_parts.append(part)
                current_types = next_types
                continue
        is_last = idx == len(loc) - 1
        safe_parts.append("<extra>" if (is_last and error_type == "extra_forbidden") else "<key>")
        current_types = []
    return ".".join(safe_parts)


def _format_safe_validation_error(
    exc: ValidationError,
    model_cls: type[BaseModel],
    *,
    max_errors: int = _MAX_VALIDATION_ERROR_ITEMS,
) -> str:
    """Format a Pydantic `ValidationError` using safe schema locations and error types only."""
    entries: list[str] = []
    raw_errors = exc.errors(include_url=False, include_input=False, include_context=False)
    for err in raw_errors[:max_errors]:
        raw_type = str(err.get("type") or "validation_error").strip()
        safe_type = raw_type if _SAFE_ERROR_TYPE_RE.fullmatch(raw_type) else "validation_error"
        raw_loc = err.get("loc")
        loc_seq = raw_loc if isinstance(raw_loc, (tuple, list)) else ()
        safe_loc = _sanitize_validation_loc(loc_seq, model_cls, error_type=safe_type)
        entries.append(f"{safe_loc} ({safe_type})")
    if len(raw_errors) > max_errors:
        entries.append(f"... (+{len(raw_errors) - max_errors} more)")
    summary = "; ".join(entries) if entries else "validation_error"
    return redact_text(summary)


__all__ = [
    "DEFAULT_EVAL_INTERVAL_SEC",
    "DEFAULT_MAX_NEW_LESSONS_PER_EVAL",
    "DEFAULT_MAX_NEW_SPECS_PER_EVAL",
    "DEFAULT_MAX_PENDING_PROPOSALS",
    "DEFAULT_MIN_MERGES_FOR_EVAL",
    "EvaluationDecision",
    "EvaluationRunResult",
    "HarnessEvaluatorAdapter",
    "LessonProposal",
    "RejectedProposal",
    "SpecProposal",
    "SubprocessHarnessEvaluator",
    "_atomic_write_markdown_report",
    "_redact_runner_error",
    "_resolve_proposal_branches",
    "build_evaluator_prompt",
    "build_strict_json_schema",
    "evaluate_and_materialize_proposals",
]


class EvaluationDecision(BaseModel):
    """Strict structured JSON decision emitted by the 0-Lessons Harness evaluator."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1)
    keep_items: list[str] = Field(default_factory=list)
    stale_lesson_notes: list[str] = Field(default_factory=list)
    lesson_proposals: list[LessonProposal] = Field(default_factory=list)
    spec_proposals: list[SpecProposal] = Field(default_factory=list)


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
    """Headless stdin subprocess evaluator delegating to core Codex/Antigravity runners."""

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
                "for read-only evaluation."
            )
            raise RunnerExecutionError(
                f"Codex read-only evaluation unavailable for {self.binary!r}: {detail}"
            )
        return list(caps.review_flags)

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

        runner_error: RunnerExecutionError | None = None
        parsed: Any = None
        with tempfile.TemporaryDirectory(prefix="fc-harness-eval-") as raw_tmp:
            tmp_root = Path(raw_tmp)
            ro_cwd = tmp_root / "ro_cwd"
            ro_cwd.mkdir(mode=0o700)
            os.chmod(ro_cwd, 0o555)
            self.last_cwd = ro_cwd
            try:
                if self._codex_runner is not None:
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
                        error_label="valid EvaluationDecision JSON",
                    )
                else:
                    assert self._agy_runner is not None
                    argv = [
                        *self._agy_runner._base_flags(timeout_sec=self.timeout_sec),
                        "--sandbox",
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
                            error_label="valid EvaluationDecision JSON",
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
            return EvaluationDecision.model_validate(parsed)
        except ValidationError as exc:
            validation_detail = _format_safe_validation_error(exc, EvaluationDecision)
        raise RunnerExecutionError(
            f"Evaluator output failed EvaluationDecision schema validation: {validation_detail}"
        )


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
        lesson_res = materialize_candidate_lessons(
            ctx,
            decision.lesson_proposals,
            max_new_lessons=max_new_lessons_per_eval,
            dry_run=dry_run,
            lock_mode="self_evolve_lessons",
        )
        created_lesson_ids.extend(lesson_res.created_lesson_ids)
        planned_lessons.extend(lesson_res.planned_lessons)
        rejected.extend(lesson_res.rejected)

        # 2. Specs SECOND (quota clamped under specs.lock; pre-save dependency graph validation).
        spec_res = materialize_review_required_specs(
            ctx,
            decision.spec_proposals,
            watch_branch=watch_branch,
            max_pending_proposals=max_pending_proposals,
            max_new_specs=max_new_specs_per_eval,
            dry_run=dry_run,
            default_target_branch=default_target_branch,
            lock_mode="self_evolve_specs",
            rationale_heading="## Evaluator Rationale",
        )
        created_spec_ids.extend(spec_res.created_spec_ids)
        planned_specs.extend(spec_res.planned_specs)
        rejected.extend(spec_res.rejected)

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
        safe_report_name = re.sub(r"[^A-Za-z0-9._-]+", "-", report_name)
        report_md = _render_evaluation_report(brief, result)
        written_path = _atomic_write_markdown_report(
            target_report_dir,
            filename=safe_report_name,
            content=report_md,
        )
        result = result.model_copy(update={"report_path": str(written_path)})

    return result
