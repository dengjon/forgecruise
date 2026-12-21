"""`CodexRunner` subprocess CLI adapter (`codex exec --json`) with Reviewer isolation."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from typing import Any

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingSeverity,
    Lesson,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.workspace import build_sanitized_env

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class RunnerExecutionError(RuntimeError):
    """Raised when `codex exec` fails or emits an unparseable response."""


def build_coding_prompt(request: CodingRequest, lessons: list[Lesson]) -> str:
    """Build Coding / Auto-Fix prompt including Spec boundaries and scoped active Lessons."""
    allowed_str = ", ".join(request.spec.allowed_paths) or "(unrestricted outside protected_paths)"
    lines: list[str] = [
        f"# ForgeCruise Coding Task — {request.spec.id}: {request.spec.title}",
        f"- Kind: `{request.spec.kind.value}`",
        f"- Allowed Paths: `{allowed_str}`",
        "",
        "## Spec Contract",
        request.spec.body_markdown.strip(),
    ]

    if lessons:
        lines.extend(["", "## Active Engineering Lessons"])
        for lesson in lessons:
            lines.append(f"### {lesson.id}: {lesson.title}")
            lines.append(f"- Cue: {lesson.cue}")
            lines.append(f"- Guidance: {lesson.guidance}")
            if lesson.counterexample:
                lines.append(f"- Counterexample to avoid: {lesson.counterexample}")

    if request.is_autofix:
        lines.extend(["", f"## Auto-Fix Round {request.round_num}"])
        if request.prior_findings:
            lines.append("Resolve all blocking review findings below:")
            for finding in request.prior_findings:
                loc = f" ({finding.file_path}:{finding.line})" if finding.file_path else ""
                lines.append(
                    f"- [{finding.severity.value.upper()}] {finding.title}{loc}: {finding.detail}"
                )
        if request.verify_failure_output:
            lines.extend(
                [
                    "Verification failed with output:",
                    "```text",
                    request.verify_failure_output.strip(),
                    "```",
                ]
            )

    lines.extend(
        [
            "",
            "Apply surgical edits directly inside the current worktree. "
            "Do not edit spec contracts or unauthorized protected paths.",
        ]
    )
    return "\n".join(lines)


def build_review_prompt(request: ReviewRequest) -> str:
    """Build epistemically isolated Independent Reviewer prompt (strictly zero lessons)."""
    changed_str = ", ".join(request.changed_files) or "(none)"
    return "\n".join(
        [
            f"# Independent Code Review — {request.spec.id}: {request.spec.title}",
            "You are an independent read-only code reviewer.",
            f"- Changed files: `{changed_str}`",
            "",
            "## Spec Contract",
            request.spec.body_markdown.strip(),
            "",
            "## Unified Diff",
            "```diff",
            request.diff_text.strip(),
            "```",
            "",
            "Respond with a JSON object matching:",
            '{"summary": "<concise verdict>", "findings": ['
            '{"severity": "blocker|major|minor|nit", "category": "correctness|security|boundary", '
            '"file_path": "path.py", "line": 1, "title": "...", "detail": "..."}]}',
        ]
    )


def _extract_codex_text(raw_stdout: str) -> str:
    """Extract final assistant message text from `codex exec --json` JSONL stream."""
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


def _parse_review_json(
    text: str, *, run_id: str, round_num: int
) -> tuple[str, list[ReviewFinding]]:
    """Parse structured review verdict JSON from assistant response text."""
    candidate = text.strip()
    fenced = JSON_BLOCK_RE.search(candidate)
    if fenced:
        candidate = fenced.group(1)
    else:
        first_brace = candidate.find("{")
        last_brace = candidate.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            candidate = candidate[first_brace : last_brace + 1]

    try:
        parsed: Any = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise RunnerExecutionError(
            f"Independent reviewer did not emit valid JSON verdict: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise RunnerExecutionError("Expected JSON object from independent reviewer")

    summary = str(parsed.get("summary") or "Review completed")
    raw_findings = parsed.get("findings") or []
    if not isinstance(raw_findings, list):
        raise RunnerExecutionError("Expected 'findings' array in review JSON")

    findings: list[ReviewFinding] = []
    for idx, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            continue
        sev_raw = str(item.get("severity") or "minor").lower()
        severity = (
            FindingSeverity(sev_raw)
            if sev_raw in FindingSeverity._value2member_map_
            else FindingSeverity.MINOR
        )
        line_val = item.get("line")
        line_num = int(line_val) if isinstance(line_val, int) and line_val >= 1 else None
        findings.append(
            ReviewFinding(
                id=f"{run_id}-r{round_num}-f{idx + 1}",
                run_id=run_id,
                round_num=round_num,
                severity=severity,
                category=str(item.get("category") or "correctness"),
                file_path=str(item["file_path"]) if item.get("file_path") else None,
                line=line_num,
                title=str(item.get("title") or "Review finding"),
                detail=str(item.get("detail") or ""),
            )
        )
    return summary, findings


class CodexRunner:
    """Subprocess adapter around `codex exec --json` enforcing Reviewer epistemic isolation."""

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        timeout_sec: int = 900,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.codex_bin = shutil.which(codex_bin) or codex_bin
        self.timeout_sec = timeout_sec
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run

    def _invoke(self, argv: list[str], *, cwd: Any) -> tuple[str, int]:
        start = time.monotonic()
        env = build_sanitized_env(extra_allow={"OPENAI_API_KEY", "CODEX_HOME"})
        proc = self._runner_fn(
            argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=self.timeout_sec,
            check=False,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise RunnerExecutionError(f"codex exec failed: {detail}")
        return proc.stdout, elapsed_ms

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Invoke `codex exec --json --full-auto` with active scoped lessons."""
        prompt = build_coding_prompt(request, lessons)
        argv = [self.codex_bin, "exec", "--json", "--full-auto", prompt]
        stdout, elapsed_ms = self._invoke(argv, cwd=request.worktree_path)
        text = _extract_codex_text(stdout)
        summary_line = text.splitlines()[0][:160] if text else "Codex coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
        )

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        """Invoke `codex exec --json --sandbox read-only` with zero lessons injected."""
        prompt = build_review_prompt(request)
        argv = [self.codex_bin, "exec", "--json", "--sandbox", "read-only", prompt]
        stdout, elapsed_ms = self._invoke(argv, cwd=request.worktree_path)
        text = _extract_codex_text(stdout)
        summary, findings = _parse_review_json(
            text, run_id=request.run_id, round_num=request.round_num
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
        )
