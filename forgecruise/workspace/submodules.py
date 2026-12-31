"""Read-only gitlink-pinned submodule discovery, mirror validation, and safe extraction."""

from __future__ import annotations

import os
import posixpath
import shutil
import tarfile
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from forgecruise.config import (
    SubmoduleMode,
    _has_control_chars,
    validate_submodule_mirror_path,
    validate_submodule_rel_path,
)
from forgecruise.workspace.boundaries import (
    _assert_dir_symlinks_contained,
    _is_unsafe_repo_path,
)
from forgecruise.workspace.processes import (
    _GIT_OID_RE,
    WorkspaceError,
    _make_scratch_tree_writable,
)

_SUBMODULE_MAX_DEPTH = 4


@dataclass(frozen=True)
class _PlannedSubmodule:
    """Resolved pinned gitlink target mapped to a validated local Git mirror."""

    rel_path: str
    oid: str
    mirror_path: Path
    depth: int


def _parse_ls_tree_gitlinks(raw_stdout: str) -> list[tuple[str, str]]:
    """Parse `git ls-tree -r -z <rev>` output, returning sorted `(rel_path, oid)` for `160000`."""
    gitlinks: list[tuple[str, str]] = []
    for entry in raw_stdout.split("\x00"):
        if not entry:
            continue
        if "\t" not in entry:
            raise WorkspaceError(f"Malformed git ls-tree -z entry: {entry!r}")
        meta, raw_path = entry.split("\t", 1)
        fields = meta.split()
        if len(fields) != 3:
            raise WorkspaceError(f"Malformed git ls-tree metadata: {meta!r}")
        mode, obj_type, oid = fields
        if mode != "160000":
            continue
        if obj_type != "commit" or not _GIT_OID_RE.fullmatch(oid):
            raise WorkspaceError(
                f"Malformed gitlink entry at {raw_path!r}: type={obj_type!r}, oid={oid!r}"
            )
        rel_path = validate_submodule_rel_path(raw_path, key_name="gitlink", err_cls=WorkspaceError)
        if _is_unsafe_repo_path(rel_path):
            raise WorkspaceError(f"Unsafe gitlink path in repository tree: {raw_path!r}")
        gitlinks.append((rel_path, oid.lower()))
    gitlinks.sort(key=lambda item: item[0])
    return gitlinks


def _prepare_submodule_target_dir(checkout_path: Path, rel_path: str) -> Path:
    """Validate containment and reset `checkout_path / rel_path` to a fresh writable dir."""
    resolved_root = checkout_path.resolve(strict=True)
    cur = checkout_path
    for seg in rel_path.split("/"):
        cur = cur / seg
        try:
            if cur.is_symlink():
                raise WorkspaceError(
                    f"Refusing symlinked submodule path component {cur} for {rel_path!r}."
                )
        except OSError as exc:
            raise WorkspaceError(
                f"Unable to inspect submodule path component {cur}: {exc}"
            ) from exc

    target_dir = checkout_path / rel_path
    if target_dir.exists():
        if not target_dir.is_dir():
            raise WorkspaceError(
                f"Submodule target path {rel_path!r} exists and is not a directory: {target_dir}"
            )
        resolved_target = target_dir.resolve(strict=True)
        if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
            raise WorkspaceError(
                f"Submodule target path {rel_path!r} escaped checkout {resolved_root}."
            )
        _make_scratch_tree_writable(target_dir)
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve(strict=True)
    if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
        raise WorkspaceError(
            f"Submodule target path {rel_path!r} escaped checkout {resolved_root}."
        )
    return target_dir


