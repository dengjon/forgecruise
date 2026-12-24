"""`AntigravityRunner` stdin-first CLI adapter (`agy` stream-json protocol)."""

from __future__ import annotations

import json
import re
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
    RUNNER_PROXY_ENV_KEYS,
    RunnerExecutionError,
    RunnerTimeoutError,
    SubprocessFn,
    build_coding_prompt,
    build_review_prompt,
    findings_from_structured,
    format_timeout_partial_output,
    parse_review_json,
    parse_skeptic_verdicts_json,
    verdicts_from_structured,
)
from forgecruise.workspace import (
    build_sanitized_env,
    combine_stop_events,
    run_subprocess_bounded,
)

AGY_EXTRA_ENV_KEYS: frozenset[str] = RUNNER_PROXY_ENV_KEYS | frozenset(
    {"AGY_CLI_DISABLE_AUTO_UPDATE"}
)

REVIEW_JSON_SCHEMA: str = json.dumps(
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "severity": {
                            "type": "string",
                            "enum": ["blocker", "major", "minor", "nit"],
                        },
                        "category": {"type": "string"},
                        "file_path": {"type": ["string", "null"]},
                        "line": {"type": ["integer", "null"]},
                        "title": {"type": "string"},
                        "detail": {"type": "string"},
                        "evidence_trace": {"type": "string"},
                        "spec_clause": {"type": ["string", "null"]},
                        "origin_finding_id": {"type": ["string", "null"]},
                    },
                    "required": ["severity", "category", "title", "detail"],
                },
            },
        },
        "required": ["summary", "findings"],
    },
    separators=(",", ":"),
)

SKEPTIC_VERIFY_JSON_SCHEMA: str = json.dumps(
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "finding_id": {"type": "string"},
                        "confirmed": {"type": "boolean"},
                        "adjusted_severity": {
                            "type": ["string", "null"],
                            "enum": ["blocker", "major", "minor", "nit", None],
                        },
                        "rationale": {"type": "string"},
                    },
                    "required": ["finding_id", "confirmed", "rationale"],
                },
            },
        },
        "required": ["summary", "verdicts"],
    },
    separators=(",", ":"),
)

# Narrowly match only `agy`'s own `--print-timeout` diagnostic so fast-fail upstream/network
# errors (e.g. "connection timed out", "DEADLINE_EXCEEDED") are not misclassified as turn timeouts.
_AGY_PRINT_TIMEOUT_RE = re.compile(r"\bprint\s+timeout\b", re.IGNORECASE)


def _encode_stream_json_prompt(prompt: str) -> str:
    """Encode a single prompt turn as an `agy --input-format stream-json` NDJSON message."""
    return (
        json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        + "\n"
    )


def _extract_agy_envelope(raw_stdout: str) -> dict[str, Any] | None:
    """Parse terminal result envelope from `agy --output-format stream-json` (or flat `json`)."""
    stripped = raw_stdout.strip()
    if not stripped:
        return None

    # Prefer the terminal `{"event": "result", "result": {...}}` NDJSON event.
    fallback_flat: dict[str, Any] | None = None
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed: Any = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if "event" in parsed:
            result_obj = parsed.get("result")
            if parsed.get("event") == "result" and isinstance(result_obj, dict):
                return result_obj
            continue
        if fallback_flat is None:
            fallback_flat = parsed

    if fallback_flat is not None:
        return fallback_flat

    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            result_obj = parsed.get("result")
            if parsed.get("event") == "result" and isinstance(result_obj, dict):
                return result_obj
            if "event" not in parsed:
                return parsed
    except json.JSONDecodeError:
        pass
    return None


def _is_agy_print_timeout(detail: str, envelope: dict[str, Any] | None = None) -> bool:
    if envelope and str(envelope.get("finished_reason") or "").strip().lower() == "print_timeout":
        return True
    return bool(_AGY_PRINT_TIMEOUT_RE.search(detail))


