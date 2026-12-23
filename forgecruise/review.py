"""Control-plane convergent review orchestration, sharding, skeptic filter, and convergence."""

from __future__ import annotations

import re
import shlex
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from forgecruise.config import ReviewPolicyConfig
from forgecruise.models import (
    CommandExecutionResult,
    DiffShard,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    PocGateMode,
    PocInconclusivePolicy,
    PocProposal,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    SpecContract,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox
from forgecruise.runners.mock import MockRunner
from forgecruise.workspace import WorkspaceError, match_repo_path_rule

_TITLE_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_TITLE_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "is",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
    }
)
_SEVERITY_RANK: dict[FindingSeverity, int] = {
    FindingSeverity.BLOCKER: 4,
    FindingSeverity.MAJOR: 3,
    FindingSeverity.MINOR: 2,
    FindingSeverity.NIT: 1,
}
_DIFF_GIT_QUOTED_RE = re.compile(r'^diff --git "a/((?:\\.|[^"\\])*)" "b/((?:\\.|[^"\\])*)"$')
_DIFF_GIT_UNQUOTED_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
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


class ReadOnlyReviewViolationError(RuntimeError):
    """Raised when an independent review invocation mutates the isolated worktree."""


def _normalize_rel_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _unquote_diff_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return cleaned


def _strip_ab_prefix(raw: str, prefix: str) -> str:
    unquoted = _unquote_diff_path(raw)
    if unquoted.startswith(prefix):
        return unquoted[len(prefix) :]
    return unquoted


def _extract_path_from_diff_chunk(chunk_lines: list[str]) -> str:
    rename_to: str | None = None
    plus_path: str | None = None
    minus_path: str | None = None
    header_a: str | None = None
    header_b: str | None = None

    for raw_line in chunk_lines:
        line = raw_line.rstrip("\r\n")
        if line.startswith("@@ "):
            break
        if line.startswith("diff --git "):
            quoted = _DIFF_GIT_QUOTED_RE.match(line)
            if quoted:
                header_a = quoted.group(1).replace('\\"', '"').replace("\\\\", "\\")
                header_b = quoted.group(2).replace('\\"', '"').replace("\\\\", "\\")
            else:
                unquoted = _DIFF_GIT_UNQUOTED_RE.match(line)
                if unquoted:
                    header_a = unquoted.group(1)
                    header_b = unquoted.group(2)
        elif line.startswith("rename to "):
            rename_to = _unquote_diff_path(line[len("rename to ") :])
        elif line.startswith("+++ "):
            candidate = line[4:].strip()
            if candidate != "/dev/null":
                plus_path = _strip_ab_prefix(candidate, "b/")
        elif line.startswith("--- "):
            candidate = line[4:].strip()
            if candidate != "/dev/null":
                minus_path = _strip_ab_prefix(candidate, "a/")

    for resolved in (rename_to, plus_path, header_b, minus_path, header_a):
        norm = _normalize_rel_path(resolved)
        if norm:
            return norm
    return "(unknown)"


def split_unified_diff_by_file(diff_text: str) -> list[tuple[str, str]]:
    """Split a multi-file unified diff on `diff --git` boundaries preserving all headers."""
    if not diff_text or not diff_text.strip():
        return []

    lines = diff_text.splitlines(keepends=True)
    chunks: list[list[str]] = []
    current: list[str] = []

    for line in lines:
        if line.startswith("diff --git "):
            if current:
                chunks.append(current)
            current = [line]
        else:
            if current:
                current.append(line)
            elif line.strip():
                current = [line]

    if current:
        chunks.append(current)

    result: list[tuple[str, str]] = []
    for chunk_lines in chunks:
        chunk_text = "".join(chunk_lines)
        if not chunk_text.strip():
            continue
        file_path = _extract_path_from_diff_chunk(chunk_lines)
        result.append((file_path, chunk_text))
    return result


def _module_affinity_key(file_path: str) -> str:
    norm = _normalize_rel_path(file_path) or ""
    parts = [part for part in norm.split("/") if part]
    if len(parts) <= 1:
        return ""
    return "/".join(parts[:-1][:2])


def _top_level_dir(files: list[str]) -> str:
    if not files:
        return ""
    norm = _normalize_rel_path(files[0]) or ""
    parts = [part for part in norm.split("/") if part]
    return parts[0] if len(parts) > 1 else ""