def _extract_submodule_tar_safely(
    tar_path: Path,
    target_dir: Path,
    *,
    checkout_root: Path,
    rel_label: str,
) -> None:
    """Safely extract a `git archive --format=tar` archive into `target_dir` without `.git`."""
    target_real = target_dir.resolve(strict=True)
    created_symlinks: list[tuple[str, Path]] = []
    try:
        with tarfile.open(tar_path, mode="r:") as tf:
            for member in tf.getmembers():
                raw_name = member.name
                if raw_name in {"", ".", "./"}:
                    continue
                if raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if member.isdir() and raw_name.endswith("/"):
                    raw_name = raw_name[:-1]
                if not raw_name:
                    continue
                if _has_control_chars(raw_name) or "\\" in raw_name or raw_name.startswith("/"):
                    raise WorkspaceError(
                        f"Refusing unsafe tar path {member.name!r} in submodule {rel_label!r}."
                    )
                segments = raw_name.split("/")
                if any(seg in {"", ".", ".."} for seg in segments):
                    raise WorkspaceError(
                        f"Refusing traversal tar path {member.name!r} in submodule {rel_label!r}."
                    )
                if any(seg.casefold() == ".git" for seg in segments):
                    raise WorkspaceError(
                        f"Refusing forbidden '.git' entry {member.name!r} in submodule "
                        f"{rel_label!r}."
                    )

                cur = target_dir
                for seg in segments[:-1]:
                    cur = cur / seg
                    if cur.is_symlink():
                        raise WorkspaceError(
                            f"Refusing symlinked parent directory {cur} while extracting "
                            f"submodule {rel_label!r}."
                        )
                    if not cur.exists():
                        cur.mkdir(mode=0o755, exist_ok=True)
                    elif not cur.is_dir():
                        raise WorkspaceError(
                            f"Parent path {cur} is not a directory while extracting submodule "
                            f"{rel_label!r}."
                        )

                dest = target_dir / raw_name
                if member.isdir():
                    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
                        raise WorkspaceError(
                            f"Refusing non-directory conflict at {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    dest.mkdir(mode=0o755, exist_ok=True)
                elif member.isreg():
                    if dest.is_symlink() or dest.exists():
                        raise WorkspaceError(
                            f"Refusing duplicate or symlinked file {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    src = tf.extractfile(member)
                    if src is None:
                        raise WorkspaceError(
                            f"Failed to read tar member {raw_name!r} in submodule {rel_label!r}."
                        )
                    file_mode = 0o755 if (member.mode & 0o111) else 0o644
                    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(dest, open_flags, file_mode)
                    try:
                        with os.fdopen(fd, "wb") as out_fh:
                            shutil.copyfileobj(src, out_fh)
                    finally:
                        src.close()
                    os.chmod(dest, file_mode)
                elif member.issym():
                    linkname = member.linkname
                    if (
                        not linkname
                        or _has_control_chars(linkname)
                        or linkname.startswith("/")
                        or "\\" in linkname
                    ):
                        raise WorkspaceError(
                            f"Refusing unsafe symlink {raw_name!r} -> {linkname!r} in "
                            f"submodule {rel_label!r}."
                        )
                    parent_rel = posixpath.dirname(raw_name)
                    joined = posixpath.normpath(posixpath.join(parent_rel, linkname))
                    if (
                        joined in {"", ".", ".."}
                        or joined.startswith("../")
                        or any(seg.casefold() == ".git" for seg in joined.split("/"))
                    ):
                        raise WorkspaceError(
                            f"Refusing escaping symlink {raw_name!r} -> {linkname!r} in "
                            f"submodule {rel_label!r}."
                        )
                    if dest.is_symlink() or dest.exists():
                        raise WorkspaceError(
                            f"Refusing duplicate symlink target {raw_name!r} in submodule "
                            f"{rel_label!r}."
                        )
                    os.symlink(linkname, dest)
                    created_symlinks.append((raw_name, dest))
                else:
                    raise WorkspaceError(
                        f"Refusing unsupported tar member type {member.type!r} at {raw_name!r} "
                        f"in submodule {rel_label!r}."
                    )
    except tarfile.TarError as exc:
        raise WorkspaceError(
            f"Failed to extract git archive for submodule {rel_label!r}: {exc}"
        ) from exc

    for raw_name, sym_path in created_symlinks:
        try:
            resolved_sym = sym_path.resolve(strict=False)
        except (RuntimeError, OSError) as exc:
            raise WorkspaceError(
                f"Refusing unresolvable symlink {raw_name!r} in submodule {rel_label!r}: {exc}"
            ) from exc
        if not resolved_sym.is_relative_to(target_real) or not resolved_sym.is_relative_to(
            checkout_root
        ):
            raise WorkspaceError(
                f"Refusing escaping symlink {raw_name!r} in submodule {rel_label!r}."
            )
        rel_to_checkout = resolved_sym.relative_to(checkout_root).as_posix()
        if rel_to_checkout in {"", "."} or any(
            seg.casefold() == ".git" for seg in rel_to_checkout.split("/")
        ):
            raise WorkspaceError(
                f"Refusing forbidden symlink target {rel_to_checkout!r} in submodule {rel_label!r}."
            )

    if (target_dir / ".git").exists() or (target_dir / ".git").is_symlink():
        raise WorkspaceError(
            f"Unexpected nested .git entry found in exported submodule {rel_label!r}."
        )


def validate_git_mirror_dir(sandbox: Any, raw_mirror: str, *, rel_path: str) -> Path:
    """Re-validate a configured local Git mirror path fail-closed at assembly time."""
    normalized = validate_submodule_mirror_path(
        raw_mirror,
        key_name=f"submodule_mirrors[{rel_path!r}]",
        err_cls=WorkspaceError,
    )
    mirror_path = Path(normalized)
    if not mirror_path.exists() or not mirror_path.is_dir():
        raise WorkspaceError(
            f"Configured submodule mirror for {rel_path!r} does not exist or is not a "
            f"directory: {mirror_path}"
        )
    try:
        mirror_real = mirror_path.resolve(strict=True)
    except OSError as exc:
        raise WorkspaceError(
            f"Unable to resolve submodule mirror for {rel_path!r} ({mirror_path}): {exc}"
        ) from exc
    if str(mirror_real) != normalized:
        raise WorkspaceError(
            f"Configured submodule mirror for {rel_path!r} resolved through a symlink "
            f"({mirror_path} -> {mirror_real}); symlinks are forbidden."
        )
    proc = sandbox._run_git(["rev-parse", "--git-dir"], cwd=mirror_real, check=False)
    raw_git_dir = proc.stdout.strip()
    if proc.returncode != 0 or not raw_git_dir:
        detail = proc.stderr.strip() or raw_git_dir or f"exit {proc.returncode}"
        raise WorkspaceError(
            f"Configured submodule mirror for {rel_path!r} is not a valid Git repository "
            f"({mirror_real}): {detail}"
        )
    resolved_git_dir = (mirror_real / raw_git_dir).resolve()
    if resolved_git_dir not in {mirror_real, (mirror_real / ".git").resolve()}:
        raise WorkspaceError(
            f"Configured submodule mirror for {rel_path!r} is not a Git repository root "
            f"({mirror_real} resolved git-dir {resolved_git_dir})."
        )
    return mirror_real


def top_level_gitlink_paths(sandbox: Any, rev: str, *, cwd: Path | None = None) -> set[str]:
    """Return top-level `160000` gitlink paths present in `rev`."""
    ls_proc = sandbox._run_git(
        ["ls-tree", "-r", "-z", rev], cwd=cwd or sandbox.repo_root, check=True
    )
    return {rel for rel, _oid in _parse_ls_tree_gitlinks(ls_proc.stdout)}


def index_stage0_gitlinks(sandbox: Any, worktree_path: Path) -> list[tuple[str, str]]:
    """Return sorted stage-0 `160000` `(rel_path, oid)` entries from the worktree index."""
    ls_proc = sandbox._run_git(["ls-files", "-s", "-z"], cwd=worktree_path, check=True)
    gitlinks: list[tuple[str, str]] = []
    for entry in ls_proc.stdout.split("\x00"):
        if not entry or "\t" not in entry:
            continue
        meta, raw_path = entry.split("\t", 1)
        fields = meta.split()
        if len(fields) != 3:
            continue
        mode, oid, stage = fields
        if mode != "160000" or stage != "0":
            continue
        if not _GIT_OID_RE.fullmatch(oid):
            raise WorkspaceError(f"Malformed index gitlink OID at {raw_path!r}: {oid!r}")
        rel_path = validate_submodule_rel_path(raw_path, key_name="gitlink", err_cls=WorkspaceError)
        if _is_unsafe_repo_path(rel_path):
            raise WorkspaceError(f"Unsafe gitlink path in index: {raw_path!r}")
        gitlinks.append((rel_path, oid.lower()))
    gitlinks.sort(key=lambda item: item[0])
    return gitlinks


def plan_submodules_from_top_gitlinks(
    sandbox: Any,
    top_gitlinks: Sequence[tuple[str, str]],
    *,
    ancestor_oids: frozenset[str],
    max_depth: int = _SUBMODULE_MAX_DEPTH,
) -> list[_PlannedSubmodule]:
    """Resolve mirrors/OIDs and recurse (up to `max_depth`) from top-level gitlinks."""
    if sandbox.submodules == SubmoduleMode.NONE or not top_gitlinks:
        return []

    planned: list[_PlannedSubmodule] = []

    def _process_gitlinks(
        gitlinks: Sequence[tuple[str, str]],
        prefix: str,
        depth: int,
        seen_oids: frozenset[str],
    ) -> None:
        if not gitlinks:
            return
        if depth > max_depth:
            raise WorkspaceError(
                f"Submodule recursion depth exceeded maximum ({max_depth}) at "
                f"{prefix or '.'!r} (nested gitlink {gitlinks[0][0]!r})."
            )
        for sub_rel, oid in gitlinks:
            full_rel = f"{prefix}/{sub_rel}" if prefix else sub_rel
            validate_submodule_rel_path(full_rel, key_name="submodule_path", err_cls=WorkspaceError)
            if oid in seen_oids:
                raise WorkspaceError(
                    f"Submodule cycle detected at {full_rel!r}: commit OID {oid} already "
                    "appears in submodule ancestry."
                )
            raw_mirror = sandbox.submodule_mirrors.get(full_rel)
            if not raw_mirror:
                raise WorkspaceError(
                    f"Missing trusted local mirror for submodule {full_rel!r} "
                    f"(pinned OID {oid}); configure `submodule_mirrors.{full_rel}` in "
                    "`.forgecruise/local.yaml` (remote `.gitmodules` URL fallback is disabled)."
                )
            mirror_dir = sandbox._validate_git_mirror_dir(raw_mirror, rel_path=full_rel)
            type_proc = sandbox._run_git(["cat-file", "-t", oid], cwd=mirror_dir, check=False)
            if type_proc.returncode != 0 or type_proc.stdout.strip() != "commit":
                detail = type_proc.stderr.strip() or type_proc.stdout.strip() or "missing"
                raise WorkspaceError(
                    f"Pinned submodule commit OID {oid} for {full_rel!r} not found as a "
                    f"commit in local mirror {mirror_dir}: {detail}"
                )
            planned.append(
                _PlannedSubmodule(
                    rel_path=full_rel,
                    oid=oid,
                    mirror_path=mirror_dir,
                    depth=depth,
                )
            )
            if sandbox.submodules == SubmoduleMode.RECURSIVE:
                ls_proc = sandbox._run_git(["ls-tree", "-r", "-z", oid], cwd=mirror_dir, check=True)
                nested = _parse_ls_tree_gitlinks(ls_proc.stdout)
                if nested:
                    _process_gitlinks(nested, full_rel, depth + 1, seen_oids | {oid})

    _process_gitlinks(top_gitlinks, "", 1, ancestor_oids)
    planned.sort(key=lambda item: (item.depth, item.rel_path))
    return planned


def plan_submodules(
    sandbox: Any,
    rev: str,
    *,
    cwd: Path | None = None,
    max_depth: int = _SUBMODULE_MAX_DEPTH,
) -> list[_PlannedSubmodule]:
    """Discover `160000` gitlinks from `rev` and validate mirrors/pinned OIDs fail-closed."""
    if sandbox.submodules == SubmoduleMode.NONE:
        return []
    root_cwd = cwd or sandbox.repo_root
    root_proc = sandbox._run_git(
        ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        cwd=root_cwd,
        check=False,
    )
    root_oid = root_proc.stdout.strip().lower()
    if root_proc.returncode != 0 or not _GIT_OID_RE.fullmatch(root_oid):
        detail = root_proc.stderr.strip() or root_proc.stdout.strip() or "invalid commit"
        raise WorkspaceError(
            f"Unable to resolve revision {rev!r} for submodule discovery: {detail}"
        )
    ls_proc = sandbox._run_git(["ls-tree", "-r", "-z", root_oid], cwd=root_cwd, check=True)
    top_gitlinks = _parse_ls_tree_gitlinks(ls_proc.stdout)
    return cast(
        list[_PlannedSubmodule],
        sandbox._plan_submodules_from_top_gitlinks(
            top_gitlinks,
            ancestor_oids=frozenset({root_oid}),
            max_depth=max_depth,
        ),
    )


def plan_index_submodules(
    sandbox: Any,
    worktree_path: Path,
    *,
    ancestor_oids: frozenset[str],
    max_depth: int = _SUBMODULE_MAX_DEPTH,
) -> list[_PlannedSubmodule]:
    """Discover stage-0 `160000` gitlinks from `worktree_path` index and validate mirrors."""
    if sandbox.submodules == SubmoduleMode.NONE:
        return []
    top_gitlinks = sandbox._index_stage0_gitlinks(worktree_path)
    return cast(
        list[_PlannedSubmodule],
        sandbox._plan_submodules_from_top_gitlinks(
            top_gitlinks,
            ancestor_oids=ancestor_oids,
            max_depth=max_depth,
        ),
    )


def prune_dropped_submodule_dirs(
    sandbox: Any,
    worktree_path: Path,
    *,
    prior_paths: Iterable[str],
    keep_paths: set[str],
) -> None:
    """Remove untracked leftover submodule directories dropped after a merge or reset."""
    if sandbox.submodules == SubmoduleMode.NONE:
        return
    dropped = sorted(set(prior_paths) - keep_paths, reverse=True)
    if not dropped:
        return
    resolved_wt = worktree_path.resolve(strict=True)
    for rel_path in dropped:
        # Never remove paths that are still tracked in the index (e.g. replaced by files).
        tracked = sandbox._run_git(
            ["ls-files", "-z", "--", rel_path], cwd=worktree_path, check=False
        )
        if tracked.returncode != 0 or tracked.stdout:
            continue
        cur = worktree_path
        symlink_found = False
        for seg in rel_path.split("/"):
            cur = cur / seg
            if cur.is_symlink():
                symlink_found = True
                break
        if symlink_found:
            continue
        target_dir = worktree_path / rel_path
        if not target_dir.exists() or not target_dir.is_dir():
            continue
        resolved_target = target_dir.resolve(strict=True)
        if resolved_target == resolved_wt or not resolved_target.is_relative_to(resolved_wt):
            continue
        _make_scratch_tree_writable(target_dir)
        shutil.rmtree(target_dir)
        parent = target_dir.parent
        while parent != worktree_path and parent.resolve(strict=False).is_relative_to(resolved_wt):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def assemble_submodules_for_worktree(
    sandbox: Any,
    worktree_path: Path,
    rev: str,
    *,
    plan: Sequence[_PlannedSubmodule] | None = None,
) -> None:
    """Check out pinned submodule OIDs detached in a coding worktree (no `.git/modules`)."""
    if sandbox.submodules == SubmoduleMode.NONE:
        return
    resolved_plan = (
        list(plan) if plan is not None else sandbox._plan_submodules(rev, cwd=worktree_path)
    )
    if not resolved_plan:
        return
    resolved_wt = worktree_path.resolve(strict=True)
    for entry in resolved_plan:
        target_dir = _prepare_submodule_target_dir(worktree_path, entry.rel_path)
        sandbox._run_git(["init", "--quiet"], cwd=target_dir, check=True)
        sandbox._run_git(
            [
                "-c",
                "protocol.file.allow=always",
                "fetch",
                "--no-tags",
                "--depth=1",
                "--",
                str(entry.mirror_path),
                entry.oid,
            ],
            cwd=target_dir,
            check=True,
        )
        sandbox._run_git(["checkout", "--detach", "--force", entry.oid], cwd=target_dir, check=True)
        actual_oid = (
            sandbox._run_git(["rev-parse", "--verify", "HEAD"], cwd=target_dir, check=True)
            .stdout.strip()
            .lower()
        )
        if actual_oid != entry.oid:
            raise WorkspaceError(
                f"Assembled submodule {entry.rel_path!r} checked out {actual_oid}, "
                f"expected pinned OID {entry.oid}."
            )
        _assert_dir_symlinks_contained(
            target_dir,
            container_root=resolved_wt,
            rel_label=entry.rel_path,
            skip_git_dirs=True,
        )


def assemble_submodules_archive(
    sandbox: Any,
    checkout_path: Path,
    rev: str,
    *,
    plan: Sequence[_PlannedSubmodule] | None = None,
) -> None:
    """Export pinned submodule trees via `git archive` (zero nested `.git`) for verification."""
    if sandbox.submodules == SubmoduleMode.NONE:
        return
    resolved_plan = (
        list(plan) if plan is not None else sandbox._plan_submodules(rev, cwd=checkout_path)
    )
    if not resolved_plan:
        return
    resolved_checkout = checkout_path.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="fc-submod-archive-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, entry in enumerate(resolved_plan):
            target_dir = _prepare_submodule_target_dir(checkout_path, entry.rel_path)
            tar_path = tmp_root / f"sub-{idx}.tar"
            sandbox._run_git(
                ["archive", "--format=tar", "--output", str(tar_path), entry.oid],
                cwd=entry.mirror_path,
                check=True,
            )
            _extract_submodule_tar_safely(
                tar_path,
                target_dir,
                checkout_root=resolved_checkout,
                rel_label=entry.rel_path,
            )
