"""`CodexRunner` subprocess CLI adapter (`codex exec --json`) with Reviewer isolation."""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Any

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    Lesson,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners.base import (
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    JSON_BLOCK_RE,
    MAX_CLI_PROMPT_BYTES,
    MAX_REVIEW_DIFF_BYTES,
    RunnerExecutionError,
    RunnerTimeoutError,
    SubprocessFn,
    _format_timeout_partial_output,
    _truncate_utf8_bytes,
)
from forgecruise.runners.parsing import (
    _extract_codex_text,
    _parse_poc_proposals_json,
    _parse_review_json,
    _parse_skeptic_verdicts_json,
    _poc_proposals_from_structured,
    _verdicts_from_structured,
)
from forgecruise.runners.prompts import build_coding_prompt, build_review_prompt
from forgecruise.workspace import build_sanitized_env


class CodexRunner:
    """Subprocess adapter around `codex exec --json` enforcing Reviewer epistemic isolation."""

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        timeout_sec: int | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.codex_bin = shutil.which(codex_bin) or codex_bin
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
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run

    def _invoke(
        self,
        argv: list[str],
        *,
        cwd: Any,
        timeout_sec: int,
    ) -> tuple[str, int]:
        start = time.monotonic()
        env = build_sanitized_env(extra_allow={"OPENAI_API_KEY", "CODEX_HOME"})
        try:
            proc = self._runner_fn(
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            partial = _format_timeout_partial_output(exc.stdout, exc.stderr)
            raise RunnerTimeoutError(
                f"codex exec timed out after {timeout_sec}s",
                timeout_sec=timeout_sec,
                elapsed_ms=elapsed_ms,
                partial_output=partial,
            ) from exc
        elapsed_ms = int((time.monotonic() - start) * 1000)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RunnerExecutionError(f"codex exec failed: {detail}")
        return proc.stdout, elapsed_ms

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Invoke `codex exec --json --full-auto` with active scoped lessons."""
        effective_timeout = request.timeout_sec or self.coding_timeout_sec
        prompt = build_coding_prompt(request, lessons)
        argv = [self.codex_bin, "exec", "--json", "--full-auto", prompt]
        stdout, elapsed_ms = self._invoke(
            argv,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
        )
        text = _extract_codex_text(stdout)
        summary_line = text.splitlines()[0][:160] if text else "Codex coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
        )

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        """Invoke `codex exec --json --sandbox read-only` with zero lessons injected."""
        effective_timeout = request.timeout_sec or self.review_timeout_sec
        prompt = build_review_prompt(request)
        argv = [self.codex_bin, "exec", "--json", "--sandbox", "read-only", prompt]
        stdout, elapsed_ms = self._invoke(
            argv,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
        )
        text = _extract_codex_text(stdout)
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            summary, verdicts = _parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
            )
        if request.review_mode == ReviewMode.POC_GENERATION:
            summary, proposals = _parse_poc_proposals_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                poc_proposals=proposals,
                output_log=text,
                duration_ms=elapsed_ms,
            )
        summary, findings = _parse_review_json(
            text, run_id=request.run_id, round_num=request.round_num
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
        )


__all__ = [
    "CodexRunner",
    "DEFAULT_CODING_TIMEOUT_SEC",
    "DEFAULT_REVIEW_TIMEOUT_SEC",
    "JSON_BLOCK_RE",
    "MAX_CLI_PROMPT_BYTES",
    "MAX_REVIEW_DIFF_BYTES",
    "RunnerExecutionError",
    "RunnerTimeoutError",
    "SubprocessFn",
    "_extract_codex_text",
    "_format_timeout_partial_output",
    "_parse_poc_proposals_json",
    "_parse_review_json",
    "_parse_skeptic_verdicts_json",
    "_poc_proposals_from_structured",
    "_truncate_utf8_bytes",
    "_verdicts_from_structured",
    "build_coding_prompt",
    "build_review_prompt",
]
