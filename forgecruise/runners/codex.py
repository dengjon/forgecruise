"""`CodexRunner` stdin-first CLI adapter (`codex exec --json`) with Reviewer isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
from typing import Any

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    Lesson,
    ReasoningEffort,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners._protocol import (
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    MAX_REVIEW_DIFF_BYTES,
    RUNNER_PROXY_ENV_KEYS,
    RunnerExecutionError,
    RunnerTimeoutError,
    SubprocessFn,
    build_coding_prompt,
    build_review_prompt,
    format_timeout_partial_output,
    invocation_error,
    parse_review_json,
    parse_skeptic_verdicts_json,
    truncate_utf8_bytes,
    verdicts_from_structured,
)
from forgecruise.workspace import (
    build_sanitized_env,
    combine_stop_events,
    run_subprocess_bounded,
)

# Backward-compatible re-exports for existing callers/imports
_parse_review_json = parse_review_json
_parse_skeptic_verdicts_json = parse_skeptic_verdicts_json
_verdicts_from_structured = verdicts_from_structured
_truncate_utf8_bytes = truncate_utf8_bytes
_format_timeout_partial_output = format_timeout_partial_output

CODEX_EXTRA_ENV_KEYS: frozenset[str] = RUNNER_PROXY_ENV_KEYS | frozenset(
    {"OPENAI_API_KEY", "CODEX_HOME"}
)


def _extract_codex_text(raw_stdout: str) -> str:
    """Extract assistant message text from `codex exec --json` JSONL stream."""
    messages: list[str] = []
    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

        if isinstance(event.get("text"), str):
            messages.append(event["text"])
        elif isinstance(event.get("message"), str):
            messages.append(event["message"])
        elif isinstance(event.get("item"), dict):
            item = event["item"]
            if isinstance(item.get("text"), str):
                messages.append(item["text"])
            content = item.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        messages.append(block["text"])

    return "\n".join(messages).strip() or raw_stdout.strip()


class CodexRunner:
    """Stdin-first subprocess adapter around `codex exec --json` enforcing Reviewer isolation."""

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        timeout_sec: int | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        runner_fn: SubprocessFn | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.codex_bin = shutil.which(codex_bin) or codex_bin
        self.model = model.strip() if isinstance(model, str) and model.strip() else None
        self.effort = effort
        self.coding_timeout_sec = (
            coding_timeout_sec
            if coding_timeout_sec is not None
            else (timeout_sec if timeout_sec is not None else DEFAULT_CODING_TIMEOUT_SEC)
        )
        self.review_timeout_sec = (
            review_timeout_sec
            if review_timeout_sec is not None
            else (timeout_sec if timeout_sec is not None else DEFAULT_REVIEW_TIMEOUT_SEC)
        )
        self.timeout_sec = timeout_sec if timeout_sec is not None else self.coding_timeout_sec
        self._runner_fn: SubprocessFn | None = runner_fn
        self._stop_event = stop_event

    def _model_effort_flags(
        self, *, model: str | None, effort: ReasoningEffort | None
    ) -> list[str]:
        effective_model = model.strip() if isinstance(model, str) and model.strip() else self.model
        effective_effort = effort if effort is not None else self.effort
        flags: list[str] = []
        if effective_model:
            flags.extend(["-m", effective_model])
        if effective_effort is not None:
            flags.extend(["-c", f"model_reasoning_effort={effective_effort.value}"])
        return flags

    def _invoke(
        self,
        argv: list[str],
        *,
        prompt: str,
        cwd: Any,
        timeout_sec: int,
        stop_event: threading.Event | None = None,
    ) -> tuple[str, int]:
        env = build_sanitized_env(extra_allow=set(CODEX_EXTRA_ENV_KEYS))
        effective_stop = combine_stop_events(self._stop_event, stop_event)
        if self._runner_fn is not None:
            if effective_stop is not None and effective_stop.is_set():
                raise RunnerExecutionError("codex exec cancelled by stop_event")
            start = time.monotonic()
            try:
                proc = self._runner_fn(
                    argv,
                    cwd=cwd,
                    env=env,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                partial = format_timeout_partial_output(exc.stdout, exc.stderr)
                raise RunnerTimeoutError(
                    f"codex exec timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                ) from exc
            elapsed_ms = int((time.monotonic() - start) * 1000)
            if proc.returncode != 0:
                detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
                raise invocation_error(f"codex exec failed: {detail}")
            return proc.stdout, elapsed_ms

        bounded = run_subprocess_bounded(
            argv,
            cwd=cwd,
            env=env,
            timeout_sec=timeout_sec,
            stop_event=effective_stop,
            stdin_text=prompt,
        )
        if bounded.timed_out:
            partial = format_timeout_partial_output(bounded.stdout, bounded.stderr)
            raise RunnerTimeoutError(
                f"codex exec timed out after {timeout_sec}s",
                timeout_sec=timeout_sec,
                elapsed_ms=bounded.duration_ms,
                partial_output=partial,
            )
        if bounded.cancelled:
            raise RunnerExecutionError("codex exec cancelled by stop_event")
        if bounded.returncode != 0:
            detail = (
                bounded.stderr.strip() or bounded.stdout.strip() or f"exit {bounded.returncode}"
            )
            raise invocation_error(f"codex exec failed: {detail}")
        return bounded.stdout, bounded.duration_ms

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Invoke `codex exec --json --full-auto -- -` piping prompt over stdin."""
        effective_timeout = request.timeout_sec or self.coding_timeout_sec
        prompt = build_coding_prompt(request, lessons)
        argv = [
            self.codex_bin,
            "exec",
            "--json",
            "--full-auto",
            *self._model_effort_flags(model=request.model, effort=request.effort),
            "--",
            "-",
        ]
        stdout, elapsed_ms = self._invoke(
            argv,
            prompt=prompt,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
            stop_event=stop_event,
        )
        text = _extract_codex_text(stdout)
        summary_line = text.splitlines()[0][:160] if text else "Codex coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
        )

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Invoke `codex exec --json --sandbox read-only -- -` with zero lessons over stdin."""
        effective_timeout = request.timeout_sec or self.review_timeout_sec
        prompt = build_review_prompt(request)
        argv = [
            self.codex_bin,
            "exec",
            "--json",
            "--sandbox",
            "read-only",
            *self._model_effort_flags(model=request.model, effort=request.effort),
            "--",
            "-",
        ]
        stdout, elapsed_ms = self._invoke(
            argv,
            prompt=prompt,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
            stop_event=stop_event,
        )
        text = _extract_codex_text(stdout)
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            summary, verdicts = parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
            )
        summary, findings = parse_review_json(
            text, run_id=request.run_id, round_num=request.round_num
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
        )


__all__ = [
    "CODEX_EXTRA_ENV_KEYS",
    "DEFAULT_CODING_TIMEOUT_SEC",
    "DEFAULT_REVIEW_TIMEOUT_SEC",
    "MAX_REVIEW_DIFF_BYTES",
    "CodexRunner",
    "RunnerExecutionError",
    "RunnerTimeoutError",
    "build_coding_prompt",
    "build_review_prompt",
]
