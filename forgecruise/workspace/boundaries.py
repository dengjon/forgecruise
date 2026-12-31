"""Path normalization, boundary governance, content-addressed grants, and symlink guards."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forgecruise.config import (
    BoundaryPolicyConfig,
    SubmoduleMode,
    _has_control_chars,
    compute_boundary_policy_digest,
)
from forgecruise.models import (
    AllowedPathsMode,
    ApprovedPathBlob,
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    ChangedFileStatus,
    DiffBudgetStats,
    FileChangeKind,
    FindingDisposition,
    PathBoundaryCheck,
    ReviewFinding,
    SpecContract,
    TestIntegrityMode,
    compute_spec_sha,
)
from forgecruise.projections import redact_text
from forgecruise.workspace.processes import (
    WorkspaceError,
    _run_git_hardened,
    _split_nul_paths,
    _truncate_utf8_bytes,
    _validate_pinned_rev,
)

_MAX_UNTRACKED_LINECOUNT_BYTES: int = 2 * 1024 * 1024
_PYTHON_CACHES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})
_BUILD_DIRS = _PYTHON_CACHES | {
    "node_modules",
    "dist",
    "build",
    ".venv",
    ".eggs",
    "htmlcov",
    "coverage",
}


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repository glob pattern (`**`, `*`, `?`) into an anchored regex."""
    i = 0
    n = len(pattern)
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out), re.DOTALL)


