"""Control-plane convergent review orchestration, sharding, skeptic filter, and delta tracking."""

from __future__ import annotations

import inspect
import re
import threading
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING

from forgecruise.config import BoundaryPolicyConfig, ReviewPolicyConfig
from forgecruise.models import (
    AllowedPathsMode,
    ChangedFileStatus,
    CodeAnchor,
    DiffManifestEntry,
    DiffShard,
    EffectiveRunnerIdentity,
    FileChangeKind,
    FindingDelta,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    LedgerResolutionVerdict,
    PathBoundaryCheck,
    ReasoningEffort,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    SkepticExecutionSummary,
    SpecContract,
    TestIntegrityMode,
)
from forgecruise.ports import AgentRunner, WorkspaceSandbox
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import (
    RunnerExecutionError,
    TransientRunnerError,
    truncate_utf8_bytes,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.workspace import (
    combine_stop_events,
    match_repo_path_rule,
    resolve_subprocess_stop_event,
)

if TYPE_CHECKING:
    from forgecruise.council import (
        BoundCouncilTarget,
        CouncilExecutionPlan,
        CouncilExecutionResult,
        ResolvedCouncilMember,
    )
    from forgecruise.engine._helpers import RunnerRelation

_SEMAPHORE_POLL_SEC = 0.05
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_HSPACE_RE = re.compile(r"[ \t]+")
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
_DETERMINISTIC_GROUNDING_FAILURE_PREFIX = "Deterministic anchor grounding failed: "
_DETERMINISTIC_GROUNDING_WARNING_PREFIX = "Deterministic anchor grounding warning: "
_MAX_UNTOUCHED_CONTEXT_BYTES = 16 * 1024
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
    cleaned = unicodedata.normalize("NFC", path.strip()).replace("\\", "/")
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


def _split_lf_lines(text: str) -> list[str]:
    """Split `text` strictly on LF (`\\n`), preserving trailing `\\n` on each line.

    Unlike `str.splitlines(keepends=True)`, never splits on `\\r`, `\\x0b`, `\\x0c`,
    `\\x85`, `\\u2028`, or `\\u2029`, preventing diff-header or hunk-header smuggling.
    """
    if not text:
        return []
    parts = text.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def split_unified_diff_by_file(diff_text: str) -> list[tuple[str, str]]:
    """Split a multi-file unified diff on `diff --git` boundaries preserving all headers."""
    if not diff_text or not diff_text.strip():
        return []

    lines = _split_lf_lines(diff_text)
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


def _head_matches_worktree(
    sandbox: WorkspaceSandbox | None,
    worktree_path: Path | None,
    head_sha: str | None,
) -> bool:
    """Return True when `head_sha` matches `worktree_path`'s checked-out `HEAD`."""
    if not head_sha or worktree_path is None or not worktree_path.is_dir():
        return False
    if sandbox is None:
        return True
    get_head = getattr(sandbox, "get_head_sha", None)
    if not callable(get_head):
        return False
    try:
        current_head = get_head(worktree_path)
    except Exception:
        return False
    return isinstance(current_head, str) and current_head.strip() == head_sha.strip()


def _read_worktree_file_lines(
    worktree_path: Path | None,
    norm_path: str,
) -> tuple[list[str] | None, bool]:
    """Read UTF-8 lines of `norm_path` from live `worktree_path` with symlink containment."""
    if worktree_path is None or not worktree_path.is_dir():
        return None, False
    if (
        not norm_path
        or norm_path == "."
        or "\x00" in norm_path
        or norm_path.startswith("/")
        or norm_path.endswith("/")
        or ".." in Path(norm_path).parts
    ):
        return None, True
    try:
        root_resolved = worktree_path.resolve()
        candidate = (worktree_path / norm_path).resolve()
        if not candidate.is_relative_to(root_resolved):
            return None, True
        rel_parts = candidate.relative_to(root_resolved).parts
        if not rel_parts or rel_parts[0].casefold() == ".git":
            return None, True
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace").splitlines(), True
        if (worktree_path / ".git").exists():
            return None, True
    except (OSError, RuntimeError):
        return None, False
    return None, False


def _read_candidate_file_lines(
    sandbox: WorkspaceSandbox | None,
    worktree_path: Path | None,
    ref: str | None,
    norm_path: str,
    *,
    prefer_worktree: bool = False,
) -> tuple[list[str] | None, bool]:
    """Read pinned or worktree lines for `norm_path`.

    When `prefer_worktree=True` (working-tree review at checked-out `HEAD`), consults
    `worktree_path / norm_path` before pinned Git blobs so newly staged files and
    uncommitted working-tree edits are grounded accurately.

    Returns `(lines, verifiable)` where `verifiable=False` signals that neither a pinned Git
    reader nor a populated worktree is available (e.g., synthetic unit-test mocks).
    """
    wt_verifiable = False
    if prefer_worktree and worktree_path is not None:
        wt_lines, wt_verifiable = _read_worktree_file_lines(worktree_path, norm_path)
        if wt_lines is not None:
            return wt_lines, True

    if sandbox is not None and worktree_path is not None and ref:
        reader = getattr(sandbox, "read_pinned_file_lines", None)
        if callable(reader):
            raw = reader(worktree_path, ref, norm_path)
            if raw is None:
                return None, True
            if isinstance(raw, list) and all(isinstance(line, str) for line in raw):
                return raw, True
            return None, wt_verifiable

    if prefer_worktree:
        return None, wt_verifiable
    return _read_worktree_file_lines(worktree_path, norm_path)


def _format_untouched_file_context(
    file_path: str,
    lines: Sequence[str],
    *,
    focus_lines: Sequence[int] = (),
    ref_label: str = "head",
    max_bytes: int = _MAX_UNTOUCHED_CONTEXT_BYTES,
) -> str:
    """Format a bounded numbered snippet of an untouched candidate/caller file for Skeptic."""
    total = len(lines)
    if total == 0:
        return f"# Candidate File Context: {file_path} ({ref_label}, 0 lines)\n"

    valid_focus = sorted({ln for ln in focus_lines if 1 <= ln <= total})
    if valid_focus:
        windows = merge_byte_intervals(
            [(max(1, ln - 30), min(total, ln + 30) + 1) for ln in valid_focus]
        )
    else:
        windows = [(1, min(total, 120) + 1)]

    header = f"# Candidate File Context: {file_path} ({ref_label}, {total} lines)\n"
    out_parts = [header]
    used = len(header.encode("utf-8"))
    for start_ln, end_excl in windows:
        marker = f"@@ lines {start_ln}-{end_excl - 1} @@\n"
        marker_b = len(marker.encode("utf-8"))
        if used + marker_b > max_bytes:
            break
        out_parts.append(marker)
        used += marker_b
        for ln in range(start_ln, end_excl):
            entry = f"{ln:>5}: {lines[ln - 1]}\n"
            entry_b = len(entry.encode("utf-8"))
            if used + entry_b > max_bytes:
                out_parts.append("# ... [context truncated]\n")
                return "".join(out_parts)
            out_parts.append(entry)
            used += entry_b
    return "".join(out_parts)


def _scope_boundary_check_for_shard(
    boundary_check: PathBoundaryCheck | None,
    *,
    shard_files: Sequence[str] | None,
    test_integrity_mode: TestIntegrityMode,
    is_subset: bool,
) -> PathBoundaryCheck | None:
    """Propagate shard-scoped signals plus global verification-control/typo/budget signals."""
    if boundary_check is None:
        return None

    verif_controls = (
        []
        if test_integrity_mode == TestIntegrityMode.OFF
        else list(boundary_check.verification_control_files)
    )
    if not is_subset or not shard_files:
        mod_del_tests = (
            []
            if test_integrity_mode == TestIntegrityMode.OFF
            else list(boundary_check.modified_or_deleted_test_files)
        )
        return boundary_check.model_copy(
            update={
                "verification_control_files": verif_controls,
                "modified_or_deleted_test_files": mod_del_tests,
            }
        )

    shard_set = {norm for raw in shard_files if (norm := _normalize_rel_path(raw)) is not None}
    shard_lower = {item.lower() for item in shard_set}

    def _in_shard(path: str) -> bool:
        norm = _normalize_rel_path(path)
        return norm is not None and (norm in shard_set or norm.lower() in shard_lower)

    scoped_mod_del = (
        []
        if test_integrity_mode == TestIntegrityMode.OFF
        else [p for p in boundary_check.modified_or_deleted_test_files if _in_shard(p)]
    )
    scoped_added = [p for p in boundary_check.added_test_files if _in_shard(p)]
    scoped_advisory = [p for p in boundary_check.advisory_outside_allowed if _in_shard(p)]
    scoped_changed = [p for p in boundary_check.changed_files if _in_shard(p)]
    scoped_statuses = [st for st in boundary_check.file_statuses if _in_shard(st.path)]

    return boundary_check.model_copy(
        update={
            "changed_files": scoped_changed or list(shard_files),
            "file_statuses": scoped_statuses,
            "advisory_outside_allowed": scoped_advisory,
            "added_test_files": scoped_added,
            "modified_or_deleted_test_files": scoped_mod_del,
            "verification_control_files": verif_controls,
            # Keep dot_typo_roots and diff_stats global across shards.
            "dot_typo_roots": list(boundary_check.dot_typo_roots),
            "diff_stats": boundary_check.diff_stats,
        }
    )


def _build_delta_boundary_check(
    *,
    spec: SpecContract,
    delta_manifest: Sequence[DiffManifestEntry] | None,
    delta_changed_files: Sequence[str],
    cumulative_boundary: PathBoundaryCheck | None,
    boundary_policy: BoundaryPolicyConfig,
    test_integrity_mode: TestIntegrityMode,
) -> PathBoundaryCheck | None:
    """Build Round >= 1 boundary signals combining `--no-renames -z` delta statuses + globals.

    Crucially classifies tests newly added in Round 0 and modified/deleted in Round 1+ as
    `modified_or_deleted_test_files` for that round's `DELTA_ATTACK` audit.
    """
    if cumulative_boundary is None and not delta_manifest and not delta_changed_files:
        return None

    status_by_path: dict[str, FileChangeKind] = {}
    if delta_manifest:
        for entry in delta_manifest:
            norm = _normalize_rel_path(entry.path)
            if not norm:
                continue
            code = entry.change_kind[:1].upper()
            if code == "A":
                kind = FileChangeKind.ADDED
            elif code == "D":
                kind = FileChangeKind.DELETED
            else:
                kind = FileChangeKind.MODIFIED
            status_by_path[norm] = kind
    for raw in delta_changed_files:
        norm = _normalize_rel_path(raw)
        if norm and norm not in status_by_path:
            status_by_path[norm] = FileChangeKind.MODIFIED

    delta_paths = sorted(status_by_path)
    delta_statuses = [
        ChangedFileStatus(path=path, change_kind=status_by_path[path]) for path in delta_paths
    ]

    verif_controls: set[str] = set()
    mod_del_tests: set[str] = set()
    added_tests: set[str] = set()
    advisory_outside: set[str] = set()

    if test_integrity_mode != TestIntegrityMode.OFF:
        if cumulative_boundary is not None:
            verif_controls.update(cumulative_boundary.verification_control_files)
            delta_set = set(delta_paths)
            for item in cumulative_boundary.modified_or_deleted_test_files:
                norm_item = _normalize_rel_path(item)
                if norm_item and norm_item in delta_set:
                    mod_del_tests.add(norm_item)

        for path, kind in status_by_path.items():
            is_verif = any(
                match_repo_path_rule(path, rule, case_insensitive=True)
                for rule in boundary_policy.verification_control_paths
            )
            if is_verif:
                verif_controls.add(path)
                continue
            is_test = any(
                match_repo_path_rule(path, rule, case_insensitive=True)
                for rule in boundary_policy.test_paths
            )
            if is_test:
                if kind == FileChangeKind.ADDED:
                    added_tests.add(path)
                else:
                    mod_del_tests.add(path)

    if cumulative_boundary is not None:
        delta_set = set(delta_paths)
        for item in cumulative_boundary.advisory_outside_allowed:
            norm_item = _normalize_rel_path(item)
            if norm_item and norm_item in delta_set:
                advisory_outside.add(norm_item)

    if spec.allowed_paths and boundary_policy.allowed_paths_mode == AllowedPathsMode.ADVISORY:
        for path in delta_paths:
            in_allowed = any(match_repo_path_rule(path, rule) for rule in spec.allowed_paths)
            in_auth = any(
                match_repo_path_rule(path, rule) for rule in spec.authorized_protected_paths
            )
            if not (in_allowed or in_auth):
                advisory_outside.add(path)

    base = cumulative_boundary or PathBoundaryCheck(passed=True)
    return base.model_copy(
        update={
            "changed_files": delta_paths or list(base.changed_files),
            "file_statuses": delta_statuses,
            "advisory_outside_allowed": sorted(advisory_outside),
            "added_test_files": sorted(added_tests),
            "modified_or_deleted_test_files": sorted(mod_del_tests),
            "verification_control_files": sorted(verif_controls),
            "dot_typo_roots": list(base.dot_typo_roots),
            "diff_stats": base.diff_stats,
        }
    )


def _extract_skeptic_context_for_findings(
    full_diff_text: str,
    findings: Sequence[ReviewFinding],
    *,
    fallback_changed_files: Sequence[str] = (),
    sandbox: WorkspaceSandbox | None = None,
    worktree_path: Path | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
    prev_head_sha: str | None = None,
    allow_worktree_head: bool | None = None,
    delta_diff_text: str = "",
) -> tuple[str, list[str], set[str]]:
    """Build exact diff + missing-caller context for `findings` and report missing-context IDs.

    Fixes partial-match slice drops: when `findings` spans both diff-included files AND
    untouched caller/consumer files, missing candidate file content is fetched explicitly from
    the pinned tree/worktree. Any candidate whose required file context cannot be located is
    returned in `missing_context_finding_ids` so Skeptic is forbidden from refuting it.
    """
    if not findings:
        return full_diff_text, list(fallback_changed_files), set()

    use_worktree_head = (
        allow_worktree_head
        if allow_worktree_head is not None
        else _head_matches_worktree(sandbox, worktree_path, head_sha)
    )

    file_diffs = split_unified_diff_by_file(full_diff_text) if full_diff_text.strip() else []
    diff_by_norm: dict[str, tuple[str, str]] = {}
    diff_by_lower: dict[str, tuple[str, str]] = {}
    for file_path, chunk_text in file_diffs:
        norm = _normalize_rel_path(file_path)
        if norm is None:
            continue
        if norm in diff_by_norm:
            prev_path, prev_chunk = diff_by_norm[norm]
            combined = (prev_path, prev_chunk + chunk_text)
            diff_by_norm[norm] = combined
            diff_by_lower[norm.lower()] = combined
        else:
            diff_by_norm[norm] = (norm, chunk_text)
            diff_by_lower[norm.lower()] = (norm, chunk_text)

    if delta_diff_text.strip():
        delta_by_norm: dict[str, str] = {}
        for file_path, chunk_text in split_unified_diff_by_file(delta_diff_text):
            norm = _normalize_rel_path(file_path)
            if norm is None:
                continue
            delta_by_norm[norm] = delta_by_norm.get(norm, "") + chunk_text
        ref_range = (
            f"{prev_head_sha[:8]}..{head_sha[:8]}"
            if prev_head_sha and head_sha
            else "prev_head_sha..head_sha"
        )
        for norm, delta_chunk in delta_by_norm.items():
            labeled_delta = f"\n# Incremental Delta Diff ({ref_range}): {norm}\n{delta_chunk}"
            if norm in diff_by_norm:
                prev_path, prev_chunk = diff_by_norm[norm]
                combined = (prev_path, prev_chunk + labeled_delta)
                diff_by_norm[norm] = combined
                diff_by_lower[norm.lower()] = combined
            else:
                entry = (norm, labeled_delta.lstrip("\n"))
                diff_by_norm[norm] = entry
                diff_by_lower[norm.lower()] = entry

    # Collect per-finding referenced paths and focus line numbers.
    finding_paths: dict[str, list[str]] = {}
    focus_by_path: dict[str, list[int]] = defaultdict(list)
    ordered_target_paths: list[str] = []
    has_fileless = False

    for item in findings:
        refs: list[str] = []
        primary_norm = _normalize_rel_path(item.file_path)
        if primary_norm is not None:
            refs.append(primary_norm)
            if item.line is not None:
                focus_by_path[primary_norm].append(item.line)
        for anchor in (item.changed_anchor, item.impact_anchor):
            if anchor is not None:
                a_norm = _normalize_rel_path(anchor.file_path)
                if a_norm is not None:
                    if a_norm not in refs:
                        refs.append(a_norm)
                    focus_by_path[a_norm].append(anchor.start_line)
                    focus_by_path[a_norm].append(anchor.end_line)
        finding_paths[item.id] = refs
        if not refs:
            has_fileless = True
        for ref_path in refs:
            if ref_path not in ordered_target_paths:
                ordered_target_paths.append(ref_path)

    matched_chunks: list[str] = []
    matched_files: list[str] = []
    seen_matched: set[str] = set()
    available_paths: set[str] = set()
    missing_paths: set[str] = set()

    if has_fileless and full_diff_text.strip():
        matched_chunks.append(full_diff_text)
        if delta_diff_text.strip():
            ref_range = (
                f"{prev_head_sha[:8]}..{head_sha[:8]}"
                if prev_head_sha and head_sha
                else "prev_head_sha..head_sha"
            )
            matched_chunks.append(f"\n# Incremental Delta Diff ({ref_range})\n{delta_diff_text}")
        for fb in fallback_changed_files:
            norm_fb = _normalize_rel_path(fb)
            if norm_fb and norm_fb not in seen_matched:
                seen_matched.add(norm_fb)
                matched_files.append(norm_fb)
        for norm_d in diff_by_norm:
            available_paths.add(norm_d)
            if norm_d not in seen_matched:
                seen_matched.add(norm_d)
                matched_files.append(norm_d)

    for target in ordered_target_paths:
        hit = diff_by_norm.get(target) or diff_by_lower.get(target.lower())
        if hit is not None:
            hit_path, hit_chunk = hit
            available_paths.add(target)
            if hit_path not in seen_matched:
                seen_matched.add(hit_path)
                matched_files.append(hit_path)
                if not (has_fileless and full_diff_text.strip()):
                    matched_chunks.append(hit_chunk)
            continue

        # Target path not in full_diff_text: fetch pinned/worktree context explicitly.
        fetched_lines: list[str] | None = None
        ref_used = "head"
        for idx, (cand_ref, label) in enumerate(
            (
                (head_sha, f"head:{head_sha[:8]}" if head_sha else "head"),
                (prev_head_sha, f"prev:{prev_head_sha[:8]}" if prev_head_sha else "prev"),
                (base_sha, f"base:{base_sha[:8]}" if base_sha else "base"),
            )
        ):
            if cand_ref is None and label != "head":
                continue
            lines, _verifiable = _read_candidate_file_lines(
                sandbox,
                worktree_path,
                cand_ref,
                target,
                prefer_worktree=use_worktree_head and idx == 0,
            )
            if lines is not None:
                fetched_lines = lines
                ref_used = label
                break

        if fetched_lines is not None:
            available_paths.add(target)
            if target not in seen_matched:
                seen_matched.add(target)
                matched_files.append(target)
            matched_chunks.append(
                _format_untouched_file_context(
                    target,
                    fetched_lines,
                    focus_lines=focus_by_path.get(target, ()),
                    ref_label=ref_used,
                )
            )
        else:
            missing_paths.add(target)

    missing_context_finding_ids: set[str] = set()
    for item in findings:
        refs = finding_paths.get(item.id, [])
        if not refs:
            if not full_diff_text.strip():
                missing_context_finding_ids.add(item.id)
            continue
        if any(ref in missing_paths for ref in refs):
            missing_context_finding_ids.add(item.id)

    if not matched_chunks:
        return full_diff_text, list(fallback_changed_files), missing_context_finding_ids
    return "".join(matched_chunks), matched_files, missing_context_finding_ids


def extract_diff_slice_for_findings(
    full_diff_text: str,
    findings: Sequence[ReviewFinding],
    *,
    fallback_changed_files: Sequence[str] = (),
    sandbox: WorkspaceSandbox | None = None,
    worktree_path: Path | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
    prev_head_sha: str | None = None,
    delta_diff_text: str = "",
) -> tuple[str, list[str]]:
    """Extract full-PR diff chunks + missing caller/candidate file context for `findings`."""
    sliced_diff, sliced_files, _missing = _extract_skeptic_context_for_findings(
        full_diff_text,
        findings,
        fallback_changed_files=fallback_changed_files,
        sandbox=sandbox,
        worktree_path=worktree_path,
        head_sha=head_sha,
        base_sha=base_sha,
        prev_head_sha=prev_head_sha,
        delta_diff_text=delta_diff_text,
    )
    return sliced_diff, sliced_files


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


class DiffRiskTier(IntEnum):
    """Risk-prioritized review tiers (Tier 1 mandatory -> Tier 4 summarized noise)."""

    TIER1_MANDATORY = 1
    TIER2_TESTS = 2
    TIER3_DOCS = 3
    TIER4_NOISE = 4


_TIER4_LOCKFILE_BASENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "uv.lock",
        "cargo.lock",
        "npm-shrinkwrap.json",
        "pipfile.lock",
        "gemfile.lock",
        "composer.lock",
    }
)
_TIER1_CONTROL_BASENAMES: frozenset[str] = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        ".pytest.ini",
        "tox.ini",
        "noxfile.py",
        "setup.cfg",
        "setup.py",
        "pyproject.toml",
        "package.json",
        "cargo.toml",
        "go.mod",
        "makefile",
        "gnumakefile",
        "justfile",
        "taskfile.yml",
        "taskfile.yaml",
        "cmakelists.txt",
        "dockerfile",
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        ".mypy.ini",
        "schema.d.ts",
        ".gitlab-ci.yml",
    }
)
_TIER1_CONTROL_DIRS: frozenset[str] = frozenset(
    {
        ".github",
        ".circleci",
        ".buildkite",
        ".forgecruise",
        "migrations",
        "alembic",
        "helm",
        "k8s",
        "deploy",
        "infra",
        "terraform",
        "scripts",
        "bin",
    }
)
_TIER1_CONTROL_SUFFIXES: frozenset[str] = frozenset(
    {
        ".sql",
        ".proto",
        ".graphql",
        ".gql",
        ".avsc",
        ".thrift",
        ".tf",
        ".tfvars",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".bat",
        ".cmd",
        ".dockerfile",
    }
)
_TIER3_DOC_BASENAMES: frozenset[str] = frozenset(
    {
        "agents.md",
        "claude.md",
        "security.md",
        "code_of_conduct.md",
    }
)
_TIER3_DOC_PREFIXES: tuple[str, ...] = ("readme", "changelog", "contributing", "license")
_TIER3_DOC_SUFFIXES: frozenset[str] = frozenset({".md", ".mdx", ".rst", ".adoc", ".txt"})
_TIER2_TEST_DIRS: frozenset[str] = frozenset({"tests", "test", "__tests__"})