def partition_diff_shards(
    file_diffs: list[tuple[str, str]],
    *,
    max_shard_bytes: int,
    max_shards: int,
) -> list[DiffShard]:
    """Deterministically partition file diffs by module affinity into bounded `DiffShard`s."""
    if not file_diffs:
        return []

    effective_max_bytes = max(1, int(max_shard_bytes))
    effective_max_shards = max(1, int(max_shards))

    # Group files deterministically by module/directory affinity
    grouped: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for file_path, chunk_text in file_diffs:
        norm_path = _normalize_rel_path(file_path) or file_path
        chunk_bytes = len(chunk_text.encode("utf-8"))
        grouped[_module_affinity_key(norm_path)].append((norm_path, chunk_text, chunk_bytes))

    buckets: list[list[tuple[str, str, int]]] = []
    bucket_bytes: list[int] = []

    for group_key in sorted(grouped):
        entries = sorted(grouped[group_key], key=lambda item: item[0])
        group_size = sum(item[2] for item in entries)

        if group_size <= effective_max_bytes:
            # Prefer placing the entire module into an existing bucket that still has room
            placed = False
            for idx, cur_size in enumerate(bucket_bytes):
                if cur_size + group_size <= effective_max_bytes:
                    buckets[idx].extend(entries)
                    bucket_bytes[idx] += group_size
                    placed = True
                    break
            if not placed:
                buckets.append(list(entries))
                bucket_bytes.append(group_size)
            continue

        # Module itself exceeds max_shard_bytes: pack individual files in deterministic order
        current_group_bucket_idx: int | None = None
        for entry in entries:
            _, _, entry_size = entry
            if entry_size > effective_max_bytes:
                # Single oversized file gets its own dedicated shard gracefully
                buckets.append([entry])
                bucket_bytes.append(entry_size)
                current_group_bucket_idx = None
                continue

            if (
                current_group_bucket_idx is not None
                and bucket_bytes[current_group_bucket_idx] + entry_size <= effective_max_bytes
            ):
                buckets[current_group_bucket_idx].append(entry)
                bucket_bytes[current_group_bucket_idx] += entry_size
            else:
                buckets.append([entry])
                bucket_bytes.append(entry_size)
                current_group_bucket_idx = len(buckets) - 1

    # Enforce max_shards cap by deterministically merging smallest/related buckets
    while len(buckets) > effective_max_shards:
        best_pair: tuple[int, int] | None = None
        best_score: tuple[int, int, int, int] | None = None
        for i in range(len(buckets)):
            top_i = _top_level_dir([item[0] for item in buckets[i]])
            for j in range(i + 1, len(buckets)):
                top_j = _top_level_dir([item[0] for item in buckets[j]])
                combined_size = bucket_bytes[i] + bucket_bytes[j]
                dir_mismatch = 0 if top_i == top_j else 1
                score = (combined_size, dir_mismatch, i, j)
                if best_score is None or score < best_score:
                    best_score = score
                    best_pair = (i, j)
        assert best_pair is not None
        i, j = best_pair
        buckets[i].extend(buckets[j])
        bucket_bytes[i] += bucket_bytes[j]
        del buckets[j]
        del bucket_bytes[j]

    total = len(buckets)
    shards: list[DiffShard] = []
    for idx, bucket in enumerate(buckets, start=1):
        diff_parts = [chunk for _, chunk, _ in bucket]
        combined_diff = "".join(diff_parts)
        shards.append(
            DiffShard(
                index=idx,
                total=total,
                files=[file_path for file_path, _, _ in bucket],
                diff_text=combined_diff,
                byte_size=len(combined_diff.encode("utf-8")),
            )
        )
    return shards


def _significant_title_tokens(title: str) -> set[str]:
    all_tokens = {tok.lower() for tok in _TITLE_TOKEN_RE.findall(title)}
    filtered = all_tokens - _TITLE_STOPWORDS
    return filtered or all_tokens


def _findings_are_duplicates(a: ReviewFinding, b: ReviewFinding) -> bool:
    path_a = (_normalize_rel_path(a.file_path) or "").lower()
    path_b = (_normalize_rel_path(b.file_path) or "").lower()
    if path_a != path_b:
        return False
    if a.category.strip().lower() != b.category.strip().lower():
        return False

    if normalize_finding_fingerprint(a) == normalize_finding_fingerprint(b):
        return True

    tokens_a = _significant_title_tokens(a.title)
    tokens_b = _significant_title_tokens(b.title)
    if not tokens_a or not tokens_b:
        return False

    shared = len(tokens_a & tokens_b)
    if shared == 0:
        return False
    overlap_coeff = shared / min(len(tokens_a), len(tokens_b))
    jaccard = shared / len(tokens_a | tokens_b)

    if a.line is not None and b.line is not None:
        if abs(a.line - b.line) <= 5 and (overlap_coeff >= 0.5 or jaccard >= 0.4):
            return True
        return abs(a.line - b.line) <= 20 and jaccard >= 0.6

    return jaccard >= 0.6


