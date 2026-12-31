"""Deterministic merge-tree probes and bounded 2-parent conflict-merge lifecycle helpers."""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from forgecruise.config import SubmoduleMode
from forgecruise.models import (
    BoundaryNonWaivableReason,
    ChangedFileStatus,
    PathBoundaryCheck,
    SpecContract,
)
from forgecruise.projections import redact_text
from forgecruise.workspace.boundaries import (
    _ambiguous_path,
    _display_path,
    _normalize_repo_rel_path,
    _parse_raw_diff_z,
    _status_code_to_change_kind,
    evaluate_path_boundaries,
)
from forgecruise.workspace.processes import (
    _GIT_OID_RE,
    WorkspaceError,
    _make_scratch_tree_writable,
    _split_lf_lines,
    _split_nul_paths,
    _truncate_utf8_bytes,
)


@dataclass(frozen=True)
class MergeTreeProbeResult:
    """Deterministic hook-disabled NUL `git merge-tree` probe result for `(T, H)`."""

    status: Literal["clean", "conflict", "error"]
    target_sha: str
    head_sha: str
    tree_oid: str | None = None
    conflict_files: tuple[str, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class MergeTreeWriteResult:
    """Classified outcome of line-oriented `git merge-tree --write-tree`."""

    status: Literal["clean", "conflict", "error"]
    tree_oid: str | None = None
    detail: str = ""
    unsupported_merge_base: bool = False


@dataclass(frozen=True)
class ActiveConflictMerge:
    """Pinned controller state for an in-progress `--no-commit --no-ff` conflict merge."""

    worktree_path: Path
    head_sha: str
    target_sha: str
    conflict_paths: tuple[str, ...]
    marker_widths: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ConflictMergeStartResult:
    """Result of attempting to open an in-progress conflict merge in a clean worktree."""

    status: Literal["conflict", "clean", "rejected", "error"]
    active_merge: ActiveConflictMerge | None = None
    reason: str = ""


@dataclass(frozen=True)
class ConflictStageResult:
    """Result of validating, controller-staging, and checking `T -> W` on conflict edits."""

    ok: bool
    tree_oid: str | None = None
    path_boundary_violation: bool = False
    boundary_check: PathBoundaryCheck | None = None
    reason: str = ""


@dataclass(frozen=True)
class ConflictCommitResult:
    """Result of committing a 2-parent conflict merge commit and verifying `[H, T]` / `W`."""

    ok: bool
    head_sha: str | None = None
    tree_oid: str | None = None
    parents: tuple[str, ...] = ()
    post_commit_invariant_failed: bool = False
    isolated_candidate_sha: str | None = None
    reason: str = ""


_STANDARD_CONFLICT_MARKER_RE = re.compile(
    r"^(?:<{7,}(?:[ \t].*)?|\|{7,}(?:[ \t].*)?|={7,}[ \t]*|>{7,}(?:[ \t].*)?)$"
)
_MAX_MERGE_TREE_CONFLICT_BYTES = 2000
_MAX_MERGE_TREE_ERROR_BYTES = 400
_UNSUPPORTED_MERGE_BASE_PATTERNS = (
    re.compile(
        r"(?:unknown|unrecognized|unsupported|invalid)\s+(?:option|flag|argument)"
        r"[^A-Za-z0-9_-]*(?:--)?merge-base(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:--)?merge-base(?![A-Za-z0-9_-])[^\n]*"
        r"(?:not\s+supported|unsupported|unknown\s+option|unrecognized)",
        re.IGNORECASE,
    ),
)
_UNSUPPORTED_MERGE_BASE_GUIDANCE = (
    " (requires Git 2.40+ for `git merge-tree --merge-base`; upgrade Git to 2.40+ "
    "or switch to another policy-permitted merge strategy such as 'squash' or 'merge')"
)


def _strip_line_eol(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1]
    return line


def _is_conflict_marker_line(line: str, *, marker_width: int = 7) -> bool:
    """Return True if `line` starts with a standard (>=7) or custom-width conflict marker."""
    stripped = _strip_line_eol(line)
    if _STANDARD_CONFLICT_MARKER_RE.match(stripped):
        return True
    if 1 <= marker_width < 7:
        w = int(marker_width)
        custom_re = re.compile(
            rf"^(?:<{{{w},}}(?:[ \t].*)?|\|{{{w},}}(?:[ \t].*)?"
            rf"|={{{w},}}[ \t]*|>{{{w},}}(?:[ \t].*)?)$"
        )
        return bool(custom_re.match(stripped))
    return False


def _count_conflict_marker_lines(text: str, *, marker_width: int = 7) -> Counter[str]:
    """Return counts of line-start conflict markers in `text` (EOL-stripped)."""
    counts: Counter[str] = Counter()
    for line in _split_lf_lines(text):
        if _is_conflict_marker_line(line, marker_width=marker_width):
            counts[_strip_line_eol(line)] += 1
    return counts


def _first_useful_output_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    for line in lines:
        if line.lower().startswith(("fatal:", "error:")):
            return line
    return lines[0]


def _indicates_unsupported_merge_base(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(pattern.search(stripped) for pattern in _UNSUPPORTED_MERGE_BASE_PATTERNS):
            return True
    return False


def classify_merge_tree_write_result(
    returncode: int,
    stdout: str,
    stderr: str,
) -> MergeTreeWriteResult:
    """Classify line-oriented `git merge-tree --write-tree` output into clean/conflict/error."""
    if returncode == 0:
        first_line = stdout.partition("\n")[0].strip()
        if _GIT_OID_RE.fullmatch(first_line):
            return MergeTreeWriteResult(status="clean", tree_oid=first_line)
        if not first_line:
            return MergeTreeWriteResult(
                status="error",
                detail="git merge-tree --write-tree exited 0 without producing a valid tree OID",
            )
        redacted_first = redact_text(first_line)
        clipped, _ = _truncate_utf8_bytes(redacted_first, _MAX_MERGE_TREE_ERROR_BYTES)
        return MergeTreeWriteResult(
            status="error",
            detail=f"git merge-tree --write-tree exited 0 with malformed tree OID: {clipped!r}",
        )

    redacted_stderr = redact_text(stderr)
    redacted_stdout = redact_text(stdout)

    if returncode == 1:
        first_line = stdout.partition("\n")[0].strip()
        tree_oid = first_line if _GIT_OID_RE.fullmatch(first_line) else None
        raw_conflict = redacted_stdout.strip() or redacted_stderr.strip()
        conflict_detail, _ = _truncate_utf8_bytes(raw_conflict, _MAX_MERGE_TREE_CONFLICT_BYTES)
        return MergeTreeWriteResult(
            status="conflict",
            tree_oid=tree_oid,
            detail=conflict_detail,
        )

    summary = _first_useful_output_line(redacted_stderr) or _first_useful_output_line(
        redacted_stdout
    )
    clipped_summary, _ = _truncate_utf8_bytes(summary, _MAX_MERGE_TREE_ERROR_BYTES)
    unsupported = _indicates_unsupported_merge_base(
        redacted_stderr
    ) or _indicates_unsupported_merge_base(redacted_stdout)

    base_detail = (
        f"git merge-tree --write-tree failed (exit {returncode}): {clipped_summary}"
        if clipped_summary
        else f"git merge-tree --write-tree failed (exit {returncode})"
    )
    if unsupported:
        base_detail += _UNSUPPORTED_MERGE_BASE_GUIDANCE
    return MergeTreeWriteResult(
        status="error",
        detail=base_detail,
        unsupported_merge_base=unsupported,
    )


def probe_merge_tree(
    sandbox: Any,
    target_sha: str,
    head_sha: str,
    *,
    cwd: Path | None = None,
) -> MergeTreeProbeResult:
    """Run hook-disabled NUL-delimited `git merge-tree` classifying `clean|conflict|error`."""
    clean_target = target_sha.strip()
    clean_head = head_sha.strip()
    if (
        not clean_target
        or not clean_head
        or clean_target.startswith("-")
        or clean_head.startswith("-")
    ):
        return MergeTreeProbeResult(
            status="error",
            target_sha=clean_target,
            head_sha=clean_head,
            error="Invalid target_sha or head_sha for merge-tree probe.",
        )
    for label, sha in (("target", clean_target), ("head", clean_head)):
        chk = sandbox._run_git(
            ["rev-parse", "--verify", f"{sha}^{{commit}}"],
            cwd=cwd,
            check=False,
        )
        if chk.returncode != 0:
            detail = chk.stderr.strip() or chk.stdout.strip() or f"exit {chk.returncode}"
            return MergeTreeProbeResult(
                status="error",
                target_sha=clean_target,
                head_sha=clean_head,
                error=f"Pinned {label} commit {sha!r} unavailable: {detail}",
            )

    merge_proc = sandbox._run_git(
        [
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            "-z",
            clean_target,
            clean_head,
        ],
        cwd=cwd,
        check=False,
    )
    tokens = merge_proc.stdout.split("\x00")
    tree_oid = tokens[0].strip() if tokens else ""
    if merge_proc.returncode == 0:
        return MergeTreeProbeResult(
            status="clean",
            target_sha=clean_target,
            head_sha=clean_head,
            tree_oid=tree_oid or None,
            conflict_files=(),
        )
    if merge_proc.returncode == 1:
        conflicts = tuple(sorted({tok for tok in tokens[1:] if tok}))
        return MergeTreeProbeResult(
            status="conflict",
            target_sha=clean_target,
            head_sha=clean_head,
            tree_oid=tree_oid or None,
            conflict_files=conflicts,
        )
    detail = (
        merge_proc.stderr.strip() or merge_proc.stdout.strip() or f"exit {merge_proc.returncode}"
    )
    return MergeTreeProbeResult(
        status="error",
        target_sha=clean_target,
        head_sha=clean_head,
        error=f"git merge-tree failed: {detail}",
    )


def check_branch_mergeability(
    sandbox: Any,
    source_branch: str,
    target_branch: str,
) -> tuple[bool, list[str], int]:
    """Return `(mergeable, conflict_files, commits_ahead)` for `target..source`."""
    target_sha = sandbox._resolve_target_sha(target_branch)
    source_sha = sandbox._resolve_target_sha(source_branch)
    count_proc = sandbox._run_git(
        ["rev-list", "--count", f"{target_sha}..{source_sha}"],
        check=True,
    )
    commits_ahead = int(count_proc.stdout.strip())

    probe = sandbox.probe_merge_tree(target_sha, source_sha)
    if probe.status == "clean":
        return True, [], commits_ahead
    if probe.status == "conflict":
        return False, list(probe.conflict_files), commits_ahead
    raise WorkspaceError(
        f"git merge-tree failed for {source_branch!r} -> {target_branch!r}: {probe.error}"
    )


def read_git_dir(sandbox: Any, worktree_path: Path) -> Path | None:
    proc = sandbox._run_git(["rev-parse", "--git-dir"], cwd=worktree_path, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    raw = Path(proc.stdout.strip())
    return raw if raw.is_absolute() else (worktree_path / raw).resolve()


def read_merge_head(sandbox: Any, worktree_path: Path) -> str | None:
    proc = sandbox._run_git(
        ["rev-parse", "--verify", "-q", "MERGE_HEAD"], cwd=worktree_path, check=False
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def is_self_owned_clean_worktree(sandbox: Any, worktree_path: Path) -> str | None:
    """Return `None` iff `worktree_path` is a clean, self-owned linked worktree."""
    try:
        resolved_wt = worktree_path.resolve(strict=True)
        resolved_root = sandbox.worktrees_root.resolve()
        resolved_repo = sandbox.repo_root.resolve()
    except OSError as exc:
        return f"Worktree path {worktree_path} unavailable: {exc}"
    if resolved_wt == resolved_repo:
        return "Refusing conflict merge inside primary repository checkout."
    if resolved_wt == resolved_root or not resolved_wt.is_relative_to(resolved_root):
        return f"Refusing conflict merge outside managed worktrees root: {worktree_path}"
    if not resolved_wt.is_dir():
        return f"Worktree path {worktree_path} is not a directory."
    git_marker = resolved_wt / ".git"
    if not git_marker.is_file():
        return f"Worktree {worktree_path} is not a linked Git worktree."
    git_dir = sandbox._read_git_dir(worktree_path)
    if git_dir is None:
        return f"Cannot resolve Git metadata directory for {worktree_path}."
    for state_name in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "REBASE_HEAD",
        "rebase-merge",
        "rebase-apply",
        "BISECT_LOG",
    ):
        if (git_dir / state_name).exists():
            return f"Worktree {worktree_path} already has in-progress Git state ({state_name})."

    status_proc = sandbox._run_git(
        ["status", "--porcelain", "--untracked-files=all", "-z"],
        cwd=worktree_path,
        check=False,
    )
    if status_proc.returncode != 0 or status_proc.stdout:
        return f"Worktree {worktree_path} is dirty; refusing conflict merge."

    idx_flags = sandbox._run_git(["ls-files", "-v", "-z"], cwd=worktree_path, check=False)
    if idx_flags.returncode != 0:
        return f"Failed to inspect index flags in {worktree_path}."
    for entry in _split_nul_paths(idx_flags.stdout):
        if entry[0].islower() or entry[0] == "S":
            return f"Unsafe index flag in {worktree_path} at {entry[2:]!r}."
    return None


def _read_tree_blob_oids(
    sandbox: Any,
    worktree_path: Path,
    commit_sha: str,
    paths: Sequence[str],
) -> dict[str, str]:
    """Return `{rel_path: blob_oid}` for exact paths present in `commit_sha`."""
    if not paths:
        return {}
    proc = sandbox._run_git(
        ["ls-tree", "-r", "-z", commit_sha, "--", *paths],
        cwd=worktree_path,
        check=True,
    )
    oids: dict[str, str] = {}
    for record in _split_nul_paths(proc.stdout):
        meta, sep, raw_path = record.partition("\t")
        if not sep or not raw_path:
            raise WorkspaceError(f"Malformed git ls-tree record: {record!r}")
        parts = meta.split()
        if len(parts) != 3:
            raise WorkspaceError(f"Malformed git ls-tree metadata: {meta!r}")
        _mode, obj_type, oid = parts
        if obj_type == "blob":
            oids[raw_path] = oid
    return oids


def list_unmerged_entries(
    sandbox: Any, worktree_path: Path
) -> dict[str, dict[int, tuple[str, str]]]:
    """Parse `git ls-files -u -z` into `{path: {stage: (mode, oid)}}`."""
    proc = sandbox._run_git(["ls-files", "-u", "-z"], cwd=worktree_path, check=True)
    unmerged: dict[str, dict[int, tuple[str, str]]] = {}
    for record in _split_nul_paths(proc.stdout):
        meta, sep, raw_path = record.partition("\t")
        if not sep or not raw_path:
            raise WorkspaceError(f"Malformed git ls-files -u record: {record!r}")
        parts = meta.split()
        if len(parts) != 3:
            raise WorkspaceError(f"Malformed git ls-files -u metadata: {meta!r}")
        mode, oid, stage_str = parts
        unmerged.setdefault(raw_path, {})[int(stage_str)] = (mode, oid)
    return unmerged


def read_conflict_attrs(
    sandbox: Any, worktree_path: Path, paths: Sequence[str]
) -> tuple[dict[str, int] | None, str]:
    """Read `.gitattributes` binary/merge/filter/marker attributes for `paths`."""
    attrs = (
        "binary",
        "diff",
        "merge",
        "text",
        "filter",
        "working-tree-encoding",
        "conflict-marker-size",
    )
    proc = sandbox._run_git(
        ["check-attr", "-z", *attrs, "--", *paths],
        cwd=worktree_path,
        check=False,
    )
    if proc.returncode != 0:
        return None, f"git check-attr failed: {proc.stderr.strip() or proc.stdout.strip()}"
    tokens = proc.stdout.split("\x00")
    by_path: dict[str, dict[str, str]] = {}
    for idx in range(0, len(tokens) - 2, 3):
        p, attr_name, val = tokens[idx], tokens[idx + 1], tokens[idx + 2]
        if p:
            by_path.setdefault(p, {})[attr_name] = val

    widths: dict[str, int] = {}
    for p in paths:
        p_attrs = by_path.get(p, {})
        if p_attrs.get("binary") == "set":
            return None, f"Conflict file {p!r} is marked binary in .gitattributes."
        if p_attrs.get("diff") == "unset":
            return None, f"Conflict file {p!r} has -diff attribute in .gitattributes."
        if p_attrs.get("text") == "unset":
            return None, f"Conflict file {p!r} has -text attribute in .gitattributes."
        merge_val = p_attrs.get("merge", "unspecified")
        if merge_val not in {"unspecified", "set", "text"}:
            return None, (
                f"Conflict file {p!r} has non-standard merge attribute "
                f"({merge_val!r}) in .gitattributes."
            )
        filter_val = p_attrs.get("filter", "unspecified")
        if filter_val not in {"unspecified", "unset"}:
            return None, (
                f"Conflict file {p!r} has filter attribute ({filter_val!r}) in .gitattributes."
            )
        enc_val = p_attrs.get("working-tree-encoding", "unspecified")
        if enc_val not in {"unspecified", "unset"}:
            return None, (
                f"Conflict file {p!r} has working-tree-encoding ({enc_val!r}) in .gitattributes."
            )
        raw_width = p_attrs.get("conflict-marker-size", "unspecified")
        if raw_width in {"unspecified", "unset", ""}:
            widths[p] = 7
        else:
            try:
                width = int(raw_width)
            except ValueError:
                return None, f"Conflict file {p!r} has invalid conflict-marker-size={raw_width!r}."
            if width < 1 or width > 128:
                return None, f"Conflict file {p!r} has out-of-range conflict-marker-size={width}."
            widths[p] = width
    return widths, ""


def read_blob_bytes(sandbox: Any, worktree_path: Path, oid: str) -> bytes | None:
    """Read raw bytes of Git blob `oid`, returning `None` if unavailable."""
    proc = sandbox._run_git(
        ["cat-file", "blob", oid],
        cwd=worktree_path,
        check=False,
        filesystem_io=True,
    )
    if proc.returncode != 0:
        return None
    return os.fsencode(proc.stdout)


def read_blob_text_at_rev(sandbox: Any, worktree_path: Path, rev: str, rel_path: str) -> str:
    """Read UTF-8 text of `rev:rel_path`, returning empty string if absent or binary."""
    proc = sandbox._run_git(
        ["show", f"{rev}:{rel_path}"],
        cwd=worktree_path,
        check=False,
        filesystem_io=True,
    )
    if proc.returncode != 0:
        return ""
    raw = os.fsencode(proc.stdout)
    if b"\x00" in raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def abort_owned_merge_if_matching(
    sandbox: Any,
    worktree_path: Path,
    *,
    expected_head_sha: str,
    expected_target_sha: str,
) -> bool:
    """Abort an active merge ONLY if HEAD and MERGE_HEAD match our own merge."""
    try:
        cur_head = sandbox.get_head_sha(worktree_path)
    except WorkspaceError:
        return False
    merge_head = sandbox._read_merge_head(worktree_path)
    if cur_head != expected_head_sha or merge_head != expected_target_sha:
        return False
    proc = sandbox._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
    tracked_clean = False
    if proc.returncode == 0 and sandbox._read_merge_head(worktree_path) is None:
        st = sandbox._run_git(
            ["status", "--porcelain", "--untracked-files=no", "-z"],
            cwd=worktree_path,
            check=False,
        )
        tracked_clean = st.returncode == 0 and not st.stdout
    if not tracked_clean:
        # Runner edits to tracked or auto-merged files can survive or prevent abort.
        reset = sandbox._run_git(
            ["reset", "--hard", expected_head_sha], cwd=worktree_path, check=False
        )
        if reset.returncode != 0 or sandbox._read_merge_head(worktree_path) is not None:
            return False
    # The owned merge started without untracked files. Preserve ignored inputs.
    if sandbox.submodules != SubmoduleMode.NONE:
        _make_scratch_tree_writable(worktree_path)
        clean = sandbox._run_git(["clean", "-ffd"], cwd=worktree_path, check=False)
        if clean.returncode != 0:
            return False
        try:
            sandbox._assemble_submodules_for_worktree(worktree_path, expected_head_sha)
        except WorkspaceError:
            return False
        return sandbox._is_self_owned_clean_worktree(worktree_path) is None
    clean = sandbox._run_git(["clean", "-fd"], cwd=worktree_path, check=False)
    return clean.returncode == 0 and sandbox._is_self_owned_clean_worktree(worktree_path) is None


def abort_conflict_merge(sandbox: Any, active_merge: ActiveConflictMerge) -> bool:
    """Abort ONLY our own in-progress conflict merge matching `(H, T)`."""
    return bool(
        sandbox._abort_owned_merge_if_matching(
            active_merge.worktree_path,
            expected_head_sha=active_merge.head_sha,
            expected_target_sha=active_merge.target_sha,
        )
    )


def begin_conflict_merge(
    sandbox: Any,
    worktree_path: Path,
    target_sha: str,
    expected_head_sha: str,
) -> ConflictMergeStartResult:
    """Start `git merge --no-commit --no-ff <T>` in a clean worktree for bounded resolution."""
    clean_target = target_sha.strip()
    clean_head = expected_head_sha.strip()
    if (
        not clean_target
        or not clean_head
        or clean_target.startswith("-")
        or clean_head.startswith("-")
    ):
        return ConflictMergeStartResult(
            status="error", reason="Invalid target_sha or expected_head_sha."
        )

    wt_err = sandbox._is_self_owned_clean_worktree(worktree_path)
    if wt_err is not None:
        return ConflictMergeStartResult(status="rejected", reason=wt_err)

    try:
        actual_head = sandbox.get_head_sha(worktree_path)
    except WorkspaceError as exc:
        return ConflictMergeStartResult(status="error", reason=str(exc))
    if actual_head != clean_head:
        return ConflictMergeStartResult(
            status="rejected",
            reason=(
                f"Worktree HEAD ({actual_head[:8]}) does not match pinned "
                f"head_sha ({clean_head[:8]})."
            ),
        )

    chk_target = sandbox._run_git(
        ["rev-parse", "--verify", f"{clean_target}^{{commit}}"],
        cwd=worktree_path,
        check=False,
    )
    if chk_target.returncode != 0:
        return ConflictMergeStartResult(
            status="error",
            reason=f"Target commit {clean_target!r} does not exist.",
        )

    anc = sandbox._run_git(
        ["merge-base", "--is-ancestor", clean_target, clean_head],
        cwd=worktree_path,
        check=False,
    )
    if anc.returncode == 0:
        return ConflictMergeStartResult(
            status="clean", reason="Target commit is already an ancestor of HEAD."
        )

    prior_submodule_paths = (
        sandbox._top_level_gitlink_paths(clean_head, cwd=worktree_path)
        if sandbox.submodules != SubmoduleMode.NONE
        else set()
    )
    merge_proc = sandbox._run_git(
        [
            "-c",
            f"user.name={sandbox.author_name}",
            "-c",
            f"user.email={sandbox.author_email}",
            "merge",
            "--no-commit",
            "--no-ff",
            clean_target,
        ],
        cwd=worktree_path,
        check=False,
    )

    def _reject(reason: str) -> ConflictMergeStartResult:
        sandbox._abort_owned_merge_if_matching(
            worktree_path,
            expected_head_sha=clean_head,
            expected_target_sha=clean_target,
        )
        return ConflictMergeStartResult(status="rejected", reason=reason)

    if merge_proc.returncode == 0:
        sandbox._abort_owned_merge_if_matching(
            worktree_path,
            expected_head_sha=clean_head,
            expected_target_sha=clean_target,
        )
        return ConflictMergeStartResult(
            status="clean",
            reason="git merge --no-commit --no-ff completed cleanly without conflicts.",
        )

    merge_head = sandbox._read_merge_head(worktree_path)
    if merge_head != clean_target or sandbox.get_head_sha(worktree_path) != clean_head:
        sandbox._abort_owned_merge_if_matching(
            worktree_path,
            expected_head_sha=clean_head,
            expected_target_sha=clean_target,
        )
        detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
        return ConflictMergeStartResult(
            status="error",
            reason=f"Merge did not enter expected conflict state: {detail}",
        )

    merge_out = f"{merge_proc.stdout}\n{merge_proc.stderr}"
    if "Cannot merge binary files" in merge_out or "CONFLICT (binary" in merge_out:
        return _reject("Unsupported binary merge conflict.")

    try:
        unmerged = sandbox._list_unmerged_entries(worktree_path)
    except WorkspaceError as exc:
        return _reject(str(exc))
    if not unmerged:
        return _reject("No unmerged entries found after conflicting merge.")

    conflict_paths = tuple(sorted(unmerged))
    marker_widths, attr_err = sandbox._read_conflict_attrs(worktree_path, conflict_paths)
    if marker_widths is None:
        return _reject(attr_err)

    try:
        head_blob_oids = sandbox._read_tree_blob_oids(worktree_path, clean_head, conflict_paths)
        target_blob_oids = sandbox._read_tree_blob_oids(worktree_path, clean_target, conflict_paths)
    except WorkspaceError as exc:
        return _reject(str(exc))

    for rel_p in conflict_paths:
        if _ambiguous_path(rel_p) or _normalize_repo_rel_path(rel_p) != rel_p:
            return _reject(f"Ambiguous conflict path {rel_p!r}.")
        stages = set(unmerged[rel_p])
        if stages != {1, 2, 3}:
            return _reject(
                f"Unsupported structural merge conflict in {rel_p!r} "
                "(expected 3-stage pure-text conflict {1, 2, 3}, "
                f"got stages {sorted(stages)})."
            )
        if (
            head_blob_oids.get(rel_p) != unmerged[rel_p][2][1]
            or target_blob_oids.get(rel_p) != unmerged[rel_p][3][1]
        ):
            return _reject(
                f"Unsupported rename/structural merge conflict in {rel_p!r}: "
                "path does not match in-place blobs in both parent commits."
            )
        modes = {mode for mode, _oid in unmerged[rel_p].values()}
        if not modes.issubset({"100644", "100755"}):
            return _reject(
                f"Conflict path {rel_p!r} involves unsupported Git entry mode(s): {sorted(modes)}."
            )
        for stage_num, (_mode, oid) in sorted(unmerged[rel_p].items()):
            raw_blob = sandbox._read_blob_bytes(worktree_path, oid)
            if raw_blob is None:
                return _reject(f"Failed to read stage {stage_num} blob for {rel_p!r}.")
            if b"\x00" in raw_blob:
                return _reject(f"Binary NUL byte found in stage {stage_num} of {rel_p!r}.")
            try:
                raw_blob.decode("utf-8")
            except UnicodeDecodeError:
                return _reject(f"Non-UTF-8 binary content in stage {stage_num} of {rel_p!r}.")
        disk_path = worktree_path / rel_p
        if disk_path.is_symlink():
            return _reject(f"Conflict path {rel_p!r} is a symlink.")
        if disk_path.is_file():
            try:
                raw = disk_path.read_bytes()
            except OSError as exc:
                return _reject(f"Failed to read conflict file {rel_p!r}: {exc}")
            if b"\x00" in raw:
                return _reject(f"Binary NUL byte found in conflict file {rel_p!r}.")
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                return _reject(f"Non-UTF-8 binary content in conflict file {rel_p!r}.")

    if sandbox.submodules != SubmoduleMode.NONE:
        try:
            idx_plan = sandbox._plan_index_submodules(
                worktree_path, ancestor_oids=frozenset({clean_head, clean_target})
            )
            sandbox._prune_dropped_submodule_dirs(
                worktree_path,
                prior_paths=prior_submodule_paths,
                keep_paths={entry.rel_path for entry in idx_plan},
            )
            if idx_plan:
                sandbox._assemble_submodules_for_worktree(worktree_path, clean_head, plan=idx_plan)
        except WorkspaceError as exc:
            return _reject(str(exc))

    return ConflictMergeStartResult(
        status="conflict",
        active_merge=ActiveConflictMerge(
            worktree_path=worktree_path,
            head_sha=clean_head,
            target_sha=clean_target,
            conflict_paths=conflict_paths,
            marker_widths=marker_widths,
        ),
    )


def validate_and_stage_conflict_resolution(
    sandbox: Any,
    active_merge: ActiveConflictMerge,
    spec: SpecContract,
) -> ConflictStageResult:
    """Validate conflict-marker absence, stage resolved worktree, and check `T -> W`."""
    wt = active_merge.worktree_path
    if not spec.allowed_paths:
        return ConflictStageResult(
            ok=False,
            reason="Auto-resolution rejected: spec.allowed_paths is empty.",
        )

    try:
        cur_head = sandbox.get_head_sha(wt)
    except WorkspaceError as exc:
        return ConflictStageResult(ok=False, reason=f"Cannot verify HEAD: {exc}")
    if cur_head != active_merge.head_sha:
        return ConflictStageResult(
            ok=False,
            reason=(
                f"HEAD changed during conflict resolution "
                f"({active_merge.head_sha[:8]} -> {cur_head[:8]}); "
                "runner commits are forbidden."
            ),
        )
    if sandbox._read_merge_head(wt) != active_merge.target_sha:
        return ConflictStageResult(
            ok=False,
            reason="MERGE_HEAD missing or changed during conflict resolution.",
        )

    idx_flags = sandbox._run_git(["ls-files", "-v", "-z"], cwd=wt, check=False)
    if idx_flags.returncode != 0:
        return ConflictStageResult(ok=False, reason="Failed to inspect index flags.")
    for entry in _split_nul_paths(idx_flags.stdout):
        if entry[0].islower() or entry[0] == "S":
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=True,
                reason=f"Unsafe index flags introduced at {entry[2:]!r}.",
            )

    ignored = sandbox._ignored_boundary_inputs(wt)
    if ignored:
        ignored_boundary = evaluate_path_boundaries(
            changed_files=ignored,
            boundary_policy=sandbox.boundary_policy,
            nonwaivable_reasons=[
                *sandbox._contract_violations(spec, ignored),
                BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT,
            ],
            protected_paths=sandbox.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )
        return ConflictStageResult(
            ok=False,
            path_boundary_violation=True,
            boundary_check=ignored_boundary,
            reason=(
                "Untrusted ignored file(s) created during conflict resolution: "
                f"{', '.join(ignored)}"
            ),
        )

    try:
        cur_unmerged = sandbox._list_unmerged_entries(wt)
    except WorkspaceError as exc:
        return ConflictStageResult(ok=False, reason=str(exc))

    conflict_set = set(active_merge.conflict_paths)
    extra_unmerged = sorted(set(cur_unmerged) - conflict_set)
    if extra_unmerged:
        extra_boundary = evaluate_path_boundaries(
            changed_files=extra_unmerged,
            boundary_policy=sandbox.boundary_policy,
            nonwaivable_reasons=sandbox._contract_violations(spec, extra_unmerged),
            protected_paths=sandbox.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )
        return ConflictStageResult(
            ok=False,
            path_boundary_violation=not extra_boundary.passed,
            boundary_check=extra_boundary if not extra_boundary.passed else None,
            reason=f"Unexpected unmerged entries appeared: {', '.join(extra_unmerged)}",
        )

    untracked = _split_nul_paths(
        sandbox._run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"], cwd=wt, check=True
        ).stdout
    )
    if untracked:
        sym_prot, sym_out, sym_reasons = sandbox._validate_symlink_boundaries(wt, untracked, spec)
        if sym_prot or sym_out or sym_reasons:
            sym_boundary = evaluate_path_boundaries(
                changed_files=untracked,
                boundary_policy=sandbox.boundary_policy,
                nonwaivable_reasons=[
                    *sandbox._contract_violations(spec, untracked),
                    BoundaryNonWaivableReason.SYMLINK_ESCAPE,
                ],
                protected_paths=sandbox.protected_paths,
                allowed_paths=spec.allowed_paths,
                authorized_protected_paths=spec.authorized_protected_paths,
            )
            return ConflictStageResult(
                ok=False,
                path_boundary_violation=True,
                boundary_check=sym_boundary,
                reason="; ".join(r for r in (sym_boundary.reason, *sym_reasons) if r),
            )

    wt_dirty = _split_nul_paths(
        sandbox._run_git(
            ["diff", "--no-renames", "--ignore-submodules=none", "--name-only", "-z", "--"],
            cwd=wt,
            check=True,
        ).stdout
    )
    staged_dirty = _split_nul_paths(
        sandbox._run_git(
            [
                "diff",
                "--cached",
                "--no-renames",
                "--ignore-submodules=none",
                "--name-only",
                "-z",
                "--",
            ],
            cwd=wt,
            check=True,
        ).stdout
    )
    paths_to_scan = sorted({*active_merge.conflict_paths, *wt_dirty, *staged_dirty, *untracked})

    # Verify zero leftover/added conflict markers on all touched and conflict files.
    merge_base = None
    for rel_p in paths_to_scan:
        disk_path = wt / rel_p
        if disk_path.is_symlink() or not disk_path.is_file():
            continue
        try:
            raw_bytes = disk_path.read_bytes()
        except OSError as exc:
            return ConflictStageResult(
                ok=False, reason=f"Cannot read resolved file {rel_p!r}: {exc}"
            )
        if b"\x00" in raw_bytes:
            if rel_p in conflict_set:
                return ConflictStageResult(
                    ok=False, reason=f"Binary NUL byte introduced in resolved file {rel_p!r}."
                )
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            if rel_p in conflict_set:
                return ConflictStageResult(
                    ok=False, reason=f"Non-UTF-8 bytes introduced in resolved file {rel_p!r}."
                )
            continue
        marker_width = active_merge.marker_widths.get(rel_p, 7)
        resolved_counts = _count_conflict_marker_lines(text, marker_width=marker_width)
        if resolved_counts:
            ours_counts = _count_conflict_marker_lines(
                sandbox._read_blob_text_at_rev(wt, active_merge.head_sha, rel_p),
                marker_width=marker_width,
            )
            theirs_counts = _count_conflict_marker_lines(
                sandbox._read_blob_text_at_rev(wt, active_merge.target_sha, rel_p),
                marker_width=marker_width,
            )
            inherited = ours_counts | theirs_counts
            if not resolved_counts <= inherited:
                # Both parents may independently add identical lines (e.g. RST headings).
                # Count shared base lines only once, allowing either parent's version.
                if merge_base is None:
                    merge_base = sandbox._run_git(
                        ["merge-base", active_merge.head_sha, active_merge.target_sha], cwd=wt
                    ).stdout.strip()
                base_counts = _count_conflict_marker_lines(
                    sandbox._read_blob_text_at_rev(wt, merge_base, rel_p),
                    marker_width=marker_width,
                )
                inherited |= ours_counts + theirs_counts - base_counts
            for marker_line, cnt in resolved_counts.items():
                if cnt > inherited[marker_line]:
                    return ConflictStageResult(
                        ok=False,
                        reason=(
                            f"Unresolved or added conflict marker in {rel_p!r}: {marker_line!r}"
                        ),
                    )

    # Block any agent modification to assembled submodules (dirty files or HEAD changes)
    # before `git add -A` (which does not stage dirty files inside a submodule worktree).
    wt_raw_diff = sandbox._run_git(
        [
            "diff",
            "--raw",
            "--no-renames",
            "--ignore-submodules=none",
            "--no-abbrev",
            "-z",
            "--",
        ],
        cwd=wt,
        check=True,
    ).stdout
    wt_gitlink_tamper = [
        rec for rec in _parse_raw_diff_z(wt_raw_diff) if "160000" in (rec.old_mode, rec.new_mode)
    ]
    if wt_gitlink_tamper:
        tamper_paths = [rec.raw_path for rec in wt_gitlink_tamper]
        tamper_boundary = evaluate_path_boundaries(
            changed_files=tamper_paths,
            file_statuses=[
                ChangedFileStatus(
                    path=rec.raw_path,
                    change_kind=_status_code_to_change_kind(rec.status_code),
                )
                for rec in wt_gitlink_tamper
            ],
            boundary_policy=sandbox.boundary_policy,
            nonwaivable_reasons=[
                *sandbox._contract_violations(spec, tamper_paths),
                BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY,
            ],
            protected_paths=sandbox.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )
        return ConflictStageResult(
            ok=False,
            path_boundary_violation=True,
            boundary_check=tamper_boundary,
            reason=(
                f"Unsupported Git submodule modification during conflict resolution: "
                f"{', '.join(tamper_paths)}"
            ),
        )

    # Stage all resolved changes and verify zero unmerged entries remain.
    sandbox._run_git(["add", "-A"], cwd=wt, check=True)

    post_unmerged = sandbox._list_unmerged_entries(wt)
    if post_unmerged:
        return ConflictStageResult(
            ok=False,
            reason=f"Unmerged entries remain after staging: {', '.join(sorted(post_unmerged))}",
        )

    tree_oid = sandbox._run_git(["write-tree"], cwd=wt, check=True).stdout.strip()
    if not tree_oid:
        return ConflictStageResult(ok=False, reason="git write-tree returned empty tree OID.")

    # Two-sided `--no-renames -z` boundary check for `T -> W`.
    raw_tree_diff = sandbox._run_git(
        [
            "diff-tree",
            "-r",
            "--raw",
            "--no-renames",
            "--ignore-submodules=none",
            "--no-abbrev",
            "-z",
            active_merge.target_sha,
            tree_oid,
        ],
        cwd=wt,
        check=True,
    ).stdout
    records = _parse_raw_diff_z(raw_tree_diff)
    paths = [rec.raw_path for rec in records]
    violations = sandbox._contract_violations(spec, paths)
    if any(
        rec.status_code not in {"A", "M", "D"} or "160000" in (rec.old_mode, rec.new_mode)
        for rec in records
    ):
        violations.append(BoundaryNonWaivableReason.UNSUPPORTED_GIT_ENTRY)
    boundary = evaluate_path_boundaries(
        changed_files=paths,
        file_statuses=[
            ChangedFileStatus(
                path=rec.raw_path, change_kind=_status_code_to_change_kind(rec.status_code)
            )
            for rec in records
        ],
        boundary_policy=sandbox.boundary_policy,
        nonwaivable_reasons=violations,
        protected_paths=sandbox.protected_paths,
        allowed_paths=spec.allowed_paths,
        authorized_protected_paths=spec.authorized_protected_paths,
    )
    sym_prot, sym_out, sym_reasons = sandbox._validate_symlink_boundaries(wt, paths, spec)
    for rec in records:
        if rec.new_mode == "120000":
            path = rec.raw_path
            target = wt / path
            if target.is_symlink():
                blob = sandbox._run_git(
                    ["cat-file", "blob", rec.new_oid], cwd=wt, filesystem_io=True
                )
                if blob.stdout == os.readlink(target):
                    continue
            sym_out.append(_display_path(path))
            sym_reasons.append(f"Masked Git symlink at {path!r}")

    if not boundary.passed or sym_prot or sym_out or sym_reasons:
        merged_prot = sorted({*boundary.unauthorized_protected, *sym_prot})
        merged_out = sorted({*boundary.outside_allowed, *sym_out})
        reasons = [r for r in (boundary.reason, *sym_reasons) if r]
        if sym_prot or sym_out or sym_reasons:
            violations.append(BoundaryNonWaivableReason.SYMLINK_ESCAPE)
        merged_nonwaivable = sorted(
            set(boundary.nonwaivable_reasons + violations), key=lambda r: r.value
        )
        full_boundary = PathBoundaryCheck.model_validate(
            {
                **boundary.model_dump(),
                "passed": False,
                "unauthorized_protected": merged_prot,
                "outside_allowed": merged_out,
                "nonwaivable_reasons": merged_nonwaivable,
                "waivable": False if merged_nonwaivable else boundary.waivable,
                "reason": "; ".join(reasons),
            }
        )
        return ConflictStageResult(
            ok=False,
            tree_oid=tree_oid,
            path_boundary_violation=True,
            boundary_check=full_boundary,
            reason=full_boundary.reason,
        )

    return ConflictStageResult(ok=True, tree_oid=tree_oid, boundary_check=boundary)


def isolate_post_commit_candidate(
    sandbox: Any,
    worktree_path: Path,
    *,
    original_head_sha: str,
    bad_candidate_sha: str,
    branch_ref: str | None,
) -> None:
    """Detach worktree at `bad_candidate_sha` and restore `branch_ref` to original HEAD."""
    sandbox._run_git(["checkout", "--detach", bad_candidate_sha], cwd=worktree_path, check=False)
    if branch_ref:
        sandbox._run_git(
            ["update-ref", branch_ref, original_head_sha, bad_candidate_sha],
            cwd=worktree_path,
            check=False,
        )


def commit_conflict_merge(
    sandbox: Any,
    active_merge: ActiveConflictMerge,
    *,
    expected_tree_oid: str,
    message: str,
) -> ConflictCommitResult:
    """Commit 2-parent merge commit and verify `tree == W` and `parents == [H, T]`."""
    wt = active_merge.worktree_path
    cur_head = sandbox.get_head_sha(wt)
    merge_head = sandbox._read_merge_head(wt)
    if cur_head != active_merge.head_sha or merge_head != active_merge.target_sha:
        return ConflictCommitResult(
            ok=False,
            reason="Merge state changed before committing conflict resolution.",
        )
    cur_tree = sandbox._run_git(["write-tree"], cwd=wt, check=True).stdout.strip()
    if cur_tree != expected_tree_oid:
        return ConflictCommitResult(
            ok=False,
            reason=(
                f"Staged tree OID ({cur_tree[:12]}) changed before commit "
                f"(expected {expected_tree_oid[:12]})."
            ),
        )

    sym_proc = sandbox._run_git(["symbolic-ref", "-q", "HEAD"], cwd=wt, check=False)
    branch_ref = sym_proc.stdout.strip() if sym_proc.returncode == 0 else None

    commit_proc = sandbox._run_git(
        [
            "-c",
            f"user.name={sandbox.author_name}",
            "-c",
            f"user.email={sandbox.author_email}",
            "commit",
            "--no-edit",
            "-m",
            message,
        ],
        cwd=wt,
        check=False,
    )
    if commit_proc.returncode != 0:
        detail = commit_proc.stderr.strip() or commit_proc.stdout.strip()
        return ConflictCommitResult(
            ok=False,
            reason=f"Failed to commit 2-parent conflict merge: {detail}",
        )

    new_head = sandbox.get_head_sha(wt)
    actual_tree = sandbox.get_tree_oid(wt, new_head)
    parents_proc = sandbox._run_git(
        ["rev-list", "--parents", "-n", "1", new_head], cwd=wt, check=True
    )
    tokens = parents_proc.stdout.strip().split()
    actual_parents = tuple(tokens[1:]) if len(tokens) > 1 else ()
    lingering_merge_head = sandbox._read_merge_head(wt)

    expected_parents = (active_merge.head_sha, active_merge.target_sha)
    if (
        actual_tree != expected_tree_oid
        or actual_parents != expected_parents
        or lingering_merge_head is not None
    ):
        sandbox._isolate_post_commit_candidate(
            wt,
            original_head_sha=active_merge.head_sha,
            bad_candidate_sha=new_head,
            branch_ref=branch_ref,
        )
        return ConflictCommitResult(
            ok=False,
            head_sha=new_head,
            tree_oid=actual_tree,
            parents=actual_parents,
            post_commit_invariant_failed=True,
            isolated_candidate_sha=new_head,
            reason=(
                "Post-commit invariant failed for conflict merge commit "
                f"{new_head[:8]}: expected tree={expected_tree_oid[:12]} and "
                f"parents=[{active_merge.head_sha[:8]}, {active_merge.target_sha[:8]}], "
                f"got tree={actual_tree[:12]} and parents={[p[:8] for p in actual_parents]}. "
                "Candidate isolated; push forbidden."
            ),
        )

    return ConflictCommitResult(
        ok=True,
        head_sha=new_head,
        tree_oid=actual_tree,
        parents=actual_parents,
    )
