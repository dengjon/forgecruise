"""`AntigravityRunner` CLI adapter (`agy --output-format json`) with Reviewer isolation."""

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
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners.base import (
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    RunnerTimeoutError,
    _format_timeout_partial_output,
)
from forgecruise.runners.parsing import (
    _parse_poc_proposals_json,
    _parse_review_json,
    _parse_skeptic_verdicts_json,
    _poc_proposals_from_structured,
    _verdicts_from_structured,
)
from forgecruise.runners.prompts import (
    build_coding_prompt,
    build_review_prompt,
)
from forgecruise.workspace import build_sanitized_env

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

AGY_EXTRA_ENV_KEYS: frozenset[str] = frozenset(
    {
        "AGY_CLI_DISABLE_AUTO_UPDATE",
        "ALL_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_DIRS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_DIRS",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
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
                        "file_path": {"type": "string"},
                        "line": {"type": "integer"},
                        "title": {"type": "string"},
                        "detail": {"type": "string"},
                        "evidence_trace": {"type": "string"},
                        "spec_clause": {"type": "string"},
                        "origin_finding_id": {"type": "string"},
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
                            "type": "string",
                            "enum": ["blocker", "major", "minor", "nit"],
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

POC_GENERATION_JSON_SCHEMA: str = json.dumps(
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "poc_proposals": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "finding_id": {"type": "string"},
                        "repro_possible": {"type": "boolean"},
                        "rel_test_path": {"type": "string"},
                        "test_code": {"type": "string"},
                        "test_cmd": {"type": "string"},
                        "rationale": {"type": "string"},
                    },
                    "required": ["finding_id", "repro_possible", "rationale"],
                },
            },
        },
        "required": ["summary", "poc_proposals"],
    },
    separators=(",", ":"),
)


def _extract_agy_envelope(raw_stdout: str) -> dict[str, Any] | None:
    """Parse JSON envelope emitted by `agy --output-format json`."""
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    try:
        parsed: Any = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _findings_from_structured(
    data: dict[str, Any], *, run_id: str, round_num: int
) -> tuple[str, list[ReviewFinding]]:
    summary = str(data.get("summary") or "Review completed")
    raw_findings = data.get("findings") or []
    if not isinstance(raw_findings, list):
        raise RunnerExecutionError("Expected 'findings' array in Antigravity structured review")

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
        raw_spec_clause = item.get("spec_clause")
        spec_clause = (
            str(raw_spec_clause).strip()
            if raw_spec_clause is not None and str(raw_spec_clause).strip()
            else None
        )
        raw_origin_id = item.get("origin_finding_id")
        origin_finding_id = (
            str(raw_origin_id).strip()
            if raw_origin_id is not None and str(raw_origin_id).strip()
            else None
        )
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
                evidence_trace=str(item.get("evidence_trace") or "").strip(),
                spec_clause=spec_clause,
                origin_finding_id=origin_finding_id,
            )
        )
    return summary, findings


_AGY_TIMEOUT_RE = re.compile(
    r"\b(?:print\s+timeout|timed?\s*out|timeout\s+after|deadline[_\s]+exceeded)\b",
    re.IGNORECASE,
)


def _is_agy_timeout_diagnostic(detail: str) -> bool:
    return bool(_AGY_TIMEOUT_RE.search(detail))