def _canonical_case_path(path: str) -> str:
    """Normalize repo-relative path to NFC forward-slash form while preserving exact case."""
    cleaned = unicodedata.normalize("NFC", path.strip()).replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    return "/".join(parts)


def _diff_chunk_is_binary(diff_chunk: str) -> bool:
    if not diff_chunk:
        return False
    has_binary_marker = False
    for raw_line in _split_lf_lines(diff_chunk):
        line = raw_line.rstrip("\r\n")
        if line.startswith("@@ "):
            return False
        if (line.startswith("Binary files ") and line.endswith(" differ")) or (
            line == "GIT binary patch"
        ):
            has_binary_marker = True
    return has_binary_marker


def classify_diff_tier(
    path: str,
    *,
    is_binary: bool = False,
    old_mode: str = "",
    new_mode: str = "",
    diff_chunk: str = "",
) -> DiffRiskTier:
    """Deterministically classify a diff path into Risk Tier 1..4."""
    norm = _canonical_case_path(path)
    lower_path = norm.lower()
    parts = [part for part in lower_path.split("/") if part]
    basename = parts[-1] if parts else lower_path
    suffix = Path(basename).suffix.lower()

    # Tier 4: Verified lockfiles, minified bundles, and binary diff summaries.
    if (
        is_binary
        or _diff_chunk_is_binary(diff_chunk)
        or basename in _TIER4_LOCKFILE_BASENAMES
        or basename.endswith(".min.js")
        or basename.endswith(".min.css")
    ):
        return DiffRiskTier.TIER4_NOISE

    # Tier 1 Control-Surface Overrides (must precede Tier 2/3 so `tests/conftest.py`,
    # `vitest.config.*`, `docs/openapi.yaml`, `requirements.txt`, etc. remain mandatory Tier 1).
    is_github_markdown_doc = (
        bool(parts)
        and parts[0] == ".github"
        and suffix in {".md", ".mdx"}
        and old_mode != "100755"
        and new_mode != "100755"
    )
    if not is_github_markdown_doc and (
        basename in _TIER1_CONTROL_BASENAMES
        or basename.startswith(
            (
                "vitest.config.",
                "vite.config.",
                "jest.config.",
                "playwright.config.",
                "eslint.config.",
                ".eslintrc",
                "tsconfig",
                "dockerfile.",
                "docker-compose",
                "compose.",
                "jenkinsfile",
                "requirements",
                "constraints",
            )
        )
        or basename.endswith(".schema.json")
        or (
            ("openapi" in basename or "swagger" in basename)
            and suffix in {".yaml", ".yml", ".json"}
        )
        or suffix in _TIER1_CONTROL_SUFFIXES
        or old_mode == "100755"
        or new_mode == "100755"
        or any(seg in _TIER1_CONTROL_DIRS for seg in parts[:-1])
    ):
        return DiffRiskTier.TIER1_MANDATORY

    # Tier 3: Docs & prose.
    if (
        (parts and parts[0] == "docs")
        or basename in _TIER3_DOC_BASENAMES
        or any(
            basename == prefix
            or basename.startswith(f"{prefix}.")
            or basename.startswith(f"{prefix}_")
            for prefix in _TIER3_DOC_PREFIXES
        )
        or suffix in _TIER3_DOC_SUFFIXES
    ):
        return DiffRiskTier.TIER3_DOCS

    # Tier 2: Ordinary tests.
    if (
        any(seg in _TIER2_TEST_DIRS for seg in parts[:-1])
        or ".test." in basename
        or ".spec." in basename
        or basename.startswith("test_")
        or basename.endswith(("_test.py", "_test.go", "_test.rs"))
    ):
        return DiffRiskTier.TIER2_TESTS

    # Default fail-safe: all production/library code and unknown configs stay mandatory Tier 1.
    return DiffRiskTier.TIER1_MANDATORY


@dataclass(frozen=True)
class _RelativeSpan:
    """Maps emitted UTF-8 bytes in a chunk slice back to canonical source file diff bytes."""

    emitted_start: int
    emitted_end: int
    source_start: int
    source_end: int


@dataclass(frozen=True)
class _SourceSpan:
    """Maps emitted UTF-8 bytes in a shard payload back to a specific source file byte range."""

    file_path: str
    tier: DiffRiskTier
    emitted_start: int
    emitted_end: int
    source_start: int
    source_end: int


@dataclass(frozen=True)
class DiffChunkSlice:
    """Bounded UTF-8 slice of a single file diff carrying exact source byte-interval mappings."""

    file_path: str
    tier: DiffRiskTier
    text: str
    byte_size: int
    spans: tuple[_RelativeSpan, ...]


@dataclass(frozen=True)
class _ParsedDiffChunk:
    primary_path: str
    old_path: str | None
    new_path: str | None
    is_rename: bool
    chunk_text: str
    chunk_count: int = 1


@dataclass(frozen=True)
class PlannedReviewShard:
    """Planned review shard pairing `DiffShard` payload with exact `_SourceSpan` metadata."""

    shard: DiffShard
    spans: tuple[_SourceSpan, ...]
    tiers: tuple[DiffRiskTier, ...]


@dataclass(frozen=True)
class DiffCoverageReport:
    """Exact unique byte-union coverage report computed over canonical UTF-8 byte intervals."""

    diff_coverage_ratio: float | None
    tier1_coverage_ratio: float | None
    truncated_bytes: int
    tier1_truncated_bytes: int
    truncated_files: tuple[str, ...]
    total_eligible_bytes: int
    delivered_eligible_bytes: int
    total_tier1_bytes: int
    delivered_tier1_bytes: int
    omitted_tier1_intervals: tuple[tuple[str, tuple[tuple[int, int], ...]], ...] = ()


@dataclass(frozen=True)
class DiffShardPlan:
    """Complete manifest-reconciled, tier-prioritized sharding plan for one review pass."""

    shards: tuple[PlannedReviewShard, ...]
    eligible_files: Mapping[str, tuple[DiffRiskTier, str, int]]
    tier4_entries: tuple[DiffManifestEntry, ...]
    tier4_header: str
    sharded: bool
    inventory_mismatch_reason: str | None = None


def merge_byte_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent half-open `[start, end)` UTF-8 byte intervals."""
    valid = sorted((s, e) for s, e in intervals if e > s)
    if not valid:
        return []
    merged: list[tuple[int, int]] = [valid[0]]
    for start, end in valid[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def uncovered_byte_intervals(
    total_bytes: int, covered: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return sorted half-open `[start, end)` gaps in `[0, total_bytes)` not yet covered."""
    if total_bytes <= 0:
        return []
    clamped = [(max(0, s), min(total_bytes, e)) for s, e in covered]
    merged = merge_byte_intervals(clamped)
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < total_bytes:
        gaps.append((cursor, total_bytes))
    return gaps


def _split_utf8_safe_segments(
    text: str, max_bytes: int, base_offset: int
) -> list[tuple[str, int, int]]:
    """Split `text` into valid UTF-8 chunks of at most `max_bytes` bytes with exact byte spans."""
    raw = text.encode("utf-8")
    n = len(raw)
    if n == 0:
        return []
    budget = max(1, int(max_bytes))
    segments: list[tuple[str, int, int]] = []
    pos = 0
    while pos < n:
        end = min(n, pos + budget)
        if end < n:
            while end > pos and (raw[end] & 0xC0) == 0x80:
                end -= 1
            if end == pos:
                # Single multi-byte char wider than budget: advance across that whole char.
                end = pos + 1
                while end < n and (raw[end] & 0xC0) == 0x80:
                    end += 1
        seg = raw[pos:end].decode("utf-8")
        segments.append((seg, base_offset + pos, base_offset + end))
        pos = end
    return segments


def _build_chunk_slice_from_parts(
    file_path: str,
    tier: DiffRiskTier,
    parts: Sequence[tuple[str, int, int]],
) -> DiffChunkSlice:
    emitted_parts: list[str] = []
    spans: list[_RelativeSpan] = []
    cursor = 0
    for piece_text, src_start, src_end in parts:
        piece_len = len(piece_text.encode("utf-8"))
        emitted_parts.append(piece_text)
        if piece_len > 0 and src_end > src_start:
            spans.append(
                _RelativeSpan(
                    emitted_start=cursor,
                    emitted_end=cursor + piece_len,
                    source_start=src_start,
                    source_end=src_end,
                )
            )
        cursor += piece_len
    combined = "".join(emitted_parts)
    return DiffChunkSlice(
        file_path=file_path,
        tier=tier,
        text=combined,
        byte_size=cursor,
        spans=tuple(spans),
    )


def split_file_diff_into_bounded_chunks(
    file_path: str,
    chunk_text: str,
    *,
    max_chunk_bytes: int,
    tier: DiffRiskTier = DiffRiskTier.TIER1_MANDATORY,
) -> list[DiffChunkSlice]:
    """Split an oversized file diff at hunk/line-window boundaries (UTF-8-safe fallback).

    Repeats file and hunk headers for readable standalone chunks while recording exact
    canonical source byte intervals so overlapping headers are counted once in coverage union.
    """
    budget = max(1, int(max_chunk_bytes))
    total_bytes = len(chunk_text.encode("utf-8"))
    if total_bytes == 0:
        return []
    if total_bytes <= budget:
        return [
            DiffChunkSlice(
                file_path=file_path,
                tier=tier,
                text=chunk_text,
                byte_size=total_bytes,
                spans=(_RelativeSpan(0, total_bytes, 0, total_bytes),),
            )
        ]

    # Walk lines once to build exact canonical UTF-8 byte spans.
    line_records: list[tuple[str, int, int]] = []
    cursor = 0
    for line in _split_lf_lines(chunk_text):
        blen = len(line.encode("utf-8"))
        line_records.append((line, cursor, cursor + blen))
        cursor += blen

    # Separate file header from hunks (`@@ ` boundaries).
    header_lines: list[tuple[str, int, int]] = []
    hunks: list[tuple[tuple[str, int, int], list[tuple[str, int, int]]]] = []
    current_hunk_hdr: tuple[str, int, int] | None = None
    current_hunk_body: list[tuple[str, int, int]] = []

    for rec in line_records:
        line_text = rec[0]
        if line_text.startswith("@@ "):
            if current_hunk_hdr is not None:
                hunks.append((current_hunk_hdr, current_hunk_body))
            current_hunk_hdr = rec
            current_hunk_body = []
        elif current_hunk_hdr is None:
            header_lines.append(rec)
        else:
            current_hunk_body.append(rec)

    if current_hunk_hdr is not None:
        hunks.append((current_hunk_hdr, current_hunk_body))

    file_hdr_text = "".join(item[0] for item in header_lines)
    file_hdr_bytes = len(file_hdr_text.encode("utf-8"))
    file_hdr_end = header_lines[-1][2] if header_lines else 0
    file_hdr_part: list[tuple[str, int, int]] = (
        [(file_hdr_text, 0, file_hdr_end)] if file_hdr_bytes > 0 else []
    )

    slices: list[DiffChunkSlice] = []

    # Case A: Header-only or hunkless oversized diff -> line windows with UTF-8 fallback.
    if not hunks:
        window: list[tuple[str, int, int]] = []
        window_bytes = 0
        for line_text, s_start, s_end in line_records:
            line_bytes = s_end - s_start
            if line_bytes > budget:
                if window:
                    slices.append(_build_chunk_slice_from_parts(file_path, tier, window))
                    window = []
                    window_bytes = 0
                for seg_text, seg_s, seg_e in _split_utf8_safe_segments(line_text, budget, s_start):
                    slices.append(
                        _build_chunk_slice_from_parts(file_path, tier, [(seg_text, seg_s, seg_e)])
                    )
                continue
            if window and window_bytes + line_bytes > budget:
                slices.append(_build_chunk_slice_from_parts(file_path, tier, window))
                window = []
                window_bytes = 0
            window.append((line_text, s_start, s_end))
            window_bytes += line_bytes
        if window:
            slices.append(_build_chunk_slice_from_parts(file_path, tier, window))
        return slices

    # Case B: File header itself exceeds or equals budget -> raw UTF-8-safe ranges.
    if file_hdr_bytes >= budget:
        for seg_text, seg_s, seg_e in _split_utf8_safe_segments(chunk_text, budget, 0):
            slices.append(
                _build_chunk_slice_from_parts(file_path, tier, [(seg_text, seg_s, seg_e)])
            )
        return slices

    # Case C: Pack whole hunks with repeated file header; split oversized hunks into line windows.
    cur_parts: list[tuple[str, int, int]] = []
    cur_bytes = 0

    def _flush_current() -> None:
        nonlocal cur_parts, cur_bytes
        if cur_parts:
            slices.append(_build_chunk_slice_from_parts(file_path, tier, cur_parts))
            cur_parts = []
            cur_bytes = 0

    for hunk_hdr, body_lines in hunks:
        hunk_records = [hunk_hdr, *body_lines]
        hunk_text = "".join(item[0] for item in hunk_records)
        hunk_start = hunk_records[0][1]
        hunk_end = hunk_records[-1][2]
        hunk_bytes = hunk_end - hunk_start

        if file_hdr_bytes + hunk_bytes <= budget:
            if not cur_parts:
                cur_parts = [*file_hdr_part, (hunk_text, hunk_start, hunk_end)]
                cur_bytes = file_hdr_bytes + hunk_bytes
            elif cur_bytes + hunk_bytes <= budget:
                cur_parts.append((hunk_text, hunk_start, hunk_end))
                cur_bytes += hunk_bytes
            else:
                _flush_current()
                cur_parts = [*file_hdr_part, (hunk_text, hunk_start, hunk_end)]
                cur_bytes = file_hdr_bytes + hunk_bytes
            continue

        # Oversized single hunk: flush any accumulated hunks, then emit bounded line windows.
        _flush_current()
        hunk_hdr_bytes = hunk_hdr[2] - hunk_hdr[1]
        prefix_bytes = file_hdr_bytes + hunk_hdr_bytes
        if prefix_bytes >= budget:
            # Extreme tiny budget or giant hunk header: split raw hunk UTF-8-safely.
            if not slices and file_hdr_part:
                slices.append(_build_chunk_slice_from_parts(file_path, tier, file_hdr_part))
            for seg_text, seg_s, seg_e in _split_utf8_safe_segments(hunk_text, budget, hunk_start):
                slices.append(
                    _build_chunk_slice_from_parts(file_path, tier, [(seg_text, seg_s, seg_e)])
                )
            continue

        body_budget = budget - prefix_bytes
        window_parts: list[tuple[str, int, int]] = []
        window_bytes = 0

        def _flush_window(
            active_hdr: tuple[str, int, int] = hunk_hdr,
        ) -> None:
            nonlocal window_parts, window_bytes
            if window_parts:
                slices.append(
                    _build_chunk_slice_from_parts(
                        file_path, tier, [*file_hdr_part, active_hdr, *window_parts]
                    )
                )
                window_parts = []
                window_bytes = 0

        if not body_lines:
            slices.append(
                _build_chunk_slice_from_parts(file_path, tier, [*file_hdr_part, hunk_hdr])
            )
            continue

        for line_text, s_start, s_end in body_lines:
            line_bytes = s_end - s_start
            if line_bytes > body_budget:
                _flush_window()
                for seg_text, seg_s, seg_e in _split_utf8_safe_segments(
                    line_text, body_budget, s_start
                ):
                    slices.append(
                        _build_chunk_slice_from_parts(
                            file_path,
                            tier,
                            [*file_hdr_part, hunk_hdr, (seg_text, seg_s, seg_e)],
                        )
                    )
                continue
            if window_parts and window_bytes + line_bytes > body_budget:
                _flush_window()
            window_parts.append((line_text, s_start, s_end))
            window_bytes += line_bytes
        _flush_window()

    _flush_current()
    return slices


def _parse_diff_chunks_detailed(diff_text: str) -> list[_ParsedDiffChunk]:
    """Parse unified diff preserving exact case, old/new rename paths, and concatenated bytes."""
    if not diff_text or not diff_text.strip():
        return []

    raw_chunks: list[list[str]] = []
    current: list[str] = []
    for line in _split_lf_lines(diff_text):
        if line.startswith("diff --git "):
            if current:
                raw_chunks.append(current)
            current = [line]
        elif current:
            current.append(line)
        elif line.strip():
            current = [line]
    if current:
        raw_chunks.append(current)

    parsed_by_primary: dict[str, _ParsedDiffChunk] = {}
    ordered_keys: list[str] = []
    for chunk_lines in raw_chunks:
        chunk_text = "".join(chunk_lines)
        if not chunk_text.strip():
            continue
        rename_from: str | None = None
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
            elif line.startswith("rename from "):
                rename_from = _unquote_diff_path(line[len("rename from ") :])
            elif line.startswith("rename to "):
                rename_to = _unquote_diff_path(line[len("rename to ") :])
            elif line.startswith("+++ "):
                cand = _strip_diff_header_timestamp(line[4:].strip())
                if cand != "/dev/null":
                    plus_path = _strip_ab_prefix(cand, "b/")
            elif line.startswith("--- "):
                cand = _strip_diff_header_timestamp(line[4:].strip())
                if cand != "/dev/null":
                    minus_path = _strip_ab_prefix(cand, "a/")

        norm_old = _canonical_case_path(rename_from or minus_path or header_a or "") or None
        norm_new = _canonical_case_path(rename_to or plus_path or header_b or "") or None
        is_rename = bool(
            (rename_from and rename_to) or (norm_old and norm_new and norm_old != norm_new)
        )
        primary = norm_new or norm_old or "(unknown)"

        existing = parsed_by_primary.get(primary)
        if existing is not None:
            # Typechange (`T`) emits two consecutive `diff --git` chunks for the same path.
            parsed_by_primary[primary] = _ParsedDiffChunk(
                primary_path=primary,
                old_path=existing.old_path or norm_old,
                new_path=existing.new_path or norm_new,
                is_rename=existing.is_rename or is_rename,
                chunk_text=existing.chunk_text + chunk_text,
                chunk_count=existing.chunk_count + 1,
            )
        else:
            parsed_by_primary[primary] = _ParsedDiffChunk(
                primary_path=primary,
                old_path=norm_old,
                new_path=norm_new,
                is_rename=is_rename,
                chunk_text=chunk_text,
                chunk_count=1,
            )
            ordered_keys.append(primary)

    return [parsed_by_primary[key] for key in ordered_keys]


def _format_tier4_manifest_header(
    tier4_entries: Sequence[DiffManifestEntry],
    *,
    max_header_bytes: int,
) -> str:
    """Build a compact bounded manifest header summarizing excluded Tier-4 noise files."""
    if not tier4_entries or max_header_bytes <= 0:
        return ""
    budget = min(4096, max_header_bytes)
    lines = [
        f"# Summarized Tier-4 Noise Manifest ({len(tier4_entries)} file(s), "
        "excluded from inline diff budget):"
    ]
    used_bytes = len((lines[0] + "\n").encode("utf-8"))
    included = 0
    for entry in tier4_entries:
        kind_tag = "binary" if entry.is_binary else "lockfile/minified"
        line = f"# - {entry.path} [{entry.change_kind}, {kind_tag}, {entry.byte_size} B]"
        line_bytes = len((line + "\n").encode("utf-8"))
        # Reserve room for trailing summary line if more entries remain.
        remaining = len(tier4_entries) - (included + 1)
        reserve = 64 if remaining > 0 else 0
        if used_bytes + line_bytes + reserve > budget:
            break
        lines.append(line)
        used_bytes += line_bytes
        included += 1
    omitted = len(tier4_entries) - included
    if omitted > 0:
        tail = f"# ... and {omitted} more Tier-4 file(s)"
        if used_bytes + len((tail + "\n").encode("utf-8")) <= budget:
            lines.append(tail)
    header = "\n".join(lines) + "\n"
    if len(header.encode("utf-8")) > budget:
        trimmed, _, _ = truncate_utf8_bytes(header, budget)
        return trimmed + ("\n" if trimmed and not trimmed.endswith("\n") else "")
    return header


