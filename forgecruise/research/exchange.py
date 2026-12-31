"""Bounded, descriptor-relative Filesystem Exchange Protocol for research attempts."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import posixpath
import secrets
import shutil
import stat
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from forgecruise._safe_files import atomic_write_bytes_nofollow, ensure_private_dir, fsync_dir
from forgecruise.config import SubmoduleMode, _has_control_chars, validate_submodule_mirrors
from forgecruise.research.models import (
    DIGEST_RE,
    MAX_BUNDLE_FILES,
    MAX_BUNDLE_TRIALS,
    ExperimentTrial,
    ResearchArtifactBundle,
    ResearchProgress,
    ResearchRequest,
    canonical_json_bytes,
    compute_research_bundle_sha,
    compute_research_request_sha,
    sha256_canonical_json,
)
from forgecruise.workspace import (
    WorkspaceError,
    _assert_dir_symlinks_contained,
    _extract_submodule_tar_safely,
    _is_unsafe_repo_path,
    _make_scratch_tree_writable,
    _parse_ls_tree_gitlinks,
    _run_git_hardened,
)

DEFAULT_MAX_JSON_BYTES = 4 * 1024 * 1024  # 4 MiB cap for untrusted JSON payloads
DEFAULT_MAX_JSON_DEPTH = 16
DEFAULT_MAX_EVENTS_BYTES = 16 * 1024 * 1024  # 16 MiB cap for events.jsonl
# Leave room for progress events and keep persisted seq hashes within the 1 MiB job record.
_MAX_EVENT_SEQ = 2 * MAX_BUNDLE_TRIALS
_MAX_GAP_SAMPLE = 32
DEFAULT_MAX_WALK_DEPTH = 16
DEFAULT_STREAM_CHUNK_BYTES = 65536
_MAX_OUT_FILES_OVERHEAD = 64  # bundle.json, events.jsonl, logs beyond MAX_BUNDLE_FILES

_FORBIDDEN_PUBLIC_PLAN_KEYS: frozenset[str] = frozenset(
    {
        "holdout_labels",
        "withheld_labels",
        "ground_truth",
        "ground_truth_labels",
        "holdout_answers",
        "holdout_targets",
        "holdout_fixtures_raw",
        "secret_labels",
        "eval_labels",
    }
)

_FORBIDDEN_ARCHIVE_EXTENSIONS: tuple[str, ...] = (
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".tzst",
    ".zip",
    ".rar",
    ".7z",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
    ".cpio",
    ".cab",
)

_ARCHIVE_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"PK\x03\x04", "zip"),
    (b"PK\x05\x06", "zip"),
    (b"PK\x07\x08", "zip"),
    (b"\x1f\x8b", "gzip"),
    (b"BZh", "bzip2"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
    (b"7z\xbc\xaf\x27\x1c", "7z"),
    (b"Rar!\x1a\x07", "rar"),
)


class ExchangeError(RuntimeError):
    """Base error for bounded filesystem exchange staging, reading, or sealing."""


class ExchangeValidationError(ExchangeError):
    """Raised when untrusted exchange JSON, paths, symlinks, lineage, or invariants fail."""


class ExchangeQuotaExceededError(ExchangeError):
    """Raised when pre-allocation or streamed output bytes exceed the configured budget."""


class ExchangeSeqConflictError(ExchangeValidationError):
    """Raised when `events.jsonl` replays a conflicting event hash for a seen sequence number."""


# ----------------------------------------------------------------------
# Strict Untrusted JSON Parsing
# ----------------------------------------------------------------------


def _scan_json_max_depth(text: str, *, max_depth: int) -> None:
    """Linear-time JSON nesting depth scanner run prior to `json.loads`."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ExchangeValidationError(
                    f"Untrusted JSON exceeds maximum nesting depth of {max_depth}"
                )
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                raise ExchangeValidationError("Malformed untrusted JSON bracket nesting")


def _verify_parsed_depth(value: Any, *, max_depth: int, current: int = 0) -> None:
    if current > max_depth:
        raise ExchangeValidationError(
            f"Untrusted JSON exceeds maximum nesting depth of {max_depth}"
        )
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ExchangeValidationError("Unpaired Unicode surrogate in JSON") from exc
    elif isinstance(value, dict):
        next_depth = current + 1
        if next_depth > max_depth:
            raise ExchangeValidationError(
                f"Untrusted JSON exceeds maximum nesting depth of {max_depth}"
            )
        for key, v in value.items():
            _verify_parsed_depth(key, max_depth=max_depth, current=next_depth)
            _verify_parsed_depth(v, max_depth=max_depth, current=next_depth)
    elif isinstance(value, list):
        next_depth = current + 1
        if next_depth > max_depth:
            raise ExchangeValidationError(
                f"Untrusted JSON exceeds maximum nesting depth of {max_depth}"
            )
        for item in value:
            _verify_parsed_depth(item, max_depth=max_depth, current=next_depth)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, val in pairs:
        if key in result:
            raise ExchangeValidationError(f"Duplicate JSON object key rejected: {key!r}")
        result[key] = val
    return result


def _reject_json_constant(constant: str) -> Any:
    raise ExchangeValidationError(f"Non-finite JSON constant rejected: {constant!r}")


def _parse_finite_float(raw_token: str) -> float:
    val = float(raw_token)
    if not math.isfinite(val):
        raise ExchangeValidationError(f"Non-finite JSON float literal rejected: {raw_token!r}")
    return val


def parse_untrusted_json_bytes(
    raw: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_JSON_BYTES,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
) -> Any:
    """Strictly parse untrusted UTF-8 JSON enforcing byte cap, depth <= 16, no dupes, no NaN."""
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    if max_depth < 1:
        raise ValueError("max_depth must be positive")
    if len(raw) > max_bytes:
        raise ExchangeQuotaExceededError(
            f"Untrusted JSON payload ({len(raw)} bytes) exceeds max_bytes={max_bytes}"
        )
    if b"\x00" in raw:
        raise ExchangeValidationError("Untrusted JSON payload contains NUL byte")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ExchangeValidationError(f"Untrusted JSON is not valid UTF-8: {exc}") from exc
    if not text.strip():
        raise ExchangeValidationError("Untrusted JSON payload is empty")
    _scan_json_max_depth(text, max_depth=max_depth)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except ExchangeError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ExchangeValidationError(f"Malformed untrusted JSON: {exc}") from exc
    _verify_parsed_depth(parsed, max_depth=max_depth)
    return parsed