class AntigravityRunner:
    """Subprocess adapter around `agy` CLI enforcing Reviewer epistemic isolation."""

    def __init__(
        self,
        *,
        agy_bin: str = "agy",
        model: str | None = None,
        timeout_sec: int | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.agy_bin = shutil.which(agy_bin) or agy_bin
        self.model = model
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

    def _base_flags(self, *, timeout_sec: int | None = None) -> list[str]:
        effective = timeout_sec if timeout_sec is not None else self.timeout_sec
        flags = [
            self.agy_bin,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{effective}s",
        ]
        if self.model:
            flags.extend(["--model", self.model])
        return flags

    def _invoke(
        self,
        argv: list[str],
        *,
        cwd: Any,
        timeout_sec: int,
    ) -> tuple[dict[str, Any] | None, str, int]:
        start = time.monotonic()
        env = build_sanitized_env(extra_allow=set(AGY_EXTRA_ENV_KEYS))
        try:
            proc = self._runner_fn(
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec + 30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            partial = _format_timeout_partial_output(exc.stdout, exc.stderr)
            raise RunnerTimeoutError(
                f"agy timed out after {timeout_sec}s",
                timeout_sec=timeout_sec,
                elapsed_ms=elapsed_ms,
                partial_output=partial,
            ) from exc
        elapsed_ms = int((time.monotonic() - start) * 1000)
        envelope = _extract_agy_envelope(proc.stdout)
        envelope_response = (
            str(envelope.get("response") or "").strip() if envelope is not None else ""
        )
        partial = envelope_response or _format_timeout_partial_output(proc.stdout, proc.stderr)
        if proc.returncode != 0:
            err_msg = ""
            if envelope and isinstance(envelope.get("error"), str):
                err_msg = envelope["error"]
            detail = (
                err_msg or proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            )
            if _is_agy_timeout_diagnostic(detail):
                raise RunnerTimeoutError(
                    f"agy timed out: {detail}",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            raise RunnerExecutionError(f"agy failed: {detail}")
        if envelope and str(envelope.get("status") or "").upper() == "ERROR":
            err_detail = str(envelope.get("error") or "Unknown Antigravity CLI error")
            if _is_agy_timeout_diagnostic(err_detail):
                raise RunnerTimeoutError(
                    f"agy timed out: {err_detail}",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            raise RunnerExecutionError(f"agy returned error status: {err_detail}")
        return envelope, proc.stdout, elapsed_ms

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Invoke `agy` in non-interactive edit mode with active scoped lessons."""
        effective_timeout = request.timeout_sec or self.coding_timeout_sec
        prompt = build_coding_prompt(request, lessons)
        argv = [
            *self._base_flags(timeout_sec=effective_timeout),
            "--dangerously-skip-permissions",
            "-p",
            prompt,
        ]
        envelope, raw_stdout, elapsed_ms = self._invoke(
            argv,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
        )
        text = (
            str(envelope.get("response") or "").strip()
            if envelope is not None
            else raw_stdout.strip()
        )
        summary_line = text.splitlines()[0][:160] if text else "Antigravity coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
        )

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        """Invoke `agy --sandbox --json-schema ...` with zero lessons injected."""
        effective_timeout = request.timeout_sec or self.review_timeout_sec
        prompt = build_review_prompt(request)
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            schema = SKEPTIC_VERIFY_JSON_SCHEMA
        elif request.review_mode == ReviewMode.POC_GENERATION:
            schema = POC_GENERATION_JSON_SCHEMA
        else:
            schema = REVIEW_JSON_SCHEMA
        argv = [
            *self._base_flags(timeout_sec=effective_timeout),
            "--sandbox",
            "--json-schema",
            schema,
            "-p",
            prompt,
        ]
        envelope, raw_stdout, elapsed_ms = self._invoke(
            argv,
            cwd=request.worktree_path,
            timeout_sec=effective_timeout,
        )
        text = (
            str(envelope.get("response") or "").strip()
            if envelope is not None
            else raw_stdout.strip()
        )

        structured = envelope.get("structured_output") if envelope is not None else None
        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            if isinstance(structured, dict):
                summary, verdicts = _verdicts_from_structured(structured)
            else:
                summary, verdicts = _parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
            )
        if request.review_mode == ReviewMode.POC_GENERATION:
            if isinstance(structured, dict):
                summary, proposals = _poc_proposals_from_structured(structured)
            else:
                summary, proposals = _parse_poc_proposals_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                poc_proposals=proposals,
                output_log=text,
                duration_ms=elapsed_ms,
            )

        if isinstance(structured, dict):
            summary, findings = _findings_from_structured(
                structured,
                run_id=request.run_id,
                round_num=request.round_num,
            )
        else:
            summary, findings = _parse_review_json(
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