def _pack_slices_into_buckets(
    slices: Sequence[DiffChunkSlice],
    *,
    target_cap: int,
    hard_cap: int,
) -> list[list[DiffChunkSlice]]:
    """Pack `DiffChunkSlice`s by module affinity into buckets strictly `<= hard_cap`."""
    if not slices:
        return []
    grouped: dict[str, list[DiffChunkSlice]] = defaultdict(list)
    for sl in slices:
        grouped[_module_affinity_key(sl.file_path)].append(sl)

    buckets: list[list[DiffChunkSlice]] = []
    bucket_sizes: list[int] = []
    cap = max(1, min(target_cap, hard_cap))

    for group_key in sorted(grouped):
        # Preserve slice order within the same file while sorting distinct files deterministically.
        by_file: dict[str, list[DiffChunkSlice]] = defaultdict(list)
        for sl in grouped[group_key]:
            by_file[sl.file_path].append(sl)
        ordered_entries = [sl for fp in sorted(by_file) for sl in by_file[fp]]
        group_size = sum(sl.byte_size for sl in ordered_entries)

        if group_size <= cap:
            placed = False
            for idx, cur_size in enumerate(bucket_sizes):
                if cur_size + group_size <= cap:
                    buckets[idx].extend(ordered_entries)
                    bucket_sizes[idx] += group_size
                    placed = True
                    break
            if not placed:
                buckets.append(list(ordered_entries))
                bucket_sizes.append(group_size)
            continue

        cur_idx: int | None = None
        for sl in ordered_entries:
            if sl.byte_size > cap:
                buckets.append([sl])
                bucket_sizes.append(sl.byte_size)
                cur_idx = None
                continue
            if cur_idx is not None and bucket_sizes[cur_idx] + sl.byte_size <= cap:
                buckets[cur_idx].append(sl)
                bucket_sizes[cur_idx] += sl.byte_size
            else:
                buckets.append([sl])
                bucket_sizes.append(sl.byte_size)
                cur_idx = len(buckets) - 1

    return buckets


def _compact_buckets_within_cap(
    buckets: list[list[DiffChunkSlice]],
    *,
    max_buckets: int,
    hard_cap: int,
) -> list[list[DiffChunkSlice]]:
    """Merge smallest compatible buckets ONLY when combined size stays strictly `<= hard_cap`."""
    sizes = [sum(sl.byte_size for sl in b) for b in buckets]
    while len(buckets) > max_buckets:
        best_pair: tuple[int, int] | None = None
        best_score: tuple[int, int, int, int] | None = None
        for i in range(len(buckets)):
            top_i = _top_level_dir([sl.file_path for sl in buckets[i]])
            for j in range(i + 1, len(buckets)):
                combined = sizes[i] + sizes[j]
                if combined > hard_cap:
                    continue
                top_j = _top_level_dir([sl.file_path for sl in buckets[j]])
                dir_mismatch = 0 if top_i == top_j else 1
                score = (combined, dir_mismatch, i, j)
                if best_score is None or score < best_score:
                    best_score = score
                    best_pair = (i, j)
        if best_pair is None:
            break
        i, j = best_pair
        buckets[i].extend(buckets[j])
        sizes[i] += sizes[j]
        del buckets[j]
        del sizes[j]
    return buckets


def _materialize_planned_shards(
    buckets: Sequence[Sequence[DiffChunkSlice]],
    *,
    tier4_header: str,
    hard_cap: int,
    start_index: int = 1,
    total_override: int | None = None,
) -> tuple[PlannedReviewShard, ...]:
    total = total_override if total_override is not None else len(buckets)
    planned: list[PlannedReviewShard] = []
    header_bytes = len(tier4_header.encode("utf-8"))

    for offset, bucket in enumerate(buckets):
        prefix = ""
        if offset == 0 and tier4_header:
            bucket_bytes = sum(sl.byte_size for sl in bucket)
            if bucket_bytes + header_bytes <= hard_cap or bucket_bytes == 0:
                prefix = tier4_header

        parts: list[str] = []
        spans: list[_SourceSpan] = []
        files_deduped: list[str] = []
        seen_files: set[str] = set()
        tiers_seen: list[DiffRiskTier] = []
        cursor = 0

        if prefix:
            parts.append(prefix)
            cursor += len(prefix.encode("utf-8"))

        for sl in bucket:
            parts.append(sl.text)
            if sl.file_path not in seen_files:
                seen_files.add(sl.file_path)
                files_deduped.append(sl.file_path)
            if sl.tier not in tiers_seen:
                tiers_seen.append(sl.tier)
            for rel_span in sl.spans:
                spans.append(
                    _SourceSpan(
                        file_path=sl.file_path,
                        tier=sl.tier,
                        emitted_start=cursor + rel_span.emitted_start,
                        emitted_end=cursor + rel_span.emitted_end,
                        source_start=rel_span.source_start,
                        source_end=rel_span.source_end,
                    )
                )
            cursor += sl.byte_size

        combined = "".join(parts)
        planned.append(
            PlannedReviewShard(
                shard=DiffShard(
                    index=start_index + offset,
                    total=max(1, total),
                    files=files_deduped,
                    diff_text=combined,
                    byte_size=len(combined.encode("utf-8")),
                ),
                spans=tuple(spans),
                tiers=tuple(tiers_seen),
            )
        )
    return tuple(planned)


def plan_priority_diff_shards(
    diff_text: str,
    *,
    manifest: Sequence[DiffManifestEntry] | None = None,
    max_shard_bytes: int,
    max_inline_diff_bytes: int,
    max_shards: int,
    shard_large_diffs: bool = True,
) -> DiffShardPlan:
    """Reconcile diff against pinned manifest, classify Tier 1..4, and build bounded shards."""
    hard_cap = max(1, int(max_inline_diff_bytes))
    effective_shard_cap = max(1, min(int(max_shard_bytes), hard_cap))
    effective_max_shards = max(1, int(max_shards))

    parsed_chunks = _parse_diff_chunks_detailed(diff_text)

    # Reconcile parsed diff chunks against authoritative pinned manifest when provided.
    manifest_by_path: dict[str, DiffManifestEntry] = {}
    if manifest is not None:
        for entry in manifest:
            manifest_by_path[_canonical_case_path(entry.path)] = entry

        reconciled_manifest_paths: set[str] = set()
        unexplained_extra: list[str] = []
        unexplained_duplicates: list[str] = []
        for chunk in parsed_chunks:
            if chunk.is_rename and chunk.old_path and chunk.new_path:
                old_hit = chunk.old_path in manifest_by_path
                new_hit = chunk.new_path in manifest_by_path
                if old_hit and new_hit:
                    if chunk.chunk_count > 1:
                        unexplained_duplicates.append(
                            f"{chunk.primary_path} (chunks={chunk.chunk_count})"
                        )
                    reconciled_manifest_paths.add(chunk.old_path)
                    reconciled_manifest_paths.add(chunk.new_path)
                    continue
            if chunk.primary_path in manifest_by_path:
                entry = manifest_by_path[chunk.primary_path]
                max_chunks = 2 if entry.change_kind == "T" else 1
                if chunk.chunk_count > max_chunks:
                    unexplained_duplicates.append(
                        f"{chunk.primary_path} (chunks={chunk.chunk_count}, "
                        f"change_kind={entry.change_kind})"
                    )
                reconciled_manifest_paths.add(chunk.primary_path)
            else:
                unexplained_extra.append(chunk.primary_path)

        unexplained_missing = sorted(set(manifest_by_path) - reconciled_manifest_paths)
        if unexplained_missing or unexplained_extra or unexplained_duplicates:
            detail_parts = [
                f"missing_in_diff={unexplained_missing}",
                f"extra_in_diff={sorted(unexplained_extra)}",
            ]
            if unexplained_duplicates:
                detail_parts.append(f"duplicate_chunks={sorted(unexplained_duplicates)}")
            return DiffShardPlan(
                shards=(),
                eligible_files={},
                tier4_entries=(),
                tier4_header="",
                sharded=False,
                inventory_mismatch_reason=(
                    "Fail-closed diff manifest inventory mismatch: " + ", ".join(detail_parts) + "."
                ),
            )

    eligible_files: dict[str, tuple[DiffRiskTier, str, int]] = {}
    tier4_entries: list[DiffManifestEntry] = []

    for chunk in parsed_chunks:
        manifest_entry = manifest_by_path.get(chunk.primary_path)
        old_entry = manifest_by_path.get(chunk.old_path) if chunk.old_path else None
        is_binary = (
            manifest_entry.is_binary
            if manifest_entry is not None
            else _diff_chunk_is_binary(chunk.chunk_text)
        )
        old_mode = manifest_entry.old_mode if manifest_entry is not None else ""
        new_mode = manifest_entry.new_mode if manifest_entry is not None else ""
        chunk_bytes = len(chunk.chunk_text.encode("utf-8"))

        tier = classify_diff_tier(
            chunk.primary_path,
            is_binary=is_binary,
            old_mode=old_mode,
            new_mode=new_mode,
            diff_chunk=chunk.chunk_text,
        )
        if chunk.is_rename and chunk.old_path:
            old_tier = classify_diff_tier(
                chunk.old_path,
                is_binary=(old_entry.is_binary if old_entry is not None else is_binary),
                old_mode=(old_entry.old_mode if old_entry is not None else ""),
                new_mode=(old_entry.new_mode if old_entry is not None else ""),
                diff_chunk=chunk.chunk_text,
            )
            tier = DiffRiskTier(min(int(tier), int(old_tier)))

        if tier == DiffRiskTier.TIER4_NOISE:
            tier4_entries.append(
                manifest_entry
                if manifest_entry is not None
                else DiffManifestEntry(
                    path=chunk.primary_path,
                    change_kind="M",
                    byte_size=chunk_bytes,
                    is_binary=is_binary,
                )
            )
            continue

        eligible_files[chunk.primary_path] = (tier, chunk.chunk_text, chunk_bytes)

    tier4_entries.sort(key=lambda item: item.path)
    tier4_header = _format_tier4_manifest_header(
        tier4_entries,
        max_header_bytes=max(0, hard_cap // 8),
    )
    header_bytes = len(tier4_header.encode("utf-8"))

    # All-noise or completely empty diff -> zero eligible bytes.
    if not eligible_files:
        if tier4_header:
            only_header_shard = PlannedReviewShard(
                shard=DiffShard(
                    index=1,
                    total=1,
                    files=[],
                    diff_text=tier4_header,
                    byte_size=header_bytes,
                ),
                spans=(),
                tiers=(),
            )
            return DiffShardPlan(
                shards=(only_header_shard,),
                eligible_files={},
                tier4_entries=tuple(tier4_entries),
                tier4_header=tier4_header,
                sharded=False,
            )
        return DiffShardPlan(
            shards=(),
            eligible_files={},
            tier4_entries=tuple(tier4_entries),
            tier4_header="",
            sharded=False,
        )

    total_eligible_bytes = sum(item[2] for item in eligible_files.values())
    ordered_eligible = sorted(
        eligible_files.items(),
        key=lambda item: (int(item[1][0]), item[0]),
    )

    # Single-call path: either sharding is disabled OR everything fits cleanly without sharding.
    single_file_fits_inline = (
        len(ordered_eligible) == 1 and total_eligible_bytes + header_bytes <= hard_cap
    )
    all_fit_below_threshold = (
        total_eligible_bytes <= effective_shard_cap
        and total_eligible_bytes + header_bytes <= hard_cap
    )
    if (not shard_large_diffs) or all_fit_below_threshold or single_file_fits_inline:
        whole_slices = [
            DiffChunkSlice(
                file_path=fp,
                tier=tier,
                text=ctext,
                byte_size=cbytes,
                spans=(_RelativeSpan(0, cbytes, 0, cbytes),),
            )
            for fp, (tier, ctext, cbytes) in ordered_eligible
        ]
        # Only prepend `tier4_header` when it fits alongside eligible bytes within `hard_cap`
        # so Tier-4 noise metadata never consumes Tier-1 budget or causes avoidable truncation.
        parts: list[str] = []
        spans: list[_SourceSpan] = []
        files_out: list[str] = []
        tiers_out: list[DiffRiskTier] = []
        cursor = 0
        if tier4_header and total_eligible_bytes + header_bytes <= hard_cap:
            parts.append(tier4_header)
            cursor += header_bytes
        for sl in whole_slices:
            parts.append(sl.text)
            files_out.append(sl.file_path)
            if sl.tier not in tiers_out:
                tiers_out.append(sl.tier)
            for rel_span in sl.spans:
                spans.append(
                    _SourceSpan(
                        file_path=sl.file_path,
                        tier=sl.tier,
                        emitted_start=cursor + rel_span.emitted_start,
                        emitted_end=cursor + rel_span.emitted_end,
                        source_start=rel_span.source_start,
                        source_end=rel_span.source_end,
                    )
                )
            cursor += sl.byte_size
        combined = "".join(parts)
        single_planned = PlannedReviewShard(
            shard=DiffShard(
                index=1,
                total=1,
                files=files_out,
                diff_text=combined,
                byte_size=len(combined.encode("utf-8")),
            ),
            spans=tuple(spans),
            tiers=tuple(tiers_out),
        )
        return DiffShardPlan(
            shards=(single_planned,),
            eligible_files=eligible_files,
            tier4_entries=tuple(tier4_entries),
            tier4_header=tier4_header,
            sharded=False,
        )

    # Sharded path: split oversized files/hunks strictly within safe payload caps.
    # Reserve `header_bytes` so Shard 1 with `tier4_header` never exceeds `hard_cap`.
    slice_hard_cap = max(1, hard_cap - header_bytes) if hard_cap > header_bytes else hard_cap
    slice_target_cap = max(1, min(effective_shard_cap, slice_hard_cap))

    slices_by_tier: dict[DiffRiskTier, list[DiffChunkSlice]] = {
        DiffRiskTier.TIER1_MANDATORY: [],
        DiffRiskTier.TIER2_TESTS: [],
        DiffRiskTier.TIER3_DOCS: [],
    }
    for fp, (tier, ctext, _cbytes) in ordered_eligible:
        file_slices = split_file_diff_into_bounded_chunks(
            fp,
            ctext,
            max_chunk_bytes=slice_hard_cap,
            tier=tier,
        )
        slices_by_tier[tier].extend(file_slices)

    t1_buckets = _pack_slices_into_buckets(
        slices_by_tier[DiffRiskTier.TIER1_MANDATORY],
        target_cap=slice_target_cap,
        hard_cap=slice_hard_cap,
    )
    t2_buckets = _pack_slices_into_buckets(
        slices_by_tier[DiffRiskTier.TIER2_TESTS],
        target_cap=slice_target_cap,
        hard_cap=slice_hard_cap,
    )
    t3_buckets = _pack_slices_into_buckets(
        slices_by_tier[DiffRiskTier.TIER3_DOCS],
        target_cap=slice_target_cap,
        hard_cap=slice_hard_cap,
    )

    # Compact within each tier ONLY up to `slice_hard_cap` (never silently merging past cap!)
    # when combined buckets across tiers exceed `effective_max_shards`. Compact lower-priority
    # tiers first, reserving slots for remaining tiers so Tier-2 tests are not starved.
    if len(t1_buckets) + len(t2_buckets) + len(t3_buckets) > effective_max_shards:
        t3_buckets = _compact_buckets_within_cap(
            t3_buckets,
            max_buckets=max(1, effective_max_shards - len(t1_buckets) - len(t2_buckets)),
            hard_cap=slice_hard_cap,
        )
    if len(t1_buckets) + len(t2_buckets) + len(t3_buckets) > effective_max_shards:
        t2_buckets = _compact_buckets_within_cap(
            t2_buckets,
            max_buckets=max(1, effective_max_shards - len(t1_buckets) - len(t3_buckets)),
            hard_cap=slice_hard_cap,
        )
    if len(t1_buckets) + len(t2_buckets) + len(t3_buckets) > effective_max_shards:
        t1_buckets = _compact_buckets_within_cap(
            t1_buckets,
            max_buckets=max(1, effective_max_shards - len(t2_buckets) - len(t3_buckets)),
            hard_cap=slice_hard_cap,
        )

    # Priority slot allocation: Tier 1 first (never merged past cap), then Tier 2, then Tier 3.
    selected_buckets: list[list[DiffChunkSlice]] = []
    leftover_lower_slices: list[DiffChunkSlice] = []

    for bucket in t1_buckets:
        if len(selected_buckets) < effective_max_shards:
            selected_buckets.append(list(bucket))

    for tier_buckets in (t2_buckets, t3_buckets):
        for bucket in tier_buckets:
            if len(selected_buckets) < effective_max_shards:
                selected_buckets.append(list(bucket))
            else:
                leftover_lower_slices.extend(bucket)

    # Opportunistically pack small leftover Tier-2/3 slices into spare tail bytes of existing
    # buckets strictly AFTER existing higher-tier slices and strictly `<= slice_hard_cap`.
    if leftover_lower_slices and selected_buckets:
        sel_sizes = [sum(sl.byte_size for sl in b) for b in selected_buckets]
        for sl in leftover_lower_slices:
            for idx in range(len(selected_buckets) - 1, -1, -1):
                if sel_sizes[idx] + sl.byte_size <= slice_hard_cap:
                    selected_buckets[idx].append(sl)
                    sel_sizes[idx] += sl.byte_size
                    break

    planned_shards = _materialize_planned_shards(
        selected_buckets,
        tier4_header=tier4_header,
        hard_cap=hard_cap,
    )
    return DiffShardPlan(
        shards=planned_shards,
        eligible_files=eligible_files,
        tier4_entries=tuple(tier4_entries),
        tier4_header=tier4_header,
        sharded=len(planned_shards) >= 2 or len(t1_buckets) > len(planned_shards),
    )


def _record_delivered_spans(
    covered_by_file: dict[str, list[tuple[int, int]]],
    *,
    planned_shard: PlannedReviewShard,
    max_inline_diff_bytes: int,
    runner_result: ReviewResult | None,
) -> None:
    """Project real delivered prompt bytes of one executed shard onto canonical source intervals."""
    payload_text = planned_shard.shard.diff_text
    payload_bytes = len(payload_text.encode("utf-8"))
    _, _, prompt_omitted = truncate_utf8_bytes(payload_text, max_inline_diff_bytes)
    runner_omitted = 0
    if runner_result is not None and runner_result.truncated_bytes > 0:
        runner_omitted = runner_result.truncated_bytes
    effective_omitted = max(prompt_omitted, runner_omitted)
    delivered_prefix = max(0, payload_bytes - effective_omitted)

    for span in planned_shard.spans:
        if delivered_prefix <= span.emitted_start:
            continue
        overlap_end = min(span.emitted_end, delivered_prefix)
        delivered_len = overlap_end - span.emitted_start
        if delivered_len <= 0:
            continue
        covered_end = min(span.source_end, span.source_start + delivered_len)
        if covered_end > span.source_start:
            covered_by_file[span.file_path].append((span.source_start, covered_end))


def compute_diff_coverage_report(
    eligible_files: Mapping[str, tuple[DiffRiskTier, str, int]],
    covered_by_file: Mapping[str, Sequence[tuple[int, int]]],
) -> DiffCoverageReport:
    """Compute exact unique byte-union coverage metrics across all eligible files."""
    total_eligible = 0
    delivered_eligible = 0
    total_tier1 = 0
    delivered_tier1 = 0
    truncated_files: list[str] = []
    omitted_tier1_intervals: list[tuple[str, tuple[tuple[int, int], ...]]] = []

    for file_path in sorted(eligible_files):
        tier, _chunk_text, file_bytes = eligible_files[file_path]
        merged = merge_byte_intervals(
            [(max(0, s), min(file_bytes, e)) for s, e in covered_by_file.get(file_path, ())]
        )
        covered_bytes = sum(e - s for s, e in merged)
        uncovered = max(0, file_bytes - covered_bytes)

        total_eligible += file_bytes
        delivered_eligible += covered_bytes
        if tier == DiffRiskTier.TIER1_MANDATORY:
            total_tier1 += file_bytes
            delivered_tier1 += covered_bytes
            if uncovered > 0:
                gaps = tuple(uncovered_byte_intervals(file_bytes, merged))
                if gaps:
                    omitted_tier1_intervals.append((file_path, gaps))
        if uncovered > 0:
            truncated_files.append(file_path)

    diff_ratio = (delivered_eligible / total_eligible) if total_eligible > 0 else None
    tier1_ratio = (delivered_tier1 / total_tier1) if total_tier1 > 0 else None
    return DiffCoverageReport(
        diff_coverage_ratio=diff_ratio,
        tier1_coverage_ratio=tier1_ratio,
        truncated_bytes=max(0, total_eligible - delivered_eligible),
        tier1_truncated_bytes=max(0, total_tier1 - delivered_tier1),
        truncated_files=tuple(truncated_files),
        total_eligible_bytes=total_eligible,
        delivered_eligible_bytes=delivered_eligible,
        total_tier1_bytes=total_tier1,
        delivered_tier1_bytes=delivered_tier1,
        omitted_tier1_intervals=tuple(omitted_tier1_intervals),
    )


def _extract_uncovered_file_slices(
    file_path: str,
    chunk_text: str,
    *,
    gaps: Sequence[tuple[int, int]],
    max_chunk_bytes: int,
    tier: DiffRiskTier = DiffRiskTier.TIER1_MANDATORY,
) -> list[DiffChunkSlice]:
    """Build bounded UTF-8 chunks covering exact uncovered byte intervals of `chunk_text`."""
    raw_bytes = chunk_text.encode("utf-8")
    total_bytes = len(raw_bytes)
    if not gaps or total_bytes == 0:
        return []
    budget = max(1, int(max_chunk_bytes))

    # Wholly uncovered file -> reuse the full hunk/line-window splitter directly.
    if len(gaps) == 1 and gaps[0] == (0, total_bytes):
        return split_file_diff_into_bounded_chunks(
            file_path, chunk_text, max_chunk_bytes=budget, tier=tier
        )

    # Extract file header and line spans for readable recovery context.
    header_lines: list[tuple[str, int, int]] = []
    hunk_headers: list[tuple[str, int, int]] = []
    cursor = 0
    in_hunks = False
    for line in _split_lf_lines(chunk_text):
        blen = len(line.encode("utf-8"))
        rec = (line, cursor, cursor + blen)
        if line.startswith("@@ "):
            in_hunks = True
            hunk_headers.append(rec)
        elif not in_hunks:
            header_lines.append(rec)
        cursor += blen

    file_hdr_text = "".join(item[0] for item in header_lines)
    file_hdr_end = header_lines[-1][2] if header_lines else 0
    file_hdr_bytes = len(file_hdr_text.encode("utf-8"))
    file_hdr_part: list[tuple[str, int, int]] = (
        [(file_hdr_text, 0, file_hdr_end)] if file_hdr_bytes > 0 else []
    )

    slices: list[DiffChunkSlice] = []
    for gap_start, gap_end in gaps:
        # Align gap boundaries to valid UTF-8 codepoint starts/ends without losing bytes.
        s = max(0, gap_start)
        while s > 0 and (raw_bytes[s] & 0xC0) == 0x80:
            s -= 1
        e = min(total_bytes, gap_end)
        while e < total_bytes and (raw_bytes[e] & 0xC0) == 0x80:
            e += 1
        if e <= s:
            continue

        # Find the active hunk header preceding `s` (if `s` starts mid-hunk).
        active_hunk_hdr: list[tuple[str, int, int]] = []
        for h_text, h_s, h_e in hunk_headers:
            if h_e <= s:
                active_hunk_hdr = [(h_text, h_s, h_e)]
            else:
                break

        gap_text = raw_bytes[s:e].decode("utf-8")
        prefix_parts: list[tuple[str, int, int]] = []
        if s >= file_hdr_end and file_hdr_part:
            prefix_parts.extend(file_hdr_part)
        if active_hunk_hdr and not gap_text.startswith("@@ "):
            prefix_parts.extend(active_hunk_hdr)

        prefix_bytes = sum(p_e - p_s for _, p_s, p_e in prefix_parts)
        if prefix_bytes >= budget:
            prefix_parts = []
            prefix_bytes = 0

        body_budget = max(1, budget - prefix_bytes)
        gap_lines: list[tuple[str, int, int]] = []
        g_cur = s
        for line in _split_lf_lines(gap_text):
            blen = len(line.encode("utf-8"))
            gap_lines.append((line, g_cur, g_cur + blen))
            g_cur += blen

        window: list[tuple[str, int, int]] = []
        window_bytes = 0
        for line_text, ls, le in gap_lines:
            lbytes = le - ls
            if lbytes > body_budget:
                if window:
                    slices.append(
                        _build_chunk_slice_from_parts(file_path, tier, [*prefix_parts, *window])
                    )
                    window = []
                    window_bytes = 0
                for seg_text, seg_s, seg_e in _split_utf8_safe_segments(line_text, body_budget, ls):
                    slices.append(
                        _build_chunk_slice_from_parts(
                            file_path, tier, [*prefix_parts, (seg_text, seg_s, seg_e)]
                        )
                    )
                continue
            if window and window_bytes + lbytes > body_budget:
                slices.append(
                    _build_chunk_slice_from_parts(file_path, tier, [*prefix_parts, *window])
                )
                window = []
                window_bytes = 0
            window.append((line_text, ls, le))
            window_bytes += lbytes
        if window:
            slices.append(_build_chunk_slice_from_parts(file_path, tier, [*prefix_parts, *window]))

    return slices


def build_tier1_recovery_shards(
    eligible_files: Mapping[str, tuple[DiffRiskTier, str, int]],
    covered_by_file: Mapping[str, Sequence[tuple[int, int]]],
    *,
    max_inline_diff_bytes: int,
    max_recovery_shards: int,
    start_index: int = 1,
) -> tuple[PlannedReviewShard, ...]:
    """Build up to `max_recovery_shards` bounded shards covering remaining uncovered Tier-1 gaps."""
    if max_recovery_shards <= 0:
        return ()
    hard_cap = max(1, int(max_inline_diff_bytes))
    recovery_slices: list[DiffChunkSlice] = []
    for file_path in sorted(eligible_files):
        tier, chunk_text, file_bytes = eligible_files[file_path]
        if tier != DiffRiskTier.TIER1_MANDATORY:
            continue
        gaps = uncovered_byte_intervals(file_bytes, covered_by_file.get(file_path, ()))
        if not gaps:
            continue
        recovery_slices.extend(
            _extract_uncovered_file_slices(
                file_path,
                chunk_text,
                gaps=gaps,
                max_chunk_bytes=hard_cap,
                tier=tier,
            )
        )
    if not recovery_slices:
        return ()
    buckets = _pack_slices_into_buckets(
        recovery_slices,
        target_cap=hard_cap,
        hard_cap=hard_cap,
    )
    buckets = _compact_buckets_within_cap(
        buckets,
        max_buckets=max_recovery_shards,
        hard_cap=hard_cap,
    )
    selected = buckets[:max_recovery_shards]
    return _materialize_planned_shards(
        selected,
        tier4_header="",
        hard_cap=hard_cap,
        start_index=start_index,
        total_override=start_index - 1 + len(selected),
    )


def plan_final_blocker_audit_subcalls(
    diff_text: str,
    *,
    manifest: Sequence[DiffManifestEntry] | None = None,
    max_inline_diff_bytes: int,
    max_subcalls: int,
    omitted_tier1_files: Sequence[str] = (),
    omitted_tier1_intervals: Mapping[str, Sequence[tuple[int, int]]] | None = None,
) -> DiffShardPlan:
    """Build bounded `FINAL_BLOCKER_AUDIT` subcalls prioritizing omitted Tier-1 + cross-module."""
    hard_cap = max(1, int(max_inline_diff_bytes))
    subcall_cap = max(1, int(max_subcalls))

    base_plan = plan_priority_diff_shards(
        diff_text,
        manifest=manifest,
        max_shard_bytes=hard_cap,
        max_inline_diff_bytes=hard_cap,
        max_shards=subcall_cap,
        shard_large_diffs=True,
    )
    if base_plan.inventory_mismatch_reason is not None or not base_plan.eligible_files:
        return base_plan

    # Fast path: entire cumulative diff fits cleanly in a single subcall.
    if (
        not base_plan.sharded
        and len(base_plan.shards) == 1
        and base_plan.shards[0].shard.byte_size <= hard_cap
    ):
        return base_plan

    omitted_file_set = {_canonical_case_path(p) for p in omitted_tier1_files if p.strip()}
    omitted_iv_map: dict[str, list[tuple[int, int]]] = {}
    if omitted_tier1_intervals:
        for raw_path, pairs in omitted_tier1_intervals.items():
            norm_path = _canonical_case_path(raw_path)
            if norm_path and pairs:
                omitted_iv_map[norm_path] = merge_byte_intervals(pairs)

    header_bytes = len(base_plan.tier4_header.encode("utf-8"))
    slice_hard_cap = max(1, hard_cap - header_bytes) if hard_cap > header_bytes else hard_cap

    priority_omitted_slices: list[DiffChunkSlice] = []
    remaining_t1_slices: list[DiffChunkSlice] = []
    lower_tier_slices: list[DiffChunkSlice] = []

    for fp in sorted(base_plan.eligible_files):
        tier, chunk_text, file_bytes = base_plan.eligible_files[fp]
        if tier == DiffRiskTier.TIER1_MANDATORY:
            explicit_gaps = omitted_iv_map.get(fp)
            clamped_gaps = (
                merge_byte_intervals([(max(0, s), min(file_bytes, e)) for s, e in explicit_gaps])
                if explicit_gaps
                else []
            )
            if clamped_gaps:
                priority_omitted_slices.extend(
                    _extract_uncovered_file_slices(
                        fp,
                        chunk_text,
                        gaps=clamped_gaps,
                        max_chunk_bytes=slice_hard_cap,
                        tier=tier,
                    )
                )
                complement = uncovered_byte_intervals(file_bytes, clamped_gaps)
                if complement:
                    remaining_t1_slices.extend(
                        _extract_uncovered_file_slices(
                            fp,
                            chunk_text,
                            gaps=complement,
                            max_chunk_bytes=slice_hard_cap,
                            tier=tier,
                        )
                    )
            elif fp in omitted_file_set or explicit_gaps:
                priority_omitted_slices.extend(
                    split_file_diff_into_bounded_chunks(
                        fp,
                        chunk_text,
                        max_chunk_bytes=slice_hard_cap,
                        tier=tier,
                    )
                )
            else:
                remaining_t1_slices.extend(
                    split_file_diff_into_bounded_chunks(
                        fp,
                        chunk_text,
                        max_chunk_bytes=slice_hard_cap,
                        tier=tier,
                    )
                )
        else:
            lower_tier_slices.extend(
                split_file_diff_into_bounded_chunks(
                    fp,
                    chunk_text,
                    max_chunk_bytes=slice_hard_cap,
                    tier=tier,
                )
            )

    p1_buckets = _pack_slices_into_buckets(
        priority_omitted_slices,
        target_cap=slice_hard_cap,
        hard_cap=slice_hard_cap,
    )
    p2_buckets = _pack_slices_into_buckets(
        remaining_t1_slices,
        target_cap=slice_hard_cap,
        hard_cap=slice_hard_cap,
    )
    p3_buckets = _pack_slices_into_buckets(
        lower_tier_slices,
        target_cap=slice_hard_cap,
        hard_cap=slice_hard_cap,
    )

    # Compact cross-module buckets within `slice_hard_cap` so cross-module pairs are visible
    # together without exceeding `subcall_cap` or dropping Priority-1 omitted Tier-1 intervals.
    if len(p1_buckets) + len(p2_buckets) + len(p3_buckets) > subcall_cap:
        p3_buckets = _compact_buckets_within_cap(
            p3_buckets,
            max_buckets=max(1, subcall_cap - len(p1_buckets) - len(p2_buckets)),
            hard_cap=slice_hard_cap,
        )
    if len(p1_buckets) + len(p2_buckets) + len(p3_buckets) > subcall_cap:
        p2_buckets = _compact_buckets_within_cap(
            p2_buckets,
            max_buckets=max(1, subcall_cap - len(p1_buckets)),
            hard_cap=slice_hard_cap,
        )
    if len(p1_buckets) > subcall_cap:
        p1_buckets = _compact_buckets_within_cap(
            p1_buckets,
            max_buckets=subcall_cap,
            hard_cap=slice_hard_cap,
        )

    selected_buckets: list[list[DiffChunkSlice]] = []
    leftover: list[DiffChunkSlice] = []
    for bucket in (*p1_buckets, *p2_buckets, *p3_buckets):
        if len(selected_buckets) < subcall_cap:
            selected_buckets.append(list(bucket))
        else:
            leftover.extend(bucket)

    if leftover and selected_buckets:
        sel_sizes = [sum(sl.byte_size for sl in b) for b in selected_buckets]
        for sl in leftover:
            for idx in range(len(selected_buckets) - 1, -1, -1):
                if sel_sizes[idx] + sl.byte_size <= slice_hard_cap:
                    selected_buckets[idx].append(sl)
                    sel_sizes[idx] += sl.byte_size
                    break

    planned = _materialize_planned_shards(
        selected_buckets,
        tier4_header=base_plan.tier4_header,
        hard_cap=hard_cap,
    )
    return DiffShardPlan(
        shards=planned,
        eligible_files=base_plan.eligible_files,
        tier4_entries=base_plan.tier4_entries,
        tier4_header=base_plan.tier4_header,
        sharded=len(planned) >= 2,
    )


def format_coverage_truncation_warning(report: DiffCoverageReport) -> str:
    """Format a deterministic, concise coverage truncation warning string."""
    t1_pct = (
        f"{report.tier1_coverage_ratio * 100.0:.1f}%"
        if report.tier1_coverage_ratio is not None
        else "N/A"
    )
    all_pct = (
        f"{report.diff_coverage_ratio * 100.0:.1f}%"
        if report.diff_coverage_ratio is not None
        else "N/A"
    )
    return (
        f"WARNING: Review diff coverage truncated (Tier-1 coverage {t1_pct}, "
        f"overall {all_pct}; {report.tier1_truncated_bytes} Tier-1 B / "
        f"{report.truncated_bytes} total B uncovered across "
        f"{len(report.truncated_files)} file(s))."
    )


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
    wall_duration_ms: int | None = None,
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
        wall_duration_ms=wall_duration_ms,
    )