def _merge_two_findings(existing: ReviewFinding, incoming: ReviewFinding) -> ReviewFinding:
    incoming_stronger = _SEVERITY_RANK[incoming.severity] > _SEVERITY_RANK[existing.severity]
    severity = incoming.severity if incoming_stronger else existing.severity
    title = incoming.title if incoming_stronger else existing.title
    evidence_trace = (
        incoming.evidence_trace.strip()
        if len(incoming.evidence_trace.strip()) > len(existing.evidence_trace.strip())
        else existing.evidence_trace.strip()
    )
    detail = (
        incoming.detail.strip()
        if len(incoming.detail.strip()) > len(existing.detail.strip())
        else existing.detail.strip()
    )
    line = (
        incoming.line
        if (incoming_stronger and incoming.line is not None) or existing.line is None
        else existing.line
    )
    spec_clause = existing.spec_clause
    if incoming.spec_clause and (
        spec_clause is None or len(incoming.spec_clause) > len(spec_clause)
    ):
        spec_clause = incoming.spec_clause
    origin_finding_id = existing.origin_finding_id or incoming.origin_finding_id
    return existing.model_copy(
        update={
            "severity": severity,
            "title": title,
            "detail": detail,
            "evidence_trace": evidence_trace,
            "line": line,
            "spec_clause": spec_clause,
            "origin_finding_id": origin_finding_id,
        }
    )


def merge_and_dedupe_shard_findings(
    shard_results: list[ReviewResult],
    *,
    run_id: str,
    round_num: int,
) -> ReviewResult:
    """Merge and deduplicate findings across parallel shard reviews deterministically."""
    merged: list[ReviewFinding] = []
    for result in shard_results:
        for finding in result.findings:
            matched_idx: int | None = None
            for idx, existing in enumerate(merged):
                if _findings_are_duplicates(existing, finding):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                merged[matched_idx] = _merge_two_findings(merged[matched_idx], finding)
            else:
                merged.append(finding)

    merged.sort(
        key=lambda item: (
            -_SEVERITY_RANK[item.severity],
            (_normalize_rel_path(item.file_path) or "").lower(),
            item.line if item.line is not None else 0,
            item.category.strip().lower(),
            item.title.strip().lower(),
        )
    )

    reindexed = [
        item.model_copy(
            update={
                "id": f"{run_id}-r{round_num}-f{idx}",
                "run_id": run_id,
                "round_num": round_num,
            }
        )
        for idx, item in enumerate(merged, start=1)
    ]

    blocking_count = sum(1 for item in reindexed if item.severity.blocks_merge)
    shard_count = len(shard_results)
    if blocking_count > 0:
        summary = (
            f"Sharded review ({shard_count} shard(s)) reported {blocking_count} "
            f"blocking finding(s) ({len(reindexed)} total)."
        )
    elif reindexed:
        summary = (
            f"Sharded review ({shard_count} shard(s)) passed "
            f"({len(reindexed)} non-blocking note(s))."
        )
    else:
        summary = f"Sharded review ({shard_count} shard(s)) passed with 0 findings."

    log_sections: list[str] = []
    for idx, res in enumerate(shard_results, start=1):
        body = res.output_log.strip() or res.summary.strip()
        if body:
            log_sections.append(f"[Shard {idx}/{shard_count}] {body}")

    return ReviewResult(
        summary=summary,
        findings=reindexed,
        output_log="\n\n".join(log_sections),
        duration_ms=sum(res.duration_ms for res in shard_results),
    )


