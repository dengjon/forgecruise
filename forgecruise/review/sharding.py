"""Unified diff splitting, module-affinity sharding, and finding deduplication."""

from __future__ import annotations

import re
from collections import defaultdict

from forgecruise.models import DiffShard, FindingSeverity, ReviewFinding, ReviewResult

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


def normalize_finding_fingerprint(finding: ReviewFinding) -> str:
    """Build a canonical fingerprint over normalized `(file_path, category, title_tokens)`."""
    norm_path = (_normalize_rel_path(finding.file_path) or "").lower()
    norm_category = finding.category.strip().lower()
    tokens = sorted({tok.lower() for tok in _TITLE_TOKEN_RE.findall(finding.title)})
    title_key = " ".join(tokens) if tokens else finding.title.strip().lower()
    return f"{norm_path}|{norm_category}|{title_key}"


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