def apply_skeptic_verdicts(
    findings: list[ReviewFinding],
    verdicts: list[FindingVerificationVerdict],
    *,
    protected_finding_ids: Collection[str] = (),
) -> list[ReviewFinding]:
    """Deterministically apply Skeptic Verifier verdicts with fail-safe preservation."""
    protected = set(protected_finding_ids)
    verdict_by_id: dict[str, FindingVerificationVerdict] = {}
    for entry in verdicts:
        verdict_by_id.setdefault(entry.finding_id, entry)

    processed: list[ReviewFinding] = []
    for finding in findings:
        if finding.id in protected:
            processed.append(finding)
            continue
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
    """Extract active merge-blocking findings from the latest round as the frozen Issue Ledger."""
    if not findings:
        return []
    latest_round = max(item.round_num for item in findings)
    return [
        item
        for item in findings
        if item.round_num == latest_round
        and item.disposition == FindingDisposition.ACTIVE
        and item.severity.blocks_merge
    ]


def _normalize_anchor_lines(lines: Sequence[str]) -> list[str]:
    """Normalize non-blank code lines for deterministic anchor quote verification."""
    return [_HSPACE_RE.sub(" ", line.strip()) for line in lines if line.strip()]


def _quote_matches_pinned_lines(quote: str, pinned_slice: Sequence[str]) -> bool:
    """Return True when normalized `quote` matches `pinned_slice` verbatim or as a sub-span."""
    quote_lines = _normalize_anchor_lines(quote.splitlines())
    pinned_lines = _normalize_anchor_lines(pinned_slice)
    if not quote_lines or not pinned_lines:
        return False
    if quote_lines == pinned_lines:
        return True
    if len(quote_lines) == 1 and len(pinned_lines) == 1:
        min_len = min(4, len(pinned_lines[0]))
        return len(quote_lines[0]) >= min_len and quote_lines[0] in pinned_lines[0]
    if len(quote_lines) <= len(pinned_lines):
        span = len(quote_lines)
        for offset in range(len(pinned_lines) - span + 1):
            if pinned_lines[offset : offset + span] == quote_lines:
                return True
    return False


def extract_delta_hunk_lines(delta_diff_text: str) -> dict[str, tuple[set[int], set[int]]]:
    """Parse unified diff hunks into `{norm_path: (prev_deleted_lines, head_added_lines)}`."""
    hunks_by_file: dict[str, tuple[set[int], set[int]]] = {}
    for file_path, chunk_text in split_unified_diff_by_file(delta_diff_text):
        norm_primary = _normalize_rel_path(file_path)
        if not norm_primary or norm_primary == "(unknown)":
            continue
        prev_lines: set[int] = set()
        head_lines: set[int] = set()
        old_path_alias: str | None = None
        old_ln = 0
        new_ln = 0
        in_hunk = False

        for raw_line in chunk_text.splitlines():
            if raw_line.startswith("rename from "):
                old_path_alias = _normalize_rel_path(
                    _unquote_diff_path(raw_line[len("rename from ") :])
                )
            elif raw_line.startswith("--- "):
                cand = _strip_diff_header_timestamp(raw_line[4:].strip())
                if cand != "/dev/null":
                    parsed_old = _normalize_rel_path(_strip_ab_prefix(cand, "a/"))
                    if parsed_old and parsed_old != norm_primary:
                        old_path_alias = parsed_old
            match = _HUNK_HEADER_RE.match(raw_line)
            if match:
                old_ln = int(match.group(1))
                new_ln = int(match.group(3))
                in_hunk = True
                continue
            if not in_hunk:
                continue
            if raw_line.startswith("\\"):
                continue
            if raw_line.startswith("-"):
                prev_lines.add(old_ln)
                old_ln += 1
            elif raw_line.startswith("+"):
                head_lines.add(new_ln)
                new_ln += 1
            else:
                old_ln += 1
                new_ln += 1

        existing_prev, existing_head = hunks_by_file.get(norm_primary, (set(), set()))
        hunks_by_file[norm_primary] = (existing_prev | prev_lines, existing_head | head_lines)
        if old_path_alias and old_path_alias != norm_primary:
            alias_prev, alias_head = hunks_by_file.get(old_path_alias, (set(), set()))
            hunks_by_file[old_path_alias] = (alias_prev | prev_lines, alias_head)

    return hunks_by_file


def verify_code_anchor(
    anchor: CodeAnchor,
    *,
    sandbox: WorkspaceSandbox,
    worktree_path: Path,
    head_sha: str,
    prev_head_sha: str | None,
    verify_prev_deletion: bool = False,
    delta_hunks: Mapping[str, tuple[set[int], set[int]]] | None = None,
) -> tuple[bool, str]:
    """Deterministically verify a `CodeAnchor` against pinned Git content."""
    norm_path = _normalize_rel_path(anchor.file_path)
    if not norm_path or norm_path.startswith("/") or ".." in Path(norm_path).parts:
        return False, f"invalid anchor path {anchor.file_path!r}"

    if anchor.side == "head":
        ref = head_sha
    elif anchor.side == "prev":
        if not prev_head_sha:
            return False, "prev_head_sha unavailable for 'prev' anchor"
        ref = prev_head_sha
    else:
        return False, f"unsupported anchor side {anchor.side!r}"

    pinned_lines = sandbox.read_pinned_file_lines(worktree_path, ref, norm_path)
    if pinned_lines is None:
        return False, f"file {norm_path!r} does not exist at {anchor.side} ({ref[:8]})"

    if anchor.start_line < 1 or anchor.end_line < anchor.start_line:
        return False, f"invalid line range {anchor.start_line}-{anchor.end_line}"
    if anchor.end_line > len(pinned_lines):
        return (
            False,
            f"line range {anchor.start_line}-{anchor.end_line} out of bounds for "
            f"{norm_path} ({len(pinned_lines)} lines)",
        )

    span = anchor.end_line - anchor.start_line + 1
    quote_line_count = max(1, len(anchor.quote.splitlines()))
    if span > max(quote_line_count + 4, 25):
        return (
            False,
            f"anchor span {anchor.start_line}-{anchor.end_line} ({span} lines) is too broad "
            f"for {quote_line_count}-line quote",
        )

    pinned_slice = pinned_lines[anchor.start_line - 1 : anchor.end_line]
    if not _quote_matches_pinned_lines(anchor.quote, pinned_slice):
        return (
            False,
            f"quote mismatch at {norm_path}:{anchor.start_line}-{anchor.end_line} ({anchor.side})",
        )

    if verify_prev_deletion and anchor.side == "prev":
        head_lines = sandbox.read_pinned_file_lines(worktree_path, head_sha, norm_path)
        if head_lines is not None:
            if delta_hunks is not None:
                prev_deleted = delta_hunks.get(norm_path, (set(), set()))[0]
                if not any(
                    ln in prev_deleted for ln in range(anchor.start_line, anchor.end_line + 1)
                ):
                    return (
                        False,
                        f"prev anchor {norm_path}:{anchor.start_line}-{anchor.end_line} "
                        "was not deleted or modified in head",
                    )
            if anchor.end_line <= len(head_lines):
                head_slice = head_lines[anchor.start_line - 1 : anchor.end_line]
                if _quote_matches_pinned_lines(anchor.quote, head_slice):
                    return (
                        False,
                        f"prev anchor quote still present unchanged at "
                        f"{norm_path}:{anchor.start_line}-{anchor.end_line} in head",
                    )
            if head_lines == pinned_lines:
                return False, f"file {norm_path!r} is unchanged between prev and head"

    return True, ""


