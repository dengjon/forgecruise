"""Shared stdin-first prompt builders, strict JSON verdict parsers, and runner error types."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any

from forgecruise.models import (
    CodingRequest,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
)

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

DEFAULT_CODING_TIMEOUT_SEC = 1800
DEFAULT_REVIEW_TIMEOUT_SEC = 900
MAX_REVIEW_DIFF_BYTES = 48 * 1024
MAX_VERIFY_OUTPUT_BYTES = 32 * 1024
MAX_CONTINUATION_CONTEXT_BYTES = 24 * 1024


RUNNER_PROXY_ENV_KEYS: frozenset[str] = frozenset(
    {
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


class RunnerExecutionError(RuntimeError):
    """Raised when an LLM runner invocation fails or emits an unparseable response."""


class TransientRunnerError(RunnerExecutionError):
    """Network or service failure eligible for retry during read-only review."""


def is_transient_runner_error(detail: str) -> bool:
    """Prefer deterministic failures over incidental network diagnostics."""
    detail = detail.lower()
    if re.search(
        r"\b(?:401|403|unauthorized|forbidden|bad credentials|permission denied|"
        r"authentication|invalid api key|validation|schema|invalid json|json parse|"
        r"jsondecodeerror|malformed json|cancelled|canceled|merge conflict)\b",
        detail,
    ):
        return False
    if re.search(r"\b(?:http|status(?: code)?)[ :]+50[234]\b", detail):
        return True
    if "please try again" in detail and re.search(r"\b(?:network|server|connection)\b", detail):
        return True
    return any(
        marker in detail
        for marker in (
            "network issue connecting",
            "there was a network issue",
            "tls handshake timeout",
            "connection reset",
            "connection refused",
            "temporary failure in name resolution",
            "name or service not known",
            "no such host",
            "i/o timeout",
            "client.timeout",
            "network unreachable",
            "network is unreachable",
            "remote end closed connection",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
        )
    )


def invocation_error(message: str) -> RunnerExecutionError:
    if is_transient_runner_error(message):
        return TransientRunnerError(message)
    return RunnerExecutionError(message)


class RunnerTimeoutError(RunnerExecutionError):
    """Raised when a coding or review runner invocation times out."""

    def __init__(
        self,
        message: str,
        *,
        timeout_sec: int,
        elapsed_ms: int,
        partial_output: str = "",
    ) -> None:
        super().__init__(message)
        self.timeout_sec = timeout_sec
        self.elapsed_ms = elapsed_ms
        self.partial_output = partial_output


def _decode_stream_excerpt(raw: str | bytes | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return raw.strip()


def format_timeout_partial_output(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    *,
    max_chars: int = 2400,
) -> str:
    """Format bounded stdout/stderr partial output captured before a runner timeout."""
    parts = [
        text for text in (_decode_stream_excerpt(stdout), _decode_stream_excerpt(stderr)) if text
    ]
    combined = "\n".join(parts).strip()
    if len(combined) <= max_chars:
        return combined
    return f"{combined[:max_chars]}\n... [truncated]"


def truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Truncate `text` to at most `max_bytes` UTF-8 bytes without splitting multi-byte chars.

    Returns `(truncated_text, was_truncated, omitted_bytes)` preferring a newline boundary.
    """
    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if max_bytes <= 0:
        return "", total_bytes > 0, total_bytes
    if total_bytes <= max_bytes:
        return text, False, 0

    decoded = encoded[:max_bytes].decode("utf-8", errors="ignore")
    kept_bytes = len(decoded.encode("utf-8"))
    next_is_newline = kept_bytes < total_bytes and encoded[kept_bytes : kept_bytes + 1] == b"\n"
    if not next_is_newline and not decoded.endswith("\n"):
        last_nl = decoded.rfind("\n")
        if last_nl > 0:
            decoded = decoded[:last_nl]
            kept_bytes = len(decoded.encode("utf-8"))

    return decoded, True, total_bytes - kept_bytes


