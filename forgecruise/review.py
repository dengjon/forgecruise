"""Control-plane convergent review orchestration, sharding, skeptic filter, and delta tracking."""

from __future__ import annotations

import inspect
import re
import threading
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise.config import ReviewPolicyConfig
from forgecruise.models import (
    DiffShard,
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    SpecContract,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox
from forgecruise.runners._protocol import TransientRunnerError
from forgecruise.runners.mock import MockRunner
from forgecruise.workspace import combine_stop_events, resolve_subprocess_stop_event

if TYPE_CHECKING:
    from forgecruise.council import (
        CouncilExecutionPlan,
        CouncilExecutionResult,
        ResolvedCouncilMember,
    )

_SEMAPHORE_POLL_SEC = 0.05

_REVIEW_RETRY_DELAYS = (5.0, 10.0)
_TITLE_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CJK_SPAN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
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
_MISSING_EVIDENCE_REASON = (
    "Downgraded to minor: blocking finding lacks both a non-empty evidence_trace "
    "and explicit file_path:line citation."
)
_FILTERED_DISPOSITIONS: frozenset[FindingDisposition] = frozenset(
    {
        FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
        FindingDisposition.REFUTED_BY_VERIFIER,
    }
)
_GIT_SIMPLE_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": ord("\\"),
    '"': ord('"'),
}


class ReadOnlyReviewViolationError(RuntimeError):
    """Raised when an independent review invocation mutates the isolated worktree."""


def _normalize_rel_path(path: str | None) -> str | None:
    if path is None:
        return None
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def _unescape_git_c_quoted(inner: str) -> str:
    """Decode Git C-style escape sequences including octal UTF-8 byte sequences (`\\ooo`)."""
    raw = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if (
                i + 3 < n
                and "0" <= nxt <= "3"
                and "0" <= inner[i + 2] <= "7"
                and "0" <= inner[i + 3] <= "7"
            ):
                raw.append(int(inner[i + 1 : i + 4], 8))
                i += 4
                continue
            if nxt in _GIT_SIMPLE_ESCAPES:
                raw.append(_GIT_SIMPLE_ESCAPES[nxt])
                i += 2
                continue
            raw.extend(nxt.encode("utf-8"))
            i += 2
            continue
        raw.extend(ch.encode("utf-8"))
        i += 1
    return raw.decode("utf-8", errors="replace")