def apply_ledger_audit_resolutions(
    ledger: Sequence[ReviewFinding],
    resolutions: Sequence[LedgerResolutionVerdict],
    *,
    sandbox: WorkspaceSandbox,
    worktree_path: Path,
    head_sha: str,
    prev_head_sha: str | None,
    delta_diff_text: str = "",
    round_num: int,
) -> tuple[list[ReviewFinding], list[str], str | None]:
    """Deterministically verify `LEDGER_AUDIT` closure verdicts against pinned Git content.

    Returns `(retained_blocking_findings, audit_notes, protocol_error)`.
    - Rejects duplicate/conflicting or unknown `finding_id` fail-closed (preserving all open
      blockers and returning a non-None `protocol_error` diagnostic).
    - Marks a ledger item resolved ONLY when `status == "resolved"`, `rationale.strip()` is
      non-empty, AND at least one `CodeAnchor` verifies against pinned content (including
      head absence/replacement verification for `prev` deletion anchors).
    - Any omitted, unresolved, blank-rationale, anchorless, stale, or quote-mismatched item
      stays active at its prior blocking severity without overwriting its original premise.
    """
    blocking_ledger = [
        item
        for item in ledger
        if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
    ]

    def _retain_item(item: ReviewFinding, reason: str) -> ReviewFinding:
        return item.model_copy(
            update={
                "round_num": round_num,
                "origin_finding_id": item.origin_finding_id or item.id,
                "disposition": FindingDisposition.ACTIVE,
                "disposition_reason": reason,
            }
        )

    ledger_by_id = {item.id: item for item in blocking_ledger}
    verdicts_by_id: dict[str, LedgerResolutionVerdict] = {}
    for verdict in resolutions:
        fid = verdict.finding_id.strip()
        if fid in verdicts_by_id:
            err = (
                f"Ledger audit protocol violation: duplicate/conflicting finding_id {fid!r}; "
                f"preserving all {len(blocking_ledger)} open blocker(s)."
            )
            return [_retain_item(item, err) for item in blocking_ledger], [], err
        if fid not in ledger_by_id:
            err = (
                f"Ledger audit protocol violation: unknown finding_id {fid!r} not in frozen "
                f"ledger; preserving all {len(blocking_ledger)} open blocker(s)."
            )
            return [_retain_item(item, err) for item in blocking_ledger], [], err
        verdicts_by_id[fid] = verdict

    delta_hunks = extract_delta_hunk_lines(delta_diff_text) if delta_diff_text.strip() else None
    retained: list[ReviewFinding] = []
    audit_notes: list[str] = []

    for item in blocking_ledger:
        resolution = verdicts_by_id.get(item.id)
        if resolution is None:
            reason = (
                f"Retained unresolved ledger obligation ({item.id}): omitted from LEDGER_AUDIT."
            )
            retained.append(_retain_item(item, reason))
            audit_notes.append(reason)
            continue

        if resolution.status != "resolved":
            extra = (
                f" ({resolution.still_blocking_detail.strip()})"
                if resolution.still_blocking_detail and resolution.still_blocking_detail.strip()
                else ""
            )
            reason = f"Retained unresolved ledger obligation ({item.id}): marked unresolved{extra}."
            retained.append(_retain_item(item, reason))
            audit_notes.append(reason)
            continue

        if not resolution.rationale.strip():
            reason = (
                f"Retained unresolved ledger obligation ({item.id}): resolved verdict "
                "lacks non-empty rationale."
            )
            retained.append(_retain_item(item, reason))
            audit_notes.append(reason)
            continue

        if not resolution.anchors:
            reason = (
                f"Retained unresolved ledger obligation ({item.id}): resolved verdict "
                "lacks pinned CodeAnchor."
            )
            retained.append(_retain_item(item, reason))
            audit_notes.append(reason)
            continue

        anchor_errors: list[str] = []
        verified = False
        for anchor in resolution.anchors:
            ok, err = verify_code_anchor(
                anchor,
                sandbox=sandbox,
                worktree_path=worktree_path,
                head_sha=head_sha,
                prev_head_sha=prev_head_sha,
                verify_prev_deletion=True,
                delta_hunks=delta_hunks,
            )
            if ok:
                verified = True
                break
            anchor_errors.append(err)

        if verified:
            audit_notes.append(f"Verified closure of ledger item {item.id}.")
        else:
            joined = "; ".join(anchor_errors) or "no anchor verified"
            reason = (
                f"Retained unresolved ledger obligation ({item.id}): pinned anchor "
                f"verification failed ({joined})."
            )
            retained.append(_retain_item(item, reason))
            audit_notes.append(reason)

    return retained, audit_notes, None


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


def _verify_anchor_against_lines(
    anchor: CodeAnchor,
    *,
    norm_path: str,
    side_label: str,
    pinned_lines: Sequence[str],
) -> tuple[bool, str]:
    """Validate `anchor` line bounds, span width, and quote against `pinned_lines`."""
    if anchor.start_line < 1 or anchor.end_line < anchor.start_line:
        return False, f"invalid line range {anchor.start_line}-{anchor.end_line}"
    if anchor.end_line > len(pinned_lines):
        return (
            False,
            f"line range {anchor.start_line}-{anchor.end_line} out of bounds for "
            f"{norm_path} ({len(pinned_lines)} lines)",
        )
    span = anchor.end_line - anchor.start_line + 1
    quote_line_count = max(1, len(anchor.quote.splitlines()))
    if span > max(quote_line_count + 4, 25):
        return (
            False,
            f"anchor span {anchor.start_line}-{anchor.end_line} ({span} lines) is too broad "
            f"for {quote_line_count}-line quote",
        )
    pinned_slice = pinned_lines[anchor.start_line - 1 : anchor.end_line]
    if not _quote_matches_pinned_lines(anchor.quote, pinned_slice):
        return (
            False,
            f"quote mismatch at {norm_path}:{anchor.start_line}-{anchor.end_line} ({side_label})",
        )
    return True, ""


def _verify_anchor_with_fallback(
    anchor: CodeAnchor,
    *,
    sandbox: WorkspaceSandbox | None,
    worktree_path: Path | None,
    head_sha: str,
    prev_head_sha: str | None,
    allow_worktree_head: bool = False,
) -> tuple[bool, str]:
    """Verify `CodeAnchor` via live worktree (`head` when matching `HEAD`) or pinned `sandbox`."""
    norm_path = _normalize_rel_path(anchor.file_path)
    if not norm_path or norm_path.startswith("/") or ".." in Path(norm_path).parts:
        return False, f"invalid anchor path {anchor.file_path!r}"

    if anchor.side == "head":
        ref: str | None = head_sha
    elif anchor.side == "prev":
        ref = prev_head_sha
    else:
        return False, f"unsupported anchor side {anchor.side!r}"

    if anchor.side == "head" and allow_worktree_head and worktree_path is not None:
        wt_lines, wt_verifiable = _read_worktree_file_lines(worktree_path, norm_path)
        if wt_lines is not None:
            return _verify_anchor_against_lines(
                anchor,
                norm_path=norm_path,
                side_label="head",
                pinned_lines=wt_lines,
            )
        if wt_verifiable:
            return False, f"file {norm_path!r} does not exist in worktree (head {head_sha[:8]})"

    if (
        sandbox is not None
        and worktree_path is not None
        and callable(getattr(sandbox, "read_pinned_file_lines", None))
    ):
        if not ref:
            return False, "prev_head_sha unavailable for 'prev' anchor"
        pinned = sandbox.read_pinned_file_lines(worktree_path, ref, norm_path)
        if pinned is None:
            return False, f"file {norm_path!r} does not exist at {anchor.side} ({ref[:8]})"
        if isinstance(pinned, list) and all(isinstance(x, str) for x in pinned):
            return _verify_anchor_against_lines(
                anchor,
                norm_path=norm_path,
                side_label=anchor.side,
                pinned_lines=pinned,
            )

    if anchor.side != "head":
        return True, ""
    lines, verifiable = _read_candidate_file_lines(
        sandbox,
        worktree_path,
        head_sha,
        norm_path,
        prefer_worktree=allow_worktree_head,
    )
    if not verifiable:
        return True, ""
    if lines is None:
        return False, f"file {norm_path!r} does not exist in worktree"
    return _verify_anchor_against_lines(
        anchor,
        norm_path=norm_path,
        side_label="head",
        pinned_lines=lines,
    )


def ground_candidate_blocking_findings(
    findings: list[ReviewFinding],
    *,
    sandbox: WorkspaceSandbox | None,
    worktree_path: Path | None,
    head_sha: str,
    base_sha: str,
    prev_head_sha: str | None = None,
    diff_text: str = "",
    allow_worktree_head: bool | None = None,
) -> tuple[list[ReviewFinding], list[str]]:
    """Run zero-LLM deterministic anchor grounding on candidate blocking findings unconditionally.

    Verifies cited `file_path`, line bounds, and any `CodeAnchor` (`changed_anchor`,
    `impact_anchor`) line ranges and quoted snippets against pinned tree/worktree content
    regardless of Skeptic verifier mode (`off` / `auto` / `blocking_only` / `all`).
    """
    processed: list[ReviewFinding] = []
    checked = 0
    downgraded = 0
    warned = 0
    effective_prev = prev_head_sha or base_sha
    use_worktree_head = (
        allow_worktree_head
        if allow_worktree_head is not None
        else _head_matches_worktree(sandbox, worktree_path, head_sha)
    )
    synthetic_diff_paths: set[str] = set()
    if base_sha == head_sha and diff_text.strip():
        for diff_path, _chunk in split_unified_diff_by_file(diff_text):
            norm_dp = _normalize_rel_path(diff_path)
            if norm_dp:
                synthetic_diff_paths.add(norm_dp)
                synthetic_diff_paths.add(norm_dp.lower())

    for finding in findings:
        if finding.disposition != FindingDisposition.ACTIVE or not finding.severity.blocks_merge:
            processed.append(finding)
            continue

        checked += 1
        anchor_error: str | None = None
        for label, anchor in (
            ("changed_anchor", finding.changed_anchor),
            ("impact_anchor", finding.impact_anchor),
        ):
            if anchor is None:
                continue
            ok, err = _verify_anchor_with_fallback(
                anchor,
                sandbox=sandbox,
                worktree_path=worktree_path,
                head_sha=head_sha,
                prev_head_sha=effective_prev,
                allow_worktree_head=use_worktree_head,
            )
            if not ok:
                anchor_error = f"{label} invalid ({err})"
                break

        if anchor_error is not None:
            downgraded += 1
            processed.append(
                finding.model_copy(
                    update={
                        "severity": FindingSeverity.MINOR,
                        "original_severity": finding.original_severity or finding.severity,
                        "disposition": FindingDisposition.ACTIVE,
                        "disposition_reason": (
                            f"{_DETERMINISTIC_GROUNDING_FAILURE_PREFIX}{anchor_error}."
                        ),
                    }
                )
            )
            continue

        norm_path = _normalize_rel_path(finding.file_path)
        if norm_path is None:
            processed.append(finding)
            continue

        lines: list[str] | None = None
        verifiable = False
        seen_refs: set[str] = set()
        for idx, ref in enumerate((head_sha, prev_head_sha, base_sha)):
            if not ref or ref in seen_refs:
                continue
            seen_refs.add(ref)
            cand_lines, cand_verifiable = _read_candidate_file_lines(
                sandbox,
                worktree_path,
                ref,
                norm_path,
                prefer_worktree=use_worktree_head and idx == 0,
            )
            verifiable = verifiable or cand_verifiable
            if cand_lines is not None:
                lines = cand_lines
                break

        if lines is None and verifiable:
            if norm_path in synthetic_diff_paths or norm_path.lower() in synthetic_diff_paths:
                processed.append(finding)
                continue
            downgraded += 1
            processed.append(
                finding.model_copy(
                    update={
                        "severity": FindingSeverity.MINOR,
                        "original_severity": finding.original_severity or finding.severity,
                        "disposition": FindingDisposition.ACTIVE,
                        "disposition_reason": (
                            f"{_DETERMINISTIC_GROUNDING_FAILURE_PREFIX}"
                            f"cited file {norm_path!r} does not exist at head ({head_sha[:8]}) "
                            f"or base ({base_sha[:8]})."
                        ),
                    }
                )
            )
            continue

        if lines is not None and finding.line is not None and finding.line > len(lines):
            warned += 1
            warn_note = (
                f"{_DETERMINISTIC_GROUNDING_WARNING_PREFIX}"
                f"cited line {finding.line} exceeds {norm_path} ({len(lines)} lines)."
            )
            existing_reason = finding.disposition_reason.strip()
            combined_reason = (
                f"{existing_reason} {warn_note}".strip() if existing_reason else warn_note
            )
            processed.append(finding.model_copy(update={"disposition_reason": combined_reason}))
            continue

        processed.append(finding)

    logs: list[str] = []
    if checked > 0:
        logs.append(
            f"[Deterministic Grounding] Checked {checked} candidate blocking finding(s): "
            f"{checked - downgraded - warned} grounded, {warned} line-bound warning(s), "
            f"{downgraded} downgraded."
        )
    return processed, logs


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


def _verify_dual_anchor_causal_regression(
    finding: ReviewFinding,
    *,
    norm_path: str,
    sandbox: WorkspaceSandbox | None,
    worktree_path: Path | None,
    head_sha: str | None,
    prev_head_sha: str | None,
    delta_hunks: Mapping[str, tuple[set[int], set[int]]],
) -> tuple[bool, str]:
    """Verify dual-anchor cross-file causal regression on an untouched caller/consumer file."""
    if finding.changed_anchor is None or finding.impact_anchor is None:
        return False, "missing required changed_anchor and impact_anchor"
    if not finding.evidence_trace.strip():
        return (
            False,
            "missing execution-path evidence_trace linking delta change to failure trigger",
        )
    if sandbox is None or worktree_path is None or not head_sha:
        return False, "pinned sandbox context unavailable to verify dual anchors"

    changed_anchor = finding.changed_anchor
    impact_anchor = finding.impact_anchor

    changed_path = _normalize_rel_path(changed_anchor.file_path)
    if not changed_path or changed_path not in delta_hunks:
        return False, f"changed_anchor path {changed_anchor.file_path!r} is not in delta hunks"

    prev_hunk_lines, head_hunk_lines = delta_hunks[changed_path]
    target_hunk_lines = head_hunk_lines if changed_anchor.side == "head" else prev_hunk_lines
    if not any(
        ln in target_hunk_lines
        for ln in range(changed_anchor.start_line, changed_anchor.end_line + 1)
    ):
        return (
            False,
            f"changed_anchor {changed_path}:{changed_anchor.start_line}-{changed_anchor.end_line} "
            f"({changed_anchor.side}) does not overlap any modified/deleted delta hunk",
        )

    ok_changed, err_changed = verify_code_anchor(
        changed_anchor,
        sandbox=sandbox,
        worktree_path=worktree_path,
        head_sha=head_sha,
        prev_head_sha=prev_head_sha,
    )
    if not ok_changed:
        return False, f"changed_anchor failed verification ({err_changed})"

    if impact_anchor.side != "head":
        return False, "impact_anchor must reference pinned 'head' caller code"
    impact_path = _normalize_rel_path(impact_anchor.file_path)
    if impact_path != norm_path:
        return (
            False,
            f"impact_anchor path {impact_anchor.file_path!r} does not match finding file "
            f"{norm_path!r}",
        )

    ok_impact, err_impact = verify_code_anchor(
        impact_anchor,
        sandbox=sandbox,
        worktree_path=worktree_path,
        head_sha=head_sha,
        prev_head_sha=prev_head_sha,
    )
    if not ok_impact:
        return False, f"impact_anchor failed verification ({err_impact})"

    return True, ""


