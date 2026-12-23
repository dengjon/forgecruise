"""Ephemeral sandbox PoC selection, exit classification, and outcome application."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Literal

from forgecruise.config import ReviewPolicyConfig
from forgecruise.models import (
    CommandExecutionResult,
    FindingDisposition,
    FindingSeverity,
    PocGateMode,
    PocInconclusivePolicy,
    PocProposal,
    ReviewFinding,
)
from forgecruise.review.sharding import _SEVERITY_RANK, _normalize_rel_path
from forgecruise.workspace import match_repo_path_rule

MAX_POC_EXCERPT_CHARS = 2400
_POC_INCONCLUSIVE_MARKER_RE = re.compile(
    r"(?:"
    r"\b(?:SyntaxError|IndentationError|TabError|ModuleNotFoundError|ImportError)\b"
    r"|ERROR\s+collecting\b"
    r"|error(?:s)?\s+during\s+collection"
    r"|ERROR\s+at\s+setup\s+of\b"
    r"|fixture\s+['\"][^'\"]+['\"]\s+not\s+found"
    r"|file\s+or\s+directory\s+not\s+found:"
    r"|command\s+not\s+found"
    r"|can't\s+open\s+file\b"
    r"|no\s+tests\s+ran"
    r"|timed?\s*out\s+after\s+\d+"
    r"|\bTimeoutExpired\b"
    r"|\bUsageError\b"
    r"|unrecognized\s+arguments:"
    r"|Cannot\s+find\s+module\b"
    r"|\bERR_MODULE_NOT_FOUND\b"
    r")",
    re.IGNORECASE,
)
_UNSAFE_POC_CMD_RE = re.compile(r"(?:[;&|`]|\$\(|[\r\n<>])")


def select_poc_eligible_findings(
    findings: list[ReviewFinding],
    policy: ReviewPolicyConfig,
) -> list[ReviewFinding]:
    """Select up to `poc_max_findings_per_round` blocking findings eligible for PoC verification."""
    if policy.poc_gate_mode == PocGateMode.OFF:
        return []

    allowed_categories = {cat.strip().lower() for cat in policy.poc_categories if cat.strip()}
    candidates: list[ReviewFinding] = []
    for finding in findings:
        if not finding.severity.blocks_merge:
            continue
        if allowed_categories and finding.category.strip().lower() not in allowed_categories:
            continue
        if policy.poc_gate_mode == PocGateMode.CORE_PATHS:
            norm_path = _normalize_rel_path(finding.file_path)
            if norm_path is None:
                continue
            if not any(match_repo_path_rule(norm_path, rule) for rule in policy.poc_path_globs):
                continue
        candidates.append(finding)

    # Prefer BLOCKER over MAJOR while preserving original order within each severity tier
    prioritized = sorted(candidates, key=lambda item: -_SEVERITY_RANK[item.severity])
    return prioritized[: policy.poc_max_findings_per_round]


def classify_poc_execution(
    result: CommandExecutionResult,
) -> Literal["confirmed", "refuted", "inconclusive"]:
    """Deterministically classify a PoC test execution outcome."""
    if result.exit_code == 0:
        return "refuted"
    if result.exit_code != 1:
        return "inconclusive"
    combined = result.combined_output.strip()
    if not combined:
        return "inconclusive"
    if _POC_INCONCLUSIVE_MARKER_RE.search(combined):
        return "inconclusive"
    return "confirmed"


def resolve_poc_test_command(
    proposal: PocProposal,
    policy: ReviewPolicyConfig,
    *,
    state_dir: Path | None = None,
) -> str | None:
    """Resolve the deterministic sandbox command for executing a proposed PoC test."""
    if not proposal.rel_test_path:
        return None
    quoted_path = shlex.quote(proposal.rel_test_path.strip())
    if policy.poc_test_cmd_template:
        tpl = policy.poc_test_cmd_template.strip()
        if "{test_path}" in tpl:
            return tpl.replace("{test_path}", quoted_path)
        return f"{tpl} {quoted_path}"

    if proposal.rel_test_path.strip().lower().endswith(".py"):
        if state_dir is not None and (state_dir / "venv" / "bin" / "pytest").is_file():
            return f'"$FORGECRUISE_STATE_DIR/venv/bin/pytest" -q {quoted_path}'
        return f"pytest -q {quoted_path}"

    if proposal.test_cmd:
        cleaned = proposal.test_cmd.strip()
        if cleaned and not _UNSAFE_POC_CMD_RE.search(cleaned):
            return cleaned
    return None


def _build_poc_test_excerpt(
    proposal: PocProposal,
    exec_result: CommandExecutionResult,
    *,
    max_chars: int = MAX_POC_EXCERPT_CHARS,
) -> str:
    """Format a bounded PoC test + failure output excerpt for persistence and Auto-Fix prompts."""
    code_budget = max(400, max_chars // 2)
    output_budget = max(400, max_chars - code_budget - 200)

    raw_code = proposal.test_code.strip()
    if len(raw_code) > code_budget:
        raw_code = f"{raw_code[:code_budget]}\n# ... [truncated]"

    raw_output = exec_result.combined_output.strip()
    if len(raw_output) > output_budget:
        raw_output = f"{raw_output[:output_budget]}\n... [truncated]"

    parts = [
        f"Test path: `{proposal.rel_test_path or '(unnamed)'}`",
        f"Command: `{exec_result.command}` (exit={exec_result.exit_code})",
    ]
    if raw_code:
        parts.extend(["```python", raw_code, "```"])
    if raw_output:
        parts.extend(["Failure output:", "```text", raw_output, "```"])
    rendered = "\n".join(parts)
    if len(rendered) <= max_chars:
        return rendered
    return f"{rendered[: max_chars - 18]}\n... [truncated]"


def apply_poc_outcome(
    finding: ReviewFinding,
    *,
    proposal: PocProposal | None,
    exec_result: CommandExecutionResult | None,
    inconclusive_policy: PocInconclusivePolicy,
) -> ReviewFinding:
    """Deterministically apply a PoC verification outcome to one `ReviewFinding`."""
    if proposal is None:
        reason = "PoC generator did not return a proposal for this finding."
        if inconclusive_policy == PocInconclusivePolicy.DOWNGRADE and finding.severity.blocks_merge:
            return finding.model_copy(
                update={
                    "severity": FindingSeverity.MINOR,
                    "original_severity": finding.original_severity or finding.severity,
                    "disposition": FindingDisposition.REFUTED_BY_POC,
                    "disposition_reason": (
                        f"{reason} Downgraded per poc_inconclusive_policy=downgrade."
                    ),
                    "poc_status": "inconclusive",
                }
            )
        return finding.model_copy(
            update={
                "disposition_reason": (
                    f"{reason} Kept blocking per poc_inconclusive_policy=keep_blocking."
                ),
                "poc_status": "inconclusive",
            }
        )

    if not proposal.repro_possible:
        rationale = (
            proposal.rationale.strip() or "Declared non-reproducible by independent PoC generator."
        )
        updates: dict[str, object] = {
            "disposition": FindingDisposition.REFUTED_BY_POC,
            "disposition_reason": rationale,
            "poc_status": "refuted",
        }
        if finding.severity.blocks_merge:
            updates["severity"] = FindingSeverity.MINOR
            updates["original_severity"] = finding.original_severity or finding.severity
        return finding.model_copy(update=updates)

    if exec_result is None:
        reason = "PoC test could not be executed in ephemeral sandbox."
        if inconclusive_policy == PocInconclusivePolicy.DOWNGRADE and finding.severity.blocks_merge:
            return finding.model_copy(
                update={
                    "severity": FindingSeverity.MINOR,
                    "original_severity": finding.original_severity or finding.severity,
                    "disposition": FindingDisposition.REFUTED_BY_POC,
                    "disposition_reason": (
                        f"{reason} Downgraded per poc_inconclusive_policy=downgrade."
                    ),
                    "poc_status": "inconclusive",
                }
            )
        return finding.model_copy(
            update={
                "disposition_reason": (
                    f"{reason} Kept blocking per poc_inconclusive_policy=keep_blocking."
                ),
                "poc_status": "inconclusive",
            }
        )

    classification = classify_poc_execution(exec_result)
    if classification == "refuted":
        updates = {
            "disposition": FindingDisposition.REFUTED_BY_POC,
            "disposition_reason": (
                f"PoC reproducer test passed on unfixed code (exit 0) for "
                f"'{proposal.rel_test_path or 'poc'}'; finding refuted."
            ),
            "poc_status": "refuted",
        }
        if finding.severity.blocks_merge:
            updates["severity"] = FindingSeverity.MINOR
            updates["original_severity"] = finding.original_severity or finding.severity
        return finding.model_copy(update=updates)

    if classification == "confirmed":
        return finding.model_copy(
            update={
                "disposition": FindingDisposition.CONFIRMED_BY_POC,
                "disposition_reason": (
                    f"PoC reproducer test failed on unfixed code (exit {exec_result.exit_code}) "
                    f"for '{proposal.rel_test_path or 'poc'}'; defect confirmed."
                ),
                "poc_status": "confirmed",
                "poc_test_excerpt": _build_poc_test_excerpt(proposal, exec_result),
            }
        )

    # classification == "inconclusive"
    err_detail = exec_result.stderr.strip().splitlines()[0] if exec_result.stderr.strip() else ""
    base_reason = f"PoC test execution was inconclusive (exit {exec_result.exit_code})" + (
        f": {err_detail[:180]}" if err_detail else ""
    )
    if inconclusive_policy == PocInconclusivePolicy.DOWNGRADE and finding.severity.blocks_merge:
        return finding.model_copy(
            update={
                "severity": FindingSeverity.MINOR,
                "original_severity": finding.original_severity or finding.severity,
                "disposition": FindingDisposition.REFUTED_BY_POC,
                "disposition_reason": (
                    f"{base_reason}. Downgraded per poc_inconclusive_policy=downgrade."
                ),
                "poc_status": "inconclusive",
            }
        )
    return finding.model_copy(
        update={
            "disposition_reason": (
                f"{base_reason}. Kept blocking per poc_inconclusive_policy=keep_blocking."
            ),
            "poc_status": "inconclusive",
        }
    )