def _unquote_diff_path(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        return _unescape_git_c_quoted(cleaned[1:-1])
    return cleaned


def _strip_ab_prefix(raw: str, prefix: str) -> str:
    unquoted = _unquote_diff_path(raw)
    if unquoted.startswith(prefix):
        return unquoted[len(prefix) :]
    return unquoted


def _consume_quoted_token(text: str, start: int) -> tuple[str, int] | None:
    """Consume a Git C-quoted string starting at `text[start] == '\"'`."""
    if start >= len(text) or text[start] != '"':
        return None
    i = start + 1
    n = len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
            continue
        if text[i] == '"':
            return _unescape_git_c_quoted(text[start + 1 : i]), i + 1
        i += 1
    return None


def _parse_diff_git_header(line: str) -> tuple[str | None, str | None]:
    """Parse `diff --git <a_path> <b_path>` handling octal escapes, mixed quotes, and ` b/`."""
    rest = line[len("diff --git ") :]
    if not rest:
        return None, None

    # Case 1: first path is C-quoted ("a/...") — second may be quoted OR unquoted
    if rest.startswith('"'):
        parsed_first = _consume_quoted_token(rest, 0)
        if parsed_first is None:
            return None, None
        raw_a, pos = parsed_first
        a_path = raw_a[2:] if raw_a.startswith("a/") else raw_a
        if pos >= len(rest) or rest[pos] != " ":
            return a_path, None
        second_str = rest[pos + 1 :]
        if second_str.startswith('"'):
            parsed_second = _consume_quoted_token(second_str, 0)
            if parsed_second is None:
                return a_path, None
            raw_b = parsed_second[0]
        else:
            raw_b = second_str
        b_path = raw_b[2:] if raw_b.startswith("b/") else raw_b
        return a_path, b_path

    # Case 2: first path is unquoted (a/...) and second path is C-quoted ("b/...")
    if rest.startswith("a/") and rest.endswith('"'):
        marker = ' "b/'
        idx = rest.rfind(marker)
        if idx != -1:
            a_path = rest[2:idx]
            parsed_second = _consume_quoted_token(rest, idx + 1)
            if parsed_second is not None:
                raw_b = parsed_second[0]
                b_path = raw_b[2:] if raw_b.startswith("b/") else raw_b
                return a_path, b_path

    # Case 3: both paths are unquoted — handle paths containing literal ` b/`
    if rest.startswith("a/"):
        split_positions: list[int] = []
        search_from = 2
        while True:
            pos = rest.find(" b/", search_from)
            if pos == -1:
                break
            split_positions.append(pos)
            search_from = pos + 1

        if split_positions:
            # Prefer exact equal-path split (`a/<P> b/<P>`), which is unambiguous even when `<P>`
            # itself contains ` b/`.
            for pos in split_positions:
                left = rest[2:pos]
                right = rest[pos + 3 :]
                if left == right:
                    return left, right
            # Otherwise fall back to the last ` b/` boundary.
            pos = split_positions[-1]
            return rest[2:pos], rest[pos + 3 :]

    return None, None


def _strip_diff_header_timestamp(candidate: str) -> str:
    """Strip optional tab-separated timestamp suffix on `--- `/`+++ ` lines."""
    if candidate.startswith('"'):
        parsed = _consume_quoted_token(candidate, 0)
        if parsed is not None:
            return f'"{candidate[1 : parsed[1] - 1]}"'
    if "\t" in candidate:
        return candidate.split("\t", 1)[0]
    return candidate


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
            header_a, header_b = _parse_diff_git_header(line)
        elif line.startswith("rename to "):
            rename_to = _unquote_diff_path(line[len("rename to ") :])
        elif line.startswith("+++ "):
            candidate = _strip_diff_header_timestamp(line[4:].strip())
            if candidate != "/dev/null":
                plus_path = _strip_ab_prefix(candidate, "b/")
        elif line.startswith("--- "):
            candidate = _strip_diff_header_timestamp(line[4:].strip())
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


def extract_diff_slice_for_findings(
    full_diff_text: str,
    findings: Sequence[ReviewFinding],
    *,
    fallback_changed_files: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """Extract the exact full-PR unified diff chunks for files referenced by `findings`."""
    if not full_diff_text.strip() or not findings:
        return full_diff_text, list(fallback_changed_files)

    target_paths: list[str] = []
    has_fileless = False
    for item in findings:
        norm = _normalize_rel_path(item.file_path)
        if norm is None:
            has_fileless = True
        elif norm not in target_paths:
            target_paths.append(norm)

    if has_fileless or not target_paths:
        return full_diff_text, list(fallback_changed_files)

    target_exact = set(target_paths)
    target_lower = {p.lower() for p in target_paths}
    file_diffs = split_unified_diff_by_file(full_diff_text)
    if not file_diffs:
        return full_diff_text, list(fallback_changed_files)

    matched_chunks: list[str] = []
    matched_files: list[str] = []
    for file_path, chunk_text in file_diffs:
        norm = _normalize_rel_path(file_path)
        if norm is None:
            continue
        if norm in target_exact or norm.lower() in target_lower:
            matched_chunks.append(chunk_text)
            if norm not in matched_files:
                matched_files.append(norm)

    if not matched_chunks:
        return full_diff_text, list(fallback_changed_files)
    return "".join(matched_chunks), matched_files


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

        current_group_bucket_idx: int | None = None
        for entry in entries:
            _, _, entry_size = entry
            if entry_size > effective_max_bytes:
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
    """Tokenize title with full Unicode & CJK bigram support for fuzzy similarity matching."""
    tokens: set[str] = set()
    for word in _TITLE_TOKEN_RE.findall(title):
        pos = 0
        for cjk_match in _CJK_SPAN_RE.finditer(word):
            if cjk_match.start() > pos:
                non_cjk = word[pos : cjk_match.start()].lower()
                if non_cjk:
                    tokens.add(non_cjk)
            span = cjk_match.group(0)
            if len(span) == 1:
                tokens.add(span)
            else:
                for i in range(len(span) - 1):
                    tokens.add(span[i : i + 2])
            pos = cjk_match.end()
        if pos < len(word):
            tail = word[pos:].lower()
            if tail:
                tokens.add(tail)

    filtered = tokens - _TITLE_STOPWORDS
    return filtered or tokens


def _title_overlap_metrics(title_a: str, title_b: str) -> tuple[int, float, float]:
    tokens_a = _significant_title_tokens(title_a)
    tokens_b = _significant_title_tokens(title_b)
    if not tokens_a or not tokens_b:
        return 0, 0.0, 0.0
    shared = len(tokens_a & tokens_b)
    if shared == 0:
        return 0, 0.0, 0.0
    overlap_coeff = shared / min(len(tokens_a), len(tokens_b))
    jaccard = shared / len(tokens_a | tokens_b)
    return shared, overlap_coeff, jaccard


def _findings_are_duplicates(a: ReviewFinding, b: ReviewFinding) -> bool:
    path_a = (_normalize_rel_path(a.file_path) or "").lower()
    path_b = (_normalize_rel_path(b.file_path) or "").lower()
    if path_a != path_b:
        return False

    same_category = a.category.strip().lower() == b.category.strip().lower()
    if same_category and normalize_finding_fingerprint(a) == normalize_finding_fingerprint(b):
        return True

    shared, overlap_coeff, jaccard = _title_overlap_metrics(a.title, b.title)
    if shared == 0:
        return False

    if same_category:
        if a.line is not None and b.line is not None:
            if abs(a.line - b.line) <= 5 and (overlap_coeff >= 0.5 or jaccard >= 0.4):
                return True
            return abs(a.line - b.line) <= 20 and jaccard >= 0.6
        return jaccard >= 0.6

    # Cross-category deduplication when the same file & defect get different labels across shards
    if a.line is not None and b.line is not None:
        if a.line == b.line and (overlap_coeff >= 0.6 or jaccard >= 0.5):
            return True
        return abs(a.line - b.line) <= 20 and jaccard >= 0.9
    return jaccard >= 0.9


def _finding_quality_key(finding: ReviewFinding) -> tuple[int, int, int, int, int]:
    trace_len = len(finding.evidence_trace.strip())
    detail_len = len(finding.detail.strip())
    return (
        _SEVERITY_RANK[finding.severity],
        1 if trace_len > 0 else 0,
        1 if finding.line is not None else 0,
        trace_len,
        detail_len,
    )


def _merge_two_findings(existing: ReviewFinding, incoming: ReviewFinding) -> ReviewFinding:
    """Merge duplicate findings keeping title, detail, evidence_trace, and line paired."""
    if _finding_quality_key(incoming) > _finding_quality_key(existing):
        winner, loser = incoming, existing
    else:
        winner, loser = existing, incoming

    evidence_trace = winner.evidence_trace.strip() or loser.evidence_trace.strip()
    detail = winner.detail.strip() or loser.detail.strip()
    line = winner.line if winner.line is not None else loser.line
    spec_clause = winner.spec_clause
    if loser.spec_clause and (spec_clause is None or len(loser.spec_clause) > len(spec_clause)):
        spec_clause = loser.spec_clause
    origin_finding_id = winner.origin_finding_id or loser.origin_finding_id

    return winner.model_copy(
        update={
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
        # Match each previous shard finding at most once in this shard.
        available = dict(enumerate(merged))
        for finding in result.findings:
            matched_idx: int | None = None
            for idx, existing in available.items():
                if _findings_are_duplicates(existing, finding):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                merged[matched_idx] = _merge_two_findings(available.pop(matched_idx), finding)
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
    """Deterministically apply Skeptic Verifier verdicts with fail-safe preservation."""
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
    """Downgrade an in-scope blocking finding lacking evidence without mislabeling out-of-scope."""
    return finding.model_copy(
        update={
            "severity": FindingSeverity.MINOR,
            "original_severity": finding.original_severity or finding.severity,
            "disposition": FindingDisposition.ACTIVE,
            "disposition_reason": _MISSING_EVIDENCE_REASON,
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


def _paths_consistent(path_a: str | None, path_b: str | None) -> bool:
    norm_a = (_normalize_rel_path(path_a) or "").lower()
    norm_b = (_normalize_rel_path(path_b) or "").lower()
    if not norm_a or not norm_b:
        return True
    return norm_a == norm_b


def _find_fuzzy_ledger_match(
    finding: ReviewFinding,
    blocking_ledger: Sequence[ReviewFinding],
) -> ReviewFinding | None:
    """Match a reworded blocking finding to a ledger finding on the same file via token overlap."""
    norm_path = (_normalize_rel_path(finding.file_path) or "").lower()
    if not norm_path:
        return None

    best_item: ReviewFinding | None = None
    best_score: tuple[float, float, int] | None = None
    for item in blocking_ledger:
        item_path = (_normalize_rel_path(item.file_path) or "").lower()
        if item_path != norm_path:
            continue
        shared, overlap_coeff, jaccard = _title_overlap_metrics(finding.title, item.title)
        if shared == 0:
            continue
        line_close = (
            finding.line is not None
            and item.line is not None
            and abs(finding.line - item.line) <= 15
        )
        matched = (
            overlap_coeff >= 0.5 or jaccard >= 0.35 or shared >= 2 or (line_close and shared >= 1)
        )
        if not matched:
            continue
        score = (overlap_coeff, jaccard, shared)
        if best_score is None or score > best_score:
            best_score = score
            best_item = item
    return best_item


def enforce_frozen_delta_scope(
    findings: list[ReviewFinding],
    *,
    ledger: list[ReviewFinding],
    delta_changed_files: list[str],
    require_evidence_trace: bool = False,
) -> list[ReviewFinding]:
    """Enforce deterministic frozen-delta scope rules on Round >= 1 review findings.

    Keeps a blocking finding (`blocker`/`major`) blocking ONLY when:
    1. Its `origin_finding_id` matches a ledger finding ID with consistent `file_path`, OR
       its normalized fingerprint matches an unresolved ledger finding, OR it matches a ledger
       finding on the same file via fuzzy token-overlap similarity (attaching `origin_finding_id`);
    2. Its `file_path` is in `delta_changed_files`; OR
    3. Its `file_path` is `None` and the frozen ledger contains an unresolved fileless
       blocking finding.

    All other blocking findings are deterministically downgraded to `FindingSeverity.MINOR`
    with `original_severity` preserved and `disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE`.
    """
    blocking_ledger = [item for item in ledger if item.severity.blocks_merge]
    ledger_by_id: dict[str, ReviewFinding] = {}
    ledger_fp_to_id: dict[str, str] = {}
    has_fileless_ledger = False
    for item in blocking_ledger:
        ledger_by_id[item.id] = item
        if item.origin_finding_id:
            ledger_by_id.setdefault(item.origin_finding_id, item)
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
        origin_target = (
            ledger_by_id.get(finding.origin_finding_id) if finding.origin_finding_id else None
        )
        matched_by_verified_id = origin_target is not None and _paths_consistent(
            origin_target.file_path, finding.file_path
        )

        matched_ledger_id: str | None = None
        if not matched_by_verified_id:
            matched_ledger_id = ledger_fp_to_id.get(normalize_finding_fingerprint(finding))
            if matched_ledger_id is None:
                fuzzy_hit = _find_fuzzy_ledger_match(finding, blocking_ledger)
                if fuzzy_hit is not None:
                    matched_ledger_id = fuzzy_hit.id

        in_delta = norm_path is not None and norm_path in delta_files
        fileless_allowed = norm_path is None and has_fileless_ledger

        candidate = finding
        if not matched_by_verified_id and matched_ledger_id is not None:
            candidate = candidate.model_copy(update={"origin_finding_id": matched_ledger_id})

        in_scope = (
            matched_by_verified_id
            or (matched_ledger_id is not None)
            or in_delta
            or fileless_allowed
        )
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


def _matches_origin_id(earlier: ReviewFinding, later: ReviewFinding) -> bool:
    later_origin = (later.origin_finding_id or "").strip()
    if not later_origin:
        return False
    if not _paths_consistent(earlier.file_path, later.file_path):
        return False
    if later_origin == earlier.id:
        return True
    earlier_origin = (earlier.origin_finding_id or "").strip()
    return bool(earlier_origin and earlier_origin == later_origin)


def _compute_delta_similarity(earlier: ReviewFinding, later: ReviewFinding) -> float:
    path_a = (_normalize_rel_path(earlier.file_path) or "").lower()
    path_b = (_normalize_rel_path(later.file_path) or "").lower()
    both_have_path = bool(path_a and path_b)
    same_path = path_a == path_b
    if both_have_path and not same_path:
        return 0.0

    same_category = earlier.category.strip().lower() == later.category.strip().lower()
    title_a = " ".join(earlier.title.strip().lower().split())
    title_b = " ".join(later.title.strip().lower().split())
    if title_a and title_a == title_b:
        if same_path and same_category:
            return 0.98
        if same_path:
            return 0.90
        return 0.75 if same_category else 0.0

    shared, overlap_coeff, jaccard = _title_overlap_metrics(earlier.title, later.title)
    if shared == 0:
        return 0.0

    if same_path and both_have_path:
        if same_category:
            if shared >= 2 or overlap_coeff >= 0.4 or jaccard >= 0.3:
                return 0.5 + 0.4 * max(overlap_coeff, jaccard)
            if (
                earlier.line is not None
                and later.line is not None
                and abs(earlier.line - later.line) <= 15
            ):
                return 0.55
            return 0.0
        # Cross-category fallback requires stronger overlap on the same file
        if overlap_coeff >= 0.6 or jaccard >= 0.5:
            return 0.45 + 0.35 * max(overlap_coeff, jaccard)
        return 0.0

    # Fileless findings require same category and stronger title overlap
    if same_category and shared >= 2 and jaccard >= 0.5:
        return 0.45 + 0.3 * jaccard
    return 0.0


def annotate_finding_deltas(
    findings_by_round: Mapping[int, Sequence[ReviewFinding]],
) -> dict[int, list[ReviewFinding]]:
    """Compute authoritative `FindingDelta` and `previous_severity` across review rounds.

    - Filtered findings (`DOWNGRADED_OUT_OF_SCOPE`, `REFUTED_BY_VERIFIER`) remain unannotated
      (`delta=None`, `previous_severity=None`) and are excluded from cross-round matching.
    - Pass 1 performs monotonic 1-to-1 matching on verified `origin_finding_id` (most recent
      earlier round first, deduplicating claimed `prev` IDs).
    - Pass 2 performs deterministic greedy 1-to-1 fallback matching using Unicode/CJK-safe
      title tokenization, normalized file paths, and line proximity.
    - Severity comparison compares each finding ONLY against its immediate matched ancestor
      (`prev_match.severity`) so 3-round downgrade-then-escalate transitions report accurate
      per-round deltas (`OPEN` -> `RECURRED` -> `ESCALATED` with exact `previous_severity`).
    """
    if not findings_by_round:
        return {}

    all_rounds = sorted(findings_by_round.keys())
    active_by_round: dict[int, list[ReviewFinding]] = {}
    for round_num in all_rounds:
        active_by_round[round_num] = [
            item
            for item in findings_by_round[round_num]
            if item.disposition not in _FILTERED_DISPOSITIONS
        ]

    prev_match_by_id: dict[str, ReviewFinding] = {}
    next_match_by_id: dict[str, ReviewFinding] = {}

    for idx in range(1, len(all_rounds)):
        curr_round = all_rounds[idx]
        curr_findings = active_by_round[curr_round]
        if not curr_findings:
            continue

        earlier_rounds = list(reversed(all_rounds[:idx]))
        used_prev_ids: set[str] = set()

        # Pass 1: monotonic 1-to-1 exact origin_finding_id matching (most recent round first)
        for curr in curr_findings:
            matched: ReviewFinding | None = None
            for prev_round in earlier_rounds:
                for prev in active_by_round[prev_round]:
                    if prev.id in used_prev_ids or prev.id in next_match_by_id:
                        continue
                    if _matches_origin_id(prev, curr):
                        matched = prev
                        break
                if matched is not None:
                    break
            if matched is not None:
                prev_match_by_id[curr.id] = matched
                used_prev_ids.add(matched.id)
                next_match_by_id.setdefault(matched.id, curr)

        # Pass 2: deterministic 1-to-1 Unicode-safe similarity fallback
        candidates: list[tuple[float, int, int, int, ReviewFinding, ReviewFinding]] = []
        for curr_idx, curr in enumerate(curr_findings):
            if curr.id in prev_match_by_id:
                continue
            for r_dist, prev_round in enumerate(earlier_rounds):
                for prev_idx, prev in enumerate(active_by_round[prev_round]):
                    if prev.id in used_prev_ids or prev.id in next_match_by_id:
                        continue
                    score = _compute_delta_similarity(prev, curr)
                    if score > 0.0:
                        candidates.append((-score, r_dist, prev_idx, curr_idx, prev, curr))

        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        for _neg_score, _r_dist, _prev_idx, _curr_idx, prev, curr in candidates:
            if (
                curr.id in prev_match_by_id
                or prev.id in used_prev_ids
                or prev.id in next_match_by_id
            ):
                continue
            prev_match_by_id[curr.id] = prev
            used_prev_ids.add(prev.id)
            next_match_by_id.setdefault(prev.id, curr)

    annotated: dict[int, list[ReviewFinding]] = {}
    for round_num in all_rounds:
        has_subsequent_round = any(r > round_num for r in all_rounds)
        round_out: list[ReviewFinding] = []
        for finding in findings_by_round[round_num]:
            if finding.disposition in _FILTERED_DISPOSITIONS:
                round_out.append(
                    finding.model_copy(update={"delta": None, "previous_severity": None})
                )
                continue

            prev_match = prev_match_by_id.get(finding.id)
            next_match = next_match_by_id.get(finding.id)
            prev_severity = prev_match.severity if prev_match is not None else None

            if has_subsequent_round and next_match is None:
                delta = FindingDelta.FIXED
            elif prev_match is not None:
                if _SEVERITY_RANK[finding.severity] > _SEVERITY_RANK[prev_match.severity]:
                    delta = FindingDelta.ESCALATED
                else:
                    delta = FindingDelta.RECURRED
            elif round_num > all_rounds[0]:
                delta = FindingDelta.NEW
            else:
                delta = FindingDelta.OPEN

            round_out.append(
                finding.model_copy(update={"delta": delta, "previous_severity": prev_severity})
            )
        annotated[round_num] = round_out

    return annotated


def evaluate_convergence_progress(
    round_blocking_counts: list[int],
    round_fingerprints: list[set[str]],
    *,
    max_stagnant_rounds: int = 1,
) -> tuple[bool, str]:
    """Evaluate monotonic convergence and oscillation across review rounds."""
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


def _acquire_semaphore_cancellable(
    semaphore: threading.Semaphore,
    stop_event: threading.Event | None,
    *,
    poll_interval: float = _SEMAPHORE_POLL_SEC,
) -> None:
    """Acquire `semaphore` with bounded polling so `stop_event` cancels without deadlocking."""
    while True:
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("Independent review cancelled")
        if semaphore.acquire(timeout=poll_interval):
            if stop_event is not None and stop_event.is_set():
                semaphore.release()
                raise RuntimeError("Independent review cancelled")
            return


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
        # Default Skeptic Verifier to `off` (opt-in) when no explicit ReviewPolicyConfig is given
        self.policy = policy or ReviewPolicyConfig(skeptic_verifier_mode="off")
        self.review_timeout_sec = review_timeout_sec
        self.agent_call_semaphore = agent_call_semaphore

    def _invoke_review(
        self,
        runner: AgentRunner,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Invoke `runner.run_review` bounded by `agent_call_semaphore` when configured."""
        sub_stop = resolve_subprocess_stop_event(stop_event)
        accepts_stop = False
        if sub_stop is not None:
            try:
                sig = inspect.signature(runner.run_review)
                accepts_stop = "stop_event" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_stop = False

        def _call() -> ReviewResult:
            if sub_stop is not None and sub_stop.is_set():
                raise RuntimeError("Independent review cancelled")
            if accepts_stop:
                return runner.run_review(request, stop_event=sub_stop)
            return runner.run_review(request)

        # Release the shared agent slot while this individual call backs off.
        wait_event = sub_stop if sub_stop is not None else threading.Event()
        delays = iter(_REVIEW_RETRY_DELAYS)
        while True:
            try:
                if self.agent_call_semaphore is None:
                    return _call()
                _acquire_semaphore_cancellable(self.agent_call_semaphore, sub_stop)
                try:
                    return _call()
                finally:
                    self.agent_call_semaphore.release()
            except TransientRunnerError:
                delay = next(delays, None)
                if delay is None:
                    raise
                if wait_event.is_set() or wait_event.wait(delay):
                    raise RuntimeError("Independent review cancelled") from None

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
        stop_event: threading.Event | None = None,
        stage: str = "dispatch",
        council_plan: CouncilExecutionPlan | None = None,
        council_runner_resolver: Callable[[int, ResolvedCouncilMember], AgentRunner] | None = None,
        on_council_completed: Callable[[CouncilExecutionResult], None] | None = None,
    ) -> ReviewResult:
        """Execute a strictly 0-Lessons review round with read-only worktree verification."""
        from forgecruise.council import (
            CouncilExecutionResult,
            CouncilIncompleteError,
            build_engine_seat_spec,
            compute_engine_council_verdict,
            execute_council_seats,
        )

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

        use_blocking_council = (
            stage == "converge"
            and council_plan is not None
            and council_plan.is_active
            and council_plan.effective_mode == "blocking"
            and review_mode == ReviewMode.FULL
        )

        shards: list[DiffShard] = []
        if (
            not use_blocking_council
            and review_mode == ReviewMode.FULL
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
        council_result: CouncilExecutionResult | None = None
        try:
            if use_blocking_council:
                assert council_plan is not None and council_plan.trigger is not None
                trigger_reason = council_plan.trigger
                seat_runner_fn = council_runner_resolver or (lambda _idx, _member: self.runner)
                council_result = execute_council_seats(
                    plan=council_plan,
                    run_id=run_id,
                    round_num=round_num,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    diff_text=diff_text,
                    changed_files=changed_files,
                    timeout_sec=effective_review_timeout,
                    build_seat_spec_fn=lambda charter, member: build_engine_seat_spec(
                        spec,
                        charter,
                        trigger=trigger_reason,
                        member_model=member.model,
                        member_effort=member.effort,
                    ),
                    runner_for_member_fn=seat_runner_fn,
                    invoke_fn=self._invoke_review,
                    stop_event=stop_event,
                )
                raw_result = council_result.merged_result
            elif shards:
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
                        model=spec.review_model,
                        effort=spec.review_effort,
                    )
                    for shard in shards
                ]
                max_workers = max(1, min(len(shard_requests), active_policy.max_parallel_shards))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    cancel = threading.Event()
                    shared_stop = combine_stop_events(
                        cancel, resolve_subprocess_stop_event(stop_event)
                    )
                    futures = [
                        executor.submit(
                            self._invoke_review, self.runner, req, stop_event=shared_stop
                        )
                        for req in shard_requests
                    ]
                    try:
                        for completed in as_completed(futures):
                            completed.result()
                    except BaseException:
                        cancel.set()
                        for sibling in futures:
                            sibling.cancel()
                        raise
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
                    model=spec.review_model,
                    effort=spec.review_effort,
                )
                raw_result = self._invoke_review(self.runner, request, stop_event=stop_event)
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
        if use_blocking_council and council_result is not None and not council_result.complete:
            if on_council_completed is not None:
                on_council_completed(council_result)
            raise CouncilIncompleteError(
                council_result.error_summary,
                execution_result=council_result,
            )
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
            # Supply exact full-PR diff slice for each candidate finding's file(s)
            skeptic_diff, skeptic_files = extract_diff_slice_for_findings(
                diff_text,
                skeptic_candidates,
                fallback_changed_files=changed_files,
            )
            skeptic_model = (
                active_policy.skeptic_verifier_model
                if active_policy.skeptic_verifier_model is not None
                else (None if self.skeptic_verifier_runner is not None else spec.review_model)
            )
            skeptic_effort = (
                active_policy.skeptic_verifier_effort
                if active_policy.skeptic_verifier_effort is not None
                else (None if self.skeptic_verifier_runner is not None else spec.review_effort)
            )
            skeptic_request = ReviewRequest(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=skeptic_diff,
                changed_files=skeptic_files,
                review_mode=ReviewMode.SKEPTIC_VERIFY,
                prev_head_sha=prev_head_sha if use_delta else None,
                delta_diff_text="",
                delta_changed_files=[],
                prior_findings=skeptic_candidates,
                timeout_sec=effective_review_timeout,
                model=skeptic_model,
                effort=skeptic_effort,
            )
            skeptic_before = self.sandbox.snapshot_worktree_state(worktree_path)
            skeptic_exc: Exception | None = None
            skeptic_result: ReviewResult | None = None
            try:
                skeptic_result = self._invoke_review(
                    verifier_runner, skeptic_request, stop_event=stop_event
                )
            except Exception as exc:
                skeptic_exc = exc

            skeptic_after = self.sandbox.snapshot_worktree_state(worktree_path)
            if skeptic_after != skeptic_before:
                raise ReadOnlyReviewViolationError(
                    f"Skeptic Verifier mutated read-only worktree during round {round_num} "
                    f"(snapshot {skeptic_before[:12]} -> {skeptic_after[:12]})."
                ) from skeptic_exc

            immediate = resolve_subprocess_stop_event(stop_event)
            if immediate is not None and immediate.is_set():
                raise RuntimeError("Skeptic review cancelled") from skeptic_exc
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

        final_result = raw_result.model_copy(
            update={
                "findings": final_findings,
                "verdicts": skeptic_verdicts,
                "duration_ms": total_duration_ms,
                "output_log": "\n\n".join(log_parts),
            }
        )

        downgraded_oos = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        )
        downgraded_missing_evidence = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.ACTIVE
            and item.original_severity is not None
            and item.disposition_reason == _MISSING_EVIDENCE_REASON
        )
        refuted_count = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        downgraded_by_verifier = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.ACTIVE
            and item.original_severity is not None
            and item.disposition_reason != _MISSING_EVIDENCE_REASON
            and _SEVERITY_RANK[item.severity] < _SEVERITY_RANK[item.original_severity]
        )

        notes: list[str] = []
        if downgraded_oos > 0:
            notes.append(f"{downgraded_oos} out-of-scope finding(s) downgraded")
        if downgraded_missing_evidence > 0:
            notes.append(
                f"{downgraded_missing_evidence} finding(s) downgraded for missing evidence"
            )
        if refuted_count > 0:
            notes.append(f"{refuted_count} finding(s) refuted by Skeptic Verifier")
        if downgraded_by_verifier > 0:
            notes.append(f"{downgraded_by_verifier} finding(s) downgraded by Skeptic Verifier")

        if notes:
            note_text = "; ".join(notes)
            if final_result.passed and not raw_result.passed:
                label = "Delta verification" if use_delta else "Independent review"
                summary = (
                    f"{label} passed ({note_text}). Original reviewer note: {raw_result.summary}"
                )
            else:
                summary = f"{raw_result.summary} [{note_text}]"
            final_result = final_result.model_copy(update={"summary": summary})

        if use_blocking_council and council_result is not None and on_council_completed is not None:
            final_verdict = compute_engine_council_verdict(
                complete=True,
                findings=final_result.findings,
            )
            on_council_completed(
                CouncilExecutionResult(
                    plan=council_result.plan,
                    seat_results=council_result.seat_results,
                    findings=list(final_result.findings),
                    merged_result=final_result,
                    verdict=final_verdict,
                    complete=True,
                    duration_ms=final_result.duration_ms,
                    error_summary="",
                )
            )

        return final_result