def enforce_frozen_delta_scope(
    findings: list[ReviewFinding],
    *,
    ledger: list[ReviewFinding],
    delta_changed_files: list[str],
    require_evidence_trace: bool = False,
    review_mode: ReviewMode = ReviewMode.DELTA_VERIFY,
    sandbox: WorkspaceSandbox | None = None,
    worktree_path: Path | None = None,
    head_sha: str | None = None,
    prev_head_sha: str | None = None,
    delta_diff_text: str = "",
) -> list[ReviewFinding]:
    """Enforce deterministic frozen-delta scope rules on Round >= 1 review findings.

    In `ReviewMode.DELTA_ATTACK` mode, keeps a blocking finding active ONLY when:
    (a) Its `file_path` is in `delta_changed_files`; OR
    (b) It targets an untouched caller/consumer file AND carries a control-plane-verified
        `changed_anchor` inside a delta hunk/deletion plus a verified `impact_anchor` on
        pinned `head` caller code and an `evidence_trace` linking the delta change to the
        failure trigger.
    Spoofed `origin_finding_id`, stale anchors, and blanket fileless permissions are rejected.

    In legacy `ReviewMode.DELTA_VERIFY` mode, preserves prior ledger matching + delta file
    allowance for backward compatibility.
    """
    delta_files: set[str] = {
        norm for raw in delta_changed_files if (norm := _normalize_rel_path(raw)) is not None
    }
    delta_hunks = extract_delta_hunk_lines(delta_diff_text) if delta_diff_text.strip() else {}

    if review_mode == ReviewMode.DELTA_ATTACK:
        processed_attack: list[ReviewFinding] = []
        for finding in findings:
            # Never permit spoofed origin_finding_id from isolated DELTA_ATTACK
            had_spoofed_origin = bool(finding.origin_finding_id)
            candidate = (
                finding.model_copy(update={"origin_finding_id": None})
                if had_spoofed_origin
                else finding
            )
            if not candidate.severity.blocks_merge:
                processed_attack.append(candidate)
                continue

            norm_path = _normalize_rel_path(candidate.file_path)
            if norm_path is None:
                reason = (
                    "Out-of-scope fileless blocking finding during delta_attack "
                    "(blanket fileless findings are not permitted)."
                )
                processed_attack.append(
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

            in_delta = norm_path in delta_files
            if not in_delta:
                dual_ok, dual_err = _verify_dual_anchor_causal_regression(
                    candidate,
                    norm_path=norm_path,
                    sandbox=sandbox,
                    worktree_path=worktree_path,
                    head_sha=head_sha,
                    prev_head_sha=prev_head_sha,
                    delta_hunks=delta_hunks,
                )
                if not dual_ok:
                    spoof_note = (
                        " (spoofed origin_finding_id rejected)" if had_spoofed_origin else ""
                    )
                    reason = (
                        f"Out-of-scope blocking finding on untouched file '{norm_path}' during "
                        f"delta_attack: {dual_err}{spoof_note}."
                    )
                    processed_attack.append(
                        candidate.model_copy(
                            update={
                                "severity": FindingSeverity.MINOR,
                                "original_severity": (
                                    candidate.original_severity or candidate.severity
                                ),
                                "disposition": FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
                                "disposition_reason": reason,
                            }
                        )
                    )
                    continue

            if require_evidence_trace and not _has_sufficient_evidence(candidate):
                processed_attack.append(_downgrade_missing_evidence(candidate))
                continue

            processed_attack.append(candidate)
        return processed_attack

    blocking_ledger = [
        item
        for item in ledger
        if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
    ]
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
    round_prior_ledger_closed: Sequence[bool] | None = None,
) -> tuple[bool, str]:
    """Evaluate progress-aware monotonic convergence and oscillation across review rounds.

    Distinguishes genuine closure + newly grounded delta defect (`[A] -> [B]`, where 100% of
    prior ledger obligations closed with verified anchors and the current blocking set is
    disjoint from all earlier rounds) from `[A] -> [A]`, `A -> B -> A` ping-pong, or
    non-decreasing unresolved obligations (`max_stagnant_rounds`).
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
            has_fps = idx < len(round_fingerprints)
            cur_fps = round_fingerprints[idx] if has_fps else set()
            all_earlier_fps: set[str] = (
                set().union(*round_fingerprints[:idx]) if has_fps and idx > 0 else set()
            )
            disjoint_from_earlier = bool(cur_fps) and not (cur_fps & all_earlier_fps)
            if round_prior_ledger_closed is not None and idx < len(round_prior_ledger_closed):
                closed_prior = bool(round_prior_ledger_closed[idx])
            else:
                closed_prior = disjoint_from_earlier
            if closed_prior and disjoint_from_earlier:
                break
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
        # Reconcile cleanly with `ReviewPolicyConfig`'s default `skeptic_verifier_mode="auto"`,
        # which runs LLM Skeptic only when verifier identity is genuinely heterogeneous.
        self.policy = policy or ReviewPolicyConfig()
        self.review_timeout_sec = review_timeout_sec
        self.agent_call_semaphore = agent_call_semaphore

    def _invoke_review_once(
        self,
        runner: AgentRunner,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Invoke `runner.run_review` exactly once (single-attempt, no retry/semaphore loop)."""
        sub_stop = resolve_subprocess_stop_event(stop_event)
        if sub_stop is not None and sub_stop.is_set():
            raise RuntimeError("Independent review cancelled")
        accepts_stop = False
        if sub_stop is not None:
            try:
                sig = inspect.signature(runner.run_review)
                accepts_stop = "stop_event" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_stop = False
        if accepts_stop and sub_stop is not None:
            return runner.run_review(request, stop_event=sub_stop)
        return runner.run_review(request)

    def _invoke_review(
        self,
        runner: AgentRunner,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Invoke `runner.run_review` bounded by `agent_call_semaphore` when configured."""
        sub_stop = resolve_subprocess_stop_event(stop_event)

        # Release the shared agent slot while this individual call backs off.
        wait_event = sub_stop if sub_stop is not None else threading.Event()
        delays = iter(_REVIEW_RETRY_DELAYS)
        while True:
            try:
                if self.agent_call_semaphore is None:
                    return self._invoke_review_once(runner, request, stop_event=sub_stop)
                _acquire_semaphore_cancellable(self.agent_call_semaphore, sub_stop)
                try:
                    return self._invoke_review_once(runner, request, stop_event=sub_stop)
                finally:
                    self.agent_call_semaphore.release()
            except TransientRunnerError:
                delay = next(delays, None)
                if delay is None:
                    raise
                if wait_event.is_set() or wait_event.wait(delay):
                    raise RuntimeError("Independent review cancelled") from None

    def _resolve_skeptic_identities(
        self,
        *,
        spec: SpecContract | None,
        policy: ReviewPolicyConfig,
        verifier_runner: AgentRunner,
    ) -> tuple[
        EffectiveRunnerIdentity,
        EffectiveRunnerIdentity,
        str | None,
        ReasoningEffort | None,
        RunnerRelation,
    ]:
        """Resolve effective reviewer & verifier identities, request flags, and relation."""
        from forgecruise.engine._helpers import (
            classify_runner_identity_relation,
            infer_runner_default_model,
            infer_runner_kind,
            resolve_effective_runner_identity_for_instance,
        )

        spec_review_model = spec.review_model if spec is not None else None
        spec_review_effort = spec.review_effort if spec is not None else None

        reviewer_identity = resolve_effective_runner_identity_for_instance(
            self.runner,
            requested_model=spec_review_model,
            source="spec.review_model",
        )
        verifier_kind = infer_runner_kind(verifier_runner)
        same_runner_kind = verifier_kind == reviewer_identity.runner_kind
        verifier_ctor_model = infer_runner_default_model(verifier_runner)
        reviewer_ctor_model = infer_runner_default_model(self.runner)

        if policy.skeptic_verifier_model is not None:
            skeptic_model: str | None = policy.skeptic_verifier_model
            verifier_identity = resolve_effective_runner_identity_for_instance(
                verifier_runner,
                requested_model=skeptic_model,
                source="review_policy.skeptic_verifier_model",
            )
        elif self.skeptic_verifier_runner is None or (
            same_runner_kind
            and verifier_ctor_model == reviewer_ctor_model
            and spec_review_model is not None
        ):
            skeptic_model = spec_review_model
            verifier_identity = resolve_effective_runner_identity_for_instance(
                verifier_runner,
                requested_model=skeptic_model,
                source="inherited_review_model",
            )
        else:
            skeptic_model = None
            verifier_identity = resolve_effective_runner_identity_for_instance(
                verifier_runner,
                requested_model=None,
                source="runner_default",
            )

        if policy.skeptic_verifier_effort is not None:
            skeptic_effort: ReasoningEffort | None = policy.skeptic_verifier_effort
        elif self.skeptic_verifier_runner is None or (
            same_runner_kind
            and getattr(verifier_runner, "effort", None) == getattr(self.runner, "effort", None)
        ):
            skeptic_effort = spec_review_effort
        else:
            skeptic_effort = None

        relation = classify_runner_identity_relation(reviewer_identity, verifier_identity)
        return reviewer_identity, verifier_identity, skeptic_model, skeptic_effort, relation

    def _select_skeptic_candidates(
        self,
        findings: list[ReviewFinding],
        *,
        policy: ReviewPolicyConfig,
        verifier_runner: AgentRunner,
        spec: SpecContract | None = None,
        relation: RunnerRelation | None = None,
    ) -> list[ReviewFinding]:
        mode = policy.skeptic_verifier_mode
        if mode == "off":
            return []
        if mode == "all":
            candidates = [
                item for item in findings if item.disposition == FindingDisposition.ACTIVE
            ]
        else:
            candidates = [
                item
                for item in findings
                if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
            ]
        if not candidates:
            return []
        if mode == "auto":
            from forgecruise.engine._helpers import infer_runner_kind

            if (
                isinstance(verifier_runner, MockRunner)
                or infer_runner_kind(verifier_runner) == "mock"
            ):
                return []
            resolved_relation = relation
            if resolved_relation is None:
                _, _, _, _, resolved_relation = self._resolve_skeptic_identities(
                    spec=spec,
                    policy=policy,
                    verifier_runner=verifier_runner,
                )
            if resolved_relation not in {"heterogeneous_runner", "heterogeneous_model"}:
                return []
            return candidates
        # Explicit "blocking_only" or "all" operator overrides run even for MockRunner / same-model.
        return candidates

    def _assign_stage_round_ids(
        self,
        findings: Sequence[ReviewFinding],
        *,
        run_id: str,
        round_num: int,
        stage: str | None,
        start_index: int = 1,
    ) -> list[ReviewFinding]:
        """Assign deterministic stage/round finding IDs before Skeptic dispatch."""
        prefix = f"{run_id}-{stage}-r{round_num}" if stage else f"{run_id}-r{round_num}"
        return [
            item.model_copy(
                update={
                    "id": f"{prefix}-f{idx}",
                    "run_id": run_id,
                    "round_num": round_num,
                }
            )
            for idx, item in enumerate(findings, start=start_index)
        ]

    def _dedupe_new_findings(
        self,
        new_findings: Sequence[ReviewFinding],
        *,
        retained_ledger: Sequence[ReviewFinding],
    ) -> list[ReviewFinding]:
        """Deduplicate newly discovered findings without ever dropping retained ledger items."""
        deduped: list[ReviewFinding] = []
        for finding in new_findings:
            if any(_findings_are_duplicates(retained, finding) for retained in retained_ledger):
                continue
            matched_idx: int | None = None
            for idx, existing in enumerate(deduped):
                if _findings_are_duplicates(existing, finding):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                deduped[matched_idx] = _merge_two_findings(deduped[matched_idx], finding)
            else:
                deduped.append(finding)
        return deduped

    def _run_readonly_review_call(
        self,
        runner: AgentRunner,
        request: ReviewRequest,
        *,
        worktree_path: Path,
        round_num: int,
        label: str,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Invoke a read-only review call with worktree snapshot immutability verification."""
        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        call_exc: Exception | None = None
        result: ReviewResult | None = None
        try:
            result = self._invoke_review(runner, request, stop_event=stop_event)
        except Exception as exc:
            call_exc = exc

        after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_snapshot != before_snapshot:
            raise ReadOnlyReviewViolationError(
                f"{label} mutated read-only worktree during round {round_num} "
                f"(snapshot {before_snapshot[:12]} -> {after_snapshot[:12]})."
            ) from call_exc
        if call_exc is not None:
            raise call_exc
        assert result is not None
        return result

    def _resolve_pinned_manifest(
        self,
        *,
        worktree_path: Path,
        from_sha: str,
        to_sha: str | None,
        diff_text: str,
    ) -> list[DiffManifestEntry] | None:
        """Fetch pinned `--no-renames -z` manifest when supported by `self.sandbox`."""
        getter = getattr(self.sandbox, "get_diff_manifest", None)
        if not callable(getter):
            return None
        manifest: list[DiffManifestEntry] = list(getter(worktree_path, from_sha, to_sha))
        if not manifest and diff_text.strip():
            # Allow synthetic unit-test diffs ONLY when `from_sha` equals HEAD/to_sha with zero
            # real Git changes in the worktree; distinct commits with empty manifest fail closed.
            if to_sha is not None and from_sha == to_sha:
                return None
            if to_sha is None:
                get_head = getattr(self.sandbox, "get_head_sha", None)
                if callable(get_head) and get_head(worktree_path) == from_sha:
                    return None
        return manifest

    def _run_shard_batch(
        self,
        requests: Sequence[ReviewRequest],
        *,
        max_parallel_shards: int,
        stop_event: threading.Event | None,
    ) -> list[ReviewResult]:
        """Run one or more review requests bounded by semaphore & sibling cancellation."""
        if not requests:
            return []
        if len(requests) == 1:
            return [self._invoke_review(self.runner, requests[0], stop_event=stop_event)]

        max_workers = max(1, min(len(requests), max_parallel_shards))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            cancel = threading.Event()
            shared_stop = combine_stop_events(cancel, resolve_subprocess_stop_event(stop_event))
            futures = [
                executor.submit(self._invoke_review, self.runner, req, stop_event=shared_stop)
                for req in requests
            ]
            try:
                for completed in as_completed(futures):
                    completed.result()
            except BaseException:
                cancel.set()
                for sibling in futures:
                    sibling.cancel()
                raise
            return [fut.result() for fut in futures]

    @staticmethod
    def _apply_coverage_gate_and_warning(
        result: ReviewResult,
        *,
        report: DiffCoverageReport,
        recovery_shards_run: int,
        fail_closed_on_tier1_truncation: bool,
        wall_duration_ms: int,
    ) -> ReviewResult:
        """Attach exact coverage telemetry, warning note, and mandatory Tier-1 fail-closed gate."""
        updates: dict[str, object] = {
            "diff_coverage_ratio": report.diff_coverage_ratio,
            "tier1_coverage_ratio": report.tier1_coverage_ratio,
            "truncated_bytes": report.truncated_bytes,
            "tier1_truncated_bytes": report.tier1_truncated_bytes,
            "truncated_files": list(report.truncated_files),
            "omitted_tier1_intervals": {
                fp: list(gaps) for fp, gaps in report.omitted_tier1_intervals
            },
            "wall_duration_ms": wall_duration_ms,
        }
        if report.tier1_truncated_bytes > 0:
            warning = format_coverage_truncation_warning(report)
            if warning not in result.summary:
                updates["summary"] = (
                    f"{result.summary.rstrip()} {warning}".strip()
                    if result.summary.strip()
                    else warning
                )
            if (
                fail_closed_on_tier1_truncation
                and result.completion_status == ReviewCompletionStatus.COMPLETE
            ):
                t1_pct = (
                    f"{report.tier1_coverage_ratio * 100.0:.1f}%"
                    if report.tier1_coverage_ratio is not None
                    else "0.0%"
                )
                updates["completion_status"] = ReviewCompletionStatus.INCOMPLETE
                updates["incomplete_reason"] = (
                    f"Fail-closed Tier-1 coverage gate tripped: {report.tier1_truncated_bytes} "
                    f"Tier-1 UTF-8 byte(s) remain uncovered ({t1_pct} Tier-1 coverage across "
                    f"{len(report.truncated_files)} truncated file(s)) after "
                    f"{recovery_shards_run} coverage recovery shard(s)."
                )
        return result.model_copy(update=updates)

    def _resolve_boundary_policy(self) -> BoundaryPolicyConfig:
        raw = getattr(self.sandbox, "boundary_policy", None)
        if isinstance(raw, BoundaryPolicyConfig):
            return raw
        return BoundaryPolicyConfig()

    def _execute_planned_review_pass(
        self,
        *,
        plan: DiffShardPlan,
        base_mode: ReviewMode,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        stage: str | None,
        prev_head_sha: str | None,
        ledger: list[ReviewFinding],
        full_diff_text: str,
        full_changed_files: list[str],
        active_policy: ReviewPolicyConfig,
        effective_review_timeout: int | None,
        wall_start: float,
        stop_event: threading.Event | None,
        boundary_check: PathBoundaryCheck | None = None,
        test_integrity_mode: TestIntegrityMode = TestIntegrityMode.AUDIT,
    ) -> tuple[ReviewResult, DiffCoverageReport, int]:
        """Execute planned shards + bounded Tier-1 coverage recovery and reconcile byte union."""
        max_inline = active_policy.max_inline_diff_bytes
        deadline = (
            (wall_start + effective_review_timeout)
            if effective_review_timeout is not None
            else None
        )
        immediate = resolve_subprocess_stop_event(stop_event)

        if plan.inventory_mismatch_reason is not None:
            empty_report = DiffCoverageReport(
                diff_coverage_ratio=None,
                tier1_coverage_ratio=None,
                truncated_bytes=0,
                tier1_truncated_bytes=0,
                truncated_files=(),
                total_eligible_bytes=0,
                delivered_eligible_bytes=0,
                total_tier1_bytes=0,
                delivered_tier1_bytes=0,
            )
            return (
                ReviewResult(
                    summary=plan.inventory_mismatch_reason,
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason=plan.inventory_mismatch_reason,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                ),
                empty_report,
                0,
            )

        def _build_request(
            planned: PlannedReviewShard | None,
            *,
            mode: ReviewMode,
            call_timeout: int | None,
            set_shard_meta: bool,
        ) -> ReviewRequest:
            payload = planned.shard.diff_text if planned is not None else ""
            shard_files = (
                list(planned.shard.files)
                if planned is not None and planned.shard.files
                else list(full_changed_files)
            )
            is_delta_mode = mode in {ReviewMode.DELTA_ATTACK, ReviewMode.DELTA_VERIFY}
            scoped_boundary = _scope_boundary_check_for_shard(
                boundary_check,
                shard_files=shard_files,
                test_integrity_mode=test_integrity_mode,
                is_subset=bool(set_shard_meta and planned is not None),
            )
            return ReviewRequest(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=full_diff_text if is_delta_mode else payload,
                changed_files=list(full_changed_files) if is_delta_mode else shard_files,
                review_mode=mode,
                stage=stage,
                prev_head_sha=prev_head_sha if is_delta_mode else None,
                delta_diff_text=payload if is_delta_mode else "",
                delta_changed_files=shard_files if is_delta_mode else [],
                prior_findings=list(ledger) if mode == ReviewMode.DELTA_VERIFY else [],
                shard_index=planned.shard.index if (set_shard_meta and planned) else None,
                shard_total=planned.shard.total if (set_shard_meta and planned) else None,
                max_inline_diff_bytes=max_inline,
                timeout_sec=call_timeout,
                model=spec.review_model,
                effort=spec.review_effort,
                boundary_check=scoped_boundary,
                test_integrity_mode=test_integrity_mode,
            )

        is_multi_shard = len(plan.shards) >= 2
        if base_mode == ReviewMode.FULL and (plan.sharded or is_multi_shard):
            initial_mode = ReviewMode.SHARD
            use_shard_meta = True
        elif base_mode == ReviewMode.DELTA_ATTACK:
            initial_mode = ReviewMode.DELTA_ATTACK
            use_shard_meta = is_multi_shard
        else:
            initial_mode = base_mode
            use_shard_meta = False

        if plan.shards:
            initial_requests = [
                _build_request(
                    ps,
                    mode=initial_mode,
                    call_timeout=effective_review_timeout,
                    set_shard_meta=use_shard_meta,
                )
                for ps in plan.shards
            ]
        else:
            initial_requests = [
                _build_request(
                    None,
                    mode=initial_mode,
                    call_timeout=effective_review_timeout,
                    set_shard_meta=False,
                )
            ]

        initial_results = self._run_shard_batch(
            initial_requests,
            max_parallel_shards=active_policy.max_parallel_shards,
            stop_event=stop_event,
        )

        covered_by_file: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for ps, res in zip(plan.shards, initial_results, strict=False):
            _record_delivered_spans(
                covered_by_file,
                planned_shard=ps,
                max_inline_diff_bytes=max_inline,
                runner_result=res,
            )

        report = compute_diff_coverage_report(plan.eligible_files, covered_by_file)
        all_results: list[ReviewResult] = list(initial_results)
        recovery_shards_run = 0
        next_shard_index = len(plan.shards) + 1
        all_initial_complete = all(
            res.completion_status == ReviewCompletionStatus.COMPLETE for res in initial_results
        )

        # Bounded coverage-recovery shards for uncovered Tier-1 intervals.
        remaining_recovery = active_policy.max_coverage_recovery_shards
        while (
            report.tier1_truncated_bytes > 0
            and active_policy.shard_large_diffs
            and remaining_recovery > 0
            and all_initial_complete
            and base_mode in {ReviewMode.FULL, ReviewMode.DELTA_ATTACK}
        ):
            if immediate is not None and immediate.is_set():
                raise RuntimeError("Independent review cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                break

            recovery_shards = build_tier1_recovery_shards(
                plan.eligible_files,
                covered_by_file,
                max_inline_diff_bytes=max_inline,
                max_recovery_shards=remaining_recovery,
                start_index=next_shard_index,
            )
            if not recovery_shards:
                break

            call_timeout = effective_review_timeout
            if effective_review_timeout is not None and deadline is not None:
                remaining_sec = int(deadline - time.monotonic())
                if remaining_sec <= 0:
                    break
                call_timeout = min(effective_review_timeout, max(30, remaining_sec))

            recovery_mode = (
                ReviewMode.DELTA_ATTACK
                if base_mode == ReviewMode.DELTA_ATTACK
                else ReviewMode.SHARD
            )
            recovery_requests = [
                _build_request(
                    ps,
                    mode=recovery_mode,
                    call_timeout=call_timeout,
                    set_shard_meta=True,
                )
                for ps in recovery_shards
            ]
            recovery_results = self._run_shard_batch(
                recovery_requests,
                max_parallel_shards=active_policy.max_parallel_shards,
                stop_event=stop_event,
            )
            recovery_shards_run += len(recovery_results)
            remaining_recovery -= len(recovery_results)
            next_shard_index += len(recovery_results)

            prev_uncovered = report.tier1_truncated_bytes
            for ps, res in zip(recovery_shards, recovery_results, strict=True):
                _record_delivered_spans(
                    covered_by_file,
                    planned_shard=ps,
                    max_inline_diff_bytes=max_inline,
                    runner_result=res,
                )
            all_results.extend(recovery_results)
            report = compute_diff_coverage_report(plan.eligible_files, covered_by_file)

            if any(
                res.completion_status != ReviewCompletionStatus.COMPLETE for res in recovery_results
            ):
                break
            if report.tier1_truncated_bytes >= prev_uncovered:
                # Anti-spin guard: stop if recovery shards made no net coverage progress.
                break

        wall_ms = int((time.monotonic() - wall_start) * 1000)
        if len(all_results) == 1:
            merged = all_results[0].model_copy(update={"wall_duration_ms": wall_ms})
        else:
            merged = merge_and_dedupe_shard_findings(
                all_results,
                run_id=run_id,
                round_num=round_num,
                wall_duration_ms=wall_ms,
            )
            incomplete_shards = [
                res
                for res in all_results
                if res.completion_status != ReviewCompletionStatus.COMPLETE
            ]
            if incomplete_shards:
                first_bad = incomplete_shards[0]
                merged = merged.model_copy(
                    update={
                        "completion_status": first_bad.completion_status,
                        "incomplete_reason": (
                            first_bad.incomplete_reason
                            or f"Shard review returned {first_bad.completion_status.value}."
                        ),
                    }
                )
        return merged, report, recovery_shards_run

    def _run_skeptic_pass(
        self,
        findings: list[ReviewFinding],
        *,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        stage: str | None,
        diff_text: str,
        changed_files: list[str],
        prev_head_sha: str | None,
        use_delta: bool,
        effective_review_timeout: int | None,
        active_policy: ReviewPolicyConfig,
        stop_event: threading.Event | None,
        delta_diff_text: str = "",
        council_result: CouncilExecutionResult | None = None,
    ) -> tuple[
        list[ReviewFinding],
        list[FindingVerificationVerdict],
        int,
        list[str],
        SkepticExecutionSummary | None,
    ]:
        """Run always-on deterministic grounding followed by eligible Skeptic verification."""
        allow_worktree_head = (not use_delta) and _head_matches_worktree(
            self.sandbox, worktree_path, head_sha
        )
        grounded_findings, grounding_logs = ground_candidate_blocking_findings(
            findings,
            sandbox=self.sandbox,
            worktree_path=worktree_path,
            head_sha=head_sha,
            base_sha=base_sha,
            prev_head_sha=prev_head_sha if use_delta else None,
            diff_text=diff_text,
            allow_worktree_head=allow_worktree_head,
        )

        verifier_runner = self.skeptic_verifier_runner or self.runner
        reviewer_id, verifier_id, skeptic_model, skeptic_effort, relation = (
            self._resolve_skeptic_identities(
                spec=spec,
                policy=active_policy,
                verifier_runner=verifier_runner,
            )
        )

        mode = active_policy.skeptic_verifier_mode
        raw_candidates = (
            [item for item in grounded_findings if item.disposition == FindingDisposition.ACTIVE]
            if mode == "all"
            else [
                item
                for item in grounded_findings
                if item.disposition == FindingDisposition.ACTIVE and item.severity.blocks_merge
            ]
        )

        # In auto mode after Council peer reassignment, require proven independence from ALL
        # executed contributing seat reviewers before allowing automatic refutation.
        if (
            mode == "auto"
            and raw_candidates
            and council_result is not None
            and council_result.reassigned_seats
        ):
            from forgecruise.engine._helpers import classify_runner_identity_relation

            contributors = (
                council_result.contributors_for_findings(raw_candidates)
                or council_result.executed_reviewer_identities
            )
            blocking_rel: RunnerRelation | None = None
            blocking_identity: EffectiveRunnerIdentity | None = None
            for contrib_kind, contrib_model in contributors:
                contrib_id = EffectiveRunnerIdentity(
                    runner_kind=contrib_kind,
                    requested_model=contrib_model,
                    identity_certainty="known" if contrib_model is not None else "unknown",
                    source="council_seat_executed",
                )
                contrib_rel = classify_runner_identity_relation(contrib_id, verifier_id)
                if contrib_rel not in {"heterogeneous_runner", "heterogeneous_model"} and (
                    blocking_rel is None or contrib_rel == "same_model"
                ):
                    blocking_rel = contrib_rel
                    blocking_identity = contrib_id
            if blocking_rel is not None and blocking_identity is not None:
                relation = blocking_rel
                reviewer_id = blocking_identity

        skeptic_candidates = self._select_skeptic_candidates(
            grounded_findings,
            policy=active_policy,
            verifier_runner=verifier_runner,
            spec=spec,
            relation=relation,
        )
        if not skeptic_candidates:
            if not raw_candidates:
                return grounded_findings, [], 0, grounding_logs, None

            if mode == "off":
                skip_reason = "mode_off"
            else:
                from forgecruise.engine._helpers import infer_runner_kind

                if (
                    isinstance(verifier_runner, MockRunner)
                    or infer_runner_kind(verifier_runner) == "mock"
                ):
                    skip_reason = "mock_runner"
                else:
                    skip_reason = relation

            skip_logs = list(grounding_logs)
            if mode == "auto" and skip_reason in {"same_model", "unknown_default"}:
                rev_model_label = reviewer_id.requested_model or "default"
                ver_model_label = verifier_id.requested_model or "default"
                skip_logs.append(
                    f"[Skeptic Verifier] Skipped self-audit (reason={skip_reason}, "
                    f"reviewer={reviewer_id.runner_kind}/{rev_model_label} "
                    f"[identity_certainty={reviewer_id.identity_certainty}], "
                    f"verifier={verifier_id.runner_kind}/{ver_model_label} "
                    f"[identity_certainty={verifier_id.identity_certainty}], "
                    f"candidates={len(raw_candidates)})."
                )
            skip_summary = SkepticExecutionSummary(
                mode=mode,
                invoked=False,
                completed=False,
                candidate_count=len(raw_candidates),
                confirmed_count=0,
                refuted_count=0,
                skip_reason=skip_reason,
                relation=relation,
                reviewer_identity=reviewer_id,
                verifier_identity=verifier_id,
            )
            return grounded_findings, [], 0, skip_logs, skip_summary

        skeptic_diff, skeptic_files, missing_context_ids = _extract_skeptic_context_for_findings(
            diff_text,
            skeptic_candidates,
            fallback_changed_files=changed_files,
            sandbox=self.sandbox,
            worktree_path=worktree_path,
            head_sha=head_sha,
            base_sha=base_sha,
            prev_head_sha=prev_head_sha if use_delta else None,
            allow_worktree_head=allow_worktree_head,
            delta_diff_text=delta_diff_text if use_delta else "",
        )
        context_logs = list(grounding_logs)
        if missing_context_ids:
            context_logs.append(
                "[Skeptic Verifier] Preserved "
                f"{len(missing_context_ids)} candidate(s) without refutation due to unavailable "
                f"file context ({', '.join(sorted(missing_context_ids))})."
            )

        eligible_candidates = [
            item for item in skeptic_candidates if item.id not in missing_context_ids
        ]
        if not eligible_candidates:
            skip_summary = SkepticExecutionSummary(
                mode=mode,
                invoked=False,
                completed=False,
                candidate_count=len(skeptic_candidates),
                confirmed_count=0,
                refuted_count=0,
                skip_reason="missing_context",
                relation=relation,
                reviewer_identity=reviewer_id,
                verifier_identity=verifier_id,
            )
            return grounded_findings, [], 0, context_logs, skip_summary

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
            stage=stage,
            prev_head_sha=prev_head_sha if use_delta else None,
            delta_diff_text="",
            delta_changed_files=[],
            prior_findings=eligible_candidates,
            max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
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
            context_logs.append(
                "[Skeptic Verifier] Fail-safe fallback preserved original findings after "
                f"error: {skeptic_exc}"
            )
            failed_summary = SkepticExecutionSummary(
                mode=mode,
                invoked=True,
                completed=False,
                candidate_count=len(eligible_candidates),
                confirmed_count=0,
                refuted_count=0,
                skip_reason=None,
                relation=relation,
                reviewer_identity=reviewer_id,
                verifier_identity=verifier_id,
            )
            return grounded_findings, [], 0, context_logs, failed_summary
        if skeptic_result is None:
            return grounded_findings, [], 0, context_logs, None
        if skeptic_result.completion_status != ReviewCompletionStatus.COMPLETE:
            reason = (
                skeptic_result.incomplete_reason
                or skeptic_result.summary
                or f"status={skeptic_result.completion_status.value}"
            )
            context_logs.append(
                "[Skeptic Verifier] Fail-safe fallback preserved original findings after "
                f"non-complete status ({skeptic_result.completion_status.value}): {reason}"
            )
            incomplete_summary = SkepticExecutionSummary(
                mode=mode,
                invoked=True,
                completed=False,
                candidate_count=len(eligible_candidates),
                confirmed_count=0,
                refuted_count=0,
                skip_reason=None,
                relation=relation,
                reviewer_identity=reviewer_id,
                verifier_identity=verifier_id,
            )
            return (
                grounded_findings,
                [],
                skeptic_result.duration_ms,
                context_logs,
                incomplete_summary,
            )

        verdicts = list(skeptic_result.verdicts)
        updated = apply_skeptic_verdicts(
            grounded_findings,
            verdicts,
            protected_finding_ids=missing_context_ids,
        )
        eligible_ids = {item.id for item in eligible_candidates}
        first_verdict_by_id: dict[str, FindingVerificationVerdict] = {}
        for verdict in verdicts:
            if verdict.finding_id in eligible_ids:
                first_verdict_by_id.setdefault(verdict.finding_id, verdict)
        confirmed_count = sum(1 for v in first_verdict_by_id.values() if v.confirmed)
        refuted_count = sum(
            1
            for item in updated
            if item.id in eligible_ids
            and item.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        skeptic_body = skeptic_result.output_log.strip() or skeptic_result.summary.strip()
        if skeptic_body:
            context_logs.append(f"[Skeptic Verifier] {skeptic_body}")
        completed_summary = SkepticExecutionSummary(
            mode=mode,
            invoked=True,
            completed=True,
            candidate_count=len(eligible_candidates),
            confirmed_count=confirmed_count,
            refuted_count=refuted_count,
            skip_reason=None,
            relation=relation,
            reviewer_identity=reviewer_id,
            verifier_identity=verifier_id,
        )
        return updated, verdicts, skeptic_result.duration_ms, context_logs, completed_summary

    def _execute_split_delta_review(
        self,
        *,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        stage: str | None,
        diff_text: str,
        changed_files: list[str],
        prev_head_sha: str,
        ledger: list[ReviewFinding],
        delta_diff_text: str,
        delta_changed_files: list[str],
        active_policy: ReviewPolicyConfig,
        effective_review_timeout: int | None,
        stop_event: threading.Event | None,
        boundary_check: PathBoundaryCheck | None = None,
        test_integrity_mode: TestIntegrityMode = TestIntegrityMode.AUDIT,
    ) -> ReviewResult:
        """Execute Round >= 1 split review: anchored `LEDGER_AUDIT` + isolated `DELTA_ATTACK`."""
        wall_start = time.monotonic()
        total_duration_ms = 0
        log_parts: list[str] = []
        ledger_resolutions: list[LedgerResolutionVerdict] = []
        retained_ledger: list[ReviewFinding] = []
        audit_notes: list[str] = []
        immediate = resolve_subprocess_stop_event(stop_event)

        # Sub-step 1: Anchored LEDGER_AUDIT (skipped cleanly when frozen_ledger is empty)
        if ledger:
            audit_request = ReviewRequest(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                diff_text=diff_text,
                changed_files=list(changed_files),
                review_mode=ReviewMode.LEDGER_AUDIT,
                stage=stage,
                prev_head_sha=prev_head_sha,
                delta_diff_text=delta_diff_text,
                delta_changed_files=list(delta_changed_files),
                prior_findings=list(ledger),
                max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
                timeout_sec=effective_review_timeout,
                model=spec.review_model,
                effort=spec.review_effort,
            )
            try:
                audit_result = self._run_readonly_review_call(
                    self.runner,
                    audit_request,
                    worktree_path=worktree_path,
                    round_num=round_num,
                    label="Independent ledger auditor",
                    stop_event=stop_event,
                )
            except RunnerExecutionError as exc:
                if immediate is not None and immediate.is_set():
                    raise
                diag = f"LEDGER_AUDIT protocol failure: {exc}"
                preserved = self._assign_stage_round_ids(
                    [
                        item.model_copy(
                            update={
                                "origin_finding_id": item.origin_finding_id or item.id,
                                "disposition": FindingDisposition.ACTIVE,
                                "disposition_reason": diag,
                            }
                        )
                        for item in ledger
                    ],
                    run_id=run_id,
                    round_num=round_num,
                    stage=stage,
                )
                return ReviewResult(
                    summary=f"Ledger audit failed protocol validation: {exc}",
                    findings=preserved,
                    ledger_resolutions=[],
                    completion_status=ReviewCompletionStatus.FAILED,
                    incomplete_reason=diag,
                    output_log=f"[LEDGER_AUDIT] {diag}",
                    duration_ms=total_duration_ms,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                )

            total_duration_ms += audit_result.duration_ms
            if audit_result.output_log.strip():
                log_parts.append(f"[LEDGER_AUDIT] {audit_result.output_log.strip()}")
            elif audit_result.summary.strip():
                log_parts.append(f"[LEDGER_AUDIT] {audit_result.summary.strip()}")

            if audit_result.completion_status != ReviewCompletionStatus.COMPLETE:
                diag = (
                    audit_result.incomplete_reason
                    or f"LEDGER_AUDIT returned non-complete status "
                    f"({audit_result.completion_status.value})."
                )
                preserved = self._assign_stage_round_ids(
                    [
                        item.model_copy(
                            update={
                                "origin_finding_id": item.origin_finding_id or item.id,
                                "disposition": FindingDisposition.ACTIVE,
                                "disposition_reason": diag,
                            }
                        )
                        for item in ledger
                    ],
                    run_id=run_id,
                    round_num=round_num,
                    stage=stage,
                )
                return ReviewResult(
                    summary=f"Ledger audit incomplete: {diag}",
                    findings=preserved,
                    ledger_resolutions=list(audit_result.ledger_resolutions),
                    completion_status=audit_result.completion_status,
                    incomplete_reason=diag,
                    output_log="\n\n".join(log_parts),
                    duration_ms=total_duration_ms,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                )

            ledger_resolutions = list(audit_result.ledger_resolutions)
            retained_ledger, audit_notes, protocol_error = apply_ledger_audit_resolutions(
                ledger,
                ledger_resolutions,
                sandbox=self.sandbox,
                worktree_path=worktree_path,
                head_sha=head_sha,
                prev_head_sha=prev_head_sha,
                delta_diff_text=delta_diff_text,
                round_num=round_num,
            )
            if protocol_error is not None:
                preserved = self._assign_stage_round_ids(
                    retained_ledger,
                    run_id=run_id,
                    round_num=round_num,
                    stage=stage,
                )
                return ReviewResult(
                    summary=protocol_error,
                    findings=preserved,
                    ledger_resolutions=ledger_resolutions,
                    completion_status=ReviewCompletionStatus.FAILED,
                    incomplete_reason=protocol_error,
                    output_log="\n\n".join([*log_parts, f"[LEDGER_AUDIT] {protocol_error}"]),
                    duration_ms=total_duration_ms,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                )

        # Sub-step 2: Fresh isolated zero-ledger DELTA_ATTACK with pinned manifest & coverage gate
        delta_manifest = self._resolve_pinned_manifest(
            worktree_path=worktree_path,
            from_sha=prev_head_sha,
            to_sha=head_sha,
            diff_text=delta_diff_text,
        )
        effective_delta_files = sorted(
            {
                norm
                for raw in (
                    *delta_changed_files,
                    *(entry.path for entry in (delta_manifest or ())),
                )
                if (norm := _normalize_rel_path(raw)) is not None
            }
        )
        delta_boundary = _build_delta_boundary_check(
            spec=spec,
            delta_manifest=delta_manifest,
            delta_changed_files=effective_delta_files,
            cumulative_boundary=boundary_check,
            boundary_policy=self._resolve_boundary_policy(),
            test_integrity_mode=test_integrity_mode,
        )
        delta_plan = plan_priority_diff_shards(
            delta_diff_text,
            manifest=delta_manifest,
            max_shard_bytes=active_policy.shard_diff_threshold_bytes,
            max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
            max_shards=active_policy.max_review_shards,
            shard_large_diffs=active_policy.shard_large_diffs,
        )
        if delta_plan.inventory_mismatch_reason is not None:
            preserved = self._assign_stage_round_ids(
                retained_ledger,
                run_id=run_id,
                round_num=round_num,
                stage=stage,
            )
            return ReviewResult(
                summary=delta_plan.inventory_mismatch_reason,
                findings=preserved,
                ledger_resolutions=ledger_resolutions,
                completion_status=ReviewCompletionStatus.INCOMPLETE,
                incomplete_reason=delta_plan.inventory_mismatch_reason,
                output_log="\n\n".join(
                    [*log_parts, f"[DELTA_ATTACK] {delta_plan.inventory_mismatch_reason}"]
                ),
                duration_ms=total_duration_ms,
                wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
            )

        before_attack = self.sandbox.snapshot_worktree_state(worktree_path)
        attack_exc: Exception | None = None
        attack_result: ReviewResult | None = None
        coverage_report: DiffCoverageReport | None = None
        recovery_shards_run = 0
        try:
            attack_result, coverage_report, recovery_shards_run = self._execute_planned_review_pass(
                plan=delta_plan,
                base_mode=ReviewMode.DELTA_ATTACK,
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                stage=stage,
                prev_head_sha=prev_head_sha,
                ledger=[],
                full_diff_text=diff_text,
                full_changed_files=effective_delta_files,
                active_policy=active_policy,
                effective_review_timeout=effective_review_timeout,
                wall_start=wall_start,
                stop_event=stop_event,
                boundary_check=delta_boundary,
                test_integrity_mode=test_integrity_mode,
            )
        except Exception as exc:
            attack_exc = exc

        after_attack = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_attack != before_attack:
            raise ReadOnlyReviewViolationError(
                f"Independent delta-attack reviewer mutated read-only worktree during round "
                f"{round_num} (snapshot {before_attack[:12]} -> {after_attack[:12]})."
            ) from attack_exc
        if attack_exc is not None:
            if isinstance(attack_exc, RunnerExecutionError):
                if immediate is not None and immediate.is_set():
                    raise attack_exc
                diag = f"DELTA_ATTACK protocol failure: {attack_exc}"
                preserved = self._assign_stage_round_ids(
                    retained_ledger,
                    run_id=run_id,
                    round_num=round_num,
                    stage=stage,
                )
                return ReviewResult(
                    summary=f"Delta attack failed protocol validation: {attack_exc}",
                    findings=preserved,
                    ledger_resolutions=ledger_resolutions,
                    completion_status=ReviewCompletionStatus.FAILED,
                    incomplete_reason=diag,
                    output_log="\n\n".join([*log_parts, f"[DELTA_ATTACK] {diag}"]),
                    duration_ms=total_duration_ms,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                )
            raise attack_exc

        assert attack_result is not None
        assert coverage_report is not None
        total_duration_ms += attack_result.duration_ms
        if attack_result.output_log.strip():
            log_parts.append(f"[DELTA_ATTACK] {attack_result.output_log.strip()}")
        elif attack_result.summary.strip():
            log_parts.append(f"[DELTA_ATTACK] {attack_result.summary.strip()}")

        if attack_result.completion_status != ReviewCompletionStatus.COMPLETE:
            diag = (
                attack_result.incomplete_reason
                or f"DELTA_ATTACK returned non-complete status "
                f"({attack_result.completion_status.value})."
            )
            preserved = self._assign_stage_round_ids(
                retained_ledger,
                run_id=run_id,
                round_num=round_num,
                stage=stage,
            )
            incomplete_res = ReviewResult(
                summary=f"Delta attack incomplete: {diag}",
                findings=preserved,
                ledger_resolutions=ledger_resolutions,
                completion_status=attack_result.completion_status,
                incomplete_reason=diag,
                output_log="\n\n".join(log_parts),
                duration_ms=total_duration_ms,
            )
            return self._apply_coverage_gate_and_warning(
                incomplete_res,
                report=coverage_report,
                recovery_shards_run=recovery_shards_run,
                fail_closed_on_tier1_truncation=active_policy.fail_closed_on_tier1_truncation,
                wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
            )

        scoped_new = enforce_frozen_delta_scope(
            attack_result.findings,
            ledger=[],
            delta_changed_files=effective_delta_files,
            require_evidence_trace=active_policy.require_evidence_trace,
            review_mode=ReviewMode.DELTA_ATTACK,
            sandbox=self.sandbox,
            worktree_path=worktree_path,
            head_sha=head_sha,
            prev_head_sha=prev_head_sha,
            delta_diff_text=delta_diff_text,
        )

        # Deduplicate ONLY newly discovered findings BEFORE Skeptic and BEFORE unioning
        # mandatory retained unresolved ledger findings.
        deduped_new = self._dedupe_new_findings(scoped_new, retained_ledger=retained_ledger)
        id_assigned_new = self._assign_stage_round_ids(
            deduped_new,
            run_id=run_id,
            round_num=round_num,
            stage=stage,
            start_index=1,
        )

        # Skeptic verification runs ONLY on newly discovered findings, NEVER on retained ledger!
        verified_new, skeptic_verdicts, skeptic_ms, skeptic_logs, skeptic_summary = (
            self._run_skeptic_pass(
                id_assigned_new,
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                stage=stage,
                diff_text=diff_text,
                changed_files=changed_files,
                prev_head_sha=prev_head_sha,
                use_delta=True,
                effective_review_timeout=effective_review_timeout,
                active_policy=active_policy,
                stop_event=stop_event,
                delta_diff_text=delta_diff_text,
            )
        )
        total_duration_ms += skeptic_ms
        log_parts.extend(skeptic_logs)

        id_assigned_retained = self._assign_stage_round_ids(
            retained_ledger,
            run_id=run_id,
            round_num=round_num,
            stage=stage,
            start_index=len(verified_new) + 1,
        )
        final_findings = [*verified_new, *id_assigned_retained]

        final_result = ReviewResult(
            summary=attack_result.summary,
            findings=final_findings,
            verdicts=skeptic_verdicts,
            ledger_resolutions=ledger_resolutions,
            completion_status=ReviewCompletionStatus.COMPLETE,
            incomplete_reason=None,
            output_log="\n\n".join(log_parts),
            duration_ms=total_duration_ms,
            skeptic_summary=skeptic_summary,
        )
        annotated = self._annotate_review_summary(
            final_result,
            raw_summary=attack_result.summary,
            raw_passed=attack_result.passed and not retained_ledger,
            use_delta=True,
            retained_ledger_count=len(id_assigned_retained),
            closed_ledger_count=max(0, len(ledger) - len(id_assigned_retained)),
            audit_notes=audit_notes,
        )
        return self._apply_coverage_gate_and_warning(
            annotated,
            report=coverage_report,
            recovery_shards_run=recovery_shards_run,
            fail_closed_on_tier1_truncation=active_policy.fail_closed_on_tier1_truncation,
            wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
        )

    def _annotate_review_summary(
        self,
        final_result: ReviewResult,
        *,
        raw_summary: str,
        raw_passed: bool,
        use_delta: bool,
        retained_ledger_count: int = 0,
        closed_ledger_count: int = 0,
        audit_notes: Sequence[str] = (),
    ) -> ReviewResult:
        """Build accurate control-plane summary reflecting downgrades, refutations, and ledger."""
        _ = audit_notes
        final_findings = final_result.findings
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
        downgraded_by_grounding = sum(
            1
            for item in final_findings
            if item.disposition == FindingDisposition.ACTIVE
            and item.original_severity is not None
            and item.disposition_reason.startswith(_DETERMINISTIC_GROUNDING_FAILURE_PREFIX)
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
            and not item.disposition_reason.startswith(_DETERMINISTIC_GROUNDING_FAILURE_PREFIX)
            and _SEVERITY_RANK[item.severity] < _SEVERITY_RANK[item.original_severity]
        )

        notes: list[str] = []
        if closed_ledger_count > 0:
            notes.append(f"{closed_ledger_count} prior ledger finding(s) verified resolved")
        if retained_ledger_count > 0:
            notes.append(f"{retained_ledger_count} prior ledger finding(s) retained unresolved")
        if downgraded_oos > 0:
            notes.append(f"{downgraded_oos} out-of-scope finding(s) downgraded")
        if downgraded_missing_evidence > 0:
            notes.append(
                f"{downgraded_missing_evidence} finding(s) downgraded for missing evidence"
            )
        if downgraded_by_grounding > 0:
            notes.append(
                f"{downgraded_by_grounding} finding(s) downgraded by deterministic anchor grounding"
            )
        if refuted_count > 0:
            notes.append(f"{refuted_count} finding(s) refuted by Skeptic Verifier")
        if downgraded_by_verifier > 0:
            notes.append(f"{downgraded_by_verifier} finding(s) downgraded by Skeptic Verifier")

        if notes:
            note_text = "; ".join(notes)
            if final_result.passed and not raw_passed:
                label = "Delta review" if use_delta else "Independent review"
                summary = f"{label} passed ({note_text}). Original reviewer note: {raw_summary}"
            elif not final_result.passed and raw_passed and retained_ledger_count > 0:
                summary = (
                    f"Delta review blocked ({note_text}). Original delta-attack note: {raw_summary}"
                )
            else:
                summary = f"{raw_summary} [{note_text}]"
            return final_result.model_copy(update={"summary": summary})
        return final_result

    def _execute_final_blocker_audit(
        self,
        *,
        run_id: str,
        spec: SpecContract,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        round_num: int,
        stage: str | None,
        diff_text: str,
        changed_files: list[str],
        omitted_tier1_files: Sequence[str],
        omitted_tier1_intervals: Mapping[str, Sequence[tuple[int, int]]] | None,
        active_policy: ReviewPolicyConfig,
        effective_review_timeout: int | None,
        stop_event: threading.Event | None,
        boundary_check: PathBoundaryCheck | None = None,
        test_integrity_mode: TestIntegrityMode = TestIntegrityMode.AUDIT,
    ) -> ReviewResult:
        """Execute read-only, 0-Lessons cumulative `FINAL_BLOCKER_AUDIT` bounded by subcalls."""
        wall_start = time.monotonic()
        immediate = resolve_subprocess_stop_event(stop_event)
        max_inline = active_policy.max_inline_diff_bytes

        get_head = getattr(self.sandbox, "get_head_sha", None)
        manifest_to = (
            None if (callable(get_head) and get_head(worktree_path) == head_sha) else head_sha
        )
        pinned_manifest = self._resolve_pinned_manifest(
            worktree_path=worktree_path,
            from_sha=base_sha,
            to_sha=manifest_to,
            diff_text=diff_text,
        )
        plan = plan_final_blocker_audit_subcalls(
            diff_text,
            manifest=pinned_manifest,
            max_inline_diff_bytes=max_inline,
            max_subcalls=active_policy.final_audit_max_subcalls,
            omitted_tier1_files=omitted_tier1_files,
            omitted_tier1_intervals=omitted_tier1_intervals,
        )
        if plan.inventory_mismatch_reason is not None:
            return ReviewResult(
                summary=plan.inventory_mismatch_reason,
                findings=[],
                completion_status=ReviewCompletionStatus.INCOMPLETE,
                incomplete_reason=plan.inventory_mismatch_reason,
                wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
            )

        use_subcall_meta = len(plan.shards) >= 2
        if plan.shards:
            requests = [
                ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text=ps.shard.diff_text,
                    changed_files=list(ps.shard.files) if ps.shard.files else list(changed_files),
                    review_mode=ReviewMode.FINAL_BLOCKER_AUDIT,
                    stage=stage,
                    prev_head_sha=None,
                    delta_diff_text="",
                    delta_changed_files=[],
                    prior_findings=[],
                    omitted_tier1_files=list(omitted_tier1_files),
                    shard_index=ps.shard.index if use_subcall_meta else None,
                    shard_total=ps.shard.total if use_subcall_meta else None,
                    max_inline_diff_bytes=max_inline,
                    timeout_sec=effective_review_timeout,
                    model=spec.review_model,
                    effort=spec.review_effort,
                    boundary_check=_scope_boundary_check_for_shard(
                        boundary_check,
                        shard_files=(
                            list(ps.shard.files) if ps.shard.files else list(changed_files)
                        ),
                        test_integrity_mode=test_integrity_mode,
                        is_subset=use_subcall_meta,
                    ),
                    test_integrity_mode=test_integrity_mode,
                )
                for ps in plan.shards
            ]
        else:
            requests = [
                ReviewRequest(
                    run_id=run_id,
                    spec=spec,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    round_num=round_num,
                    diff_text="",
                    changed_files=list(changed_files),
                    review_mode=ReviewMode.FINAL_BLOCKER_AUDIT,
                    stage=stage,
                    prev_head_sha=None,
                    delta_diff_text="",
                    delta_changed_files=[],
                    prior_findings=[],
                    omitted_tier1_files=list(omitted_tier1_files),
                    max_inline_diff_bytes=max_inline,
                    timeout_sec=effective_review_timeout,
                    model=spec.review_model,
                    effort=spec.review_effort,
                    boundary_check=_scope_boundary_check_for_shard(
                        boundary_check,
                        shard_files=changed_files,
                        test_integrity_mode=test_integrity_mode,
                        is_subset=False,
                    ),
                    test_integrity_mode=test_integrity_mode,
                )
            ]

        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        audit_exc: Exception | None = None
        subcall_results: list[ReviewResult] | None = None
        try:
            subcall_results = self._run_shard_batch(
                requests,
                max_parallel_shards=active_policy.max_parallel_shards,
                stop_event=stop_event,
            )
        except Exception as exc:
            audit_exc = exc

        after_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        if after_snapshot != before_snapshot:
            raise ReadOnlyReviewViolationError(
                f"Independent final blocker auditor mutated read-only worktree during round "
                f"{round_num} (snapshot {before_snapshot[:12]} -> {after_snapshot[:12]})."
            ) from audit_exc
        if audit_exc is not None:
            if isinstance(audit_exc, RunnerExecutionError):
                if immediate is not None and immediate.is_set():
                    raise audit_exc
                diag = f"FINAL_BLOCKER_AUDIT protocol/execution failure: {audit_exc}"
                return ReviewResult(
                    summary=f"Final blocker audit failed: {audit_exc}",
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason=diag,
                    output_log=f"[FINAL_BLOCKER_AUDIT] {diag}",
                    duration_ms=0,
                    wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
                )
            raise audit_exc

        assert subcall_results is not None
        covered_by_file: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for ps, res in zip(plan.shards, subcall_results, strict=False):
            _record_delivered_spans(
                covered_by_file,
                planned_shard=ps,
                max_inline_diff_bytes=max_inline,
                runner_result=res,
            )
        report = compute_diff_coverage_report(plan.eligible_files, covered_by_file)
        wall_ms = int((time.monotonic() - wall_start) * 1000)

        if len(subcall_results) == 1:
            raw_result = subcall_results[0].model_copy(update={"wall_duration_ms": wall_ms})
        else:
            raw_result = merge_and_dedupe_shard_findings(
                subcall_results,
                run_id=run_id,
                round_num=round_num,
                wall_duration_ms=wall_ms,
            )
            incomplete_subs = [
                res
                for res in subcall_results
                if res.completion_status != ReviewCompletionStatus.COMPLETE
            ]
            if incomplete_subs:
                first_bad = incomplete_subs[0]
                raw_result = raw_result.model_copy(
                    update={
                        "completion_status": first_bad.completion_status,
                        "incomplete_reason": (
                            first_bad.incomplete_reason
                            or f"Final blocker audit subcall returned "
                            f"{first_bad.completion_status.value}."
                        ),
                    }
                )

        # Cumulative audit: NO delta-only scope filter!
        if active_policy.require_evidence_trace:
            scoped_findings = enforce_evidence_requirement(raw_result.findings)
        else:
            scoped_findings = list(raw_result.findings)

        final_findings = self._assign_stage_round_ids(
            scoped_findings,
            run_id=run_id,
            round_num=round_num,
            stage=stage,
        )

        total_duration_ms = raw_result.duration_ms
        log_parts: list[str] = []
        if raw_result.output_log.strip():
            log_parts.append(raw_result.output_log.strip())

        skeptic_summary: SkepticExecutionSummary | None = None
        if raw_result.completion_status == ReviewCompletionStatus.COMPLETE:
            (
                final_findings,
                skeptic_verdicts,
                skeptic_ms,
                skeptic_logs,
                skeptic_summary,
            ) = self._run_skeptic_pass(
                final_findings,
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                stage=stage,
                diff_text=diff_text,
                changed_files=changed_files,
                prev_head_sha=None,
                use_delta=False,
                effective_review_timeout=effective_review_timeout,
                active_policy=active_policy,
                stop_event=stop_event,
            )
            total_duration_ms += skeptic_ms
            log_parts.extend(skeptic_logs)
        else:
            skeptic_verdicts = []

        final_result = raw_result.model_copy(
            update={
                "findings": final_findings,
                "verdicts": skeptic_verdicts,
                "duration_ms": total_duration_ms,
                "output_log": "\n\n".join(log_parts),
                "skeptic_summary": skeptic_summary,
            }
        )
        annotated = self._annotate_review_summary(
            final_result,
            raw_summary=raw_result.summary,
            raw_passed=raw_result.passed,
            use_delta=False,
        )
        return self._apply_coverage_gate_and_warning(
            annotated,
            report=report,
            recovery_shards_run=0,
            fail_closed_on_tier1_truncation=active_policy.fail_closed_on_tier1_truncation,
            wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
        )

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
        stage: str | None = None,
        prev_head_sha: str | None = None,
        prior_findings: list[ReviewFinding] | None = None,
        policy: ReviewPolicyConfig | None = None,
        review_mode: ReviewMode | None = None,
        omitted_tier1_files: Sequence[str] | None = None,
        omitted_tier1_intervals: Mapping[str, Sequence[tuple[int, int]]] | None = None,
        boundary_check: PathBoundaryCheck | None = None,
        test_integrity_mode: TestIntegrityMode | None = None,
        stop_event: threading.Event | None = None,
        council_plan: CouncilExecutionPlan | None = None,
        council_runner_resolver: Callable[[int, ResolvedCouncilMember], AgentRunner] | None = None,
        council_member_targets: Sequence[BoundCouncilTarget] | None = None,
        council_primary_target: BoundCouncilTarget | None = None,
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

        wall_start = time.monotonic()
        active_policy = policy or self.policy
        effective_review_timeout = spec.review_timeout_sec or self.review_timeout_sec
        effective_test_integrity_mode = (
            test_integrity_mode
            if test_integrity_mode is not None
            else self._resolve_boundary_policy().test_integrity_mode
        )

        if review_mode == ReviewMode.FINAL_BLOCKER_AUDIT:
            return self._execute_final_blocker_audit(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                stage=stage,
                diff_text=diff_text,
                changed_files=changed_files,
                omitted_tier1_files=tuple(omitted_tier1_files or ()),
                omitted_tier1_intervals=omitted_tier1_intervals,
                active_policy=active_policy,
                effective_review_timeout=effective_review_timeout,
                stop_event=stop_event,
                boundary_check=boundary_check,
                test_integrity_mode=effective_test_integrity_mode,
            )

        use_blocking_council = (
            stage == "converge"
            and review_mode in (None, ReviewMode.FULL)
            and council_plan is not None
            and council_plan.is_blocking
        )

        ledger = build_issue_ledger(prior_findings or [])
        use_delta = (
            not use_blocking_council
            and round_num >= 1
            and active_policy.scope_policy == ReviewScopePolicy.FROZEN_DELTA
            and prev_head_sha is not None
        )

        if use_delta and review_mode != ReviewMode.DELTA_VERIFY:
            assert prev_head_sha is not None
            delta_diff_text, delta_changed_files = self.sandbox.get_diff_between(
                worktree_path, prev_head_sha, head_sha
            )
            return self._execute_split_delta_review(
                run_id=run_id,
                spec=spec,
                worktree_path=worktree_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=round_num,
                stage=stage,
                diff_text=diff_text,
                changed_files=changed_files,
                prev_head_sha=prev_head_sha,
                ledger=ledger,
                delta_diff_text=delta_diff_text,
                delta_changed_files=delta_changed_files,
                active_policy=active_policy,
                effective_review_timeout=effective_review_timeout,
                stop_event=stop_event,
                boundary_check=boundary_check,
                test_integrity_mode=effective_test_integrity_mode,
            )

        effective_mode = ReviewMode.FULL
        delta_diff_text = ""
        delta_changed_files = []
        if use_delta:
            assert prev_head_sha is not None
            effective_mode = ReviewMode.DELTA_VERIFY
            delta_diff_text, delta_changed_files = self.sandbox.get_diff_between(
                worktree_path, prev_head_sha, head_sha
            )

        target_diff = delta_diff_text if use_delta else diff_text
        if use_delta:
            assert prev_head_sha is not None
            manifest_from = prev_head_sha
            manifest_to: str | None = head_sha
        else:
            manifest_from = base_sha
            get_head = getattr(self.sandbox, "get_head_sha", None)
            manifest_to = (
                None if (callable(get_head) and get_head(worktree_path) == head_sha) else head_sha
            )

        pinned_manifest = self._resolve_pinned_manifest(
            worktree_path=worktree_path,
            from_sha=manifest_from,
            to_sha=manifest_to,
            diff_text=target_diff,
        )
        effective_boundary = (
            _build_delta_boundary_check(
                spec=spec,
                delta_manifest=pinned_manifest,
                delta_changed_files=delta_changed_files,
                cumulative_boundary=boundary_check,
                boundary_policy=self._resolve_boundary_policy(),
                test_integrity_mode=effective_test_integrity_mode,
            )
            if use_delta
            else boundary_check
        )
        if use_blocking_council:
            plan = plan_priority_diff_shards(
                diff_text,
                manifest=pinned_manifest,
                max_shard_bytes=active_policy.shard_diff_threshold_bytes,
                max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
                max_shards=1,
                shard_large_diffs=False,
            )
        else:
            plan = plan_priority_diff_shards(
                target_diff,
                manifest=pinned_manifest,
                max_shard_bytes=active_policy.shard_diff_threshold_bytes,
                max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
                max_shards=active_policy.max_review_shards,
                shard_large_diffs=(
                    active_policy.shard_large_diffs and effective_mode == ReviewMode.FULL
                ),
            )
        if plan.inventory_mismatch_reason is not None:
            return ReviewResult(
                summary=plan.inventory_mismatch_reason,
                findings=[],
                completion_status=ReviewCompletionStatus.INCOMPLETE,
                incomplete_reason=plan.inventory_mismatch_reason,
                wall_duration_ms=int((time.monotonic() - wall_start) * 1000),
            )

        before_snapshot = self.sandbox.snapshot_worktree_state(worktree_path)
        review_exc: Exception | None = None
        raw_result: ReviewResult | None = None
        council_result: CouncilExecutionResult | None = None
        coverage_report: DiffCoverageReport | None = None
        recovery_shards_run = 0
        try:
            if use_blocking_council:
                assert council_plan is not None and council_plan.trigger is not None
                trigger_reason = council_plan.trigger
                seat_runner_fn = (
                    None
                    if council_member_targets is not None
                    else (council_runner_resolver or (lambda _idx, _member: self.runner))
                )
                council_diff_text = plan.shards[0].shard.diff_text if plan.shards else diff_text

                def _check_worktree_integrity() -> str | None:
                    current = self.sandbox.snapshot_worktree_state(worktree_path)
                    if current != before_snapshot:
                        return (
                            f"Independent reviewer mutated read-only worktree during round "
                            f"{round_num} (snapshot {before_snapshot[:12]} -> {current[:12]})."
                        )
                    return None

                def _invoke_council_seat(
                    seat_runner: AgentRunner,
                    seat_request: ReviewRequest,
                    *,
                    stop_event: threading.Event | None = None,
                ) -> ReviewResult:
                    enriched_req = seat_request.model_copy(
                        update={
                            "boundary_check": effective_boundary,
                            "test_integrity_mode": effective_test_integrity_mode,
                        }
                    )
                    return self._invoke_review_once(
                        seat_runner, enriched_req, stop_event=stop_event
                    )

                council_result = execute_council_seats(
                    plan=council_plan,
                    run_id=run_id,
                    round_num=round_num,
                    worktree_path=worktree_path,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    diff_text=council_diff_text,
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
                    member_targets=council_member_targets,
                    primary_target=council_primary_target,
                    invoke_fn=_invoke_council_seat,
                    stop_event=stop_event,
                    agent_call_semaphore=self.agent_call_semaphore,
                    worktree_integrity_check=_check_worktree_integrity,
                    transient_retry_delays=_REVIEW_RETRY_DELAYS,
                    max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
                )
                raw_result = council_result.merged_result
            else:
                raw_result, coverage_report, recovery_shards_run = (
                    self._execute_planned_review_pass(
                        plan=plan,
                        base_mode=effective_mode,
                        run_id=run_id,
                        spec=spec,
                        worktree_path=worktree_path,
                        base_sha=base_sha,
                        head_sha=head_sha,
                        round_num=round_num,
                        stage=stage,
                        prev_head_sha=prev_head_sha if use_delta else None,
                        ledger=ledger if use_delta else [],
                        full_diff_text=diff_text,
                        full_changed_files=delta_changed_files if use_delta else changed_files,
                        active_policy=active_policy,
                        effective_review_timeout=effective_review_timeout,
                        wall_start=wall_start,
                        stop_event=stop_event,
                        boundary_check=effective_boundary,
                        test_integrity_mode=effective_test_integrity_mode,
                    )
                )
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

        if use_blocking_council and council_result is not None:
            covered_by_file: dict[str, list[tuple[int, int]]] = defaultdict(list)
            if plan.shards:
                max_seat_omitted = max(
                    (
                        max(0, seat.review_result.truncated_bytes)
                        for seat in council_result.seat_results
                        if seat.status == "ok" and seat.review_result is not None
                    ),
                    default=0,
                )
                _record_delivered_spans(
                    covered_by_file,
                    planned_shard=plan.shards[0],
                    max_inline_diff_bytes=active_policy.max_inline_diff_bytes,
                    runner_result=(
                        ReviewResult(summary="", truncated_bytes=max_seat_omitted)
                        if max_seat_omitted > 0
                        else None
                    ),
                )
            coverage_report = compute_diff_coverage_report(plan.eligible_files, covered_by_file)

        if use_delta:
            scoped_findings = enforce_frozen_delta_scope(
                raw_result.findings,
                ledger=ledger,
                delta_changed_files=delta_changed_files,
                require_evidence_trace=active_policy.require_evidence_trace,
                review_mode=ReviewMode.DELTA_VERIFY,
            )
        elif active_policy.require_evidence_trace:
            scoped_findings = enforce_evidence_requirement(raw_result.findings)
        else:
            scoped_findings = list(raw_result.findings)

        final_findings = self._assign_stage_round_ids(
            scoped_findings,
            run_id=run_id,
            round_num=round_num,
            stage=stage,
        )

        total_duration_ms = raw_result.duration_ms
        log_parts: list[str] = []
        if raw_result.output_log.strip():
            log_parts.append(raw_result.output_log.strip())

        (
            final_findings,
            skeptic_verdicts,
            skeptic_ms,
            skeptic_logs,
            skeptic_summary,
        ) = self._run_skeptic_pass(
            final_findings,
            run_id=run_id,
            spec=spec,
            worktree_path=worktree_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=round_num,
            stage=stage,
            diff_text=diff_text,
            changed_files=changed_files,
            prev_head_sha=prev_head_sha,
            use_delta=use_delta,
            effective_review_timeout=effective_review_timeout,
            active_policy=active_policy,
            stop_event=stop_event,
            delta_diff_text=delta_diff_text,
            council_result=council_result,
        )
        total_duration_ms += skeptic_ms
        log_parts.extend(skeptic_logs)

        final_result = raw_result.model_copy(
            update={
                "findings": final_findings,
                "verdicts": skeptic_verdicts,
                "duration_ms": total_duration_ms,
                "output_log": "\n\n".join(log_parts),
                "skeptic_summary": skeptic_summary,
            }
        )
        annotated = self._annotate_review_summary(
            final_result,
            raw_summary=raw_result.summary,
            raw_passed=raw_result.passed,
            use_delta=use_delta,
        )
        wall_ms = int((time.monotonic() - wall_start) * 1000)
        if coverage_report is not None:
            final_out = self._apply_coverage_gate_and_warning(
                annotated,
                report=coverage_report,
                recovery_shards_run=recovery_shards_run,
                fail_closed_on_tier1_truncation=active_policy.fail_closed_on_tier1_truncation,
                wall_duration_ms=wall_ms,
            )
        else:
            final_out = annotated.model_copy(update={"wall_duration_ms": wall_ms})

        if use_blocking_council and council_result is not None and on_council_completed is not None:
            final_complete = final_out.completion_status == ReviewCompletionStatus.COMPLETE
            final_verdict = compute_engine_council_verdict(
                complete=final_complete,
                findings=final_out.findings,
            )
            final_error_summary = (
                ""
                if final_complete
                else redact_text(final_out.incomplete_reason or final_out.summary)
            )
            on_council_completed(
                CouncilExecutionResult(
                    plan=council_result.plan,
                    seat_results=council_result.seat_results,
                    findings=list(final_out.findings),
                    merged_result=final_out,
                    verdict=final_verdict,
                    complete=final_complete,
                    duration_ms=final_out.duration_ms,
                    error_summary=final_error_summary,
                )
            )

        return final_out