class AntigravityRunner:
    """Stdin-first subprocess adapter around `agy` CLI enforcing Reviewer epistemic isolation."""

    def __init__(
        self,
        *,
        agy_bin: str = "agy",
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        timeout_sec: int | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        runner_fn: SubprocessFn | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.agy_bin = shutil.which(agy_bin) or agy_bin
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

    def _base_flags(
        self,
        *,
        timeout_sec: int | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
    ) -> list[str]:
        effective_timeout = timeout_sec if timeout_sec is not None else self.timeout_sec
        effective_model = model.strip() if isinstance(model, str) and model.strip() else self.model
        effective_effort = effort if effort is not None else self.effort
        flags = [
            self.agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{effective_timeout}s",
        ]
        if effective_model:
            flags.extend(["--model", effective_model])
        if effective_effort is not None:
            flags.extend(["--effort", effective_effort.value])
        return flags

    def _invoke(
        self,
        argv: list[str],
        *,
        prompt: str,
        cwd: Any,
        timeout_sec: int,
        stop_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any], str, int]:
        env = build_sanitized_env(extra_allow=set(AGY_EXTRA_ENV_KEYS))
        subprocess_timeout = timeout_sec + 30
        stdin_payload = _encode_stream_json_prompt(prompt)
        effective_stop = combine_stop_events(self._stop_event, stop_event)

        if self._runner_fn is not None:
            if effective_stop is not None and effective_stop.is_set():
                raise RunnerExecutionError("agy cancelled by stop_event")
            start = time.monotonic()
            try:
                proc = self._runner_fn(
                    argv,
                    cwd=cwd,
                    env=env,
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                    timeout=subprocess_timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                partial = format_timeout_partial_output(exc.stdout, exc.stderr)
                raise RunnerTimeoutError(
                    f"agy timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                ) from exc
            elapsed_ms = int((time.monotonic() - start) * 1000)
            returncode = proc.returncode
            stdout = proc.stdout
            stderr = proc.stderr
        else:
            bounded = run_subprocess_bounded(
                argv,
                cwd=cwd,
                env=env,
                timeout_sec=subprocess_timeout,
                stop_event=effective_stop,
                stdin_text=stdin_payload,
            )
            if bounded.timed_out:
                partial = format_timeout_partial_output(bounded.stdout, bounded.stderr)
                raise RunnerTimeoutError(
                    f"agy timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=bounded.duration_ms,
                    partial_output=partial,
                )
            if bounded.cancelled:
                raise RunnerExecutionError("agy cancelled by stop_event")
            elapsed_ms = bounded.duration_ms
            returncode = bounded.returncode
            stdout = bounded.stdout
            stderr = bounded.stderr

        envelope = _extract_agy_envelope(stdout)
        envelope_response = (
            str(envelope.get("response") or "").strip() if envelope is not None else ""
        )
        partial = envelope_response or format_timeout_partial_output(stdout, stderr)
        if returncode != 0:
            err_msg = ""
            if envelope and isinstance(envelope.get("error"), str):
                err_msg = envelope["error"]
            detail = err_msg or stderr.strip() or stdout.strip() or f"exit {returncode}"
            if _is_agy_print_timeout(detail, envelope):
                raise RunnerTimeoutError(
                    f"agy timed out: {detail}",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            raise RunnerExecutionError(f"agy failed: {detail}")
        if envelope is None:
            detail = stderr.strip() or stdout.strip() or "no terminal result event emitted"
            if _is_agy_print_timeout(detail):
                raise RunnerTimeoutError(
                    f"agy timed out: {detail}",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            raise RunnerExecutionError(f"agy exited without a terminal result event: {detail}")
        status_val = str(envelope.get("status") or "").strip().upper()
        if status_val and status_val != "SUCCESS":
            err_detail = str(envelope.get("error") or f"Unknown Antigravity CLI {status_val} error")
            if _is_agy_print_timeout(err_detail, envelope):
                raise RunnerTimeoutError(
                    f"agy timed out: {err_detail}",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            raise RunnerExecutionError(f"agy returned {status_val} status: {err_detail}")
        return envelope, stdout, elapsed_ms

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Invoke `agy` in non-interactive edit mode streaming the prompt as NDJSON over stdin."""
        effective_timeout = request.timeout_sec or self.coding_timeout_sec
        prompt = build_coding_prompt(request, lessons)
        argv = [
            *self._base_flags(
                timeout_sec=effective_timeout,
                model=request.model,
                effort=request.effort,
            ),
            "--dangerously-skip-permissions",
        ]
        envelope, raw_stdout, elapsed_ms = self._invoke(
            argv,
            prompt=prompt,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
            stop_event=stop_event,
        )
        text = str(envelope.get("response") or "").strip() or raw_stdout.strip()
        summary_line = text.splitlines()[0][:160] if text else "Antigravity coding completed"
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
        """Invoke `agy --sandbox --json-schema ...` with zero lessons over stream-json stdin."""
        effective_timeout = request.timeout_sec or self.review_timeout_sec
        prompt = build_review_prompt(request)
        schema = (
            SKEPTIC_VERIFY_JSON_SCHEMA
            if request.review_mode == ReviewMode.SKEPTIC_VERIFY
            else REVIEW_JSON_SCHEMA
        )
        argv = [
            *self._base_flags(
                timeout_sec=effective_timeout,
                model=request.model,
                effort=request.effort,
            ),
            "--sandbox",
            "--json-schema",
            schema,
        ]
        envelope, raw_stdout, elapsed_ms = self._invoke(
            argv,
            prompt=prompt,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
            stop_event=stop_event,
        )
        text = str(envelope.get("response") or "").strip() or raw_stdout.strip()

        structured = envelope.get("structured_output")
        key = "verdicts" if request.review_mode == ReviewMode.SKEPTIC_VERIFY else "findings"
        if structured is not None and (not isinstance(structured, dict) or key not in structured):
            raise RunnerExecutionError(f"Structured output is missing required '{key}' key")
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            if isinstance(structured, dict):
                summary, verdicts = verdicts_from_structured(structured)
            else:
                summary, verdicts = parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
            )

        if isinstance(structured, dict):
            summary, findings = findings_from_structured(
                structured,
                run_id=request.run_id,
                round_num=request.round_num,
            )
        else:
            summary, findings = parse_review_json(
                text,
                run_id=request.run_id,
                round_num=request.round_num,
            )

        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
        )