def build_coding_prompt(
    request: CodingRequest,
    lessons: list[Lesson],
    *,
    max_verify_bytes: int = MAX_VERIFY_OUTPUT_BYTES,
    max_continuation_bytes: int = MAX_CONTINUATION_CONTEXT_BYTES,
    include_pr_notes_hint: bool = True,
) -> str:
    """Build Coding / Auto-Fix prompt delivered over stdin (including scoped active Lessons)."""
    allowed_str = ", ".join(request.spec.allowed_paths) or "(unrestricted outside protected_paths)"
    lines = [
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
                suffix = f":{finding.line}" if finding.line else ""
                loc = f" ({finding.file_path}{suffix})" if finding.file_path else ""
                lines.append(
                    f"- [{finding.severity.value.upper()}] {finding.title}{loc}: {finding.detail}"
                )
        raw_verify = request.verify_failure_output.strip()
        if raw_verify:
            verify_text, was_cut, omitted = truncate_utf8_bytes(raw_verify, max_verify_bytes)
            lines.extend(
                [
                    "Verification failed with output:",
                    "```text",
                    verify_text,
                    "```",
                ]
            )
            if was_cut:
                total = len(raw_verify.encode("utf-8"))
                lines.append(
                    f"[Verification output truncated: omitted {omitted} of {total} UTF-8 bytes. "
                    "Re-run verify_cmd in the worktree for full logs.]"
                )

    if request.continuation_attempt > 0:
        lines.extend(
            [
                "",
                (
                    f"## Continuation Attempt {request.continuation_attempt} "
                    "(Previous Turn Timed Out With Progress)"
                ),
                (
                    "The previous coding turn made real worktree progress before reaching "
                    "its timeout. Preserve existing valid worktree edits, avoid redoing "
                    "already completed files, and finish the remaining Acceptance Criteria "
                    "and tests."
                ),
            ]
        )
        raw_cont = request.continuation_context.strip()
        if raw_cont:
            cont_text, was_cut, omitted = truncate_utf8_bytes(raw_cont, max_continuation_bytes)
            lines.append(cont_text)
            if was_cut:
                total = len(raw_cont.encode("utf-8"))
                lines.append(
                    f"[Continuation context truncated: omitted {omitted} of {total} UTF-8 bytes. "
                    "Inspect `git status` and `git diff` in the worktree.]"
                )

    if include_pr_notes_hint:
        lines.extend(
            [
                "",
                "## Optional PR Report Notes (Stdout Only)",
                (
                    "Optionally conclude your final stdout message with a fenced "
                    "```forgecruise-pr-notes JSON block summarizing your change for the PR "
                    "description (keys: `eli5`, `problem_and_why`, `what_changed`, "
                    "`performance`, `risk_notes`, `unverified`). "
                    "NEVER create any report or sidecar file inside the worktree."
                ),
                "```forgecruise-pr-notes",
                (
                    '{"eli5": "1-2 plain-language sentences", '
                    '"problem_and_why": "concise rationale", '
                    '"what_changed": ["key change"], '
                    '"performance": "None, because <concrete reason>", '
                    '"risk_notes": "optional boundary/rollback note", '
                    '"unverified": ["optional unverified scope"]}'
                ),
                "```",
            ]
        )

    lines.extend(
        [
            "",
            (
                "Apply surgical edits directly inside the current worktree. "
                "Do not edit spec contracts or unauthorized protected paths."
            ),
        ]
    )
    return "\n".join(lines)


def _format_prior_findings_ledger(prior_findings: list[ReviewFinding]) -> str:
    lines = ["## Frozen Issue Ledger (Prior Blocking Findings)"]
    if not prior_findings:
        lines.append(
            "(none — verify that the Auto-Fix delta below introduces no new blocking regressions)"
        )
        return "\n".join(lines)
    lines.append(
        "Audit strictly whether each finding below is resolved. If still unresolved, emit it "
        "with `origin_finding_id` set to the matching ledger ID:"
    )
    for finding in prior_findings:
        loc = ""
        if finding.file_path:
            loc = (
                f" ({finding.file_path}:{finding.line})"
                if finding.line is not None
                else f" ({finding.file_path})"
            )
        lines.append(
            f"- [{finding.id}] [{finding.severity.value.upper()}] "
            f"[{finding.category}] {finding.title}{loc}: {finding.detail}"
        )
        if finding.evidence_trace:
            lines.append(f"  Evidence trace: {finding.evidence_trace}")
    return "\n".join(lines)


def _format_candidate_findings_for_skeptic(candidates: list[ReviewFinding]) -> str:
    lines = ["## Candidate Findings to Audit"]
    if not candidates:
        lines.append("(none)")
        return "\n".join(lines)
    lines.append(
        "Adversarially verify each candidate finding below against the read-only worktree "
        "and the Spec Contract. Emit one verdict entry per `finding_id`:"
    )
    for finding in candidates:
        loc = ""
        if finding.file_path:
            loc = (
                f" ({finding.file_path}:{finding.line})"
                if finding.line is not None
                else f" ({finding.file_path})"
            )
        lines.append(
            f"- finding_id=`{finding.id}` [{finding.severity.value.upper()}] "
            f"[{finding.category}] {finding.title}{loc}: {finding.detail}"
        )
        if finding.evidence_trace:
            lines.append(f"  Claimed evidence_trace: {finding.evidence_trace}")
        if finding.spec_clause:
            lines.append(f"  Claimed spec_clause: {finding.spec_clause}")
    return "\n".join(lines)


def build_review_prompt(
    request: ReviewRequest,
    *,
    max_diff_bytes: int = MAX_REVIEW_DIFF_BYTES,
) -> str:
    """Build epistemically isolated Independent Reviewer prompt (strictly zero lessons)."""
    is_delta = request.review_mode == ReviewMode.DELTA_VERIFY
    is_shard = request.review_mode == ReviewMode.SHARD
    is_skeptic = request.review_mode == ReviewMode.SKEPTIC_VERIFY
    shard_idx = request.shard_index or 1
    shard_tot = request.shard_total or 1
    changed_str = ", ".join(request.changed_files) or "(none)"
    delta_changed_str = ", ".join(request.delta_changed_files) or "(none)"
    prev_sha = request.prev_head_sha or request.base_sha

    if is_skeptic:
        header_lines = [
            f"# Independent Skeptic Verifier — {request.spec.id}: {request.spec.title}",
            "You are an independent read-only adversarial false-positive verifier.",
            f"- Review Mode: `{request.review_mode.value}` (round {request.round_num})",
            f"- Base SHA: `{request.base_sha}`",
            f"- Head SHA: `{request.head_sha}`",
            f"- Changed files: `{changed_str}`",
        ]
    elif is_shard:
        header_lines = [
            f"# Independent Sharded Code Review (Shard {shard_idx}/{shard_tot}) — "
            f"{request.spec.id}: {request.spec.title}",
            (
                "You are an independent read-only code reviewer inspecting "
                f"Shard {shard_idx}/{shard_tot}."
            ),
            f"- Review Mode: `{request.review_mode.value}` "
            f"(Shard {shard_idx}/{shard_tot}, round {request.round_num})",
            f"- Base SHA: `{request.base_sha}`",
            f"- Head SHA: `{request.head_sha}`",
            f"- Shard assigned files: `{changed_str}`",
        ]
    elif is_delta:
        header_lines = [
            f"# Independent Delta Verification Review — {request.spec.id}: {request.spec.title}",
            "You are an independent read-only code reviewer performing a "
            "frozen-scope delta verification.",
            f"- Review Mode: `{request.review_mode.value}` (round {request.round_num})",
            f"- Base SHA: `{request.base_sha}`",
            f"- Prev Head SHA: `{prev_sha}`",
            f"- Head SHA: `{request.head_sha}`",
            f"- Delta changed files: `{delta_changed_str}`",
            f"- Changed files: `{changed_str}`",
        ]
    else:
        header_lines = [
            f"# Independent Code Review — {request.spec.id}: {request.spec.title}",
            "You are an independent read-only code reviewer.",
            f"- Base SHA: `{request.base_sha}`",
            f"- Head SHA: `{request.head_sha}`",
            f"- Changed files: `{changed_str}`",
        ]

    if is_skeptic:
        rubric_lines = [
            "## Adversarial False-Positive Verification Mandate",
            "- Verify every candidate finding's factual premises directly against the actual "
            "code lines in the read-only worktree, checking callers, upstream guards, type "
            "invariants, and explicit Spec Contract clauses.",
            "- Challenge speculative, unreachable, already-guarded, or out-of-spec claims: "
            "set `confirmed: false` with concrete file:line or Spec rationale whenever a "
            "candidate finding is a false positive or mischaracterizes the code.",
            "- Confirm genuine defects (`confirmed: true`) only when the claimed failure path "
            "is demonstrably real; optionally set `adjusted_severity` to a strictly lower "
            "severity (`major|minor|nit`) if the real defect is non-blocking or overstated.",
            "- Never escalate severity upward, never fabricate new findings, and emit one "
            "verdict per candidate `finding_id`.",
        ]
    else:
        rubric_lines = [
            "## Review Rubric & Calibration",
            "- Zero-Findings Permission: Returning `findings: []` is the expected high-signal "
            "verdict when the diff satisfies the Spec without real defects; never invent "
            "speculative issues or unrequested requirements outside the Spec.",
            "- Objective Blocking Severity Contract:",
            "  - `blocker` / `major`: restrict strictly to reproducible runtime crashes, data "
            "corruption, security or path-boundary violations, concurrency/deadlock bugs, or "
            "explicit Spec contract violations.",
            "  - `minor` / `nit`: style preferences, naming suggestions, optional refactors, or "
            "speculative defensive checks (non-blocking).",
            "- Semi-Formal Evidence: For every `blocker` or `major` finding, populate "
            "`evidence_trace` with `file:line` premise + execution path + failure trigger "
            "(and `spec_clause` when citing a specific Spec requirement).",
        ]
        if is_shard:
            rubric_lines.append(
                f"- Shard Inspection Scope (Shard {shard_idx}/{shard_tot}): Inspect every line "
                "of the assigned shard diff thoroughly. Consult other files in the read-only "
                "worktree only as needed for caller, import, or type context; report findings "
                "anchored to this shard's assigned files."
            )
        if is_delta:
            rubric_lines.append(
                "- Frozen-Scope Delta Policy: Verify ONLY (1) whether items in the Frozen Issue "
                "Ledger are resolved (set `origin_finding_id` for unresolved items) and (2) "
                "whether the Auto-Fix delta introduced new blocking regressions in "
                "`Delta changed files`. Do NOT emit new `blocker` or `major` findings on "
                "untouched files outside the delta."
            )

    if is_skeptic:
        ledger_section = _format_candidate_findings_for_skeptic(request.prior_findings)
    elif is_delta:
        ledger_section = _format_prior_findings_ledger(request.prior_findings)
    else:
        ledger_section = ""

    # Skeptic Verifier ALWAYS receives `request.diff_text` (exact per-finding full-PR diff slice)
    # rather than Round-1-only delta diff.
    use_delta_diff = is_delta
    if use_delta_diff:
        diff_heading = f"## Auto-Fix Delta Diff (`{prev_sha}..{request.head_sha}`)"
    elif is_shard:
        diff_heading = f"## Shard {shard_idx}/{shard_tot} Unified Diff"
    elif is_skeptic:
        diff_heading = "## Candidate File Unified Diff"
    else:
        diff_heading = "## Unified Diff"

    raw_diff = (request.delta_diff_text if use_delta_diff else request.diff_text).strip()
    diff_from_sha = prev_sha if use_delta_diff else request.base_sha
    diff_text, diff_was_cut, diff_omitted = truncate_utf8_bytes(raw_diff, max_diff_bytes)

    if is_skeptic:
        footer_lines = [
            "Respond with a JSON object matching:",
            '{"summary": "<concise verification summary>", "verdicts": ['
            '{"finding_id": "<candidate finding id>", "confirmed": true, '
            '"adjusted_severity": "blocker|major|minor|nit"|null, '
            '"rationale": "<concrete code/spec evidence for confirming or refuting>"}]}',
        ]
    else:
        footer_lines = [
            "Respond with a JSON object matching:",
            '{"summary": "<concise verdict>", "findings": ['
            '{"severity": "blocker|major|minor|nit", '
            '"category": "correctness|security|boundary", '
            '"file_path": "path.py", "line": 1, "title": "...", "detail": "...", '
            '"evidence_trace": "path.py:1 premise -> execution path -> failure trigger", '
            '"spec_clause": "optional spec requirement", '
            '"origin_finding_id": "optional prior ledger finding id"}]}',
        ]

    lines = [
        *header_lines,
        "",
        *rubric_lines,
        "",
        "## Spec Contract",
        request.spec.body_markdown.strip(),
    ]
    if ledger_section:
        lines.extend(["", ledger_section])
    lines.extend(
        [
            "",
            diff_heading,
            "```diff",
            diff_text,
            "```",
        ]
    )
    if diff_was_cut:
        total_diff = len(raw_diff.encode("utf-8"))
        lines.append(
            f"[Diff truncated: omitted {diff_omitted} of {total_diff} UTF-8 bytes. "
            "Inspect omitted changes inside the read-only worktree with: "
            f"`git diff {diff_from_sha} {request.head_sha} -- <file>`]"
        )
    lines.extend(["", *footer_lines])
    return "\n".join(lines)


def coerce_positive_line(raw: Any) -> int | None:
    """Safely coerce an int or digit string to a positive 1-based line number (rejects bool)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            val = int(stripped)
            return val if val >= 1 else None
    return None


def parse_finding_severity(raw: Any) -> FindingSeverity:
    """Parse severity strictly; fail-closed unknown/unrecognized severities to `MAJOR`."""
    if raw is None:
        return FindingSeverity.MAJOR
    sev_raw = str(raw).strip().lower()
    if sev_raw in FindingSeverity._value2member_map_:
        return FindingSeverity(sev_raw)
    return FindingSeverity.MAJOR


def extract_final_json_object(
    text: str,
    *,
    expected_key: str | None = None,
    error_label: str = "valid JSON verdict",
) -> dict[str, Any]:
    """Use only the terminal verdict, never a preceding example."""
    # A terminal fenced block must itself be a verdict, including when it is malformed.
    text = text.rstrip()
    if text.endswith("```"):
        _, fence, block = ("\n" + text[:-3]).rpartition("\n```")
        if fence:
            text = block.strip().removeprefix("json").strip()
    decoder = json.JSONDecoder()
    final: dict[str, Any] | None = None
    pos = 0
    while (start := text.find("{", pos)) != -1:
        try:
            final, pos = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            final = None
            pos = start + 1
    if not isinstance(final, dict) or text[pos:].strip():
        raise RunnerExecutionError(f"Runner did not emit {error_label}")
    if expected_key is not None and expected_key not in final:
        raise RunnerExecutionError(f"Final JSON payload is missing required '{expected_key}' key")
    return final


def findings_from_structured(
    data: dict[str, Any], *, run_id: str, round_num: int
) -> tuple[str, list[ReviewFinding]]:
    """Convert a structured review verdict mapping into validated `ReviewFinding` models."""
    summary = str(data.get("summary") or "Review completed")
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list):
        raise RunnerExecutionError("Expected 'findings' array in review JSON")

    findings: list[ReviewFinding] = []
    for idx, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            raise RunnerExecutionError("Expected objects in 'findings' array")
        severity = parse_finding_severity(item.get("severity"))
        line_num = coerce_positive_line(item.get("line"))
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
        raw_file_path = item.get("file_path")
        file_path = (
            str(raw_file_path).strip()
            if raw_file_path is not None and str(raw_file_path).strip()
            else None
        )
        findings.append(
            ReviewFinding(
                id=f"{run_id}-r{round_num}-f{idx + 1}",
                run_id=run_id,
                round_num=round_num,
                severity=severity,
                category=str(item.get("category") or "correctness").strip() or "correctness",
                file_path=file_path,
                line=line_num,
                title=str(item.get("title") or "Review finding").strip() or "Review finding",
                detail=str(item.get("detail") or ""),
                evidence_trace=str(item.get("evidence_trace") or "").strip(),
                spec_clause=spec_clause,
                origin_finding_id=origin_finding_id,
            )
        )
    return summary, findings


def verdicts_from_structured(
    data: dict[str, Any],
) -> tuple[str, list[FindingVerificationVerdict]]:
    """Convert structured skeptic verification JSON mapping into validated verdict models."""
    summary = str(data.get("summary") or "Skeptic verification completed")
    raw_verdicts = data.get("verdicts")
    if not isinstance(raw_verdicts, list):
        raise RunnerExecutionError("Expected 'verdicts' array in skeptic verification JSON")

    verdicts: list[FindingVerificationVerdict] = []
    for item in raw_verdicts:
        if not isinstance(item, dict):
            raise RunnerExecutionError("Expected objects in 'verdicts' array")
        raw_fid = item.get("finding_id")
        finding_id = str(raw_fid).strip() if raw_fid is not None else ""
        if not finding_id:
            continue

        raw_confirmed = item.get("confirmed")
        if isinstance(raw_confirmed, bool):
            confirmed = raw_confirmed
        elif isinstance(raw_confirmed, str):
            confirmed = raw_confirmed.strip().lower() != "false"
        else:
            confirmed = True

        raw_adj = item.get("adjusted_severity")
        adjusted_severity: FindingSeverity | None = None
        if raw_adj is not None:
            adj_str = str(raw_adj).strip().lower()
            if adj_str in FindingSeverity._value2member_map_:
                adjusted_severity = FindingSeverity(adj_str)

        rationale = str(item.get("rationale") or "").strip()
        verdicts.append(
            FindingVerificationVerdict(
                finding_id=finding_id,
                confirmed=confirmed,
                adjusted_severity=adjusted_severity,
                rationale=rationale,
            )
        )
    return summary, verdicts


def parse_review_json(text: str, *, run_id: str, round_num: int) -> tuple[str, list[ReviewFinding]]:
    """Parse the final structured review verdict JSON payload from assistant response text."""
    parsed = extract_final_json_object(
        text,
        expected_key="findings",
        error_label="valid JSON verdict",
    )
    return findings_from_structured(parsed, run_id=run_id, round_num=round_num)


def parse_skeptic_verdicts_json(
    text: str,
) -> tuple[str, list[FindingVerificationVerdict]]:
    """Parse the final structured Skeptic Verifier JSON verdicts payload from response text."""
    parsed = extract_final_json_object(
        text,
        expected_key="verdicts",
        error_label="valid JSON verdicts",
    )
    return verdicts_from_structured(parsed)