def apply_skeptic_verdicts(
    findings: list[ReviewFinding],
    verdicts: list[FindingVerificationVerdict],
) -> list[ReviewFinding]:
    """Deterministically apply Skeptic Verifier verdicts with fail-safe preservation.

    - Matching `confirmed=False` refutes the finding (`REFUTED_BY_VERIFIER`), downgrading
      blocking findings to `MINOR` with `original_severity` preserved.
    - Matching `confirmed=True` with strictly lower `adjusted_severity` applies the
      downgrade with `original_severity` preserved; upward escalation is never allowed.
    - Findings absent from `verdicts` are preserved unchanged (fail-safe).
    - Unknown verdict `finding_id`s are ignored (never fabricate findings).
    """
    verdict_by_id: dict[str, FindingVerificationVerdict] = {}
    for entry in verdicts:
        verdict_by_id.setdefault(entry.finding_id, entry)

    processed: list[ReviewFinding] = []
    for finding in findings:
        verdict = verdict_by_id.get(finding.id)
        if verdict is None:
            processed.append(finding)
            continue

        rationale = verdict.rationale.strip()
        if not verdict.confirmed:
            if finding.severity.blocks_merge:
                processed.append(
                    finding.model_copy(
                        update={
                            "severity": FindingSeverity.MINOR,
                            "original_severity": finding.original_severity or finding.severity,
                            "disposition": FindingDisposition.REFUTED_BY_VERIFIER,
                            "disposition_reason": (
                                rationale or "Refuted by independent Skeptic Verifier."
                            ),
                        }
                    )
                )
            else:
                processed.append(
                    finding.model_copy(
                        update={
                            "disposition": FindingDisposition.REFUTED_BY_VERIFIER,
                            "disposition_reason": (
                                rationale or "Refuted by independent Skeptic Verifier."
                            ),
                        }
                    )
                )
            continue

        if (
            verdict.adjusted_severity is not None
            and _SEVERITY_RANK[verdict.adjusted_severity] < _SEVERITY_RANK[finding.severity]
        ):
            updates: dict[str, object] = {
                "severity": verdict.adjusted_severity,
                "original_severity": finding.original_severity or finding.severity,
            }
            if rationale:
                updates["disposition_reason"] = rationale
            processed.append(finding.model_copy(update=updates))
            continue

        processed.append(finding)

    return processed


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


def normalize_finding_fingerprint(finding: ReviewFinding) -> str:
    """Build a canonical fingerprint over normalized `(file_path, category, title_tokens)`."""
    norm_path = (_normalize_rel_path(finding.file_path) or "").lower()
    norm_category = finding.category.strip().lower()
    tokens = sorted({tok.lower() for tok in _TITLE_TOKEN_RE.findall(finding.title)})
    title_key = " ".join(tokens) if tokens else finding.title.strip().lower()
    return f"{norm_path}|{norm_category}|{title_key}"


def build_issue_ledger(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """Extract merge-blocking findings from the latest round as the frozen Issue Ledger."""
    if not findings:
        return []
    latest_round = max(item.round_num for item in findings)
    return [
        item for item in findings if item.round_num == latest_round and item.severity.blocks_merge
    ]


def _has_sufficient_evidence(finding: ReviewFinding) -> bool:
    """Return True if finding supplies a non-empty `evidence_trace` or explicit `file:line`."""
    if finding.evidence_trace.strip():
        return True
    norm_path = _normalize_rel_path(finding.file_path)
    return norm_path is not None and finding.line is not None


def _downgrade_missing_evidence(finding: ReviewFinding) -> ReviewFinding:
    return finding.model_copy(
        update={
            "severity": FindingSeverity.MINOR,
            "original_severity": finding.original_severity or finding.severity,
            "disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            "disposition_reason": (
                "Blocking finding lacks both a non-empty evidence_trace and explicit "
                "file_path:line citation."
            ),
        }
    )


