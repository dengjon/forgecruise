"""Structured review finding, skeptic verdict, and PoC proposal JSON parsers."""

from __future__ import annotations

import json
from typing import Any

from forgecruise.models import (
    FindingSeverity,
    FindingVerificationVerdict,
    PocProposal,
    ReviewFinding,
)
from forgecruise.runners.base import JSON_BLOCK_RE, RunnerExecutionError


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


def _verdicts_from_structured(
    data: dict[str, Any],
) -> tuple[str, list[FindingVerificationVerdict]]:
    """Convert structured skeptic verification JSON mapping into validated verdict models."""
    summary = str(data.get("summary") or "Skeptic verification completed")
    raw_verdicts = data.get("verdicts")
    if raw_verdicts is None:
        raw_verdicts = []
    if not isinstance(raw_verdicts, list):
        raise RunnerExecutionError("Expected 'verdicts' array in skeptic verification JSON")

    verdicts: list[FindingVerificationVerdict] = []
    for item in raw_verdicts:
        if not isinstance(item, dict):
            continue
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


def _parse_skeptic_verdicts_json(
    text: str,
) -> tuple[str, list[FindingVerificationVerdict]]:
    """Parse structured Skeptic Verifier JSON verdicts from assistant response text."""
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
            f"Skeptic verifier did not emit valid JSON verdicts: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise RunnerExecutionError("Expected JSON object from skeptic verifier")

    return _verdicts_from_structured(parsed)


def _poc_proposals_from_structured(
    data: dict[str, Any],
) -> tuple[str, list[PocProposal]]:
    """Convert structured PoC proposal JSON mapping into validated `PocProposal` models."""
    summary = str(data.get("summary") or "PoC generation completed")
    raw_proposals = data.get("poc_proposals")
    if raw_proposals is None:
        raw_proposals = []
    if not isinstance(raw_proposals, list):
        raise RunnerExecutionError("Expected 'poc_proposals' array in PoC generation JSON")

    proposals: list[PocProposal] = []
    for item in raw_proposals:
        if not isinstance(item, dict):
            continue
        raw_fid = item.get("finding_id")
        finding_id = str(raw_fid).strip() if raw_fid is not None else ""
        if not finding_id:
            continue

        raw_possible = item.get("repro_possible")
        if isinstance(raw_possible, bool):
            repro_possible = raw_possible
        elif isinstance(raw_possible, str):
            repro_possible = raw_possible.strip().lower() == "true"
        else:
            repro_possible = False

        raw_rel_path = item.get("rel_test_path")
        rel_test_path = (
            str(raw_rel_path).strip()
            if raw_rel_path is not None and str(raw_rel_path).strip()
            else None
        )
        raw_test_code = item.get("test_code")
        test_code = str(raw_test_code) if raw_test_code is not None else ""
        raw_test_cmd = item.get("test_cmd")
        test_cmd = (
            str(raw_test_cmd).strip()
            if raw_test_cmd is not None and str(raw_test_cmd).strip()
            else None
        )
        rationale = str(item.get("rationale") or "").strip()
        proposals.append(
            PocProposal(
                finding_id=finding_id,
                repro_possible=repro_possible,
                rel_test_path=rel_test_path,
                test_code=test_code,
                test_cmd=test_cmd,
                rationale=rationale,
            )
        )
    return summary, proposals


def _parse_poc_proposals_json(
    text: str,
) -> tuple[str, list[PocProposal]]:
    """Parse structured PoC proposal JSON from assistant response text."""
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
            f"PoC generator did not emit valid JSON proposals: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise RunnerExecutionError("Expected JSON object from PoC generator")

    return _poc_proposals_from_structured(parsed)
