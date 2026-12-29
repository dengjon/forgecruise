"""`SpecImmutabilityGuard` and `CodingExecutor` with bounded continuation and try/finally seal."""

from __future__ import annotations

import contextlib
import math
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from forgecruise._safe_files import read_checked, replace_checked
from forgecruise.engine._helpers import (
    _excerpt,
    call_with_optional_stop_event,
    classify_coding_failure_outcome,
    elapsed_ms_since,
    resolve_verify_cmd,
)
from forgecruise.engine._runtime import EngineRuntime
from forgecruise.harness.lessons import select_lessons_within_budget
from forgecruise.models import (
    BoundaryNonWaivableReason,
    CodingRequest,
    CodingResult,
    HandoffStage,
    Lesson,
    PathBoundaryCheck,
    ReviewFinding,
    RunRecord,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.pr_report import CodingPrNotes, parse_coding_pr_notes
from forgecruise.projections import redact_text
from forgecruise.review import split_unified_diff_by_file
from forgecruise.runners._protocol import RunnerTimeoutError, truncate_utf8_head_tail
from forgecruise.specs import FilesystemSpecStore
from forgecruise.workspace import _acquire_semaphore_cancellable

_MAX_VERIFY_LOG_FILE_BYTES = 2 * 1024 * 1024
_MIN_TURN_BUDGET_SEC = 30


def _write_sanitized_verify_log(
    raw_output: str,
    *,
    run_id: str,
    round_num: int,
) -> Path | None:
    """Persist bounded, sanitized verify failure output to a read-only temp log outside worktree."""
    cleaned = raw_output.strip()
    if not cleaned:
        return None
    sanitized = redact_text(cleaned)
    bounded, _was_cut, _omitted = truncate_utf8_head_tail(sanitized, _MAX_VERIFY_LOG_FILE_BYTES)
    safe_run = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in run_id)[:40]
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"fc-verify-{safe_run}-r{round_num}-",
        suffix=".log",
    )
    log_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(bounded)
            if not bounded.endswith("\n"):
                handle.write("\n")
            handle.flush()
            with contextlib.suppress(OSError):
                os.fchmod(handle.fileno(), 0o400)
    except Exception:
        with contextlib.suppress(OSError):
            log_path.unlink()
        raise
    return log_path


class SpecImmutabilityGuard:
    """Guard the exact contract bytes without following replacement symlinks."""

    def __init__(self, spec_store: FilesystemSpecStore, spec: SpecContract) -> None:
        self.spec_store = spec_store
        self.spec = spec
        with spec_store.locked():
            self.spec_path = spec_store.resolve_spec_path(spec)
            self.root = spec_store.repo_root.absolute()
            self.relative = self.spec_path.absolute().relative_to(self.root)
            original = read_checked(self.root, self.relative)
            if original is None:
                raise FileNotFoundError(self.spec_path)
            self.original_bytes = original
            self.trusted_snapshot = spec_store.parse_spec_bytes(
                self.original_bytes,
                spec_path=self.spec_path,
            )

    @contextlib.contextmanager
    def protect_store_reads(self) -> Iterator[None]:
        """Serve `trusted_snapshot` for `self.spec_path` until execution and restore complete."""
        token = self.spec_store.register_guarded_spec(self.spec_path, self.trusted_snapshot)
        try:
            yield
        finally:
            self.spec_store.unregister_guarded_spec(self.spec_path, token)

    def check_and_restore_detail(self) -> tuple[str, BoundaryNonWaivableReason] | None:
        """Verify `spec.md` is byte-identical; return `(message, typed_reason)` on tampering."""
        with self.spec_store.locked():
            try:
                current = read_checked(self.root, self.relative)
                if current == self.original_bytes:
                    return None
                replace_checked(self.root, self.relative, self.original_bytes)
            except OSError as exc:
                return (
                    f"Unsafe Spec contract path for {self.spec.id}, restoration refused: {exc}",
                    BoundaryNonWaivableReason.SPEC_RESTORE_FAILED,
                )
            change = "deleted" if current is None else "mutated"
            return (
                f"Spec contract {self.spec.id} was {change} during execution and has been "
                "restored.",
                BoundaryNonWaivableReason.SPEC_TAMPERED,
            )

    def check_and_restore(self) -> str | None:
        """Verify `spec.md` is byte-identical & valid; restore original bytes on any tampering."""
        detail = self.check_and_restore_detail()
        return detail[0] if detail is not None else None