def _normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path preserving dotfiles/dotdirs and Unicode NFC."""
    cleaned = unicodedata.normalize("NFC", raw.strip()).replace("\\", "/")
    if not cleaned:
        return ""
    trailing_slash = cleaned.endswith("/")
    parts = [part for part in cleaned.split("/") if part not in {"", "."}]
    if not parts:
        return "." if "." in cleaned else ""
    joined = "/".join(parts)
    return f"{joined}/" if trailing_slash else joined


def match_repo_path_rule(rel_path: str, rule: str, *, case_insensitive: bool = False) -> bool:
    """Return True if `rel_path` matches directory prefix, exact path, or glob `rule`."""
    norm_path = _normalize_repo_rel_path(rel_path)
    norm_rule = _normalize_repo_rel_path(rule)
    if not norm_path or norm_path == "." or not norm_rule:
        return False
    if norm_rule == ".":
        return True

    if case_insensitive:
        norm_path = norm_path.casefold()
        norm_rule = norm_rule.casefold()

    if any(ch in norm_rule for ch in ("*", "?")):
        pattern = norm_rule + "**" if norm_rule.endswith("/") else norm_rule
        return bool(_glob_to_regex(pattern).fullmatch(norm_path))
    if norm_rule.endswith("/"):
        return norm_path.startswith(norm_rule)

    return norm_path == norm_rule or norm_path.startswith(f"{norm_rule}/")


def _segment_may_overlap(seg_a: str, seg_b: str) -> bool:
    """Conservatively return True if two single path segments can match a common name."""
    if seg_a == seg_b:
        return True
    glob_a = "*" in seg_a or "?" in seg_a
    glob_b = "*" in seg_b or "?" in seg_b
    if not glob_a and not glob_b:
        return False
    if not glob_a:
        return bool(_glob_to_regex(seg_b).match(seg_a))
    if not glob_b:
        return bool(_glob_to_regex(seg_a).match(seg_b))
    pre_a = seg_a.split("*", 1)[0].split("?", 1)[0]
    pre_b = seg_b.split("*", 1)[0].split("?", 1)[0]
    if pre_a[: min(len(pre_a), len(pre_b))] != pre_b[: min(len(pre_a), len(pre_b))]:
        return False
    suf_a = seg_a.rsplit("*", 1)[-1].rsplit("?", 1)[-1]
    suf_b = seg_b.rsplit("*", 1)[-1].rsplit("?", 1)[-1]
    min_suf = min(len(suf_a), len(suf_b))
    return not min_suf or suf_a[-min_suf:] == suf_b[-min_suf:]


def _path_rules_may_overlap(rule_a: str, rule_b: str) -> bool:
    norm_a = _normalize_repo_rel_path(rule_a)
    norm_b = _normalize_repo_rel_path(rule_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == "." or norm_b == ".":
        return True
    segs_a = [seg for seg in norm_a.rstrip("/").split("/") if seg]
    segs_b = [seg for seg in norm_b.rstrip("/").split("/") if seg]
    dir_a, dir_b = norm_a.endswith("/"), norm_b.endswith("/")
    prefix_a = dir_a or not any(ch in norm_a for ch in ("*", "?")) or segs_a[-1] == "**"
    prefix_b = dir_b or not any(ch in norm_b for ch in ("*", "?")) or segs_b[-1] == "**"
    for seg_a, seg_b in zip(segs_a, segs_b, strict=False):
        if "**" in seg_a or "**" in seg_b:
            return True
        if not _segment_may_overlap(seg_a, seg_b):
            return False
    if len(segs_a) == len(segs_b):
        return not ((dir_a and not prefix_b) or (dir_b and not prefix_a))
    if len(segs_a) < len(segs_b):
        return prefix_a or segs_b[len(segs_a)] == "**"
    return prefix_b or segs_a[len(segs_b)] == "**"


def paths_may_overlap(
    paths_a: list[str],
    paths_b: list[str],
    *,
    authorized_protected_a: list[str] | None = None,
    authorized_protected_b: list[str] | None = None,
) -> bool:
    """Conservatively return True if two path scopes can match a common path.

    Includes optional `authorized_protected_paths` alongside `allowed_paths`. Returns True when
    either `allowed_paths` list is empty (unrestricted Spec conservatively conflicts with any
    sibling Spec on the same branch under `path_overlap_policy: defer`).
    """
    if not paths_a or not paths_b:
        return True
    effective_a = [*paths_a, *(authorized_protected_a or ())]
    effective_b = [*paths_b, *(authorized_protected_b or ())]
    norm_list_a = [norm for raw in effective_a if (norm := _normalize_repo_rel_path(raw))]
    norm_list_b = [norm for raw in effective_b if (norm := _normalize_repo_rel_path(raw))]
    if not norm_list_a or not norm_list_b:
        return True
    return any(
        _path_rules_may_overlap(rule_a, rule_b) for rule_a in norm_list_a for rule_b in norm_list_b
    )


def _display_path(path: str) -> str:
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def _ambiguous_path(path: str) -> bool:
    return (
        path != path.strip()
        or "\\" in path
        or path != _display_path(path)
        or not unicodedata.is_normalized("NFC", path)
    )


def _is_unsafe_repo_path(path: str) -> bool:
    if not path or "\x00" in path or _ambiguous_path(path):
        return True
    if path.startswith("/"):
        return True
    parts = [part for part in path.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        return True
    return parts[0].casefold() == ".git"


@dataclass(frozen=True)
class _RawDiffRecord:
    raw_path: str
    norm_path: str
    display_path: str
    status_code: str
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str


def _parse_raw_diff_z(raw_stdout: str) -> list[_RawDiffRecord]:
    """Parse `git diff --raw --no-renames --no-abbrev -z` output fail-closed."""
    tokens = raw_stdout.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise WorkspaceError(
            "Malformed git diff --raw --no-renames -z output (odd NUL token count)"
        )
    records: list[_RawDiffRecord] = []
    for meta, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
        fields = meta.lstrip(":").split()
        if len(fields) != 5:
            raise WorkspaceError(f"Malformed git diff --raw metadata record: {meta!r}")
        old_mode, new_mode, old_oid, new_oid, status_raw = fields
        status_code = status_raw[:1].upper() or "M"
        norm_path = _normalize_repo_rel_path(raw_path)
        display_path = _display_path(norm_path if (norm_path and norm_path != ".") else raw_path)
        records.append(
            _RawDiffRecord(
                raw_path=raw_path,
                norm_path=norm_path,
                display_path=display_path,
                status_code=status_code,
                old_mode=old_mode,
                new_mode=new_mode,
                old_oid=old_oid,
                new_oid=new_oid,
            )
        )
    return records


def _status_code_to_change_kind(status_code: str) -> FileChangeKind:
    if status_code == "A":
        return FileChangeKind.ADDED
    if status_code == "D":
        return FileChangeKind.DELETED
    return FileChangeKind.MODIFIED


def _lookup_pinned_blob(
    worktree_path: Path,
    ref: str,
    literal_path: str,
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> tuple[str | None, str | None]:
    """Return `(blob_oid, mode)` for exact `literal_path` at `ref`, or `(None, None)` if absent."""
    return _lookup_pinned_blobs_batch(
        worktree_path, ref, [literal_path], git_bin=git_bin, timeout_sec=timeout_sec
    )[literal_path]


def _lookup_pinned_blobs_batch(
    worktree_path: Path,
    ref: str,
    literal_paths: Sequence[str],
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
    allow_symlinks: bool = False,
) -> dict[str, tuple[str | None, str | None]]:
    """Batch-lookup `(blob_oid, mode)` for exact literal paths at `ref`."""
    cleaned_ref = ref.strip()
    if not cleaned_ref or cleaned_ref.startswith("-"):
        raise WorkspaceError(f"Invalid Git ref for blob lookup: {ref!r}")
    unique_paths = sorted(set(literal_paths))
    for literal_path in unique_paths:
        if _is_unsafe_repo_path(literal_path) or literal_path.endswith("/"):
            raise WorkspaceError(f"Unsafe literal path for boundary grant: {literal_path!r}")
    results: dict[str, tuple[str | None, str | None]] = {p: (None, None) for p in unique_paths}
    if not unique_paths:
        return results

    # ls-tree expands directory pathspecs when queried alongside descendants.
    # Separate depths so a file/directory replacement is always an exact lookup.
    by_depth: dict[int, list[str]] = {}
    for path in unique_paths:
        by_depth.setdefault(path.count("/"), []).append(path)
    chunks = (
        group[idx : idx + 500] for group in by_depth.values() for idx in range(0, len(group), 500)
    )
    for chunk in chunks:
        expected_chunk = set(chunk)
        proc = _run_git_hardened(
            ["ls-tree", "-z", cleaned_ref, "--", *chunk],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            filesystem_io=True,
            literal_pathspecs=True,
            check=True,
        )
        seen: set[str] = set()
        for rec in proc.stdout.split("\x00"):
            if not rec:
                continue
            if "\t" not in rec:
                raise WorkspaceError(f"Malformed ls-tree record at {cleaned_ref}: {rec!r}")
            meta, returned_path = rec.split("\t", 1)
            if returned_path not in expected_chunk or returned_path in seen:
                raise WorkspaceError(
                    f"Unexpected ls-tree path {returned_path!r} for literal batch at {cleaned_ref}"
                )
            parts = meta.split(" ", 2)
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed ls-tree metadata: {meta!r}")
            mode, obj_type, oid = parts
            seen.add(returned_path)
            if (mode, obj_type) == ("040000", "tree"):
                # No file here. Descendants are independent diff/grant entries.
                continue
            if obj_type != "blob" or mode == "160000" or (mode == "120000" and not allow_symlinks):
                raise WorkspaceError(
                    f"Unsupported Git entry for boundary grant at {returned_path!r} "
                    f"(type={obj_type!r}, mode={mode!r})"
                )
            results[returned_path] = (oid, mode)
    return results


def snapshot_path_blobs(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    paths: list[str],
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> list[ApprovedPathBlob]:
    """Snapshot exact literal Git blob OIDs and file modes at `base_sha` and `head_sha`."""
    unique_paths = sorted(set(paths))
    base_map = _lookup_pinned_blobs_batch(
        worktree_path, base_sha, unique_paths, git_bin=git_bin, timeout_sec=timeout_sec
    )
    head_map = _lookup_pinned_blobs_batch(
        worktree_path, head_sha, unique_paths, git_bin=git_bin, timeout_sec=timeout_sec
    )
    entries: list[ApprovedPathBlob] = []
    for literal_path in unique_paths:
        base_oid, base_mode = base_map[literal_path]
        head_oid, head_mode = head_map[literal_path]
        entries.append(
            ApprovedPathBlob(
                path=literal_path,
                base_blob_oid=base_oid,
                base_mode=base_mode,
                head_blob_oid=head_oid,
                head_mode=head_mode,
            )
        )
    return entries


def verify_boundary_grant(
    worktree_path: Path,
    base_sha: str,
    head_sha: str,
    spec_sha: str,
    policy_digest: str,
    grant: BoundaryApprovalGrant,
    *,
    git_bin: str = "git",
    timeout_sec: float = 120.0,
) -> set[str]:
    """Return ONLY exact literal paths whose blobs, modes, and commit lineage match `grant`."""
    cleaned_base = base_sha.strip()
    cleaned_head = head_sha.strip()
    cleaned_grant_head = grant.head_sha.strip()
    if (
        not cleaned_base
        or cleaned_base.startswith("-")
        or not cleaned_head
        or cleaned_head.startswith("-")
        or not cleaned_grant_head
        or cleaned_grant_head.startswith("-")
        or not spec_sha.strip()
        or not policy_digest.strip()
    ):
        return set()

    if (
        grant.base_sha != cleaned_base
        or grant.spec_sha != spec_sha.strip()
        or grant.policy_digest != policy_digest.strip()
    ):
        return set()

    if cleaned_head != cleaned_grant_head:
        anc = _run_git_hardened(
            ["merge-base", "--is-ancestor", cleaned_grant_head, cleaned_head],
            cwd=worktree_path,
            git_bin=git_bin,
            timeout_sec=timeout_sec,
            check=False,
        )
        if anc.returncode != 0:
            return set()

    eligible_entries = [
        entry
        for entry in grant.approved_entries
        if not (_is_unsafe_repo_path(entry.path) or entry.path.endswith("/"))
        and not (entry.base_blob_oid is None and entry.head_blob_oid is None)
    ]
    if not eligible_entries:
        return set()

    paths = [entry.path for entry in eligible_entries]
    try:
        base_map = _lookup_pinned_blobs_batch(
            worktree_path, cleaned_base, paths, git_bin=git_bin, timeout_sec=timeout_sec
        )
        head_map = _lookup_pinned_blobs_batch(
            worktree_path, cleaned_head, paths, git_bin=git_bin, timeout_sec=timeout_sec
        )
    except WorkspaceError:
        # Fall back to per-entry lookup so one invalid/non-blob path does not abort other entries.
        verified: set[str] = set()
        for entry in eligible_entries:
            try:
                cur_base_oid, cur_base_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_base,
                    entry.path,
                    git_bin=git_bin,
                    timeout_sec=timeout_sec,
                )
                cur_head_oid, cur_head_mode = _lookup_pinned_blob(
                    worktree_path,
                    cleaned_head,
                    entry.path,
                    git_bin=git_bin,
                    timeout_sec=timeout_sec,
                )
            except WorkspaceError:
                continue
            if (
                cur_base_oid == entry.base_blob_oid
                and cur_base_mode == entry.base_mode
                and cur_head_oid == entry.head_blob_oid
                and cur_head_mode == entry.head_mode
            ):
                verified.add(entry.path)
        return verified

    verified = set()
    for entry in eligible_entries:
        cur_base_oid, cur_base_mode = base_map[entry.path]
        cur_head_oid, cur_head_mode = head_map[entry.path]
        if (
            cur_base_oid == entry.base_blob_oid
            and cur_base_mode == entry.base_mode
            and cur_head_oid == entry.head_blob_oid
            and cur_head_mode == entry.head_mode
        ):
            verified.add(entry.path)
    return verified


def evaluate_path_boundaries(
    *,
    changed_files: list[str],
    protected_paths: list[str],
    allowed_paths: list[str],
    authorized_protected_paths: list[str],
    file_statuses: list[ChangedFileStatus] | None = None,
    boundary_policy: BoundaryPolicyConfig | None = None,
    verified_literal_paths: set[str] | frozenset[str] | None = None,
    diff_stats: DiffBudgetStats | None = None,
    nonwaivable_reasons: list[BoundaryNonWaivableReason] | None = None,
    require_non_empty_allowed_paths: bool = False,
) -> PathBoundaryCheck:
    """Deterministically evaluate changed files against layered boundary governance policy."""
    policy = boundary_policy or BoundaryPolicyConfig()
    verified_exact = set(verified_literal_paths or ())
    merged_nonwaivable: set[BoundaryNonWaivableReason] = set(nonwaivable_reasons or ())

    deduped_norm = sorted(
        {
            norm
            for item in changed_files
            if item.strip() and (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
    )
    ambiguous = sorted({_display_path(item) for item in changed_files if _ambiguous_path(item)})
    unsafe_raw = sorted(
        {_display_path(item) for item in changed_files if _is_unsafe_repo_path(item)}
    )
    if ambiguous or unsafe_raw:
        merged_nonwaivable.add(BoundaryNonWaivableReason.UNSAFE_PATH)

    deduped = sorted(
        {_display_path(item) for item in deduped_norm} | set(ambiguous) | set(unsafe_raw)
    )

    status_by_path: dict[str, FileChangeKind] = {}
    if file_statuses:
        for entry in file_statuses:
            norm = _normalize_repo_rel_path(entry.path)
            key = _display_path(norm if (norm and norm != ".") else entry.path)
            status_by_path[key] = entry.change_kind
    resolved_statuses = [
        ChangedFileStatus(
            path=path,
            change_kind=status_by_path.get(path, FileChangeKind.MODIFIED),
        )
        for path in deduped
    ]

    unauthorized_protected: list[str] = []
    outside_allowed: list[str] = sorted(set(ambiguous) | set(unsafe_raw))
    advisory_outside_allowed: list[str] = []
    added_test_files: list[str] = []
    modified_or_deleted_test_files: list[str] = []
    verification_control_files: list[str] = []

    effective_allowed_paths = [
        norm for raw_rule in allowed_paths if (norm := _normalize_repo_rel_path(raw_rule))
    ]
    empty_allowed_violation = require_non_empty_allowed_paths and not effective_allowed_paths
    if empty_allowed_violation:
        merged_nonwaivable.add(BoundaryNonWaivableReason.MISSING_BOUNDARY_EVIDENCE)

    for rel_file in deduped:
        change_kind = status_by_path.get(rel_file, FileChangeKind.MODIFIED)
        is_exact_granted = rel_file in verified_exact
        is_authorized = is_exact_granted or any(
            match_repo_path_rule(rel_file, rule) for rule in authorized_protected_paths
        )
        is_protected = any(
            match_repo_path_rule(rel_file, rule, case_insensitive=True) for rule in protected_paths
        )
        if is_protected and not is_authorized:
            unauthorized_protected.append(rel_file)

        if policy.test_integrity_mode != TestIntegrityMode.OFF:
            is_verif_control = any(
                match_repo_path_rule(rel_file, rule, case_insensitive=True)
                for rule in policy.verification_control_paths
            )
            if is_verif_control:
                verification_control_files.append(rel_file)
                if (
                    policy.test_integrity_mode == TestIntegrityMode.HARD
                    and not is_authorized
                    and rel_file not in unauthorized_protected
                ):
                    unauthorized_protected.append(rel_file)
            else:
                is_test_file = any(
                    match_repo_path_rule(rel_file, rule, case_insensitive=True)
                    for rule in policy.test_paths
                )
                if is_test_file:
                    if change_kind == FileChangeKind.ADDED:
                        added_test_files.append(rel_file)
                    else:
                        modified_or_deleted_test_files.append(rel_file)
                        if (
                            policy.test_integrity_mode == TestIntegrityMode.HARD
                            and not is_authorized
                            and rel_file not in unauthorized_protected
                        ):
                            unauthorized_protected.append(rel_file)

        if empty_allowed_violation:
            if rel_file not in outside_allowed:
                outside_allowed.append(rel_file)
        elif effective_allowed_paths:
            in_allowed = any(
                match_repo_path_rule(rel_file, rule) for rule in effective_allowed_paths
            )
            if not (in_allowed or is_authorized):
                if policy.allowed_paths_mode == AllowedPathsMode.ADVISORY:
                    if rel_file not in outside_allowed:
                        advisory_outside_allowed.append(rel_file)
                else:
                    if rel_file not in outside_allowed:
                        outside_allowed.append(rel_file)

    unauthorized_protected = sorted(set(unauthorized_protected))
    outside_allowed = sorted(set(outside_allowed))
    advisory_outside_allowed = sorted(set(advisory_outside_allowed))
    added_test_files = sorted(set(added_test_files))
    modified_or_deleted_test_files = sorted(set(modified_or_deleted_test_files))
    verification_control_files = sorted(set(verification_control_files))
    ordered_nonwaivable = sorted(merged_nonwaivable, key=lambda r: r.value)

    reasons: list[str] = []
    if empty_allowed_violation:
        reasons.append("Empty allowed_paths is forbidden for reusable finalist evaluation")
    if BoundaryNonWaivableReason.SPEC_TAMPERED in merged_nonwaivable:
        reasons.append("Candidate modifies the active Spec contract")
    if unauthorized_protected:
        joined = ", ".join(unauthorized_protected)
        reasons.append(f"Touched protected_paths without authorization: {joined}")
    if outside_allowed:
        joined = ", ".join(outside_allowed)
        reasons.append(f"Touched files outside allowed_paths: {joined}")

    effective_stats = (
        diff_stats
        if diff_stats is not None
        else DiffBudgetStats(
            files_changed=len(deduped),
            exceeds_budget=len(deduped) > policy.max_files_warning,
            max_files_warning=policy.max_files_warning,
            max_lines_warning=policy.max_lines_warning,
        )
    )
    passed = not unauthorized_protected and not outside_allowed and not ordered_nonwaivable
    return PathBoundaryCheck(
        passed=passed,
        changed_files=deduped,
        unauthorized_protected=unauthorized_protected,
        outside_allowed=outside_allowed,
        reason="; ".join(reasons),
        file_statuses=resolved_statuses,
        advisory_outside_allowed=advisory_outside_allowed,
        added_test_files=added_test_files,
        modified_or_deleted_test_files=modified_or_deleted_test_files,
        verification_control_files=verification_control_files,
        diff_stats=effective_stats,
        nonwaivable_reasons=ordered_nonwaivable,
    )


MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED = 200
MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS = 64
MAX_ANCHOR_CONFLICT_ITEMS = 10
MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES = 2048
MAX_ANCHOR_CONFLICT_SUMMARY_BYTES = 1024
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_GLOB_META_CHARS = frozenset("*?[]")


@dataclass(frozen=True)
class ReviewBoundaryAnchorConflictReport:
    """Bounded, redacted static boundary-anchor conflict diagnostic for blocking review findings."""

    has_conflicts: bool = False
    unauthorized_protected: tuple[str, ...] = ()
    outside_allowed: tuple[str, ...] = ()
    anchor_conflict_finding_ids: tuple[str, ...] = ()
    truncated: bool = False
    base_lookup_failed: bool = False
    summary: str = ""
    event_payload: dict[str, Any] = field(default_factory=dict)


def _is_valid_canonical_anchor_path(
    raw: Any,
    *,
    excluded_paths: frozenset[str],
) -> str | None:
    """Return canonical literal repo-relative anchor path, or None if invalid/excluded."""
    if not isinstance(raw, str) or not raw:
        return None
    if _has_control_chars(raw):
        return None
    if _DRIVE_PREFIX_RE.match(raw):
        return None
    if raw.endswith("/"):
        return None
    if any(ch in _GLOB_META_CHARS for ch in raw):
        return None
    if _is_unsafe_repo_path(raw) or _ambiguous_path(raw):
        return None
    norm = _normalize_repo_rel_path(raw)
    if not norm or norm == "." or raw != norm:
        return None
    if norm in excluded_paths:
        return None
    return norm


def _build_anchor_conflict_payload(
    unauthorized_protected: Sequence[str],
    outside_allowed: Sequence[str],
    finding_ids: Sequence[str],
    *,
    truncated: bool,
) -> dict[str, Any]:
    return {
        "boundary_anchor_conflicts": {
            "unauthorized_protected": list(unauthorized_protected),
            "outside_allowed": list(outside_allowed),
            "anchor_conflict_finding_ids": list(finding_ids),
            "truncated": truncated,
        }
    }


def _serialized_json_utf8_bytes(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _format_anchor_conflict_summary(
    unauthorized_protected: Sequence[str],
    outside_allowed: Sequence[str],
    *,
    truncated: bool,
    max_summary_bytes: int,
) -> tuple[str, bool]:
    prot_items = list(unauthorized_protected)
    out_items = list(outside_allowed)
    was_truncated = truncated

    def _render(p_items: Sequence[str], o_items: Sequence[str], is_trunc: bool) -> str:
        buckets: list[str] = []
        if p_items:
            buckets.append(f"protected/hard-integrity: {', '.join(p_items)}")
        if o_items:
            buckets.append(f"outside_allowed: {', '.join(o_items)}")
        detail = "; ".join(buckets) if buckets else "details truncated"
        if is_trunc:
            detail = f"{detail} (truncated)"
        return redact_text(
            "Static boundary-anchor diagnostic: blocking review finding anchors fall outside "
            f"the Spec's static hard boundary policy ({detail}). "
            "The actual fix may belong in an in-scope caller/callee, or Spec scope may need "
            "human review."
        )

    summary = _render(prot_items, out_items, was_truncated)
    while len(summary.encode("utf-8")) > max_summary_bytes and (prot_items or out_items):
        was_truncated = True
        if len(out_items) > 1 or (out_items and prot_items):
            out_items.pop()
        elif len(prot_items) > 1:
            prot_items.pop()
        elif out_items:
            out_items.pop()
        else:
            prot_items.pop()
        summary = _render(prot_items, out_items, was_truncated)

    if len(summary.encode("utf-8")) > max_summary_bytes:
        summary, _ = _truncate_utf8_bytes(summary, max_summary_bytes)
        was_truncated = True
    return summary, was_truncated


def analyze_review_boundary_anchor_conflicts(
    *,
    findings: Sequence[ReviewFinding],
    eval_spec: SpecContract,
    protected_paths: Sequence[str],
    boundary_policy: BoundaryPolicyConfig | None = None,
    worktree_path: Path | None = None,
    base_sha: str | None = None,
    excluded_paths: Sequence[str | Path] = (),
    git_bin: str = "git",
    timeout_sec: float = 30.0,
    max_findings_scanned: int = MAX_ANCHOR_CONFLICT_FINDINGS_SCANNED,
    max_candidate_paths: int = MAX_ANCHOR_CONFLICT_CANDIDATE_PATHS,
    max_items: int = MAX_ANCHOR_CONFLICT_ITEMS,
    max_payload_bytes: int = MAX_ANCHOR_CONFLICT_PAYLOAD_BYTES,
    max_summary_bytes: int = MAX_ANCHOR_CONFLICT_SUMMARY_BYTES,
) -> ReviewBoundaryAnchorConflictReport:
    """Evaluate blocking review finding anchors against static hard boundaries of `eval_spec`."""
    if not findings:
        return ReviewBoundaryAnchorConflictReport()

    max_scan = max(1, max_findings_scanned)
    max_candidates = max(1, max_candidate_paths)
    max_items_cap = max(1, max_items)
    payload_budget = max(1, max_payload_bytes)
    summary_budget = max(1, min(max_summary_bytes, payload_budget))

    excluded_set: set[str] = set()
    for item in excluded_paths:
        raw_excl = item.as_posix() if isinstance(item, Path) else str(item)
        norm_excl = _normalize_repo_rel_path(raw_excl)
        if norm_excl and norm_excl != ".":
            excluded_set.add(norm_excl)
    frozen_excluded = frozenset(excluded_set)

    truncated = len(findings) > max_scan
    scanned_findings = findings[:max_scan]

    candidate_paths: list[str] = []
    candidate_set: set[str] = set()
    finding_ids_by_path: dict[str, list[str]] = {}
    for finding in scanned_findings:
        if not (finding.severity.blocks_merge and finding.disposition == FindingDisposition.ACTIVE):
            continue
        canonical = _is_valid_canonical_anchor_path(
            finding.file_path,
            excluded_paths=frozen_excluded,
        )
        if canonical is None:
            continue
        if canonical not in candidate_set:
            if len(candidate_paths) >= max_candidates:
                truncated = True
                continue
            candidate_set.add(canonical)
            candidate_paths.append(canonical)
            finding_ids_by_path[canonical] = []
        fid = finding.id.strip() if isinstance(finding.id, str) else ""
        if fid and fid not in finding_ids_by_path[canonical]:
            finding_ids_by_path[canonical].append(fid)

    if not candidate_paths:
        return ReviewBoundaryAnchorConflictReport()

    effective_policy = boundary_policy or BoundaryPolicyConfig()
    file_statuses: list[ChangedFileStatus] | None = None
    base_lookup_failed = False

    cleaned_base = (base_sha or "").strip()
    if worktree_path is not None and cleaned_base:
        try:
            blob_map = _lookup_pinned_blobs_batch(
                worktree_path,
                cleaned_base,
                candidate_paths,
                git_bin=git_bin,
                timeout_sec=timeout_sec,
            )
        except (WorkspaceError, OSError):
            base_lookup_failed = True
        else:
            file_statuses = [
                ChangedFileStatus(
                    path=path,
                    change_kind=(
                        FileChangeKind.MODIFIED
                        if blob_map.get(path, (None, None))[0] is not None
                        else FileChangeKind.ADDED
                    ),
                )
                for path in candidate_paths
            ]
    else:
        base_lookup_failed = True

    if base_lookup_failed:
        # evaluate_path_boundaries defaults missing statuses to FileChangeKind.MODIFIED;
        # suppress ONLY test_paths while keeping verification_control_paths & protected_paths HARD.
        effective_policy = effective_policy.model_copy(update={"test_paths": []})

    check = evaluate_path_boundaries(
        changed_files=candidate_paths,
        protected_paths=list(protected_paths),
        allowed_paths=list(eval_spec.allowed_paths),
        authorized_protected_paths=list(eval_spec.authorized_protected_paths),
        file_statuses=file_statuses,
        boundary_policy=effective_policy,
    )

    # Subtract unauthorized_protected from outside_allowed BEFORE truncation (disjoint buckets).
    raw_protected = list(check.unauthorized_protected)
    raw_protected_set = set(raw_protected)
    raw_outside = [path for path in check.outside_allowed if path not in raw_protected_set]

    if not raw_protected and not raw_outside:
        return ReviewBoundaryAnchorConflictReport(base_lookup_failed=base_lookup_failed)

    raw_finding_ids: list[str] = []
    seen_fids: set[str] = set()
    for path in (*raw_protected, *raw_outside):
        for fid in finding_ids_by_path.get(path, ()):
            if fid not in seen_fids:
                seen_fids.add(fid)
                raw_finding_ids.append(fid)

    # Redact all structured strings BEFORE measuring budgets or persisting to SQLite.
    redacted_protected = list(dict.fromkeys(redact_text(p) for p in raw_protected))
    redacted_protected_set = set(redacted_protected)
    redacted_outside = [
        p
        for p in dict.fromkeys(redact_text(p) for p in raw_outside)
        if p not in redacted_protected_set
    ]
    redacted_finding_ids = list(dict.fromkeys(redact_text(fid) for fid in raw_finding_ids))

    if (
        len(redacted_protected) > max_items_cap
        or len(redacted_outside) > max_items_cap
        or len(redacted_finding_ids) > max_items_cap
    ):
        truncated = True

    capped_protected = redacted_protected[:max_items_cap]
    capped_outside = redacted_outside[:max_items_cap]
    capped_finding_ids = redacted_finding_ids[:max_items_cap]

    max_item_bytes = min(256, max(24, payload_budget // 6))

    def _bound_items(items: list[str]) -> list[str]:
        nonlocal truncated
        bounded: list[str] = []
        for entry in items:
            clipped, was_cut = _truncate_utf8_bytes(entry, max_item_bytes)
            if was_cut:
                truncated = True
            if clipped not in bounded:
                bounded.append(clipped)
        return bounded

    capped_protected = _bound_items(capped_protected)
    capped_protected_set = set(capped_protected)
    capped_outside = [p for p in _bound_items(capped_outside) if p not in capped_protected_set]
    capped_finding_ids = _bound_items(capped_finding_ids)

    payload = _build_anchor_conflict_payload(
        capped_protected,
        capped_outside,
        capped_finding_ids,
        truncated=truncated,
    )
    while _serialized_json_utf8_bytes(payload) > payload_budget:
        truncated = True
        if capped_finding_ids:
            capped_finding_ids.pop()
        elif len(capped_outside) > 1 or (capped_outside and capped_protected):
            capped_outside.pop()
        elif len(capped_protected) > 1:
            capped_protected.pop()
        elif capped_outside:
            capped_outside.pop()
        elif capped_protected:
            capped_protected.pop()
        else:
            break
        payload = _build_anchor_conflict_payload(
            capped_protected,
            capped_outside,
            capped_finding_ids,
            truncated=truncated,
        )

    summary, summary_truncated = _format_anchor_conflict_summary(
        capped_protected,
        capped_outside,
        truncated=truncated,
        max_summary_bytes=summary_budget,
    )
    if summary_truncated and not truncated:
        truncated = True
        payload = _build_anchor_conflict_payload(
            capped_protected,
            capped_outside,
            capped_finding_ids,
            truncated=True,
        )

    return ReviewBoundaryAnchorConflictReport(
        has_conflicts=True,
        unauthorized_protected=tuple(capped_protected),
        outside_allowed=tuple(capped_outside),
        anchor_conflict_finding_ids=tuple(capped_finding_ids),
        truncated=truncated,
        base_lookup_failed=base_lookup_failed,
        summary=summary,
        event_payload=payload,
    )


def _assert_dir_symlinks_contained(
    root_dir: Path,
    *,
    container_root: Path,
    rel_label: str,
    skip_git_dirs: bool = True,
) -> None:
    """Verify every symlink inside `root_dir` resolves within `root_dir` & `container_root`."""
    resolved_dir = root_dir.resolve(strict=True)
    resolved_container = container_root.resolve(strict=True)
    stack: list[Path] = [root_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if skip_git_dirs and entry.name.casefold() == ".git":
                        continue
                    entry_path = Path(entry.path)
                    try:
                        is_sym = entry.is_symlink()
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Refusing verification: could not inspect entry in submodule "
                            f"{rel_label!r} ({exc})."
                        ) from exc
                    if is_sym:
                        try:
                            resolved_target = entry_path.resolve(strict=False)
                        except (RuntimeError, OSError) as exc:
                            raise WorkspaceError(
                                f"Refusing verification: symlink in submodule {rel_label!r} "
                                f"could not be resolved ({exc})."
                            ) from exc
                        if not resolved_target.is_relative_to(
                            resolved_dir
                        ) or not resolved_target.is_relative_to(resolved_container):
                            raise WorkspaceError(
                                f"Refusing verification: symlink inside submodule {rel_label!r} "
                                "escapes containment."
                            )
                        rel_to_container = resolved_target.relative_to(
                            resolved_container
                        ).as_posix()
                        if rel_to_container in {"", "."} or any(
                            seg.casefold() == ".git" for seg in rel_to_container.split("/")
                        ):
                            raise WorkspaceError(
                                f"Refusing verification: symlink inside submodule {rel_label!r} "
                                f"targets forbidden path {rel_to_container!r}."
                            )
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry_path)
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Refusing verification: could not traverse submodule "
                            f"{rel_label!r} ({exc})."
                        ) from exc
        except OSError as exc:
            raise WorkspaceError(
                f"Refusing verification: could not scan submodule {rel_label!r} ({exc})."
            ) from exc


def collect_raw_diff_records(
    sandbox: Any,
    worktree_path: Path,
    rev_args: list[str],
) -> list[_RawDiffRecord]:
    """Run ONE shared hook-disabled `--raw --no-renames --no-abbrev -z` inventory query."""
    validated_args: list[str] = []
    for idx, arg in enumerate(rev_args):
        if idx == 0 and arg == "--cached":
            validated_args.append(arg)
        else:
            validated_args.append(_validate_pinned_rev(arg, label="diff revision"))
    raw_proc = sandbox._run_git(
        [
            "diff",
            "--no-color",
            "--raw",
            "--no-renames",
            "--ignore-submodules=none",
            "--no-abbrev",
            "-z",
            *validated_args,
            "--",
        ],
        cwd=worktree_path,
    )
    return _parse_raw_diff_z(raw_proc.stdout)


def contract_violations(
    sandbox: Any,
    spec: SpecContract,
    paths: Sequence[str],
) -> list[BoundaryNonWaivableReason]:
    """An active contract cannot authorize its own replacement in a candidate tree."""
    if spec.file_path:
        contract = Path(spec.file_path)
        if contract.is_absolute():
            resolved_root = sandbox.repo_root.resolve()
            resolved_contract = contract.resolve()
            if not resolved_contract.is_relative_to(resolved_root):
                return []
            contract = resolved_contract.relative_to(resolved_root)
        contract_norm = _normalize_repo_rel_path(contract.as_posix())
        norm_paths = {
            norm for item in paths if (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
        if contract_norm and contract_norm in norm_paths:
            return [BoundaryNonWaivableReason.SPEC_TAMPERED]
    return []


def ignored_boundary_inputs(sandbox: Any, worktree_path: Path) -> list[str]:
    """Include self-hidden ignore files and inputs without walking caches or parsing rules."""
    raw = sandbox._run_git(
        ["ls-files", "--others", "--ignored", "--exclude-standard", "-z"], cwd=worktree_path
    ).stdout

    def protected(path: str) -> bool:
        return any(
            match_repo_path_rule(path, rule, case_insensitive=True)
            for rule in sandbox.protected_paths
        )

    inputs: set[str] = set()
    cache_ignores: set[str] = set()
    root = worktree_path.resolve()
    for path in _split_nul_paths(raw):
        parts = path.split("/")
        build = next(
            (i for i, p in enumerate(parts[:-1]) if p in _BUILD_DIRS or p.endswith(".egg-info")),
            None,
        )
        file = root / path
        try:
            mode = file.lstat().st_mode
        except FileNotFoundError:
            # Git's ignored inventory may outlive a concurrently cleaned artifact.
            continue
        except OSError as exc:
            raise WorkspaceError(f"Cannot inspect ignored path {path!r}: {exc}") from exc
        # Running pytest in place writes bytecode even below protected tests/.
        if (
            file.parent.name == "__pycache__"
            and file.suffix in {".pyc", ".pyo"}
            and stat.S_ISREG(mode)
        ):
            continue
        if (
            stat.S_ISREG(mode)
            and not protected(path)
            and (
                file.name == ".coverage"
                or file.name.startswith(".coverage.")
                or file.suffix == ".tsbuildinfo"
            )
        ):
            continue
        if build is None or protected(path):
            inputs.add(path)
            continue
        if stat.S_ISLNK(mode):
            # Only links internal to the same generated tree (e.g. .bin/vite) are artifacts.
            try:
                target = file.resolve(strict=False)
            except (OSError, RuntimeError):
                inputs.add(path)
                continue
            if (
                build is None
                or not target.is_relative_to(root.joinpath(*parts[: build + 1]))
                or protected(target.relative_to(root).as_posix())
            ):
                inputs.add(path)
        elif file.name == ".gitignore" and file.parent.name in _PYTHON_CACHES:
            cache_ignores.add(path)
        elif file.name == ".gitignore" or (
            build is not None
            and parts[build] in _PYTHON_CACHES
            and file.suffix in {".py", ".pyi", ".pth", ".sh"}
        ):
            inputs.add(path)
    # Include a cache's own ignore file when it conceals a boundary input.
    parents = {p.rpartition("/")[0] + "/.gitignore" for p in inputs}
    return sorted(inputs | (cache_ignores & parents))


def collect_ignored_porcelain_paths(sandbox: Any, worktree_path: Path) -> list[str]:
    """Collect raw ignored paths via `git status --ignored=matching --untracked-files=all`."""
    proc = sandbox._run_git(
        ["status", "--ignored=matching", "--untracked-files=all", "--porcelain", "-z"],
        cwd=worktree_path,
    )
    tokens = proc.stdout.split("\x00")
    ignored: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 3:
            continue
        xy = tok[:2]
        path_part = tok[3:]
        if "R" in xy or "C" in xy:
            i += 1
        if xy == "!!" and path_part:
            ignored.append(path_part)
    return sorted(set(ignored))


def collect_raw_changed_files(sandbox: Any, worktree_path: Path, base_sha: str) -> list[str]:
    """Collect raw NUL-delimited changed and untracked paths."""
    working_records = sandbox._collect_raw_diff_records(worktree_path, [base_sha])
    cached_records = sandbox._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
    head_records = sandbox._collect_raw_diff_records(worktree_path, [base_sha, "HEAD"])
    untracked = _split_nul_paths(
        sandbox._run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            cwd=worktree_path,
        ).stdout
    )
    return sorted(
        {
            item
            for item in (
                *(rec.raw_path for rec in head_records),
                *(rec.raw_path for rec in working_records),
                *(rec.raw_path for rec in cached_records),
                *untracked,
            )
            if item and item != "."
        }
    )


def compute_diff_budget_stats(
    sandbox: Any,
    worktree_path: Path,
    base_sha: str,
    raw_untracked: list[str],
    files_changed: int,
) -> DiffBudgetStats:
    """Compute insertions, deletions, binary count, and warning threshold flags."""
    numstat_proc = sandbox._run_git(
        [
            "diff",
            "--no-color",
            "--no-renames",
            "--ignore-submodules=none",
            "--numstat",
            "-z",
            base_sha,
            "--",
        ],
        cwd=worktree_path,
    )
    insertions = 0
    deletions = 0
    binary_files = 0
    counted_raw: set[str] = set()
    for record in numstat_proc.stdout.split("\x00"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            continue
        added_str, deleted_str, raw_path = parts
        counted_raw.add(raw_path)
        if added_str == "-" and deleted_str == "-":
            binary_files += 1
        else:
            if added_str.isdigit():
                insertions += int(added_str)
            if deleted_str.isdigit():
                deletions += int(deleted_str)

    for raw_rel in raw_untracked:
        if not raw_rel or raw_rel in counted_raw or _is_unsafe_repo_path(raw_rel):
            continue
        full_path = worktree_path / raw_rel
        try:
            st = os.lstat(full_path)
        except OSError:
            continue
        # Never follow symlinks or read special files (FIFOs/devices).
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        try:
            with open(full_path, "rb") as fh:
                head = fh.read(8192)
                if b"\x00" in head:
                    binary_files += 1
                    continue
                if st.st_size > _MAX_UNTRACKED_LINECOUNT_BYTES:
                    binary_files += 1
                    continue
                rest = fh.read(_MAX_UNTRACKED_LINECOUNT_BYTES - len(head))
            data = head + rest
        except OSError:
            continue
        if b"\x00" in data:
            binary_files += 1
        elif data:
            insertions += data.count(b"\n") + (0 if data.endswith(b"\n") else 1)

    max_files = sandbox.boundary_policy.max_files_warning
    max_lines = sandbox.boundary_policy.max_lines_warning
    exceeds_budget = (files_changed > max_files) or ((insertions + deletions) > max_lines)
    return DiffBudgetStats(
        files_changed=files_changed,
        insertions=insertions,
        deletions=deletions,
        binary_files=binary_files,
        exceeds_budget=exceeds_budget,
        max_files_warning=max_files,
        max_lines_warning=max_lines,
    )


def validate_symlink_boundaries(
    sandbox: Any,
    worktree_path: Path,
    raw_paths: list[str],
    spec: SpecContract,
) -> tuple[list[str], list[str], list[str]]:
    """Validate changed/untracked symlinks stay inside worktree and authorized boundaries.

    Uses raw repo-relative paths from Git so on-disk lookups work on byte-exact
    filesystems even for Unicode NFD or whitespace-padded filenames, while using
    normalized paths for policy matching and reporting.

    Returns `(unauthorized_protected, outside_allowed, reasons)`.
    """
    resolved_root = worktree_path.resolve()
    extra_protected: set[str] = set()
    extra_outside: set[str] = set()
    reasons: list[str] = []

    policy = sandbox.boundary_policy
    integrity_rules = (
        [*policy.test_paths, *policy.verification_control_paths]
        if policy.test_integrity_mode != TestIntegrityMode.OFF
        else []
    )

    def integrity_path(path: str) -> bool:
        return any(
            match_repo_path_rule(path, rule, case_insensitive=True)
            or match_repo_path_rule(f"{path}/", rule, case_insensitive=True)
            for rule in integrity_rules
        )

    for raw_rel in raw_paths:
        if not raw_rel or raw_rel == ".":
            continue
        norm = _normalize_repo_rel_path(raw_rel)
        report_name = _display_path(norm if (norm and norm != ".") else raw_rel)
        parts = [part for part in raw_rel.split("/") if part not in {"", "."}]
        if not parts:
            continue
        cur = worktree_path
        for part in parts:
            cur = cur / part
            try:
                is_sym = cur.is_symlink()
            except OSError:
                is_sym = False
            if not is_sym:
                continue
            link_rel = _normalize_repo_rel_path(cur.relative_to(worktree_path).as_posix())
            link_cf = link_rel.casefold()
            if link_cf == ".git" or link_cf.startswith(".git/"):
                extra_protected.add(report_name)
                reasons.append(f"Symlink {report_name!r} occupies forbidden '.git' path")
                break
            if integrity_path(link_rel):
                extra_protected.add(report_name)
                reasons.append(
                    f"Symlink {report_name!r} occupies test or verification path {link_rel!r}"
                )
                break
            link_is_protected = bool(link_rel) and any(
                match_repo_path_rule(link_rel, rule, case_insensitive=True)
                or match_repo_path_rule(f"{link_rel}/", rule, case_insensitive=True)
                for rule in sandbox.protected_paths
            )
            link_is_authorized = bool(link_rel) and any(
                match_repo_path_rule(link_rel, rule) or match_repo_path_rule(f"{link_rel}/", rule)
                for rule in spec.authorized_protected_paths
            )
            if link_is_protected and not link_is_authorized:
                extra_protected.add(report_name)
                reasons.append(
                    f"Symlink {report_name!r} occupies unauthorized protected path {link_rel!r}"
                )
                break
            try:
                resolved_target = cur.resolve(strict=False)
            except (RuntimeError, OSError) as exc:
                extra_outside.add(report_name)
                reasons.append(f"Symlink {report_name!r} could not be resolved ({exc})")
                break
            if not resolved_target.is_relative_to(resolved_root):
                extra_outside.add(report_name)
                reasons.append(f"Symlink {report_name!r} resolves outside worktree root")
                break
            target_rel = resolved_target.relative_to(resolved_root).as_posix()
            if target_rel in {"", "."}:
                extra_protected.add(report_name)
                reasons.append(f"Symlink {report_name!r} targets worktree root")
                break
            if _ambiguous_path(target_rel):
                extra_outside.add(report_name)
                reasons.append(f"Symlink {report_name!r} targets ambiguous path {target_rel!r}")
                break
            target_cf = target_rel.casefold()
            if target_cf == ".git" or target_cf.startswith(".git/"):
                extra_protected.add(report_name)
                reasons.append(f"Symlink {report_name!r} targets forbidden '.git' path")
                break
            if integrity_path(target_rel):
                extra_protected.add(report_name)
                reasons.append(
                    f"Symlink {report_name!r} targets test or verification path {target_rel!r}"
                )
                break
            is_protected = any(
                match_repo_path_rule(target_rel, rule, case_insensitive=True)
                or match_repo_path_rule(f"{target_rel}/", rule, case_insensitive=True)
                for rule in sandbox.protected_paths
            )
            is_authorized = any(
                match_repo_path_rule(target_rel, rule)
                or match_repo_path_rule(f"{target_rel}/", rule)
                for rule in spec.authorized_protected_paths
            )
            if is_protected and not is_authorized:
                extra_protected.add(report_name)
                reasons.append(
                    f"Symlink {report_name!r} targets unauthorized protected path {target_rel!r}"
                )
                break
            if spec.allowed_paths:
                in_allowed = any(
                    match_repo_path_rule(target_rel, rule)
                    or match_repo_path_rule(f"{target_rel}/", rule)
                    for rule in spec.allowed_paths
                )
                if not (in_allowed or is_authorized):
                    extra_outside.add(report_name)
                    reasons.append(
                        f"Symlink {report_name!r} targets path outside "
                        f"allowed_paths ({target_rel!r})"
                    )
                    break
    return sorted(extra_protected), sorted(extra_outside), reasons


def check_path_boundaries(
    sandbox: Any,
    worktree_path: Path,
    base_sha: str,
    spec: SpecContract,
    *,
    grant: BoundaryApprovalGrant | None = None,
    spec_sha: str | None = None,
    expected_head_sha: str | None = None,
    require_non_empty_allowed_paths: bool = False,
) -> PathBoundaryCheck:
    """Inspect diff paths against layered boundary policy, security guards, and grants."""
    base_sha = _validate_pinned_rev(base_sha, label="base_sha")
    working_records = sandbox._collect_raw_diff_records(worktree_path, [base_sha])
    cached_records = sandbox._collect_raw_diff_records(worktree_path, ["--cached", base_sha])
    head_records = sandbox._collect_raw_diff_records(worktree_path, [base_sha, "HEAD"])
    raw_untracked = _split_nul_paths(
        sandbox._run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            cwd=worktree_path,
        ).stdout
    )

    ignored = sandbox._ignored_boundary_inputs(worktree_path)
    raw_changed = sorted(
        {
            item
            for item in (
                *(rec.raw_path for rec in head_records),
                *(rec.raw_path for rec in working_records),
                *(rec.raw_path for rec in cached_records),
                *raw_untracked,
                *ignored,
            )
            if item and item != "."
        }
    )

    nonwaivable: set[BoundaryNonWaivableReason] = set()
    extra_protected: set[str] = set()
    extra_outside: set[str] = set()
    extra_reasons: list[str] = []

    if expected_head_sha is not None and (
        sandbox.get_head_sha(worktree_path) != expected_head_sha
        or raw_untracked
        or ignored
        or sandbox._collect_raw_diff_records(worktree_path, ["HEAD"])
        or sandbox._collect_raw_diff_records(worktree_path, ["--cached", "HEAD"])
    ):
        nonwaivable.add(BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE)
        extra_reasons.append("Candidate HEAD, index and worktree do not match the pinned commit")
    nonwaivable.update(sandbox._contract_violations(spec, raw_changed))
    if ignored:
        nonwaivable.add(BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT)
        extra_reasons.append(f"Untrusted ignored input in worktree: {_display_path(ignored[0])!r}")

    # Build operation-aware status inventory and detect unsupported Git entries (T/160000/U)
    status_by_key: dict[str, FileChangeKind] = {}
    for rec in working_records:
        status_by_key[rec.display_path] = _status_code_to_change_kind(rec.status_code)
    for rec in (*cached_records, *head_records):
        status_by_key.setdefault(rec.display_path, _status_code_to_change_kind(rec.status_code))
    for raw_item in (*raw_untracked, *ignored):
        if raw_item and raw_item != ".":
            norm = _normalize_repo_rel_path(raw_item)
            key = _display_path(norm if (norm and norm != ".") else raw_item)
            status_by_key.setdefault(key, FileChangeKind.ADDED)

    for rec in (*working_records, *cached_records, *head_records):
        is_gitlink = rec.old_mode == "160000" or rec.new_mode == "160000"
        is_bad_status = rec.status_code not in {"A", "M", "D"}
        if is_gitlink or is_bad_status:
            nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
            extra_outside.add(rec.display_path)
            extra_reasons.append(
                f"Unsupported Git entry (status={rec.status_code}, "
                f"modes={rec.old_mode}->{rec.new_mode}) at {rec.display_path!r}"
            )

    file_statuses = [
        ChangedFileStatus(path=path, change_kind=kind)
        for path, kind in sorted(status_by_key.items())
    ]

    # Verify optional content-addressed grant strictly against committed HEAD (no dirty ride)
    verified_literal: set[str] = set()
    if grant is not None:
        head_sha = sandbox.get_head_sha(worktree_path)
        effective_spec_sha = spec_sha or compute_spec_sha(spec)
        policy_digest = compute_boundary_policy_digest(
            sandbox.protected_paths, sandbox.boundary_policy
        )
        verified_literal = sandbox.verify_boundary_grant(
            worktree_path,
            base_sha,
            head_sha,
            effective_spec_sha,
            policy_digest,
            grant,
        )
        if verified_literal:
            dirty_vs_head = (
                {
                    rec.display_path
                    for rec in sandbox._collect_raw_diff_records(worktree_path, ["HEAD"])
                }
                | {
                    rec.display_path
                    for rec in sandbox._collect_raw_diff_records(
                        worktree_path, ["--cached", "HEAD"]
                    )
                }
                | {_display_path(_normalize_repo_rel_path(p) or p) for p in raw_untracked if p}
            )
            verified_literal -= dirty_vs_head

    diff_stats = sandbox._compute_diff_budget_stats(
        worktree_path, base_sha, raw_untracked, len(file_statuses)
    )

    symlink_candidates = sorted(
        {
            *raw_changed,
            *(rec.raw_path for rec in (*cached_records, *head_records) if rec.new_mode == "120000"),
        }
    )
    sym_prot, sym_out, sym_reasons = sandbox._validate_symlink_boundaries(
        worktree_path, symlink_candidates, spec
    )
    if sym_prot or sym_out or sym_reasons:
        nonwaivable.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
        extra_protected.update(sym_prot)
        extra_outside.update(sym_out)
        extra_reasons.extend(sym_reasons)

    # Sparse or hidden entries cannot prove that verification used the committed files.
    index = sandbox._run_git(["ls-files", "-v", "-z"], cwd=worktree_path)
    for entry in _split_nul_paths(index.stdout):
        if entry[0].islower() or entry[0] == "S":
            nonwaivable.add(BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE)
            extra_outside.add(_display_path(entry[2:]))
            extra_reasons.append(f"Unsafe index flags at {entry[2:]!r}")

    # Both the staged and committed tree can differ from the checked-out link.
    # Inspect changed modes and require the exact link blob we checked on disk.
    for rec in (*head_records, *cached_records):
        if rec.new_mode != "120000":
            continue
        target = worktree_path / rec.raw_path
        if target.is_symlink():
            blob = sandbox._run_git(
                ["cat-file", "blob", rec.new_oid], cwd=worktree_path, filesystem_io=True
            )
            if blob.stdout == os.readlink(target):
                continue
        nonwaivable.add(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
        extra_outside.add(rec.display_path)
        extra_reasons.append(f"Masked Git symlink at {rec.raw_path!r}")

    base_check = evaluate_path_boundaries(
        changed_files=raw_changed,
        protected_paths=sandbox.protected_paths,
        allowed_paths=spec.allowed_paths,
        authorized_protected_paths=spec.authorized_protected_paths,
        file_statuses=file_statuses,
        boundary_policy=sandbox.boundary_policy,
        verified_literal_paths=verified_literal,
        diff_stats=diff_stats,
        nonwaivable_reasons=sorted(nonwaivable, key=lambda r: r.value),
        require_non_empty_allowed_paths=require_non_empty_allowed_paths,
    )
    # Literal grants support regular file blobs only, including on the deletion side.
    offending = (
        set(base_check.unauthorized_protected)
        | set(base_check.outside_allowed)
        | extra_protected
        | extra_outside
    )
    if offending and (
        any(
            rec.display_path in offending and "120000" in (rec.old_mode, rec.new_mode)
            for rec in (*working_records, *cached_records, *head_records)
        )
        or any(
            _display_path(_normalize_repo_rel_path(path) or path) in offending
            and (worktree_path / path).is_symlink()
            for path in raw_untracked
        )
    ):
        nonwaivable.add(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
        extra_reasons.append("Literal boundary approval does not support symlinks")
    if not extra_protected and not extra_outside and not extra_reasons:
        return base_check

    merged_protected = sorted({*base_check.unauthorized_protected, *extra_protected})
    merged_outside = sorted({*base_check.outside_allowed, *extra_outside})
    merged_nonwaivable = sorted(
        {*base_check.nonwaivable_reasons, *nonwaivable}, key=lambda r: r.value
    )
    reasons = [r for r in (base_check.reason, *dict.fromkeys(extra_reasons)) if r]
    return PathBoundaryCheck(
        passed=False,
        changed_files=base_check.changed_files,
        unauthorized_protected=merged_protected,
        outside_allowed=merged_outside,
        reason="; ".join(reasons),
        file_statuses=base_check.file_statuses,
        advisory_outside_allowed=base_check.advisory_outside_allowed,
        added_test_files=base_check.added_test_files,
        modified_or_deleted_test_files=base_check.modified_or_deleted_test_files,
        verification_control_files=base_check.verification_control_files,
        diff_stats=base_check.diff_stats,
        nonwaivable_reasons=merged_nonwaivable,
    )


def assert_checkout_symlinks_contained(sandbox: Any, checkout_path: Path) -> None:
    """Fail closed if any tracked, typechanged, or untracked symlink escapes `checkout_path`."""
    resolved_root = checkout_path.resolve(strict=True)
    index_proc = sandbox._run_git(
        ["ls-files", "-s", "-z"],
        cwd=checkout_path,
    )
    symlink_paths: list[str] = []
    gitlink_paths: list[str] = []
    for entry in index_proc.stdout.split("\x00"):
        if not entry or "\t" not in entry:
            continue
        meta, raw_path = entry.split("\t", 1)
        fields = meta.split()
        if fields and fields[0] == "120000" and raw_path:
            symlink_paths.append(raw_path)
        elif fields and fields[0] == "160000" and raw_path:
            gitlink_paths.append(raw_path)

    # Catch tracked regular files replaced on disk by unstaged symlinks (typechange).
    wt_diff = sandbox._run_git(
        [
            "diff",
            "--no-color",
            "--raw",
            "--no-renames",
            "--ignore-submodules=none",
            "--no-abbrev",
            "-z",
            "--",
        ],
        cwd=checkout_path,
    )
    for rec in _parse_raw_diff_z(wt_diff.stdout):
        if rec.status_code == "T" or rec.new_mode == "120000":
            symlink_paths.append(rec.raw_path)
        else:
            try:
                if (checkout_path / rec.raw_path).is_symlink():
                    symlink_paths.append(rec.raw_path)
            except OSError:
                symlink_paths.append(rec.raw_path)

    # Omit --exclude-standard so dirty verification and retries also check ignored links.
    untracked_paths = _split_nul_paths(
        sandbox._run_git(["ls-files", "--others", "-z"], cwd=checkout_path).stdout
    )
    for raw_path in untracked_paths:
        if not raw_path:
            continue
        try:
            if (checkout_path / raw_path).is_symlink():
                symlink_paths.append(raw_path)
        except OSError:
            symlink_paths.append(raw_path)

    for raw_rel in sorted(set(symlink_paths)):
        if _is_unsafe_repo_path(raw_rel):
            raise WorkspaceError(
                f"Refusing verification: unsafe symlink path {raw_rel!r} in checkout."
            )
        parts = [part for part in raw_rel.split("/") if part not in {"", "."}]
        cur = checkout_path
        for part in parts:
            cur = cur / part
            try:
                is_sym = cur.is_symlink()
            except OSError as exc:
                raise WorkspaceError(
                    f"Refusing verification: could not inspect symlink {raw_rel!r} ({exc})."
                ) from exc
            if not is_sym:
                continue
            try:
                resolved_target = cur.resolve(strict=False)
            except (RuntimeError, OSError) as exc:
                raise WorkspaceError(
                    f"Refusing verification: symlink {raw_rel!r} could not be resolved ({exc})."
                ) from exc
            if not resolved_target.is_relative_to(resolved_root):
                raise WorkspaceError(
                    f"Refusing verification: symlink {raw_rel!r} escapes verification checkout."
                )
            target_rel = resolved_target.relative_to(resolved_root).as_posix()
            target_cf = target_rel.casefold()
            if target_rel in {"", "."} or target_cf == ".git" or target_cf.startswith(".git/"):
                raise WorkspaceError(
                    f"Refusing verification: symlink {raw_rel!r} targets forbidden path "
                    f"{target_rel!r}."
                )

    if sandbox.submodules != SubmoduleMode.NONE and gitlink_paths:
        for gl_rel in sorted(set(gitlink_paths)):
            if _is_unsafe_repo_path(gl_rel):
                continue
            gl_dir = checkout_path / gl_rel
            if gl_dir.is_symlink():
                raise WorkspaceError(f"Refusing verification: symlinked submodule path {gl_rel!r}.")
            if gl_dir.is_dir():
                _assert_dir_symlinks_contained(
                    gl_dir,
                    container_root=resolved_root,
                    rel_label=gl_rel,
                    skip_git_dirs=True,
                )