def _assert_no_symlink_ancestors(path: Path, *, label: str) -> None:
    """Fail closed if any existing component of `path` is a symlink or contains `..`."""
    raw = Path(path)
    if ".." in raw.parts:
        raise ExchangeValidationError(f"Parent traversal forbidden in {label}: {path}")
    cur = Path(raw.anchor) if raw.is_absolute() else Path(".")
    parts = raw.parts[1:] if raw.is_absolute() else raw.parts
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                raise ExchangeValidationError(f"Symlink component forbidden in {label}: {cur}")
        except OSError as exc:
            raise ExchangeValidationError(
                f"Unable to inspect {label} component {cur}: {exc}"
            ) from exc


def _open_regular_file_nofollow_bounded(
    path: Path,
    *,
    max_bytes: int,
    reject_hardlinks: bool = True,
) -> bytes:
    """Read a regular file without following symlinks, enforcing a pre-read byte cap."""
    _assert_no_symlink_ancestors(path, label="exchange file")
    parent = path.parent
    name = path.name
    if not name or name in {".", ".."}:
        raise ExchangeValidationError(f"Invalid filename: {path}")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        parent_fd = os.open(parent, dir_flags)
    except FileNotFoundError as exc:
        raise ExchangeValidationError(f"Parent directory missing for {path}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExchangeValidationError(f"Symlink parent directory forbidden: {parent}") from exc
        raise ExchangeValidationError(f"Unable to open parent directory {parent}: {exc}") from exc

    file_fd = -1
    try:
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            file_fd = os.open(name, file_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ExchangeValidationError(f"Symlink forbidden: {path}") from exc
            raise ExchangeValidationError(f"Unable to open regular file {path}: {exc}") from exc

        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ExchangeValidationError(f"Non-regular file forbidden: {path}")
        if reject_hardlinks and fst.st_nlink > 1:
            raise ExchangeValidationError(
                f"Hardlinked file (st_nlink={fst.st_nlink}) forbidden: {path}"
            )
        if fst.st_size > max_bytes:
            raise ExchangeQuotaExceededError(
                f"File {path} size ({fst.st_size} bytes) exceeds max_bytes={max_bytes}"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            to_read = min(DEFAULT_STREAM_CHUNK_BYTES, max_bytes + 1 - total)
            chunk = os.read(file_fd, to_read)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ExchangeQuotaExceededError(
                    f"File {path} exceeded pre-read cap max_bytes={max_bytes}"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if file_fd >= 0:
            with suppress(OSError):
                os.close(file_fd)
        with suppress(OSError):
            os.close(parent_fd)


def parse_untrusted_json_file(
    path: Path,
    *,
    max_bytes: int = DEFAULT_MAX_JSON_BYTES,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
) -> Any:
    """Read and strictly parse an untrusted JSON file with pre-read cap and O_NOFOLLOW."""
    raw = _open_regular_file_nofollow_bounded(path, max_bytes=max_bytes)
    return parse_untrusted_json_bytes(raw, max_bytes=max_bytes, max_depth=max_depth)


# ----------------------------------------------------------------------
# Staging Read-Only `in/`, Isolated `scratch/`, and Quota-Bounded `out/`
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class StagedExchangePaths:
    """Paths and canonical digests for a staged research exchange workspace."""

    root: Path
    in_dir: Path
    snapshot_dir: Path
    scratch_dir: Path
    out_dir: Path
    blobs_dir: Path
    request_path: Path
    program_path: Path
    public_plan_path: Path
    events_path: Path
    bundle_path: Path
    request_sha: str
    snapshot_sha: str
    input_manifest_sha: str


def _validate_public_plan_no_holdout_labels(value: Any, *, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            if not isinstance(raw_key, str) or _has_control_chars(raw_key):
                raise ExchangeValidationError(
                    f"public_plan key at {path} must be a clean string: {raw_key!r}"
                )
            if raw_key.strip().lower() in _FORBIDDEN_PUBLIC_PLAN_KEYS:
                raise ExchangeValidationError(
                    f"public_plan must never include withheld holdout label key {raw_key!r} "
                    f"(at {path}); provide opaque SHA-256 commitments only."
                )
            _validate_public_plan_no_holdout_labels(item, path=f"{path}.{raw_key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_public_plan_no_holdout_labels(item, path=f"{path}[{idx}]")


def _export_git_tree_archive(
    repo_root: Path,
    oid: str,
    target_dir: Path,
    *,
    git_bin: str = "git",
    rel_label: str = "snapshot",
) -> None:
    """Export a clean metadata-free tree from `oid` using hook-disabled `git archive`."""
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fc-research-archive-") as tmp_dir:
        tar_path = Path(tmp_dir) / "export.tar"
        try:
            _run_git_hardened(
                ["archive", "--format=tar", "-o", str(tar_path), oid],
                cwd=repo_root,
                git_bin=git_bin,
                check=True,
            )
            _extract_submodule_tar_safely(
                tar_path,
                target_dir,
                checkout_root=target_dir.resolve(strict=True),
                rel_label=rel_label,
            )
        except WorkspaceError as exc:
            raise ExchangeError(f"Failed to export pinned snapshot at {oid}: {exc}") from exc


def _materialize_snapshot_submodules(
    repo_root: Path,
    base_oid: str,
    snapshot_dir: Path,
    *,
    submodules: SubmoduleMode,
    submodule_mirrors: Mapping[str, str] | None,
    git_bin: str,
    depth: int = 1,
    path_prefix: str = "",
    ancestor_oids: frozenset[str] = frozenset(),
) -> None:
    """Inspect `160000` gitlinks at `base_oid`; export pinned trees or fail closed."""
    try:
        ls_proc = _run_git_hardened(
            ["ls-tree", "-r", "-z", base_oid],
            cwd=repo_root,
            git_bin=git_bin,
            check=True,
        )
        gitlinks = _parse_ls_tree_gitlinks(ls_proc.stdout)
    except WorkspaceError as exc:
        raise ExchangeError(f"Unable to inspect gitlinks at {base_oid}: {exc}") from exc

    if not gitlinks:
        return

    if depth > 4:
        raise ExchangeError("Submodule recursion depth exceeded limit (4) while staging snapshot")

    if submodules == SubmoduleMode.NONE and not submodule_mirrors:
        names = ", ".join(f"{path_prefix}/{rel}" if path_prefix else rel for rel, _ in gitlinks)
        raise ExchangeError(
            f"Pinned base_oid {base_oid} contains unresolvable submodule gitlink(s): {names}. "
            "Configure local submodule_mirrors to materialize pinned submodules safely."
        )

    try:
        validated_mirrors = validate_submodule_mirrors(submodule_mirrors, err_cls=WorkspaceError)
    except WorkspaceError as exc:
        raise ExchangeError(str(exc)) from exc

    snapshot_real = snapshot_dir.resolve(strict=True)
    for rel_path, child_oid in gitlinks:
        canonical_rel = f"{path_prefix}/{rel_path}" if path_prefix else rel_path
        if child_oid in ancestor_oids:
            raise ExchangeError(
                f"Detected cyclic submodule gitlink at {canonical_rel!r} ({child_oid})"
            )
        raw_mirror = validated_mirrors.get(canonical_rel)
        if not raw_mirror:
            raise ExchangeError(
                f"Missing local submodule mirror for pinned gitlink {canonical_rel!r} ({child_oid})"
            )
        mirror_path = Path(raw_mirror)
        if not mirror_path.is_dir():
            raise ExchangeError(
                f"Submodule mirror for {canonical_rel!r} is not a directory: {mirror_path}"
            )
        try:
            verify_proc = _run_git_hardened(
                ["cat-file", "-t", child_oid],
                cwd=mirror_path,
                git_bin=git_bin,
                check=False,
            )
        except WorkspaceError as exc:
            raise ExchangeError(
                f"Failed to verify submodule OID {child_oid} in {mirror_path}: {exc}"
            ) from exc
        if verify_proc.returncode != 0 or verify_proc.stdout.strip() != "commit":
            raise ExchangeError(
                f"Pinned submodule OID {child_oid} for {canonical_rel!r} not found in mirror "
                f"{mirror_path}"
            )
        sub_target = snapshot_dir / rel_path
        _assert_no_symlink_ancestors(sub_target, label=f"submodule target {canonical_rel!r}")
        if sub_target.exists():
            _make_scratch_tree_writable(sub_target)
            shutil.rmtree(sub_target)
        sub_target.mkdir(parents=True, exist_ok=True)
        resolved_sub = sub_target.resolve(strict=True)
        if not resolved_sub.is_relative_to(snapshot_real):
            raise ExchangeError(f"Submodule target {canonical_rel!r} escaped snapshot root")
        _export_git_tree_archive(
            mirror_path,
            child_oid,
            sub_target,
            git_bin=git_bin,
            rel_label=canonical_rel,
        )
        if submodules == SubmoduleMode.RECURSIVE:
            _materialize_snapshot_submodules(
                mirror_path,
                child_oid,
                sub_target,
                submodules=submodules,
                submodule_mirrors=submodule_mirrors,
                git_bin=git_bin,
                depth=depth + 1,
                path_prefix=canonical_rel,
                ancestor_oids=ancestor_oids | {child_oid},
            )


def compute_tree_manifest_sha(root: Path) -> str:
    """Compute a deterministic SHA-256 manifest digest over a clean directory tree."""
    _assert_no_symlink_ancestors(root, label="snapshot root")
    entries: list[dict[str, Any]] = []
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)

    def _walk(dir_fd: int, prefix: str, depth: int) -> None:
        if depth > DEFAULT_MAX_WALK_DEPTH:
            raise ExchangeValidationError(f"Directory depth exceeded {DEFAULT_MAX_WALK_DEPTH}")
        names = sorted(os.listdir(dir_fd))
        for name in names:
            rel = f"{prefix}/{name}" if prefix else name
            st = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(name, dir_fd=dir_fd)
                entries.append({"path": rel, "type": "symlink", "target": target})
            elif stat.S_ISDIR(st.st_mode):
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=dir_fd,
                )
                try:
                    _walk(child_fd, rel, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode):
                file_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=dir_fd,
                )
                try:
                    hasher = hashlib.sha256()
                    while True:
                        chunk = os.read(file_fd, DEFAULT_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        hasher.update(chunk)
                    entries.append(
                        {
                            "path": rel,
                            "type": "file",
                            "sha256": hasher.hexdigest(),
                            "exec": bool(st.st_mode & 0o111),
                        }
                    )
                finally:
                    os.close(file_fd)
            else:
                raise ExchangeValidationError(f"Unsupported non-regular entry in tree: {rel!r}")

    try:
        _walk(root_fd, "", 0)
    finally:
        os.close(root_fd)
    return sha256_canonical_json({"entries": entries}, exclude_fields=())


def compute_input_manifest_sha(
    *,
    snapshot_sha: str,
    program_md: str,
    public_plan: Mapping[str, Any],
) -> str:
    """Compute canonical `input_manifest_sha` covering snapshot, program.md, and public plan."""
    if not DIGEST_RE.fullmatch(snapshot_sha):
        raise ExchangeValidationError(f"Invalid snapshot_sha: {snapshot_sha!r}")
    _validate_public_plan_no_holdout_labels(public_plan)
    program_sha = hashlib.sha256(program_md.encode("utf-8")).hexdigest()
    public_plan_sha = hashlib.sha256(canonical_json_bytes(public_plan)).hexdigest()
    return sha256_canonical_json(
        {
            "snapshot_sha": snapshot_sha,
            "program_md_sha": program_sha,
            "public_plan_sha": public_plan_sha,
        },
        exclude_fields=(),
    )


def _set_tree_readonly(root: Path) -> None:
    """Set read-only permissions (`0o555` dirs, `0o444`/`0o555` files) bottom-up without links."""
    dirs: list[Path] = []
    stack: list[Path] = [root]
    while stack:
        cur = stack.pop()
        st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode):
            continue
        if stat.S_ISDIR(st.st_mode):
            dirs.append(cur)
            with os.scandir(cur) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    p = Path(entry.path)
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(p)
                    elif entry.is_file(follow_symlinks=False):
                        fst = entry.stat(follow_symlinks=False)
                        mode = 0o555 if (fst.st_mode & 0o111) else 0o444
                        os.chmod(p, mode)
    for d in reversed(dirs):
        os.chmod(d, 0o555)


def cleanup_staged_exchange(exchange_root: Path) -> None:
    """Restore owner write bits inside `exchange_root` and delete it without following links."""
    if not exchange_root.exists() and not exchange_root.is_symlink():
        return
    if exchange_root.is_symlink():
        raise ExchangeValidationError(f"Refusing to clean symlinked exchange root: {exchange_root}")
    _make_scratch_tree_writable(exchange_root)
    shutil.rmtree(exchange_root)


def stage_research_exchange(
    exchange_root: Path,
    *,
    request: ResearchRequest,
    repo_root: Path,
    program_md: str,
    public_plan: Mapping[str, Any],
    submodules: SubmoduleMode = SubmoduleMode.NONE,
    submodule_mirrors: Mapping[str, str] | None = None,
    git_bin: str = "git",
    verify_input_manifest: bool = False,
) -> StagedExchangePaths:
    """Stage read-only `in/`, isolated `scratch/`, and quota-bounded `out/` for an attempt."""
    if "\x00" in program_md:
        raise ExchangeValidationError("program_md cannot contain NUL bytes")
    _validate_public_plan_no_holdout_labels(public_plan)
    _assert_no_symlink_ancestors(exchange_root, label="exchange_root")
    _assert_no_symlink_ancestors(repo_root, label="repo_root")

    ensure_private_dir(exchange_root, mode=0o700)
    in_dir = exchange_root / "in"
    snapshot_dir = in_dir / "snapshot"
    scratch_dir = exchange_root / "scratch"
    out_dir = exchange_root / "out"
    blobs_dir = out_dir / "blobs"

    for d in (in_dir, scratch_dir, out_dir):
        if d.exists() or d.is_symlink():
            if d.is_symlink():
                raise ExchangeValidationError(f"Refusing symlinked exchange subdirectory: {d}")
            _make_scratch_tree_writable(d)
            shutil.rmtree(d)

    ensure_private_dir(in_dir, mode=0o700)
    ensure_private_dir(snapshot_dir, mode=0o700)
    ensure_private_dir(scratch_dir, mode=0o700)
    ensure_private_dir(out_dir, mode=0o700)
    ensure_private_dir(blobs_dir, mode=0o700)

    _export_git_tree_archive(
        repo_root,
        request.base_oid,
        snapshot_dir,
        git_bin=git_bin,
        rel_label="snapshot",
    )
    _materialize_snapshot_submodules(
        repo_root,
        request.base_oid,
        snapshot_dir,
        submodules=submodules,
        submodule_mirrors=submodule_mirrors,
        git_bin=git_bin,
        ancestor_oids=frozenset({request.base_oid.lower()}),
    )
    if (snapshot_dir / ".git").exists() or (snapshot_dir / ".git").is_symlink():
        raise ExchangeValidationError("Staged snapshot unexpectedly contains a .git entry")
    try:
        _assert_dir_symlinks_contained(
            snapshot_dir,
            container_root=snapshot_dir,
            rel_label="snapshot",
            skip_git_dirs=False,
        )
    except WorkspaceError as exc:
        raise ExchangeValidationError(f"Unsafe symlink inside staged snapshot: {exc}") from exc

    snapshot_sha = compute_tree_manifest_sha(snapshot_dir)
    computed_input_sha = compute_input_manifest_sha(
        snapshot_sha=snapshot_sha,
        program_md=program_md,
        public_plan=public_plan,
    )
    if verify_input_manifest and computed_input_sha != request.input_manifest_sha:
        raise ExchangeValidationError(
            f"Staged input_manifest_sha ({computed_input_sha}) does not match "
            f"request.input_manifest_sha ({request.input_manifest_sha})"
        )

    request_path = in_dir / "request.json"
    program_path = in_dir / "program.md"
    public_plan_path = in_dir / "public_plan.json"

    request_bytes = canonical_json_bytes(request)
    request_sha = compute_research_request_sha(request)
    if hashlib.sha256(request_bytes).hexdigest() != request_sha:
        raise ExchangeValidationError("Canonical request digest mismatch")

    atomic_write_bytes_nofollow(
        request_path, request_bytes, state_dir=exchange_root, file_mode=0o444, sync_dir=True
    )
    atomic_write_bytes_nofollow(
        program_path,
        program_md.encode("utf-8"),
        state_dir=exchange_root,
        file_mode=0o444,
        sync_dir=True,
    )
    atomic_write_bytes_nofollow(
        public_plan_path,
        canonical_json_bytes(public_plan),
        state_dir=exchange_root,
        file_mode=0o444,
        sync_dir=True,
    )

    _set_tree_readonly(in_dir)
    fsync_dir(exchange_root)

    return StagedExchangePaths(
        root=exchange_root,
        in_dir=in_dir,
        snapshot_dir=snapshot_dir,
        scratch_dir=scratch_dir,
        out_dir=out_dir,
        blobs_dir=blobs_dir,
        request_path=request_path,
        program_path=program_path,
        public_plan_path=public_plan_path,
        events_path=out_dir / "events.jsonl",
        bundle_path=out_dir / "bundle.json",
        request_sha=request_sha,
        snapshot_sha=snapshot_sha,
        input_manifest_sha=computed_input_sha,
    )


# ----------------------------------------------------------------------
# Per-Sequence Hashed `out/events.jsonl` Validation
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class EventsReadResult:
    """Validated incremental or complete journal read from `out/events.jsonl`."""

    events: tuple[ResearchProgress | ExperimentTrial, ...]
    seq_hashes: Mapping[int, str]
    highest_seq: int
    missing_seqs: tuple[int, ...]
    has_partial_tail: bool
    bytes_read: int


def compute_event_seq_hash(event: ResearchProgress | ExperimentTrial) -> str:
    """Return canonical SHA-256 hash for a single journal event record."""
    return sha256_canonical_json(event, exclude_fields=())


def _parse_event_object(obj: Any) -> ResearchProgress | ExperimentTrial:
    if not isinstance(obj, dict):
        raise ExchangeValidationError(
            f"Journal event line must be a JSON object, got {type(obj).__name__}"
        )
    try:
        if "trial_id" in obj:
            return ExperimentTrial.model_validate(obj)
        if "substate" in obj:
            return ResearchProgress.model_validate(obj)
    except Exception as exc:
        raise ExchangeValidationError(f"Invalid journal event schema: {exc}") from exc
    raise ExchangeValidationError(
        "Journal event object is neither ExperimentTrial nor ResearchProgress"
    )


def _validate_events_bytes(
    raw: bytes,
    *,
    after_seq: int,
    prior_seq_hashes: Mapping[int, str] | None,
    max_line_bytes: int,
    max_depth: int,
    require_complete: bool,
    require_no_gaps: bool,
    max_trials: int,
) -> EventsReadResult:
    if after_seq < 0:
        raise ValueError("after_seq must be non-negative")
    priors: dict[int, str] = {}
    if prior_seq_hashes:
        for seq_key, digest in prior_seq_hashes.items():
            if not isinstance(seq_key, int) or isinstance(seq_key, bool) or seq_key < 1:
                raise ExchangeValidationError(f"Invalid prior_seq_hashes key: {seq_key!r}")
            if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
                raise ExchangeValidationError(
                    f"Invalid prior_seq_hashes digest for seq {seq_key}: {digest!r}"
                )
            priors[seq_key] = digest

    has_partial_tail = False
    complete_bytes = raw
    if raw and not raw.endswith(b"\n"):
        has_partial_tail = True
        if require_complete:
            raise ExchangeValidationError(
                "events.jsonl ends with an incomplete (non-newline-terminated) trailing line"
            )
        last_nl = raw.rfind(b"\n")
        complete_bytes = raw[: last_nl + 1] if last_nl >= 0 else b""

    observed_hashes: dict[int, str] = {}
    trial_ids: set[str] = set()
    events_by_seq: dict[int, ResearchProgress | ExperimentTrial] = {}
    for line_no, raw_line in enumerate(complete_bytes.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        parsed = parse_untrusted_json_bytes(stripped, max_bytes=max_line_bytes, max_depth=max_depth)
        event = _parse_event_object(parsed)
        seq = event.seq
        if not 1 <= seq <= _MAX_EVENT_SEQ:
            raise ExchangeValidationError(
                f"Journal line {line_no} has invalid seq={seq} (expected 1..{_MAX_EVENT_SEQ})"
            )
        seq_hash = compute_event_seq_hash(event)

        # Verify against persisted historical hashes BEFORE and AT/AFTER `after_seq`.
        if seq in priors and priors[seq] != seq_hash:
            raise ExchangeSeqConflictError(
                f"Historical replay conflict at seq={seq}: persisted hash "
                f"{priors[seq]} != observed hash {seq_hash}"
            )
        if seq in observed_hashes:
            if observed_hashes[seq] != seq_hash:
                raise ExchangeSeqConflictError(
                    f"Conflicting duplicate journal entry at seq={seq}: "
                    f"{observed_hashes[seq]} != {seq_hash}"
                )
            # Identical duplicate record: deduplicate cleanly.
            continue

        if isinstance(event, ExperimentTrial):
            if event.trial_id in trial_ids:
                raise ExchangeValidationError(f"Duplicate journal trial_id: {event.trial_id!r}")
            trial_ids.add(event.trial_id)
            trials = len(trial_ids)
        else:
            trials = event.completed_trials
        if trials > max_trials:
            raise ExchangeValidationError(f"Research journal exceeds hard trial cap ({max_trials})")
        observed_hashes[seq] = seq_hash
        if seq > after_seq:
            events_by_seq[seq] = event

    # Every previously persisted seq in `priors` MUST still be present in the journal;
    # never allow priors to backfill deleted or truncated historical lines.
    missing_priors = sorted(seq for seq in priors if seq not in observed_hashes)
    if missing_priors:
        raise ExchangeSeqConflictError(
            "Historical journal truncation/deletion detected: previously persisted "
            f"seq(s) missing from events.jsonl: {missing_priors}"
        )

    highest_seq = max(observed_hashes.keys(), default=0)
    missing_seqs: tuple[int, ...] = ()
    if len(observed_hashes) != highest_seq:
        gaps = (seq for seq in range(1, highest_seq + 1) if seq not in observed_hashes)
        missing_seqs = tuple(islice(gaps, _MAX_GAP_SAMPLE))
    if require_no_gaps and missing_seqs:
        raise ExchangeValidationError(
            f"events.jsonl has missing sequence gap(s) before final_seq={highest_seq}: "
            f"{list(missing_seqs)}"
        )

    ordered_events = tuple(events_by_seq[seq] for seq in sorted(events_by_seq))
    return EventsReadResult(
        events=ordered_events,
        seq_hashes=dict(observed_hashes),
        highest_seq=highest_seq,
        missing_seqs=missing_seqs,
        has_partial_tail=has_partial_tail,
        bytes_read=len(complete_bytes),
    )


def read_events_jsonl(
    path: Path,
    *,
    after_seq: int = 0,
    prior_seq_hashes: Mapping[int, str] | None = None,
    max_bytes: int = DEFAULT_MAX_EVENTS_BYTES,
    max_line_bytes: int = DEFAULT_MAX_JSON_BYTES,
    max_depth: int = DEFAULT_MAX_JSON_DEPTH,
    require_complete: bool = False,
    require_no_gaps: bool = False,
    max_trials: int = MAX_BUNDLE_TRIALS,
) -> EventsReadResult:
    """Read complete newline-terminated lines from `events.jsonl` with per-seq hash checks.

    - Reads with `O_NOFOLLOW` + regular-file + hardlink checks and a pre-read byte cap.
    - Verifies every observed sequence number against `prior_seq_hashes` (quarantining
      historical conflicting replays or deletions even when `seq <= after_seq`).
    - Deduplicates identical `(seq, seq_hash)` records cleanly.
    - Reports a bounded sample of missing sequences and detects partial trailing lines.
    """
    try:
        raw = _open_regular_file_nofollow_bounded(path, max_bytes=max_bytes)
    except FileNotFoundError:
        if prior_seq_hashes:
            missing = sorted(prior_seq_hashes.keys())
            raise ExchangeSeqConflictError(
                f"events.jsonl disappeared after persisted sequence(s) {missing}: {path}"
            ) from None
        if require_complete:
            raise ExchangeValidationError(f"Required events.jsonl is missing: {path}") from None
        return EventsReadResult(
            events=(),
            seq_hashes={},
            highest_seq=0,
            missing_seqs=(),
            has_partial_tail=False,
            bytes_read=0,
        )
    return _validate_events_bytes(
        raw,
        after_seq=after_seq,
        prior_seq_hashes=prior_seq_hashes,
        max_line_bytes=max_line_bytes,
        max_depth=max_depth,
        require_complete=require_complete,
        require_no_gaps=require_no_gaps,
        max_trials=max_trials,
    )


# ----------------------------------------------------------------------
# Post-Exit Pre-Allocation-Capped `O_NOFOLLOW` Streaming Bundle Sealing
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class SealedFileRecord:
    """Metadata for a single regular file streamed into immutable controller storage."""

    rel_path: str
    sha256: str
    size_bytes: int
    stored_path: Path


@dataclass(frozen=True)
class SealedArtifactBundle:
    """Immutable controller-sealed output bundle returned by `seal_artifact_bundle`."""

    bundle: ResearchArtifactBundle
    bundle_sha: str
    store_dir: Path
    total_bytes_sealed: int
    files: Mapping[str, SealedFileRecord]
    blob_paths: Mapping[str, Path]
    undeclared_files: tuple[str, ...]
    events_result: EventsReadResult


def _is_forbidden_archive(rel_path: str, first_chunk: bytes) -> str | None:
    lowered = rel_path.lower()
    for ext in _FORBIDDEN_ARCHIVE_EXTENSIONS:
        if lowered.endswith(ext):
            return f"unexpected archive extension {ext!r}"
    for magic, label in _ARCHIVE_MAGIC_PREFIXES:
        if first_chunk.startswith(magic):
            return f"unexpected {label} archive magic header"
    if len(first_chunk) >= 263 and first_chunk[257:262] == b"ustar":
        return "unexpected tar archive magic header"
    return None


def _validate_out_entry_name(name: str, *, rel_path: str) -> None:
    if not name or name in {".", ".."} or "\x00" in name or "\\" in name or "/" in name:
        raise ExchangeValidationError(f"Unsafe path entry name in out/: {rel_path!r}")
    if _has_control_chars(name):
        raise ExchangeValidationError(f"Control character in out/ path: {rel_path!r}")
    if name.casefold() == ".git" or _is_unsafe_repo_path(rel_path):
        raise ExchangeValidationError(f"Forbidden path in out/: {rel_path!r}")


def _validate_trial_lineage(trials: tuple[ExperimentTrial, ...]) -> dict[str, ExperimentTrial]:
    by_id: dict[str, ExperimentTrial] = {}
    for trial in trials:
        if trial.trial_id in by_id:
            raise ExchangeValidationError(
                f"Duplicate trial_id in ResearchArtifactBundle: {trial.trial_id!r}"
            )
        by_id[trial.trial_id] = trial

    # Validate parent existence and acyclic lineage (3-color DFS).
    visiting: set[str] = set()
    visited: set[str] = set()
    for trial_id in by_id:
        if trial_id in visited:
            continue
        chain: list[str] = []
        cursor: str | None = trial_id
        while cursor is not None:
            if cursor in visiting:
                raise ExchangeValidationError(
                    f"Cyclic parent_trial_id lineage detected involving {cursor!r}"
                )
            if cursor in visited:
                break
            if cursor not in by_id:
                raise ExchangeValidationError(
                    f"Trial parent_trial_id {cursor!r} references missing trial"
                )
            visiting.add(cursor)
            chain.append(cursor)
            cursor = by_id[cursor].parent_trial_id
        for node in chain:
            visiting.discard(node)
            visited.add(node)
    return by_id


def _normalize_bundle_rel_path(path_str: str) -> str:
    cleaned = path_str.strip()
    if cleaned.startswith("out/"):
        cleaned = cleaned[4:]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned:
        raise ExchangeValidationError(f"Invalid bundle artifact relative path: {path_str!r}")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in {".", ".."} for part in parts):
        raise ExchangeValidationError(f"Escaping bundle artifact path: {path_str!r}")
    return posixpath.normpath(cleaned)


def seal_artifact_bundle(
    out_dir: Path,
    controller_store_dir: Path,
    *,
    expected_request_sha: str,
    max_output_bytes: int,
    max_trials: int = MAX_BUNDLE_TRIALS,
    prior_seq_hashes: Mapping[int, str] | None = None,
    task_mode: Literal["A", "B", "C"] | None = None,
    max_json_bytes: int = DEFAULT_MAX_JSON_BYTES,
    max_json_depth: int = DEFAULT_MAX_JSON_DEPTH,
) -> SealedArtifactBundle:
    """Seal `out_dir` into immutable controller storage strictly after writer termination.

    Enforces:
    - Descriptor-relative (`dir_fd`) `O_NOFOLLOW` traversal rejecting symlinks, hardlinks
      (`st_nlink > 1`), FIFOs/devices, escaping paths, and unexpected archives.
    - Cumulative pre-allocation byte budget across ALL files in `out_dir` (declared blobs,
      `bundle.json`, `events.jsonl`, logs, and any undeclared files).
    - SHA-256 computed strictly over the exact streamed bytes written into controller storage.
    - Strict untrusted JSON parsing, `request_sha` & `journal_sha` matching, complete
      gap-free `events.jsonl` validation against `prior_seq_hashes`, unique trial IDs,
      acyclic `parent_trial_id` chains, and mode-specific invariants.
    """
    if not DIGEST_RE.fullmatch(expected_request_sha):
        raise ExchangeValidationError(f"Invalid expected_request_sha: {expected_request_sha!r}")
    if max_output_bytes < 1:
        raise ValueError("max_output_bytes must be positive")

    _assert_no_symlink_ancestors(out_dir, label="out_dir")
    _assert_no_symlink_ancestors(controller_store_dir, label="controller_store_dir")

    out_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root_fd = os.open(out_dir, out_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExchangeValidationError(f"Refusing symlinked out_dir: {out_dir}") from exc
        raise ExchangeValidationError(f"Unable to open out_dir {out_dir}: {exc}") from exc

    ensure_private_dir(controller_store_dir, mode=0o700)
    blobs_store = controller_store_dir / "blobs"
    ensure_private_dir(blobs_store, mode=0o700)
    staging_tmp = controller_store_dir / f".seal-tmp-{secrets.token_hex(8)}"
    ensure_private_dir(staging_tmp, mode=0o700)

    cumulative_bytes = 0
    entry_count = 0
    file_count = 0
    max_total_files = MAX_BUNDLE_FILES + _MAX_OUT_FILES_OVERHEAD
    sealed_files: dict[str, SealedFileRecord] = {}
    blob_paths: dict[str, Path] = {}
    staged_tmp_files: list[Path] = []

    def _stream_copy_file(dir_fd: int, name: str, rel_path: str) -> None:
        nonlocal cumulative_bytes, file_count
        file_count += 1
        if file_count > max_total_files:
            raise ExchangeQuotaExceededError(f"out/ file count exceeded limit ({max_total_files})")

        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            src_fd = os.open(name, file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ExchangeValidationError(
                    f"Symlink forbidden inside out/: {rel_path!r}"
                ) from exc
            raise ExchangeValidationError(
                f"Unable to open regular file inside out/ ({rel_path!r}): {exc}"
            ) from exc

        tmp_dest = staging_tmp / f"blob-{secrets.token_hex(12)}"
        dst_fd = -1
        try:
            fst = os.fstat(src_fd)
            if not stat.S_ISREG(fst.st_mode):
                raise ExchangeValidationError(
                    f"Non-regular file forbidden inside out/: {rel_path!r}"
                )
            if fst.st_nlink > 1:
                raise ExchangeValidationError(
                    f"Hardlinked file (st_nlink={fst.st_nlink}) forbidden inside out/: {rel_path!r}"
                )
            if fst.st_size < 0 or cumulative_bytes + fst.st_size > max_output_bytes:
                raise ExchangeQuotaExceededError(
                    f"Pre-allocation output budget exceeded at {rel_path!r}: "
                    f"{cumulative_bytes} + {fst.st_size} > {max_output_bytes} bytes"
                )

            dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            dst_fd = os.open(tmp_dest, dst_flags, 0o600)
            staged_tmp_files.append(tmp_dest)

            hasher = hashlib.sha256()
            file_bytes = 0
            first_chunk_checked = False
            header_buf = bytearray()

            while True:
                chunk = os.read(src_fd, DEFAULT_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                if cumulative_bytes + len(chunk) > max_output_bytes:
                    raise ExchangeQuotaExceededError(
                        f"Streamed output budget exceeded while copying {rel_path!r}: "
                        f"> {max_output_bytes} bytes"
                    )
                if not first_chunk_checked:
                    header_buf.extend(chunk[: 512 - len(header_buf)])
                    if len(header_buf) >= 263 or len(chunk) < DEFAULT_STREAM_CHUNK_BYTES:
                        archive_reason = _is_forbidden_archive(rel_path, bytes(header_buf))
                        if archive_reason is not None:
                            raise ExchangeValidationError(
                                f"Rejected {rel_path!r} in out/: {archive_reason}"
                            )
                        first_chunk_checked = True
                cumulative_bytes += len(chunk)
                file_bytes += len(chunk)
                hasher.update(chunk)
                view = memoryview(chunk)
                written = 0
                while written < len(view):
                    written += os.write(dst_fd, view[written:])

            if not first_chunk_checked:
                archive_reason = _is_forbidden_archive(rel_path, bytes(header_buf))
                if archive_reason is not None:
                    raise ExchangeValidationError(
                        f"Rejected {rel_path!r} in out/: {archive_reason}"
                    )

            os.fsync(dst_fd)
            os.close(dst_fd)
            dst_fd = -1

            digest = hasher.hexdigest()
            final_blob = blobs_store / digest
            if not final_blob.exists():
                os.chmod(tmp_dest, 0o444)
                os.replace(tmp_dest, final_blob)
                fsync_dir(blobs_store)
            else:
                with suppress(OSError):
                    tmp_dest.unlink()

            blob_paths[digest] = final_blob
            sealed_files[rel_path] = SealedFileRecord(
                rel_path=rel_path,
                sha256=digest,
                size_bytes=file_bytes,
                stored_path=final_blob,
            )
        finally:
            if dst_fd >= 0:
                with suppress(OSError):
                    os.close(dst_fd)
            with suppress(OSError):
                os.close(src_fd)

    def _walk_out(dir_fd: int, prefix: str, depth: int) -> None:
        nonlocal entry_count
        if depth > DEFAULT_MAX_WALK_DEPTH:
            raise ExchangeValidationError(
                f"out/ directory nesting exceeded maximum depth ({DEFAULT_MAX_WALK_DEPTH})"
            )
        # Bound enumeration itself before sorting, including empty directories.
        names = []
        with os.scandir(dir_fd) as entries:
            for entry in entries:
                entry_count += 1
                if entry_count > 2 * max_total_files:
                    raise ExchangeQuotaExceededError("out/ entry count exceeded limit")
                names.append(entry.name)
        for name in sorted(names):
            rel = f"{prefix}/{name}" if prefix else name
            _validate_out_entry_name(name, rel_path=rel)
            st = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ExchangeValidationError(f"Symlink forbidden inside out/: {rel!r}")
            if stat.S_ISDIR(st.st_mode):
                try:
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=dir_fd,
                    )
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ExchangeValidationError(
                            f"Symlink directory forbidden inside out/: {rel!r}"
                        ) from exc
                    raise ExchangeValidationError(
                        f"Unable to open directory {rel!r} inside out/: {exc}"
                    ) from exc
                try:
                    child_fst = os.fstat(child_fd)
                    if (
                        not stat.S_ISDIR(child_fst.st_mode)
                        or child_fst.st_dev != st.st_dev
                        or child_fst.st_ino != st.st_ino
                    ):
                        raise ExchangeValidationError(
                            f"Directory changed concurrently during out/ walk: {rel!r}"
                        )
                    _walk_out(child_fd, rel, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode):
                _stream_copy_file(dir_fd, name, rel)
            else:
                raise ExchangeValidationError(
                    f"Non-regular file (FIFO/socket/device) forbidden inside out/: {rel!r}"
                )

    try:
        try:
            _walk_out(root_fd, "", 0)
        finally:
            os.close(root_fd)

        # All validation below reads ONLY from immutable controller-copied files.
        bundle_rec = sealed_files.get("bundle.json")
        if bundle_rec is None:
            raise ExchangeValidationError("Missing required out/bundle.json")
        bundle_raw = _open_regular_file_nofollow_bounded(
            bundle_rec.stored_path, max_bytes=max_json_bytes, reject_hardlinks=False
        )
        bundle_obj = parse_untrusted_json_bytes(
            bundle_raw, max_bytes=max_json_bytes, max_depth=max_json_depth
        )
        try:
            bundle = ResearchArtifactBundle.model_validate(bundle_obj)
        except Exception as exc:
            raise ExchangeValidationError(f"Invalid ResearchArtifactBundle: {exc}") from exc

        if bundle.request_sha != expected_request_sha:
            raise ExchangeValidationError(
                f"Bundle request_sha mismatch: expected {expected_request_sha}, "
                f"got {bundle.request_sha}"
            )

        events_rec = sealed_files.get("events.jsonl")
        if events_rec is None:
            raise ExchangeValidationError("Missing required out/events.jsonl")
        if events_rec.sha256 != bundle.journal_sha:
            raise ExchangeValidationError(
                f"Bundle journal_sha mismatch: bundle declares {bundle.journal_sha}, "
                f"copied events.jsonl hashes to {events_rec.sha256}"
            )
        events_raw = _open_regular_file_nofollow_bounded(
            events_rec.stored_path,
            max_bytes=max(max_output_bytes, 1),
            reject_hardlinks=False,
        )
        events_result = _validate_events_bytes(
            events_raw,
            after_seq=0,
            prior_seq_hashes=prior_seq_hashes,
            max_line_bytes=max_json_bytes,
            max_depth=max_json_depth,
            require_complete=True,
            require_no_gaps=True,
            max_trials=max_trials,
        )
        if events_result.highest_seq != bundle.final_seq:
            raise ExchangeValidationError(
                f"Bundle final_seq ({bundle.final_seq}) does not match events.jsonl "
                f"highest_seq ({events_result.highest_seq})"
            )

        if len(bundle.trials) > max_trials:
            raise ExchangeValidationError(f"Research bundle exceeds hard trial cap ({max_trials})")
        trials_by_id = _validate_trial_lineage(bundle.trials)
        # Bidirectional cross-check: bundle.trials must match logged journal trials exactly.
        journal_trials: dict[str, ExperimentTrial] = {}
        for ev in events_result.events:
            if isinstance(ev, ExperimentTrial):
                journal_trials[ev.trial_id] = ev
        unlogged_trials = sorted(set(trials_by_id) - set(journal_trials))
        if unlogged_trials:
            raise ExchangeValidationError(
                f"Unlogged/fabricated trial(s) in bundle.trials absent from events.jsonl: "
                f"{unlogged_trials}"
            )
        for tid, b_trial in trials_by_id.items():
            if b_trial.seq < 1 or b_trial.seq > bundle.final_seq:
                raise ExchangeValidationError(
                    f"Bundle trial {tid!r} has out-of-range seq={b_trial.seq} "
                    f"(expected 1..{bundle.final_seq})"
                )
        for tid, j_trial in journal_trials.items():
            matched_trial = trials_by_id.get(tid)
            if matched_trial is None:
                raise ExchangeValidationError(
                    f"Journal trial {tid!r} is missing from bundle.trials"
                )
            if compute_event_seq_hash(matched_trial) != compute_event_seq_hash(j_trial):
                raise ExchangeValidationError(
                    f"Bundle trial {tid!r} differs from recorded journal entry"
                )

        # Verify every declared artifact file matches controller-copied bytes.
        declared_paths: set[str] = {"bundle.json", "events.jsonl"}
        report_matched = False
        patch_matched = False
        seen_artifact_paths: set[str] = set()
        for artifact in bundle.files:
            norm_rel = _normalize_bundle_rel_path(artifact.path)
            if norm_rel in seen_artifact_paths:
                raise ExchangeValidationError(
                    f"Duplicate artifact path declared in bundle.files: {norm_rel!r}"
                )
            seen_artifact_paths.add(norm_rel)
            declared_paths.add(norm_rel)

            copied = sealed_files.get(norm_rel)
            if copied is None:
                raise ExchangeValidationError(f"Declared artifact {norm_rel!r} missing from out/")
            if copied.sha256 != artifact.sha256:
                raise ExchangeValidationError(
                    f"Artifact SHA-256 mismatch for {norm_rel!r}: declared {artifact.sha256}, "
                    f"copied {copied.sha256}"
                )
            if copied.size_bytes != artifact.size_bytes:
                raise ExchangeValidationError(
                    f"Artifact size mismatch for {norm_rel!r}: declared {artifact.size_bytes}, "
                    f"copied {copied.size_bytes}"
                )
            if artifact.role == "report" and artifact.sha256 == bundle.report_sha:
                # Verify report is UTF-8 text (never a native pickle/checkpoint binary).
                report_raw = _open_regular_file_nofollow_bounded(
                    copied.stored_path,
                    max_bytes=max(max_output_bytes, 1),
                    reject_hardlinks=False,
                )
                try:
                    report_raw.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    raise ExchangeValidationError(
                        f"Report artifact {norm_rel!r} is not valid UTF-8 text: {exc}"
                    ) from exc
                report_matched = True
            if (
                bundle.finalist_patch_sha is not None
                and artifact.role == "patch"
                and artifact.sha256 == bundle.finalist_patch_sha
            ):
                patch_matched = True

        if not report_matched:
            raise ExchangeValidationError(
                f"bundle.report_sha ({bundle.report_sha}) does not match any role='report' "
                "artifact in bundle.files"
            )
        if task_mode == "A" and bundle.finalist_patch_sha is not None:
            raise ExchangeValidationError(
                "Type A (Discovery) research bundle must not include finalist_patch_sha"
            )
        if bundle.finalist_patch_sha is not None and not patch_matched:
            raise ExchangeValidationError(
                f"bundle.finalist_patch_sha ({bundle.finalist_patch_sha}) does not match any "
                "role='patch' artifact in bundle.files"
            )

        undeclared = tuple(sorted(p for p in sealed_files if p not in declared_paths))
        bundle_sha = compute_research_bundle_sha(bundle)

        manifest_payload = {
            "bundle_sha": bundle_sha,
            "request_sha": bundle.request_sha,
            "total_bytes_sealed": cumulative_bytes,
            "files": {
                rel: {"sha256": rec.sha256, "size_bytes": rec.size_bytes}
                for rel, rec in sorted(sealed_files.items())
            },
            "undeclared_files": list(undeclared),
        }
        atomic_write_bytes_nofollow(
            controller_store_dir / "sealed_bundle.json",
            canonical_json_bytes(bundle),
            state_dir=controller_store_dir,
            file_mode=0o444,
            sync_dir=True,
        )
        atomic_write_bytes_nofollow(
            controller_store_dir / "seal_manifest.json",
            canonical_json_bytes(manifest_payload),
            state_dir=controller_store_dir,
            file_mode=0o444,
            sync_dir=True,
        )

        return SealedArtifactBundle(
            bundle=bundle,
            bundle_sha=bundle_sha,
            store_dir=controller_store_dir,
            total_bytes_sealed=cumulative_bytes,
            files=dict(sealed_files),
            blob_paths=dict(blob_paths),
            undeclared_files=undeclared,
            events_result=events_result,
        )
    finally:
        for tmp_file in staged_tmp_files:
            with suppress(OSError):
                if tmp_file.exists():
                    tmp_file.unlink()
        with suppress(OSError):
            shutil.rmtree(staging_tmp, ignore_errors=True)