def record_lesson_exposure(
    runtime: EngineRuntime, run: RunRecord, step: TimelineStep, lesson_ids: list[str]
) -> tuple[RunRecord, TimelineStep]:
    """Commit both records at the call boundary or leave both untouched on failure."""
    merged = list(dict.fromkeys([*run.lessons_used, *lesson_ids]))
    with runtime.store._write_tx():
        step = runtime.store.update_step(step.model_copy(update={"lessons_injected": lesson_ids}))
        if merged != run.lessons_used:
            run = runtime.store.update_run(run.model_copy(update={"lessons_used": merged}))
    return run, step


class CodingExecutor:
    """Runs coding & Auto-Fix with continuation, `(model, effort)` routing, and immutability."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self.runtime = runtime
        self._notes_lock = threading.Lock()
        self._coding_notes_by_run: dict[str, CodingPrNotes] = {}

    def get_coding_notes(self, run_id: str) -> CodingPrNotes | None:
        """Return latest in-memory `CodingPrNotes` captured for `run_id`, if enabled."""
        if not self.runtime.config.pr_report.enable_coding_notes:
            return None
        with self._notes_lock:
            return self._coding_notes_by_run.get(run_id)

    def _capture_coding_notes(self, run_id: str, raw_output: str) -> None:
        if not self.runtime.config.pr_report.enable_coding_notes:
            return
        parsed = parse_coding_pr_notes(raw_output)
        if parsed is not None:
            with self._notes_lock:
                self._coding_notes_by_run[run_id] = parsed

    @staticmethod
    def build_continuation_context(
        *,
        changed_files: list[str],
        diff_text: str,
        partial_output: str,
        timeout_sec: int,
        attempt: int,
        max_continuations: int,
        timeout_reason: str = "ceiling",
    ) -> str:
        stats_by_file: dict[str, tuple[int, int]] = {}
        for rel_path, chunk in split_unified_diff_by_file(diff_text):
            added = sum(
                1 for ln in chunk.splitlines() if ln.startswith("+") and not ln.startswith("+++")
            )
            removed = sum(
                1 for ln in chunk.splitlines() if ln.startswith("-") and not ln.startswith("---")
            )
            stats_by_file[rel_path] = (added, removed)

        reason_label = (
            f"hit idle timeout after `{timeout_sec}s` of inactivity"
            if timeout_reason == "idle"
            else f"timed out after `{timeout_sec}s`"
        )
        lines = [
            f"- Previous attempt {reason_label} "
            f"(launching continuation `{attempt}/{max_continuations}`).",
            f"- Preserved changed files in worktree ({len(changed_files)} total):",
        ]
        for rel_path in changed_files[:50]:
            if rel_path in stats_by_file:
                added, removed = stats_by_file[rel_path]
                lines.append(f"  - `{rel_path}` (+{added}/-{removed})")
            else:
                lines.append(f"  - `{rel_path}` (new/untracked or binary)")
        if len(changed_files) > 50:
            lines.append(f"  - ... and {len(changed_files) - 50} more file(s)")

        excerpt = _excerpt(partial_output, limit=1600)
        if excerpt:
            lines.extend(
                ["- Bounded partial output from timed-out turn:", "```text", excerpt, "```"]
            )
        return "\n".join(lines)

    def run_coding(
        self,
        *,
        spec: SpecContract,
        run: RunRecord,
        worktree_path: Path,
        base_sha: str,
        round_num: int,
        is_autofix: bool,
        active_lessons: list[Lesson],
        prior_findings: list[ReviewFinding],
        verify_failure_output: str,
        immutability_guard: SpecImmutabilityGuard | None = None,
        immutability_spec: SpecContract | None = None,
        runner: AgentRunner | None = None,
        stage: str = "dispatch",
        session_ref: str | None = None,
        handoff_stage: HandoffStage | None = None,
        boundary_spec_sha: str | None = None,
        drift_context: str = "",
        stop_event: threading.Event | None = None,
    ) -> tuple[RunRecord, bool]:
        effective_runner = runner or self.runtime.runner
        active_session_ref = session_ref if session_ref is not None else run.coding_session_ref
        lp = self.runtime.config.lesson_policy
        budgeted_lessons = select_lessons_within_budget(
            active_lessons,
            max_lessons=lp.max_injected_lessons,
            max_bytes=lp.max_injected_bytes,
        )
        lesson_ids = [lesson.id for lesson in budgeted_lessons]
        effective_timeout = spec.coding_timeout_sec or self.runtime.config.coding_timeout_sec
        max_cont = (
            spec.max_coding_continuations
            if spec.max_coding_continuations is not None
            else self.runtime.config.max_coding_continuations
        )
        eff_model, eff_effort = self.runtime.resolve_coding_model_effort(spec, stage=stage)
        step_kind = StepKind.AUTOFIX if is_autofix else StepKind.CODING
        stage_label = f"Auto-Fix round {round_num}" if is_autofix else "Coding runner"
        duration_field = "autofix_ms" if is_autofix else "coding_ms"
        target_spec = immutability_spec or spec
        effective_boundary_spec_sha = boundary_spec_sha or compute_spec_sha(target_spec)

        attempt = 0
        continuation_context = ""
        total_elapsed_ms = 0
        stage_start = time.monotonic()
        stage_deadline = stage_start + float(effective_timeout)
        eff_verify_cmd = (
            resolve_verify_cmd(self.runtime.config, spec, stage=stage) if is_autofix else None
        )
        sanitized_verify_output = (
            redact_text(verify_failure_output) if verify_failure_output else ""
        )
        verify_log_path = (
            _write_sanitized_verify_log(sanitized_verify_output, run_id=run.id, round_num=round_num)
            if is_autofix and sanitized_verify_output.strip()
            else None
        )

        try:
            while True:
                if attempt == 0:
                    summary = (
                        f"Running Auto-Fix round {round_num}"
                        if is_autofix
                        else f"Running Coding Agent in isolated worktree ({run.branch_name})"
                    )
                elif is_autofix:
                    summary = (
                        f"Running Auto-Fix round {round_num} continuation {attempt}/{max_cont}"
                    )
                else:
                    summary = (
                        f"Running Coding Agent continuation {attempt}/{max_cont} "
                        f"({run.branch_name})"
                    )

                attempt_step = self.runtime.record_step(
                    run.id,
                    round_num,
                    step_kind,
                    StepStatus.RUNNING,
                    summary,
                    lessons_injected=[],
                    finished=False,
                    continuation_index=attempt,
                    duration_measured=False,
                )
                before_snapshot = self.runtime.sandbox.snapshot_worktree_state(worktree_path)
                current_head_sha: str | None = run.head_sha
                with contextlib.suppress(Exception):
                    current_head_sha = self.runtime.sandbox.get_head_sha(worktree_path)

                coding_res: CodingResult | None = None
                caught_exc: Exception | None = None
                guard_detail: tuple[str, BoundaryNonWaivableReason] | None = None
                call_started_mono = time.monotonic()
                sem_acquired = False
                sem_cancelled_state: str | None = None
                ceiling_exhausted_remaining: float | None = None
                guard_ctx = (
                    immutability_guard.protect_store_reads()
                    if immutability_guard is not None
                    else contextlib.nullcontext()
                )
                with guard_ctx:
                    try:
                        if self.runtime.agent_call_semaphore is not None:
                            acq_state = _acquire_semaphore_cancellable(
                                self.runtime.agent_call_semaphore,
                                stop_event=stop_event,
                                deadline=stage_deadline,
                            )
                            if acq_state == "timed_out":
                                ceiling_exhausted_remaining = max(
                                    0.0, stage_deadline - time.monotonic()
                                )
                            elif acq_state != "acquired":
                                sem_cancelled_state = acq_state
                            else:
                                sem_acquired = True
                        if sem_cancelled_state is None and ceiling_exhausted_remaining is None:
                            wall_remaining = stage_deadline - time.monotonic()
                            reported_remaining = float(effective_timeout) - (
                                total_elapsed_ms / 1000.0
                            )
                            remaining_budget = min(wall_remaining, reported_remaining)
                            if remaining_budget < float(_MIN_TURN_BUDGET_SEC) and not (
                                attempt == 0
                                and effective_timeout == _MIN_TURN_BUDGET_SEC
                                and remaining_budget >= float(_MIN_TURN_BUDGET_SEC) - 0.5
                            ):
                                ceiling_exhausted_remaining = max(0.0, remaining_budget)
                            else:
                                attempt_timeout_sec = min(
                                    effective_timeout,
                                    max(_MIN_TURN_BUDGET_SEC, math.ceil(remaining_budget)),
                                )
                                request = CodingRequest(
                                    run_id=run.id,
                                    spec=spec,
                                    worktree_path=worktree_path,
                                    base_sha=base_sha,
                                    head_sha=current_head_sha,
                                    round_num=round_num,
                                    is_autofix=is_autofix,
                                    prior_findings=prior_findings,
                                    verify_failure_output=sanitized_verify_output,
                                    verify_cmd=eff_verify_cmd,
                                    verify_log_path=verify_log_path,
                                    session_ref=active_session_ref,
                                    timeout_sec=attempt_timeout_sec,
                                    continuation_attempt=attempt,
                                    continuation_context=continuation_context,
                                    model=eff_model,
                                    effort=eff_effort,
                                    allowed_paths_mode=(
                                        self.runtime.config.boundary_policy.allowed_paths_mode
                                    ),
                                    protected_paths=list(self.runtime.config.protected_paths),
                                    drift_context=(
                                        drift_context
                                        if (attempt == 0 and not is_autofix and round_num == 0)
                                        else ""
                                    ),
                                )
                                if lesson_ids:
                                    run, attempt_step = record_lesson_exposure(
                                        self.runtime, run, attempt_step, lesson_ids
                                    )
                                call_started_mono = time.monotonic()
                                coding_res = call_with_optional_stop_event(
                                    effective_runner.run_coding,
                                    request,
                                    budgeted_lessons,
                                    stop_event=stop_event,
                                )
                    except Exception as exc:
                        caught_exc = exc
                    finally:
                        if sem_acquired and self.runtime.agent_call_semaphore is not None:
                            self.runtime.agent_call_semaphore.release()
                        if immutability_guard is not None:
                            guard_detail = immutability_guard.check_and_restore_detail()

                guard_violation = guard_detail[0] if guard_detail is not None else None
                guard_reason_enum = guard_detail[1] if guard_detail is not None else None

                if ceiling_exhausted_remaining is not None:
                    exhausted_msg = (
                        f"{stage_label} stage timeout ceiling exhausted before launch "
                        f"({effective_timeout}s ceiling, "
                        f"{int(ceiling_exhausted_remaining)}s remaining < "
                        f"{_MIN_TURN_BUDGET_SEC}s minimum)."
                    )
                    self.runtime.finish_step(
                        attempt_step,
                        StepStatus.FAILED,
                        exhausted_msg,
                        duration_ms=elapsed_ms_since(call_started_mono),
                        output_excerpt=_excerpt(exhausted_msg),
                        outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
                        duration_measured=True,
                    )
                    if guard_violation is not None:
                        return self.trip_path_violation(
                            target_spec,
                            run,
                            round_num,
                            guard_violation,
                            handoff_stage,
                            nonwaivable_reason=guard_reason_enum,
                            spec_sha=effective_boundary_spec_sha,
                        ), False
                    return self.runtime.pause_cb(
                        target_spec,
                        run,
                        exhausted_msg,
                        handoff_stage=handoff_stage,
                        error_excerpt=exhausted_msg,
                    ), False

                if sem_cancelled_state is not None:
                    cancel_msg = (
                        f"{stage_label} cancelled before acquiring agent slot "
                        f"({sem_cancelled_state})."
                    )
                    self.runtime.finish_step(
                        attempt_step,
                        StepStatus.FAILED,
                        cancel_msg,
                        duration_ms=elapsed_ms_since(call_started_mono),
                        outcome_code=StepOutcomeCode.CODING_INTERRUPTED.value,
                        duration_measured=True,
                    )
                    if guard_violation is not None:
                        return self.trip_path_violation(
                            target_spec,
                            run,
                            round_num,
                            guard_violation,
                            handoff_stage,
                            nonwaivable_reason=guard_reason_enum,
                            spec_sha=effective_boundary_spec_sha,
                        ), False
                    return self.runtime.pause_cb(
                        target_spec,
                        run,
                        cancel_msg,
                        handoff_stage=handoff_stage,
                    ), False

                if caught_exc is not None and getattr(caught_exc, "preserve_worktree", False):
                    self.runtime.finish_step(
                        attempt_step,
                        StepStatus.FAILED,
                        str(caught_exc),
                        duration_ms=elapsed_ms_since(call_started_mono),
                        output_excerpt=_excerpt(str(caught_exc)),
                        outcome_code=classify_coding_failure_outcome(caught_exc, stop_event).value,
                        duration_measured=True,
                    )
                    if guard_violation is not None:
                        return self.trip_path_violation(
                            target_spec,
                            run,
                            round_num,
                            guard_violation,
                            handoff_stage,
                            nonwaivable_reason=guard_reason_enum,
                            spec_sha=effective_boundary_spec_sha,
                        ), False
                    return self.runtime.pause_cb(
                        target_spec,
                        run,
                        (
                            "Agent cancellation could not be confirmed, preserving worktree: "
                            f"{caught_exc}"
                        ),
                        handoff_stage=handoff_stage,
                    ), False
                if isinstance(caught_exc, RunnerTimeoutError):
                    timeout_reason = getattr(caught_exc, "timeout_reason", "ceiling")
                    step_elapsed_ms = max(
                        caught_exc.elapsed_ms, elapsed_ms_since(call_started_mono)
                    )
                    total_elapsed_ms += step_elapsed_ms
                    cur_ms = run.autofix_ms if is_autofix else run.coding_ms
                    run = self.runtime.store.update_run(
                        run.model_copy(update={duration_field: cur_ms + step_elapsed_ms})
                    )
                    timeout_summary = (
                        f"{stage_label} timed out after {caught_exc.timeout_sec}s of inactivity "
                        f"(idle, attempt {attempt + 1})"
                        if timeout_reason == "idle"
                        else f"{stage_label} timed out after {step_elapsed_ms / 1000:g}s "
                        f"(ceiling, attempt {attempt + 1})"
                    )
                    self.runtime.finish_step(
                        attempt_step,
                        StepStatus.FAILED,
                        timeout_summary,
                        duration_ms=step_elapsed_ms,
                        output_excerpt=_excerpt(caught_exc.partial_output or str(caught_exc)),
                        outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
                        duration_measured=True,
                    )
                    boundary = self.runtime.sandbox.check_path_boundaries(
                        worktree_path,
                        base_sha,
                        spec,
                        grant=run.boundary_approval,
                        spec_sha=effective_boundary_spec_sha,
                    )
                    run = self.runtime.store.update_run(
                        run.model_copy(
                            update={
                                "changed_files": boundary.changed_files,
                                "boundary_check": boundary,
                            }
                        )
                    )
                    if guard_violation is not None or not boundary.passed:
                        parts = [
                            p
                            for p in (guard_violation, "" if boundary.passed else boundary.reason)
                            if p
                        ]
                        extra_reasons = [BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE]
                        if guard_reason_enum is not None:
                            extra_reasons.append(guard_reason_enum)
                        merged_reasons = sorted(
                            {*boundary.nonwaivable_reasons, *extra_reasons},
                            key=lambda item: item.value,
                        )
                        merged_check = PathBoundaryCheck.model_validate(
                            {
                                **boundary.model_dump(mode="python"),
                                "passed": False,
                                "reason": "; ".join(parts),
                                "nonwaivable_reasons": merged_reasons,
                            }
                        )
                        return self.trip_path_violation(
                            target_spec,
                            run,
                            round_num,
                            "; ".join(parts),
                            handoff_stage,
                            boundary_check=merged_check,
                            spec_sha=effective_boundary_spec_sha,
                        ), False

                    if stop_event is not None and stop_event.is_set():
                        return self.runtime.pause_cb(
                            target_spec,
                            run,
                            f"{stage_label} interrupted by graceful shutdown.",
                            handoff_stage=handoff_stage,
                        ), False

                    if getattr(caught_exc, "cancellation_confirmed", False) is not True:
                        unconfirmed = (
                            f"{stage_label} timed out ({timeout_reason}) and turn "
                            "cancellation could not be confirmed; pausing to preserve worktree."
                        )
                        return self.runtime.pause_cb(
                            target_spec,
                            run,
                            unconfirmed,
                            handoff_stage=handoff_stage,
                            error_excerpt=caught_exc.partial_output or unconfirmed,
                        ), False

                    if timeout_reason != "idle":
                        return self.runtime.pause_cb(
                            target_spec,
                            run,
                            timeout_summary,
                            handoff_stage=handoff_stage,
                            error_excerpt=caught_exc.partial_output or timeout_summary,
                        ), False

                    after_snap = self.runtime.sandbox.snapshot_worktree_state(worktree_path)
                    if after_snap == before_snapshot:
                        stalled = (
                            f"{stage_label} stalled and timed out after {caught_exc.timeout_sec}s "
                            f"with zero worktree progress (attempt {attempt + 1})."
                        )
                        return self.runtime.pause_cb(
                            target_spec,
                            run,
                            stalled,
                            handoff_stage=handoff_stage,
                            error_excerpt=caught_exc.partial_output or stalled,
                        ), False

                    wall_remaining_after = stage_deadline - time.monotonic()
                    reported_remaining_after = float(effective_timeout) - (
                        total_elapsed_ms / 1000.0
                    )
                    remaining_after = min(wall_remaining_after, reported_remaining_after)

                    if remaining_after < float(_MIN_TURN_BUDGET_SEC):
                        elapsed_sec = round(total_elapsed_ms / 1000.0, 1)
                        ceiling_msg = (
                            f"{stage_label} reached stage timeout ceiling ({effective_timeout}s; "
                            f"{timeout_reason} timeout after {elapsed_sec}s elapsed, "
                            f"{max(0, int(remaining_after))}s remaining < "
                            f"{_MIN_TURN_BUDGET_SEC}s minimum; "
                            f"{len(boundary.changed_files)} changed file(s) preserved "
                            "in worktree)."
                        )
                        return self.runtime.pause_cb(
                            target_spec,
                            run,
                            ceiling_msg,
                            handoff_stage=handoff_stage,
                            error_excerpt=caught_exc.partial_output or ceiling_msg,
                        ), False

                    if attempt < max_cont:
                        if stop_event is not None and stop_event.is_set():
                            msg = (
                                f"{stage_label} interrupted by graceful shutdown before "
                                f"continuation {attempt + 1}/{max_cont}."
                            )
                            return self.runtime.pause_cb(
                                target_spec,
                                run,
                                msg,
                                handoff_stage=handoff_stage,
                                error_excerpt=caught_exc.partial_output or msg,
                            ), False
                        next_attempt = attempt + 1
                        next_budget_sec = min(
                            effective_timeout,
                            max(_MIN_TURN_BUDGET_SEC, math.ceil(remaining_after)),
                        )
                        diff_text = self.runtime.sandbox.get_diff(worktree_path, base_sha)
                        continuation_context = self.build_continuation_context(
                            changed_files=boundary.changed_files,
                            diff_text=diff_text,
                            partial_output=caught_exc.partial_output,
                            timeout_sec=caught_exc.timeout_sec,
                            attempt=next_attempt,
                            max_continuations=max_cont,
                            timeout_reason=timeout_reason,
                        )
                        self.runtime.store.append_event(
                            "run.coding_continuation",
                            (
                                f"{stage_label} timed out ({timeout_reason}) after "
                                f"{caught_exc.timeout_sec}s with "
                                f"progress ({len(boundary.changed_files)} changed file(s)); "
                                f"launching continuation {next_attempt}/{max_cont} "
                                f"({next_budget_sec}s stage budget remaining)."
                            ),
                            spec_id=spec.id,
                            run_id=run.id,
                            payload={
                                "continuation_attempt": next_attempt,
                                "max_continuations": max_cont,
                                "timeout_sec": caught_exc.timeout_sec,
                                "timeout_reason": timeout_reason,
                                "remaining_budget_sec": next_budget_sec,
                                "changed_files_count": len(boundary.changed_files),
                            },
                        )
                        attempt = next_attempt
                        continue

                    elapsed_sec = round(total_elapsed_ms / 1000.0, 1)
                    exhausted = (
                        f"{stage_label} timed out and exhausted continuation budget after "
                        f"{attempt + 1} attempt(s) ({max_cont} continuation(s) max, {elapsed_sec}s "
                        f"elapsed; {len(boundary.changed_files)} changed file(s) preserved "
                        "in worktree)."
                    )
                    return self.runtime.pause_cb(
                        target_spec,
                        run,
                        exhausted,
                        handoff_stage=handoff_stage,
                        error_excerpt=caught_exc.partial_output or exhausted,
                    ), False

                if caught_exc is not None:
                    self.runtime.finish_step(
                        attempt_step,
                        StepStatus.FAILED,
                        f"{stage_label} failed: {caught_exc}",
                        duration_ms=elapsed_ms_since(call_started_mono),
                        output_excerpt=_excerpt(str(caught_exc)),
                        outcome_code=classify_coding_failure_outcome(caught_exc, stop_event).value,
                        duration_measured=True,
                    )
                    if guard_violation is not None:
                        return self.trip_path_violation(
                            target_spec,
                            run,
                            round_num,
                            guard_violation,
                            handoff_stage,
                            nonwaivable_reason=guard_reason_enum,
                            spec_sha=effective_boundary_spec_sha,
                        ), False
                    return self.runtime.pause_cb(
                        target_spec,
                        run,
                        f"{stage_label} failed: {caught_exc}",
                        handoff_stage=handoff_stage,
                        error_excerpt=str(caught_exc),
                    ), False

                assert coding_res is not None
                self._capture_coding_notes(run.id, coding_res.output_log)
                step_duration_ms = (
                    coding_res.duration_ms
                    if coding_res.duration_ms > 0
                    else elapsed_ms_since(call_started_mono)
                )
                self.runtime.finish_step(
                    attempt_step,
                    StepStatus.PASSED,
                    coding_res.summary,
                    duration_ms=step_duration_ms,
                    output_excerpt=_excerpt(coding_res.output_log),
                    outcome_code=StepOutcomeCode.PASSED.value,
                    duration_measured=True,
                )
                cur_ms = run.autofix_ms if is_autofix else run.coding_ms
                updates: dict[str, Any] = {duration_field: cur_ms + coding_res.duration_ms}
                if coding_res.session_ref:
                    updates["coding_session_ref"] = coding_res.session_ref
                run = self.runtime.store.update_run(run.model_copy(update=updates))

                if guard_violation is not None:
                    return self.trip_path_violation(
                        target_spec,
                        run,
                        round_num,
                        guard_violation,
                        handoff_stage,
                        nonwaivable_reason=guard_reason_enum,
                        spec_sha=effective_boundary_spec_sha,
                    ), False
                return run, True
        finally:
            if verify_log_path is not None:
                with contextlib.suppress(OSError):
                    verify_log_path.unlink()

    def trip_path_violation(
        self,
        spec: SpecContract,
        run: RunRecord,
        round_num: int,
        reason: str,
        handoff_stage: HandoffStage | None,
        *,
        boundary_check: PathBoundaryCheck | None = None,
        nonwaivable_reason: BoundaryNonWaivableReason | None = None,
        spec_sha: str | None = None,
    ) -> RunRecord:
        if boundary_check is not None:
            if nonwaivable_reason is not None:
                merged = sorted(
                    {*boundary_check.nonwaivable_reasons, nonwaivable_reason},
                    key=lambda item: item.value,
                )
                eff_check = PathBoundaryCheck.model_validate(
                    {
                        **boundary_check.model_dump(mode="python"),
                        "passed": False,
                        "reason": reason,
                        "nonwaivable_reasons": merged,
                    }
                )
            else:
                eff_check = boundary_check
        else:
            nw_reasons = (
                [nonwaivable_reason]
                if nonwaivable_reason is not None
                else [BoundaryNonWaivableReason.SPEC_TAMPERED]
            )
            eff_check = PathBoundaryCheck(
                passed=False,
                changed_files=list(run.changed_files),
                reason=reason,
                nonwaivable_reasons=nw_reasons,
            )
        self.runtime.record_step(
            run.id,
            round_num,
            StepKind.PATH_CHECK,
            StepStatus.FAILED,
            reason,
            outcome_code=StepOutcomeCode.BOUNDARY_VIOLATION.value,
            duration_ms=0,
            duration_measured=False,
        )
        return self.runtime.pause_path(
            spec,
            run,
            reason,
            handoff_stage=handoff_stage,
            boundary_check=eff_check,
            spec_sha=spec_sha,
        )