def enforce_evidence_requirement(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """Deterministically downgrade blocking findings lacking both evidence_trace and file:line."""
    processed: list[ReviewFinding] = []
    for finding in findings:
        if finding.severity.blocks_merge and not _has_sufficient_evidence(finding):
            processed.append(_downgrade_missing_evidence(finding))
        else:
            processed.append(finding)
    return processed


def enforce_frozen_delta_scope(
    findings: list[ReviewFinding],
    *,
    ledger: list[ReviewFinding],
    delta_changed_files: list[str],
    require_evidence_trace: bool = False,
) -> list[ReviewFinding]:
    """Enforce deterministic frozen-delta scope rules on Round >= 1 review findings.

    Keeps a blocking finding (`blocker`/`major`) blocking ONLY when:
    1. Its `origin_finding_id` matches a ledger finding ID or its normalized fingerprint
       matches an unresolved ledger finding (attaching `origin_finding_id` when matched); OR
    2. Its `file_path` is in `delta_changed_files`; OR
    3. Its `file_path` is `None` and the frozen ledger contains an unresolved fileless
       blocking finding.

    All other blocking findings are deterministically downgraded to `FindingSeverity.MINOR`
    with `original_severity` preserved and `disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE`.
    """
    blocking_ledger = [item for item in ledger if item.severity.blocks_merge]
    ledger_ids: set[str] = set()
    ledger_fp_to_id: dict[str, str] = {}
    has_fileless_ledger = False
    for item in blocking_ledger:
        ledger_ids.add(item.id)
        if item.origin_finding_id:
            ledger_ids.add(item.origin_finding_id)
        fp = normalize_finding_fingerprint(item)
        ledger_fp_to_id.setdefault(fp, item.id)
        if _normalize_rel_path(item.file_path) is None:
            has_fileless_ledger = True

    delta_files: set[str] = {
        norm for raw in delta_changed_files if (norm := _normalize_rel_path(raw)) is not None
    }

    processed: list[ReviewFinding] = []
    for finding in findings:
        if not finding.severity.blocks_merge:
            processed.append(finding)
            continue

        norm_path = _normalize_rel_path(finding.file_path)
        matched_by_id = bool(finding.origin_finding_id and finding.origin_finding_id in ledger_ids)
        matched_ledger_id = ledger_fp_to_id.get(normalize_finding_fingerprint(finding))
        in_delta = norm_path is not None and norm_path in delta_files
        fileless_allowed = norm_path is None and has_fileless_ledger

        candidate = finding
        if not matched_by_id and matched_ledger_id is not None:
            candidate = candidate.model_copy(update={"origin_finding_id": matched_ledger_id})

        in_scope = matched_by_id or (matched_ledger_id is not None) or in_delta or fileless_allowed
        if not in_scope:
            reason = (
                f"Out-of-scope blocking finding on untouched file '{norm_path}' during "
                "delta verification (not in issue ledger or delta_changed_files)."
                if norm_path is not None
                else (
                    "Out-of-scope fileless blocking finding during delta verification "
                    "(no fileless blocking item in frozen issue ledger)."
                )
            )
            processed.append(
                candidate.model_copy(
                    update={
                        "severity": FindingSeverity.MINOR,
                        "original_severity": candidate.original_severity or candidate.severity,
                        "disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
                        "disposition_reason": reason,
                    }
                )
            )
            continue

        if require_evidence_trace and not _has_sufficient_evidence(candidate):
            processed.append(_downgrade_missing_evidence(candidate))
            continue

        processed.append(candidate)

    return processed


def evaluate_convergence_progress(
    round_blocking_counts: list[int],
    round_fingerprints: list[set[str]],
    *,
    max_stagnant_rounds: int = 1,
) -> tuple[bool, str]:
    """Evaluate monotonic convergence and oscillation across review rounds.

    Returns `(is_converging, diagnostic_reason)`:
    - `(True, "")` when convergence is healthy or complete.
    - `(False, reason)` when blocking counts fail to decrease for `max_stagnant_rounds`
      consecutive autofix rounds, or when ping-pong oscillation occurs (an identical
      non-empty blocking fingerprint set repeats, or a previously resolved finding
      absent in round `r - 1` reappears in round `r`).
    """
    if len(round_blocking_counts) < 2:
        return True, ""
    if round_blocking_counts[-1] == 0:
        return True, ""

    if len(round_fingerprints) >= 2:
        latest_idx = len(round_fingerprints) - 1
        latest_fps = round_fingerprints[latest_idx]
        if latest_fps:
            for prev_idx, prev_fps in enumerate(round_fingerprints[:latest_idx]):
                if prev_fps == latest_fps:
                    return (
                        False,
                        (
                            f"Convergence guard tripped: identical blocking finding set "
                            f"({len(latest_fps)} finding(s)) repeated between round "
                            f"{prev_idx} and round {latest_idx}."
                        ),
                    )
            if latest_idx >= 2:
                earlier_fps: set[str] = set().union(*round_fingerprints[: latest_idx - 1])
                reappeared = (latest_fps & earlier_fps) - round_fingerprints[latest_idx - 1]
                if reappeared:
                    return (
                        False,
                        (
                            f"Convergence guard tripped: ping-pong oscillation detected "
                            f"({len(reappeared)} previously resolved finding(s) reappeared "
                            f"in round {latest_idx})."
                        ),
                    )

    stagnant_streak = 0
    for idx in range(len(round_blocking_counts) - 1, 0, -1):
        cur = round_blocking_counts[idx]
        prev = round_blocking_counts[idx - 1]
        if prev > 0 and cur >= prev:
            stagnant_streak += 1
        else:
            break

    if stagnant_streak >= max_stagnant_rounds:
        trajectory = " -> ".join(str(count) for count in round_blocking_counts)
        return (
            False,
            (
                f"Convergence guard tripped: blocking finding count failed to decrease "
                f"({trajectory}) for {stagnant_streak} consecutive autofix round(s)."
            ),
        )

    return True, ""


class ReviewOrchestrator:
    """Composable control-plane orchestrator for epistemically isolated, convergent reviews."""

    def __init__(
        self,
        *,
        sandbox: WorkspaceSandbox,
        runner: AgentRunner,
        skeptic_verifier_runner: AgentRunner | None = None,
        policy: ReviewPolicyConfig | None = None,
        review_timeout_sec: int | None = None,
        agent_call_semaphore: threading.Semaphore | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.runner = runner
        self.skeptic_verifier_runner = skeptic_verifier_runner
        self.policy = policy or ReviewPolicyConfig()
        self.review_timeout_sec = review_timeout_sec
        self.agent_call_semaphore = agent_call_semaphore

    def _invoke_review(self, runner: AgentRunner, request: ReviewRequest) -> ReviewResult:
        """Invoke `runner.run_review` bounded by `agent_call_semaphore` when configured."""
        if self.agent_call_semaphore is None:
            return runner.run_review(request)
        with self.agent_call_semaphore:
            return runner.run_review(request)

    def _select_skeptic_candidates(
        self,
        findings: list[ReviewFinding],
        *,
        policy: ReviewPolicyConfig,
        verifier_runner: AgentRunner,
    ) -> list[ReviewFinding]:
        mode = policy.skeptic_verifier_mode
        if mode == "off":
            return []
        if mode == "auto":
            if isinstance(verifier_runner, MockRunner):
                return []
            return [item for item in findings if item.severity.blocks_merge]
        if mode == "blocking_only":
            return [item for item in findings if item.severity.blocks_merge]
        # mode == "all"
        return [item for item in findings if item.disposition == FindingDisposition.ACTIVE]

    def execute_review(
        self,
        *,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        diff_text: str,
        changed_files: list[str],
        prev_head_sha: str | None = None,
        prior_findings: list[ReviewFinding] | None = None,
        policy: ReviewPolicyConfig | None = None,
    ) -> ReviewResult:
        """Execute a strictly 0-Lessons review round with read-only worktree verification."""
        active_policy = policy or self.policy
        ledger = build_issue_ledger(prior_findings or [])
        use_delta = (
            round_num >= 1
            and active_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
            and prev_head_sha is not None
        )

        review_mode = ReviewMode.FULL
        delta_diff_text = ""
        delta_changed_files: list[str] = []
        if use_delta:
            assert prev_head_sha is not None
            review_mode = ReviewMode.DELTA_VERIFY
            delta_diff_text, delta_changed_files = self.sandbox.get_diff_between(
                worktree_path, prev_head_sha, head_sha
            )

        shards: list[DiffShard] = []
        if (
            review_mode == ReviewMode.FULL
            and round_num == 0
            and active_policy.shard_large_diffs
            and len(diff_text.encode("utf-8")) > active_policy.shard_diff_threshold_bytes
        ):
            file_diffs = split_unified_diff_by_file(diff_text)
            if len(file_diffs) >= 2:
                candidate_shards = partition_diff_shards(
                    file_diffs,
                    max_shard_bytes=active_policy.shard_diff_threshold_bytes,
                    max_shards=active_policy.max_review_shards,
                )
                if len(candidate_shards) >= 2:
                    shards = candidate_shards

        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        effective_review_timeout = spec.review_timeout_sec or self.review_timeout_sec
        review_exc: Exception | None = None
        raw_result: ReviewResult | None = None
        try:
            if shards:
                shard_requests = [
                    ReviewRequest(
                        run_id=run_id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=round_num,
                        diff_text=shard.diff_text,
                        changed_files=list(shard.files),
                        review_mode=ReviewMode.SHARD,
                        shard_index=shard.index,
                        shard_total=shard.total,
                        timeout_sec=effective_review_timeout,
                    )
                    for shard in shards
                ]
                max_workers = max(1, min(len(shard_requests), active_policy.max_parallel_shards))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        executor.submit(self._invoke_review, self.runner, req)
                        for req in shard_requests
                    ]
                    shard_results = [fut.result() for fut in futures]
                raw_result = merge_and_dedupe_shard_findings(
                    shard_results, run_id=run_id, round_num=round_num
                )
            else:
                request = ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=list(changed_files),
                    review_mode=review_mode,
                    prev_head_sha=prev_head_sha if use_delta else None,
                    delta_diff_text=delta_diff_text,
                    delta_changed_files=delta_changed_files,
                    prior_findings=ledger if use_delta else [],
                    timeout_sec=effective_review_timeout,
                )
                raw_result = self._invoke_review(self.runner, request)
        except Exception as exc:
            review_exc = exc

        after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_snapshot != before_snapshot:
            raise ReadOnlyReviewViolationError(
                f"Independent reviewer mutated read-only worktree during round {round_num} "
                f"(snapshot {before_snapshot[:12]} -> {after_snapshot[:12]})."
            ) from review_exc
        if review_exc is not None:
            raise review_exc
        assert raw_result is not None

        if use_delta:
            final_findings = enforce_frozen_delta_scope(
                raw_result.findings,
                ledger=ledger,
                delta_changed_files=delta_changed_files,
                require_evidence_trace=active_policy.require_evidence_trace,
            )
        elif active_policy.require_evidence_trace:
            final_findings = enforce_evidence_requirement(raw_result.findings)
        else:
            final_findings = list(raw_result.findings)

        total_duration_ms = raw_result.duration_ms
        log_parts: list[str] = []
        if raw_result.output_log.strip():
            log_parts.append(raw_result.output_log.strip())

        skeptic_verdicts: list[FindingVerificationVerdict] = []
        verifier_runner = self.skeptic_verifier_runner or self.runner
        skeptic_candidates = self._select_skeptic_candidates(
            final_findings,
            policy=active_policy,
            verifier_runner=verifier_runner,
        )
        if skeptic_candidates:
            skeptic_request = ReviewRequest(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=diff_text,
                changed_files=list(changed_files),
                review_mode=ReviewMode.SKEPTIC_VERIFY,
                prev_head_sha=prev_head_sha if use_delta else None,
                delta_diff_text=delta_diff_text,
                delta_changed_files=delta_changed_files,
                prior_findings=skeptic_candidates,
                timeout_sec=effective_review_timeout,
            )
            skeptic_before = self.sandbox.snapshot_worktree_state(worktree_path)
            skeptic_exc: Exception | None = None
            skeptic_result: ReviewResult | None = None
            try:
                skeptic_result = self._invoke_review(verifier_runner, skeptic_request)
            except Exception as exc:
                skeptic_exc = exc

            skeptic_after = self.sandbox.snapshot_worktree_state(worktree_path)
            if skeptic_after != skeptic_before:
                raise ReadOnlyReviewViolationError(
                    f"Skeptic Verifier mutated read-only worktree during round {round_num} "
                    f"(snapshot {skeptic_before[:12]} -> {skeptic_after[:12]})."
                ) from skeptic_exc

            if skeptic_exc is not None:
                log_parts.append(
                    f"[Skeptic Verifier] Fail-safe fallback preserved original findings after "
                    f"error: {skeptic_exc}"
                )
            elif skeptic_result is not None:
                skeptic_verdicts = list(skeptic_result.verdicts)
                final_findings = apply_skeptic_verdicts(final_findings, skeptic_verdicts)
                total_duration_ms += skeptic_result.duration_ms
                skeptic_body = skeptic_result.output_log.strip() or skeptic_result.summary.strip()
                if skeptic_body:
                    log_parts.append(f"[Skeptic Verifier] {skeptic_body}")

        poc_proposals: list[PocProposal] = []
        if active_policy.poc_gate_mode != PocGateMode.OFF:
            poc_eligible = select_poc_eligible_findings(final_findings, active_policy)
            eligible_ids = {item.id for item in poc_eligible}
            if not poc_eligible:
                final_findings = [
                    item.model_copy(update={"poc_status": "skipped"})
                    if item.severity.blocks_merge
                    else item
                    for item in final_findings
                ]
            else:
                poc_request = ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=diff_text,
                    changed_files=list(changed_files),
                    review_mode=ReviewMode.POC_GENERATION,
                    prev_head_sha=prev_head_sha if use_delta else None,
                    delta_diff_text=delta_diff_text,
                    delta_changed_files=delta_changed_files,
                    prior_findings=poc_eligible,
                    timeout_sec=effective_review_timeout,
                )
                poc_before = self.sandbox.snapshot_worktree_state(worktree_path)
                poc_exc: Exception | None = None
                poc_result: ReviewResult | None = None
                try:
                    poc_result = self._invoke_review(self.runner, poc_request)
                except Exception as exc:
                    poc_exc = exc

                poc_after = self.sandbox.snapshot_worktree_state(worktree_path)
                if poc_after != poc_before:
                    raise ReadOnlyReviewViolationError(
                        f"PoC generator mutated read-only worktree during round {round_num} "
                        f"(snapshot {poc_before[:12]} -> {poc_after[:12]})."
                    ) from poc_exc

                if poc_exc is not None:
                    log_parts.append(
                        f"[PoC Verification] Fail-safe fallback preserved original findings after "
                        f"error: {poc_exc}"
                    )
                elif poc_result is not None:
                    total_duration_ms += poc_result.duration_ms
                    poc_proposals = list(poc_result.poc_proposals)
                    proposal_by_id: dict[str, PocProposal] = {}
                    for prop in poc_proposals:
                        proposal_by_id.setdefault(prop.finding_id, prop)

                    sandbox_state_dir = getattr(self.sandbox, "state_dir", None)
                    resolved_state_dir = (
                        sandbox_state_dir if isinstance(sandbox_state_dir, Path) else None
                    )
                    updated_findings: list[ReviewFinding] = []
                    for finding in final_findings:
                        if finding.id not in eligible_ids:
                            if finding.severity.blocks_merge:
                                updated_findings.append(
                                    finding.model_copy(update={"poc_status": "skipped"})
                                )
                            else:
                                updated_findings.append(finding)
                            continue

                        proposal = proposal_by_id.get(finding.id)
                        if proposal is None or not proposal.repro_possible:
                            updated_findings.append(
                                apply_poc_outcome(
                                    finding,
                                    proposal=proposal,
                                    exec_result=None,
                                    inconclusive_policy=active_policy.poc_inconclusive_policy,
                                )
                            )
                            continue

                        cmd = resolve_poc_test_command(
                            proposal,
                            active_policy,
                            state_dir=resolved_state_dir,
                        )
                        exec_result: CommandExecutionResult | None = None
                        if proposal.rel_test_path and proposal.test_code.strip() and cmd:
                            try:
                                exec_result = self.sandbox.run_ephemeral_poc_test(
                                    worktree_path,
                                    head_sha,
                                    rel_test_path=proposal.rel_test_path,
                                    test_content=proposal.test_code,
                                    test_cmd=cmd,
                                    timeout_sec=active_policy.poc_timeout_sec,
                                )
                            except WorkspaceError as exc:
                                exec_result = CommandExecutionResult(
                                    command=cmd,
                                    exit_code=2,
                                    stdout="",
                                    stderr=f"PoC sandbox rejected test: {exc}",
                                    duration_ms=0,
                                )
                            total_duration_ms += exec_result.duration_ms

                        updated_findings.append(
                            apply_poc_outcome(
                                finding,
                                proposal=proposal,
                                exec_result=exec_result,
                                inconclusive_policy=active_policy.poc_inconclusive_policy,
                            )
                        )
                    final_findings = updated_findings
                    poc_confirmed = sum(
                        1 for item in final_findings if item.poc_status == "confirmed"
                    )
                    poc_refuted = sum(1 for item in final_findings if item.poc_status == "refuted")
                    poc_inconclusive = sum(
                        1 for item in final_findings if item.poc_status == "inconclusive"
                    )
                    log_parts.append(
                        f"[PoC Verification] {poc_confirmed} confirmed, {poc_refuted} refuted, "
                        f"{poc_inconclusive} inconclusive."
                    )

        final_result = raw_result.model_copy(
            update={
                "findings": final_findings,
                "verdicts": skeptic_verdicts,
                "poc_proposals": poc_proposals,
                "duration_ms": total_duration_ms,
                "output_log": "\n\n".join(log_parts),
            }
        )
        downgraded_oos = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        )
        refuted_count = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        poc_refuted_count = sum(
            1 for item in final_findings if item.disposition == FindingDisposition.REFUTED_BY_POC
        )
        poc_confirmed_count = sum(
            1 for item in final_findings if item.disposition == FindingDisposition.CONFIRMED_BY_POC
        )
        if (
            downgraded_oos > 0
            or refuted_count > 0
            or poc_refuted_count > 0
            or poc_confirmed_count > 0
        ):
            notes: list[str] = []
            if downgraded_oos > 0:
                notes.append(f"{downgraded_oos} out-of-scope finding(s) downgraded")
            if refuted_count > 0:
                notes.append(f"{refuted_count} finding(s) refuted by Skeptic Verifier")
            if poc_refuted_count > 0:
                notes.append(f"{poc_refuted_count} finding(s) refuted by PoC gate")
            if poc_confirmed_count > 0:
                notes.append(f"{poc_confirmed_count} finding(s) confirmed by PoC gate")
            note_text = "; ".join(notes)
            if final_result.passed and not raw_result.passed:
                label = "Delta verification" if use_delta else "Independent review"
                summary = (
                    f"{label} passed ({note_text}). Original reviewer note: {raw_result.summary}"
                )
            else:
                summary = f"{raw_result.summary} [{note_text}]"
            final_result = final_result.model_copy(update={"summary": summary})

        return final_result
