"""`CodexRunner` stdin-first CLI adapter (`codex exec --json`) with Reviewer isolation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from forgecruise.config import RunnerKind
from forgecruise.detect import RunnerCapabilities, build_probe_env, probe_runner_capabilities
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
    CODEX_LEDGER_AUDIT_JSON_SCHEMA,
    CODEX_REVIEW_JSON_SCHEMA,
    CODEX_SKEPTIC_VERIFY_JSON_SCHEMA,
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    LEDGER_AUDIT_JSON_SCHEMA,
    MAX_REVIEW_DIFF_BYTES,
    REVIEW_JSON_SCHEMA,
    RUNNER_PROXY_ENV_KEYS,
    SKEPTIC_VERIFY_JSON_SCHEMA,
    RunnerExecutionError,
    RunnerTimeoutError,
    SubprocessFn,
    build_coding_prompt,
    build_review_prompt,
    build_review_prompt_with_telemetry,
    format_timeout_partial_output,
    invocation_error,
    parse_ledger_audit_json,
    parse_review_json,
    parse_skeptic_verdicts_json,
    review_json_schema_for_mode,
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
_parse_ledger_audit_json = parse_ledger_audit_json
_verdicts_from_structured = verdicts_from_structured
_truncate_utf8_bytes = truncate_utf8_bytes
_format_timeout_partial_output = format_timeout_partial_output

CODEX_EXTRA_ENV_KEYS: frozenset[str] = RUNNER_PROXY_ENV_KEYS | frozenset(
    {"OPENAI_API_KEY", "CODEX_HOME"}
)

_NON_ASSISTANT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "error",
        "item.started",
        "item.updated",
        "reasoning",
        "command_execution",
        "tool_call",
        "tool_result",
        "function_call",
        "function_call_output",
        "mcp_tool_call",
        "file_change",
        "web_search",
        "todo_list",
    }
)
_ASSISTANT_ITEM_TYPES: frozenset[str] = frozenset(
    {"", "agent_message", "assistant_message", "message"}
)
_NON_ASSISTANT_ROLES: frozenset[str] = frozenset({"user", "system", "developer", "tool"})
_NON_TEXT_BLOCK_TYPES: frozenset[str] = frozenset(
    {"reasoning", "thinking", "tool_use", "tool_call", "tool_result"}
)


def _extract_content_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        if btype in _NON_TEXT_BLOCK_TYPES:
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n".join(parts).strip()


def _format_codex_event_error(event: dict[str, Any]) -> str:
    """Extract a readable diagnostic message from a Codex JSONL failure/error event."""
    err = event.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    msg = event.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    return json.dumps(event, ensure_ascii=False)


def _extract_codex_text(raw_stdout: str, *, final_only: bool = False) -> str:
    """Extract assistant message text from `codex exec --json` JSONL stream.

    Ignores reasoning, tool execution, and non-assistant JSONL items. When `final_only=True`,
    returns ONLY the final assistant message payload so earlier prose/examples cannot leak,
    and fails closed on `turn.failed`, unresolved terminal `error` events, or truncated/
    malformed JSONL lines after JSONL output has started.
    """
    assistant_messages: list[str] = []
    saw_jsonl_events = False
    pending_error: str | None = None

    for raw_line in raw_stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            if final_only and saw_jsonl_events:
                raise RunnerExecutionError(
                    f"codex exec emitted truncated or malformed JSONL line: {line[:200]}"
                ) from exc
            continue
        if not isinstance(event, dict):
            if final_only and saw_jsonl_events:
                raise RunnerExecutionError(
                    f"codex exec emitted non-object JSONL line: {line[:200]}"
                )
            continue

        saw_jsonl_events = True
        ev_type = str(event.get("type") or "").strip().lower()
        ev_role = str(event.get("role") or "").strip().lower()

        if final_only:
            if ev_type == "turn.failed":
                raise RunnerExecutionError(
                    f"codex exec emitted turn.failed event: {_format_codex_event_error(event)}"
                )
            if ev_type == "error":
                pending_error = _format_codex_event_error(event)
                continue
            if ev_type == "turn.completed":
                pending_error = None
                continue

        if ev_type in _NON_ASSISTANT_EVENT_TYPES or ev_role in _NON_ASSISTANT_ROLES:
            continue

        item = event.get("item")
        if isinstance(item, dict):
            item_type = str(item.get("type") or "").strip().lower()
            item_role = str(item.get("role") or "").strip().lower()
            if final_only and item_type == "error":
                pending_error = _format_codex_event_error(item)
                continue
            if item_type not in _ASSISTANT_ITEM_TYPES or item_role in _NON_ASSISTANT_ROLES:
                continue
            item_text = item.get("text")
            if isinstance(item_text, str) and item_text.strip():
                assistant_messages.append(item_text)
                pending_error = None
                continue
            block_text = _extract_content_blocks(item.get("content"))
            if block_text:
                assistant_messages.append(block_text)
                pending_error = None
            continue

        if ev_type not in {"", "message", "agent_message", "assistant_message", "result"}:
            continue

        if isinstance(event.get("text"), str) and event["text"].strip():
            assistant_messages.append(event["text"])
            pending_error = None
        elif isinstance(event.get("message"), str) and event["message"].strip():
            assistant_messages.append(event["message"])
            pending_error = None
        else:
            block_text = _extract_content_blocks(event.get("content"))
            if block_text:
                assistant_messages.append(block_text)
                pending_error = None

    if final_only and pending_error is not None:
        raise RunnerExecutionError(f"codex exec terminated on error event: {pending_error}")

    if assistant_messages:
        if final_only:
            return assistant_messages[-1].strip()
        return "\n".join(assistant_messages).strip()

    if saw_jsonl_events:
        return ""
    return raw_stdout.strip()


class CodexRunner:
    """Stdin-first subprocess adapter around `codex exec --json` enforcing Reviewer isolation."""

    runner_kind: RunnerKind = RunnerKind.CODEX
    requires_explicit_consent: bool = False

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
        supports_output_schema: bool | None = None,
        allow_shell_inspection: bool = True,
        capabilities: RunnerCapabilities | None = None,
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
        self._supports_output_schema_cached: bool | None = supports_output_schema
        self.allow_shell_inspection = allow_shell_inspection
        if capabilities is not None:
            if capabilities.runner.strip().lower() != RunnerKind.CODEX.value:
                raise ValueError(f"Expected codex RunnerCapabilities, got {capabilities.runner!r}")
            self._capabilities: RunnerCapabilities | None = capabilities.model_copy(deep=True)
        else:
            self._capabilities = None

    def probe_capabilities(self, *, bypass_cache: bool = False) -> RunnerCapabilities:
        """Return probed `RunnerCapabilities` for this Codex CLI binary."""
        if self._capabilities is not None and not bypass_cache:
            return self._capabilities.model_copy(deep=True)
        if self._runner_fn is not None:
            return RunnerCapabilities(
                runner=RunnerKind.CODEX.value,
                binary=self.codex_bin,
                available=True,
                coding_flags=["--sandbox", "workspace-write", "--approve-for-me", "--ephemeral"],
                review_flags=["--sandbox", "read-only", "--ephemeral", "--ignore-rules"],
                supports_readonly_review=True,
                requires_explicit_consent=False,
                error=None,
            )
        return probe_runner_capabilities(
            RunnerKind.CODEX,
            binary=self.codex_bin,
            bypass_cache=bypass_cache,
        )

    def _coding_flags(self) -> list[str]:
        caps = self.probe_capabilities()
        if not caps.available or not caps.coding_flags:
            detail = caps.error or (
                f"Codex binary {self.codex_bin!r} does not advertise supported non-interactive "
                "coding flags (`--sandbox workspace-write --approve-for-me` or `--full-auto`)."
            )
            raise RunnerExecutionError(
                f"Codex coding mode unavailable for {self.codex_bin!r}: {detail}"
            )
        return list(caps.coding_flags)

    def _review_flags(self) -> list[str]:
        caps = self.probe_capabilities()
        if not caps.supports_readonly_review or not caps.review_flags:
            detail = caps.error or (
                f"Codex binary {self.codex_bin!r} does not advertise `--sandbox read-only` "
                "for read-only review."
            )
            raise RunnerExecutionError(
                f"Codex read-only review unavailable for {self.codex_bin!r}: {detail}"
            )
        return list(caps.review_flags)

    def _supports_output_schema(self) -> bool:
        """Capability-gate `--output-schema` support without polluting injected test runners."""
        if self._supports_output_schema_cached is not None:
            return self._supports_output_schema_cached
        if self._runner_fn is not None:
            self._supports_output_schema_cached = False
            return False
        env = build_probe_env()
        try:
            probe = run_subprocess_bounded(
                [self.codex_bin, "exec", "--help"],
                env=env,
                timeout_sec=5.0,
                supervise=False,
            )
            supported = (
                not probe.timed_out
                and probe.returncode == 0
                and "--output-schema" in (probe.stdout + "\n" + probe.stderr)
            )
        except OSError:
            supported = False
        self._supports_output_schema_cached = supported
        return supported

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
        """Invoke `codex exec --json <probed-coding-flags> -- -` piping prompt over stdin."""
        effective_timeout = request.timeout_sec or self.coding_timeout_sec
        coding_flags = self._coding_flags()
        prompt = build_coding_prompt(request, lessons)
        argv = [
            self.codex_bin,
            "exec",
            "--json",
            *coding_flags,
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
        text = _extract_codex_text(stdout, final_only=False)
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
        """Invoke `codex exec --json <probed-review-flags> -- -` with zero lessons over stdin."""
        effective_timeout = request.timeout_sec or self.review_timeout_sec
        review_flags = self._review_flags()
        prompt, telemetry = build_review_prompt_with_telemetry(
            request,
            allow_shell_inspection=self.allow_shell_inspection,
        )
        schema_file: Path | None = None
        schema_flags: list[str] = []
        try:
            if self._supports_output_schema():
                fd, tmp_name = tempfile.mkstemp(prefix="fc-codex-schema-", suffix=".json")
                schema_file = Path(tmp_name)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(
                        review_json_schema_for_mode(request.review_mode, openai_strict=True)
                    )
                schema_flags = ["--output-schema", str(schema_file)]

            argv = [
                self.codex_bin,
                "exec",
                "--json",
                *review_flags,
                *schema_flags,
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
        finally:
            if schema_file is not None:
                with suppress(OSError):
                    schema_file.unlink()

        text = _extract_codex_text(stdout, final_only=True)
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            summary, verdicts = parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
                wall_duration_ms=elapsed_ms,
            )
        if request.review_mode == ReviewMode.LEDGER_AUDIT:
            summary, resolutions = parse_ledger_audit_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                ledger_resolutions=resolutions,
                output_log=text,
                duration_ms=elapsed_ms,
                wall_duration_ms=elapsed_ms,
            )
        summary, findings = parse_review_json(
            text, run_id=request.run_id, round_num=request.round_num
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
            wall_duration_ms=elapsed_ms,
            diff_coverage_ratio=telemetry.diff_coverage_ratio,
            truncated_bytes=telemetry.truncated_bytes,
            truncated_files=list(telemetry.truncated_files),
        )


__all__ = [
    "CODEX_EXTRA_ENV_KEYS",
    "CODEX_LEDGER_AUDIT_JSON_SCHEMA",
    "CODEX_REVIEW_JSON_SCHEMA",
    "CODEX_SKEPTIC_VERIFY_JSON_SCHEMA",
    "DEFAULT_CODING_TIMEOUT_SEC",
    "DEFAULT_REVIEW_TIMEOUT_SEC",
    "LEDGER_AUDIT_JSON_SCHEMA",
    "MAX_REVIEW_DIFF_BYTES",
    "REVIEW_JSON_SCHEMA",
    "SKEPTIC_VERIFY_JSON_SCHEMA",
    "CodexRunner",
    "RunnerExecutionError",
    "RunnerTimeoutError",
    "build_coding_prompt",
    "build_review_prompt",
]
