"""Unified Markdown + YAML Spec parser, validator, and filesystem store."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from pydantic import ValidationError

from forgecruise._yaml import safe_load_yaml
from forgecruise.config import (
    SPEC_SCOPE_PATTERN,
    ProjectConfig,
    SpecIdStrategy,
    validate_branch_policy_for_spec,
)
from forgecruise.models import (
    BaseSyncStrategy,
    DispatchMode,
    MergeStrategy,
    ReasoningEffort,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)

__all__ = [
    "FilesystemSpecStore",
    "SpecNotFoundError",
    "SpecValidationError",
    "compute_spec_sha",
    "default_spec_body",
    "parse_spec_markdown",
    "render_spec_markdown",
    "resolve_spec_scope",
    "slugify",
    "validate_research_dependency_edges",
]

_FORBIDDEN_FRONTMATTER_KEYS: frozenset[str] = frozenset(
    {"slug", "archived", "body_markdown", "file_path"}
)
_FENCE_RE = re.compile(r"^---[ \t]*$")


class SpecValidationError(ValueError):
    """Raised when a Spec file has invalid frontmatter, markdown body, or dependency edges."""


class SpecNotFoundError(KeyError):
    """Raised when a requested Spec ID does not exist in active or archived storage."""


def slugify(text: str) -> str:
    """Convert text (including non-ASCII titles) into a clean lowercase kebab-case slug."""
    stripped = text.strip()
    if not stripped:
        raise SpecValidationError(f"Cannot derive a non-empty slug from {text!r}")

    ascii_text = unicodedata.normalize("NFKD", stripped).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-z0-9]+", "-", ascii_text.strip().lower()).strip("-")
    if cleaned:
        return cleaned

    if any(ch.isalnum() for ch in stripped):
        digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:8]
        return f"spec-{digest}"

    raise SpecValidationError(f"Cannot derive a non-empty slug from {text!r}")


def default_spec_body(title: str) -> str:
    """Return concise default Markdown sections for a newly initialized Spec."""
    return (
        "## Goal\n"
        f"{title}.\n\n"
        "## Scope & Non-Goals\n"
        "- In scope: Primary implementation and verification.\n"
        "- Out of scope: Unrelated refactors.\n\n"
        "## Acceptance Criteria\n"
        "- [ ] Implementation satisfies contract boundaries.\n"
        "- [ ] Verification command exits 0.\n"
    )


def _split_frontmatter(raw: str, *, label: str) -> tuple[str, str]:
    """Split YAML frontmatter and body handling BOM, fence whitespace, and block scalars."""
    text = raw.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if not lines or not _FENCE_RE.match(lines[0]):
        raise SpecValidationError(
            f"Spec file {label} must start with YAML frontmatter delimiter '---'"
        )

    # Track YAML block scalars (`|`, `>`, `|-`, `>+`, `|2`, etc.) so even an edge-case
    # line inside a block scalar is respected, while column-0 `---` fences close frontmatter.
    closing_line_idx: int | None = None
    block_scalar_indent: int | None = None

    for idx in range(1, len(lines)):
        line = lines[idx]
        if block_scalar_indent is not None:
            if line.strip() == "":
                continue
            leading_spaces = len(line) - len(line.lstrip(" "))
            if leading_spaces > block_scalar_indent:
                continue
            block_scalar_indent = None

        if _FENCE_RE.match(line):
            closing_line_idx = idx
            break

        # Detect start of a YAML block scalar header on a mapping/sequence entry
        if re.match(r"^[ \t]*(?:[^:#\n]+:|-)[^#\n]*[|>][+-]?\d*[ \t]*(?:#.*)?$", line):
            block_scalar_indent = len(line) - len(line.lstrip(" "))

    if closing_line_idx is None:
        raise SpecValidationError(f"Spec file {label} lacks closing frontmatter delimiter '---'")

    yaml_block = "\n".join(lines[1:closing_line_idx])
    body = "\n".join(lines[closing_line_idx + 1 :]).lstrip("\n")
    return yaml_block, body


def parse_spec_markdown(
    raw: str,
    *,
    slug: str = "",
    file_path: str = "",
    archived: bool = False,
) -> SpecContract:
    """Parse a Markdown document with YAML frontmatter into a validated `SpecContract`."""
    label = file_path or "<memory>"
    yaml_block, body = _split_frontmatter(raw, label=label)

    try:
        loaded: Any = safe_load_yaml(yaml_block)
    except yaml.YAMLError as exc:
        raise SpecValidationError(f"Invalid YAML frontmatter in {label}: {exc}") from exc

    if not isinstance(loaded, dict):
        raise SpecValidationError(f"Frontmatter in {label} must be a YAML mapping")

    forbidden = sorted(_FORBIDDEN_FRONTMATTER_KEYS.intersection(str(k) for k in loaded))
    if forbidden:
        raise SpecValidationError(
            f"Frontmatter in {label} contains forbidden derived key(s): {', '.join(forbidden)}"
        )

    payload: dict[str, Any] = dict(loaded)
    payload["slug"] = slug
    payload["body_markdown"] = body.rstrip() + ("\n" if body.strip() else "")
    payload["file_path"] = file_path
    payload["archived"] = archived

    try:
        return SpecContract.model_validate(payload)
    except ValidationError as exc:
        raise SpecValidationError(f"Spec validation failed for {label}: {exc}") from exc


_OWNER_SCOPE_ALLOWED_RE = re.compile(r"^[A-Za-z0-9 \t\-_.]+$", re.ASCII)
_OWNER_SCOPE_SPLIT_RE = re.compile(r"[ \t\-_.]+", re.ASCII)
_SCOPE_CONFIG_HINT = (
    "Pass `--scope <TOKEN>` (2-8 ASCII letters/digits), set `FORGECRUISE_SPEC_SCOPE`, "
    "or configure `spec_id_scope` in gitignored `.forgecruise/local.yaml`."
)


def resolve_spec_scope(*, owner: str | None = None, scope: str | None = None) -> str:
    """Resolve a `[A-Z0-9]{2,8}` member scope from explicit `scope` or strictly ASCII `owner`.

    Fails closed with `SpecValidationError` whenever no valid scope is provided or cleanly
    derivable (never silently falling back to a date namespace).
    """
    if scope is not None:
        cleaned_scope = scope.strip() if isinstance(scope, str) else ""
        if not isinstance(scope, str) or not SPEC_SCOPE_PATTERN.fullmatch(cleaned_scope):
            raise SpecValidationError(
                f"Invalid Spec ID scope {scope!r}: must match ^[A-Za-z0-9]{{2,8}}$ "
                f"(2-8 ASCII letters/digits). {_SCOPE_CONFIG_HINT}"
            )
        return cleaned_scope.upper()

    raw_owner = owner.strip() if isinstance(owner, str) else ""
    if not raw_owner:
        raise SpecValidationError(
            "Cannot derive Spec ID scope under `spec_id_strategy: scoped` without an owner. "
            f"{_SCOPE_CONFIG_HINT}"
        )

    candidate = raw_owner.split("@", 1)[0].strip() if "@" in raw_owner else raw_owner
    if not candidate:
        raise SpecValidationError(
            f"Cannot derive Spec ID scope from owner {owner!r}: empty local part before '@'. "
            f"{_SCOPE_CONFIG_HINT}"
        )

    if not _OWNER_SCOPE_ALLOWED_RE.fullmatch(candidate):
        raise SpecValidationError(
            f"Cannot derive Spec ID scope from owner {owner!r}: owner must contain only "
            "ASCII letters/digits separated by whitespace, '-', '_', or '.'. "
            f"{_SCOPE_CONFIG_HINT}"
        )

    tokens = [tok for tok in _OWNER_SCOPE_SPLIT_RE.split(candidate) if tok]
    if not tokens:
        raise SpecValidationError(
            f"Cannot derive Spec ID scope from owner {owner!r}: no ASCII alphanumeric tokens "
            f"found. {_SCOPE_CONFIG_HINT}"
        )

    if len(tokens) == 1:
        token = tokens[0]
        if not (2 <= len(token) <= 8):
            raise SpecValidationError(
                f"Cannot derive Spec ID scope from single-token owner {owner!r}: "
                f"token length {len(token)} must be between 2 and 8 characters. "
                f"{_SCOPE_CONFIG_HINT}"
            )
        return token.upper()

    initials = "".join(tok[0] for tok in tokens).upper()
    if not (2 <= len(initials) <= 8):
        raise SpecValidationError(
            f"Cannot derive Spec ID scope from owner {owner!r}: "
            f"derived initials length {len(initials)} must be between 2 and 8 characters. "
            f"{_SCOPE_CONFIG_HINT}"
        )
    return initials


def render_spec_markdown(spec: SpecContract) -> str:
    """Render a `SpecContract` back into deterministic YAML frontmatter + Markdown."""
    frontmatter_dict = spec.to_frontmatter().model_dump(mode="json")
    for optional_none_key in (
        "base_branch",
        "promote_from",
        "merge_strategy",
        "backport_of",
        "fast_verify_cmd",
        "owner",
        "coding_timeout_sec",
        "review_timeout_sec",
        "max_coding_continuations",
        "coding_model",
        "coding_effort",
        "review_model",
        "review_effort",
    ):
        if frontmatter_dict.get(optional_none_key) is None:
            frontmatter_dict.pop(optional_none_key, None)

    if frontmatter_dict.get("wait_for_branch_specs", True) is True:
        frontmatter_dict.pop("wait_for_branch_specs", None)
    if frontmatter_dict.get("integration_review", True) is True:
        frontmatter_dict.pop("integration_review", None)
    if frontmatter_dict.get("base_sync_strategy") == BaseSyncStrategy.TRIAL_MERGE.value:
        frontmatter_dict.pop("base_sync_strategy", None)
    if not frontmatter_dict.get("spec_approved"):
        frontmatter_dict.pop("spec_approved", None)
    if not frontmatter_dict.get("merge_after"):
        frontmatter_dict.pop("merge_after", None)
    if not frontmatter_dict.get("backport_targets"):
        frontmatter_dict.pop("backport_targets", None)
    if not frontmatter_dict.get("reviewers"):
        frontmatter_dict.pop("reviewers", None)
    if frontmatter_dict.get("dispatch_mode") == DispatchMode.ANY.value:
        frontmatter_dict.pop("dispatch_mode", None)

    yaml_text = yaml.safe_dump(frontmatter_dict, sort_keys=False, allow_unicode=True).strip()
    body = spec.body_markdown.strip()
    if body:
        return f"---\n{yaml_text}\n---\n\n{body}\n"
    return f"---\n{yaml_text}\n---\n"


def _atomic_write_text(dest_file: Path, content: str) -> None:
    """Write UTF-8 text via a same-directory hidden temp file and atomic `os.replace()`."""
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = dest_file.parent / f".{dest_file.name}.{uuid4().hex}.tmp"
    try:
        tmp_file.write_text(content, encoding="utf-8")
        os.replace(tmp_file, dest_file)
    except BaseException:
        with suppress(OSError):
            tmp_file.unlink(missing_ok=True)
        raise


def validate_research_dependency_edges(specs: Sequence[SpecContract]) -> list[str]:
    """Reject non-terminal Specs that declare `depends_on` or `merge_after` on research SPIKEs."""
    by_id = {spec.id: spec for spec in specs}
    errors: list[str] = []
    for spec in specs:
        if spec.archived or spec.status in {SpecStatus.CLOSED, SpecStatus.MERGED}:
            continue
        for dep_id in spec.depends_on:
            dep = by_id.get(dep_id)
            if dep is not None and dep.research is not None:
                errors.append(
                    f"Spec {spec.id} cannot depend on research-enabled SPIKE {dep.id} "
                    "via depends_on; use provenance_from instead"
                )
        for ma_id in spec.merge_after:
            ma_spec = by_id.get(ma_id)
            if ma_spec is not None and ma_spec.research is not None:
                errors.append(
                    f"Spec {spec.id} cannot declare merge_after on research-enabled SPIKE "
                    f"{ma_spec.id}; use provenance_from instead"
                )
    return errors


def _exact_spec_id_in_text(spec_id: str, text: str) -> bool:
    """Return True only when `spec_id` appears as an exact token (never matching `FIX-0010`)."""
    pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(spec_id)}(?![A-Za-z0-9_-])")
    return bool(pattern.search(text))


class FilesystemSpecStore:
    """Git-native Spec store backed by `specs/active/` and `specs/archive/`."""

    def __init__(self, specs_root: Path, *, repo_root: Path | None = None) -> None:
        self.specs_root = specs_root
        self.repo_root = repo_root or specs_root.parent
        self.active_dir = self.specs_root / "active"
        self.archive_dir = self.specs_root / "archive"
        self.lessons_dir = self.specs_root / "lessons"
        self._lock = threading.RLock()
        self.research_managed_ids: Callable[[], set[str]] = set
        self._guarded_specs: dict[Path, list[tuple[object, SpecContract]]] = {}

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Acquire the store's reentrant lock for compound read/sync operations."""
        with self._lock:
            yield

    def _canonical_spec_key(self, spec_path: Path) -> Path:
        """Return canonical exact `spec_path` key without following in-repo symlinks."""
        norm_candidate = Path(os.path.normpath(str(spec_path.absolute())))
        norm_root = Path(os.path.normpath(str(self.repo_root.absolute())))
        resolved_root = self.repo_root.resolve(strict=False)
        if norm_candidate.is_relative_to(norm_root):
            return resolved_root / norm_candidate.relative_to(norm_root)
        if norm_candidate.is_relative_to(resolved_root):
            return norm_candidate
        return spec_path.resolve(strict=False)

    def _get_guarded_snapshot_unlocked(self, canonical_path: Path) -> SpecContract | None:
        entries = self._guarded_specs.get(canonical_path)
        if not entries:
            return None
        return entries[-1][1].model_copy(deep=True)

    def register_guarded_spec(self, spec_path: Path, snapshot: SpecContract) -> object:
        """Register an immutable trusted `SpecContract` snapshot for exact `spec_path`."""
        key = self._canonical_spec_key(spec_path)
        token = object()
        stored = snapshot.model_copy(deep=True)
        with self._lock:
            self._guarded_specs.setdefault(key, []).append((token, stored))
        return token

    def unregister_guarded_spec(self, spec_path: Path, token: object) -> None:
        """Idempotently remove a previously registered guarded snapshot by exact `token`."""
        key = self._canonical_spec_key(spec_path)
        with self._lock:
            entries = self._guarded_specs.get(key)
            if not entries:
                return
            remaining = [item for item in entries if item[0] is not token]
            if remaining:
                self._guarded_specs[key] = remaining
            else:
                self._guarded_specs.pop(key, None)

    def _validate_path(self, path: Path) -> None:
        """Check each component before following any link in a checkout."""
        root = self.repo_root.absolute()
        candidate = path.absolute()
        if not candidate.is_relative_to(root) or ".." in candidate.relative_to(root).parts:
            raise SpecValidationError(f"Spec path outside repository: {path}")
        current = root
        for part in ("", *candidate.relative_to(root).parts):
            current = current / part
            if current.is_symlink():
                raise SpecValidationError(f"Symlink in Spec path: {current}")
        if not candidate.resolve().is_relative_to(root.resolve()):
            raise SpecValidationError(f"Spec path outside repository: {path}")

    def validate_layout(self) -> None:
        """Validate both buckets before scanning or mutating either one."""
        for path in (self.active_dir, self.archive_dir, self.lessons_dir):
            self._validate_path(path)

    def ensure_dirs(self) -> None:
        """Ensure `active/`, `archive/`, and `lessons/` subdirectories exist."""
        with self._lock:
            self.validate_layout()
            self.active_dir.mkdir(parents=True, exist_ok=True)
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            self.lessons_dir.mkdir(parents=True, exist_ok=True)

    def _rel_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.repo_root).as_posix()
        except ValueError:
            try:
                return (
                    path.resolve(strict=False)
                    .relative_to(self.repo_root.resolve(strict=False))
                    .as_posix()
                )
            except ValueError:
                return path.as_posix()

    def _derive_safe_slug(self, spec: SpecContract) -> str:
        try:
            return slugify(spec.title)
        except SpecValidationError:
            return spec.id.lower()

    def parse_spec_bytes(
        self,
        raw_bytes: bytes,
        *,
        spec_path: Path,
        archived: bool | None = None,
    ) -> SpecContract:
        """Parse exact raw `spec.md` bytes using the store's path and slug validation rules."""
        label = self._rel_path(spec_path)
        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SpecValidationError(f"Invalid UTF-8 in Spec file {label}: {exc}") from exc
        if archived is None:
            canonical = self._canonical_spec_key(spec_path)
            archived = canonical.parent.parent == self._canonical_spec_key(self.archive_dir)
        spec = parse_spec_markdown(raw, file_path=label, archived=archived)
        entry_name = spec_path.parent.name
        prefix = f"{spec.id}-"
        if entry_name == spec.id:
            derived_slug = self._derive_safe_slug(spec)
        elif entry_name.startswith(prefix):
            raw_slug = entry_name[len(prefix) :]
            derived_slug = raw_slug if raw_slug.strip("-") else self._derive_safe_slug(spec)
        else:
            raise SpecValidationError(
                f"Directory {entry_name!r} does not match Spec ID {spec.id!r}"
            )
        return spec.model_copy(update={"slug": derived_slug})

    def _load_spec_file_unlocked(self, spec_file: Path, *, archived: bool) -> SpecContract:
        guarded = self._get_guarded_snapshot_unlocked(self._canonical_spec_key(spec_file))
        if guarded is not None:
            return guarded
        self._validate_path(spec_file)
        return self.parse_spec_bytes(
            spec_file.read_bytes(),
            spec_path=spec_file,
            archived=archived,
        )

    def _load_spec_file(self, spec_file: Path, *, archived: bool) -> SpecContract:
        """Load a single `spec.md`, serving the exact active guarded snapshot when present."""
        with self._lock:
            return self._load_spec_file_unlocked(spec_file, archived=archived)

    def _read_frontmatter_id(self, spec_file: Path) -> str | None:
        """Read and normalize the frontmatter `id` from `spec_file`, or return None."""
        with self._lock:
            guarded = self._get_guarded_snapshot_unlocked(self._canonical_spec_key(spec_file))
            if guarded is not None:
                return guarded.id.strip().upper() or None
        if not spec_file.is_file():
            return None
        try:
            raw = spec_file.read_text(encoding="utf-8")
            yaml_block, _body = _split_frontmatter(raw, label=self._rel_path(spec_file))
            loaded: Any = safe_load_yaml(yaml_block)
        except (OSError, SpecValidationError, yaml.YAMLError):
            return None
        if not isinstance(loaded, dict):
            return None
        raw_id = loaded.get("id")
        if raw_id is None:
            return None
        cleaned = str(raw_id).strip().upper()
        return cleaned or None

    def _find_existing_spec_file(
        self,
        spec_id: str,
        *,
        archived: bool,
    ) -> Path | None:
        """Locate the actual on-disk `spec.md` for `spec_id` in the requested bucket."""
        with self._lock:
            bucket = self.archive_dir if archived else self.active_dir
            self._validate_path(bucket)
            resolved_bucket = self._canonical_spec_key(bucket)
            target_id = spec_id.strip().upper()
            prefix = f"{target_id}-"
            if bucket.is_dir():
                for entry in sorted(bucket.iterdir(), key=lambda p: p.name):
                    if entry.name == target_id or entry.name.startswith(prefix):
                        logical_spec_key = resolved_bucket / entry.name / "spec.md"
                        guarded = self._get_guarded_snapshot_unlocked(logical_spec_key)
                        if guarded is not None:
                            if guarded.id.strip().upper() == target_id:
                                return entry / "spec.md"
                            continue
                    if entry.is_symlink():
                        raise SpecValidationError(f"Symlink in Spec path: {entry}")
                    if not entry.is_dir() or entry.name.startswith("."):
                        continue
                    if entry.name == target_id or entry.name.startswith(prefix):
                        spec_file = entry / "spec.md"
                        self._validate_path(spec_file)
                        if (
                            spec_file.is_file()
                            and self._read_frontmatter_id(spec_file) == target_id
                        ):
                            return spec_file
            for guarded_key in sorted(self._guarded_specs):
                if guarded_key.name == "spec.md" and guarded_key.parent.parent == resolved_bucket:
                    guarded = self._get_guarded_snapshot_unlocked(guarded_key)
                    if guarded is not None and guarded.id.strip().upper() == target_id:
                        return bucket / guarded_key.parent.name / "spec.md"
            return None

    def _scan_bucket(self, bucket_dir: Path, *, archived: bool) -> list[SpecContract]:
        with self._lock:
            self._validate_path(bucket_dir)
            resolved_bucket = self._canonical_spec_key(bucket_dir)
            found: list[SpecContract] = []
            emitted_guarded: set[Path] = set()
            if bucket_dir.is_dir():
                for entry in sorted(bucket_dir.iterdir(), key=lambda p: p.name):
                    logical_spec_key = resolved_bucket / entry.name / "spec.md"
                    guarded = self._get_guarded_snapshot_unlocked(logical_spec_key)
                    if guarded is not None:
                        found.append(guarded)
                        emitted_guarded.add(logical_spec_key)
                        continue
                    if entry.is_symlink():
                        raise SpecValidationError(f"Symlink in Spec path: {entry}")
                    if not entry.is_dir() or entry.name.startswith("."):
                        continue
                    spec_file = entry / "spec.md"
                    self._validate_path(spec_file)
                    if not spec_file.is_file():
                        continue
                    found.append(self._load_spec_file_unlocked(spec_file, archived=archived))
            for guarded_key in sorted(self._guarded_specs):
                if guarded_key in emitted_guarded:
                    continue
                if guarded_key.name == "spec.md" and guarded_key.parent.parent == resolved_bucket:
                    guarded = self._get_guarded_snapshot_unlocked(guarded_key)
                    if guarded is not None:
                        found.append(guarded)
            return found

    def list_specs(self, *, include_archived: bool = True) -> list[SpecContract]:
        """List specs from `active/` (and optionally `archive/`), ensuring unique IDs."""
        with self._lock:
            specs = self._scan_bucket(self.active_dir, archived=False)
            if include_archived:
                specs.extend(self._scan_bucket(self.archive_dir, archived=True))

            seen: dict[str, str] = {}
            for spec in specs:
                if spec.id in seen:
                    raise SpecValidationError(
                        f"Duplicate Spec ID {spec.id} in {seen[spec.id]} and {spec.file_path}"
                    )
                seen[spec.id] = spec.file_path

            return sorted(specs, key=lambda item: item.id)

    def get_spec(self, spec_id: str) -> SpecContract:
        """Return a single `SpecContract` by ID or raise `SpecNotFoundError`."""
        target = spec_id.strip().upper()
        with self._lock:
            for spec in self.list_specs(include_archived=True):
                if spec.id == target:
                    return spec
        raise SpecNotFoundError(f"Spec {target!r} not found under {self.specs_root}")

    def _next_spec_id(
        self,
        kind: SpecKind,
        *,
        strategy: SpecIdStrategy = SpecIdStrategy.SEQUENTIAL,
        owner: str | None = None,
        spec_scope: str | None = None,
        prefix_override: str | None = None,
    ) -> str:
        prefix = prefix_override.upper() if prefix_override else kind.value.upper()
        if strategy == SpecIdStrategy.SCOPED or spec_scope is not None:
            prefix = f"{prefix}-{resolve_spec_scope(owner=owner, scope=spec_scope)}"
        max_num = 0
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
        for spec in self.list_specs(include_archived=True):
            match = pattern.match(spec.id)
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"{prefix}-{max_num + 1:03d}"

    def _canonical_spec_file_for(self, spec: SpecContract) -> Path:
        bucket = self.archive_dir if spec.archived else self.active_dir
        slug_part = spec.slug or self._derive_safe_slug(spec)
        path = bucket / f"{spec.id}-{slug_part}" / "spec.md"
        if path.parent.parent != bucket:
            raise SpecValidationError(f"Invalid Spec directory: {path.parent}")
        self._validate_path(path)
        return path

    def _spec_file_for(self, spec: SpecContract) -> Path:
        existing = self._find_existing_spec_file(spec.id, archived=spec.archived)
        if existing is not None:
            return existing
        return self._canonical_spec_file_for(spec)

    def resolve_spec_path(self, spec: SpecContract) -> Path:
        """Return the absolute filesystem path for `spec.md` (preserving existing slugless dirs)."""
        with self._lock:
            return self._spec_file_for(spec)

    def create_spec(
        self,
        *,
        kind: SpecKind,
        slug: str,
        title: str | None = None,
        target_branch: str = "main",
        base_branch: str | None = None,
        promote_from: str | None = None,
        wait_for_branch_specs: bool = True,
        merge_strategy: MergeStrategy | str | None = None,
        integration_review: bool = True,
        base_sync_strategy: BaseSyncStrategy | str = BaseSyncStrategy.TRIAL_MERGE,
        spec_id: str | None = None,
        spec_id_strategy: SpecIdStrategy | str = SpecIdStrategy.SEQUENTIAL,
        spec_scope: str | None = None,
        owner: str | None = None,
        reviewers: list[str] | None = None,
        dispatch_mode: DispatchMode | str = DispatchMode.ANY,
        depends_on: list[str] | None = None,
        merge_after: list[str] | None = None,
        backport_targets: list[str] | None = None,
        backport_of: str | None = None,
        spec_review: bool | None = None,
        allowed_paths: list[str] | None = None,
        authorized_protected_paths: list[str] | None = None,
        verify_cmd: str | None = None,
        fast_verify_cmd: str | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        max_coding_continuations: int | None = None,
        coding_model: str | None = None,
        coding_effort: ReasoningEffort | str | None = None,
        review_model: str | None = None,
        review_effort: ReasoningEffort | str | None = None,
        body_markdown: str | None = None,
    ) -> SpecContract:
        """Create and persist a new draft Spec contract under `specs/active/`."""
        clean_slug = slugify(slug)
        try:
            resolved_strategy = (
                spec_id_strategy
                if isinstance(spec_id_strategy, SpecIdStrategy)
                else SpecIdStrategy(str(spec_id_strategy).strip().lower())
            )
        except ValueError as exc:
            raise SpecValidationError(f"Invalid spec_id_strategy: {spec_id_strategy!r}") from exc

        try:
            resolved_dispatch_mode = (
                dispatch_mode
                if isinstance(dispatch_mode, DispatchMode)
                else DispatchMode(str(dispatch_mode).strip().lower())
            )
        except ValueError as exc:
            raise SpecValidationError(f"Invalid dispatch_mode: {dispatch_mode!r}") from exc

        resolved_merge_strategy: MergeStrategy | None = None
        if merge_strategy is not None:
            try:
                resolved_merge_strategy = (
                    merge_strategy
                    if isinstance(merge_strategy, MergeStrategy)
                    else MergeStrategy(str(merge_strategy).strip().lower())
                )
            except ValueError as exc:
                raise SpecValidationError(f"Invalid merge_strategy: {merge_strategy!r}") from exc

        try:
            resolved_base_sync = (
                base_sync_strategy
                if isinstance(base_sync_strategy, BaseSyncStrategy)
                else BaseSyncStrategy(str(base_sync_strategy).strip().lower())
            )
        except ValueError as exc:
            raise SpecValidationError(
                f"Invalid base_sync_strategy: {base_sync_strategy!r}"
            ) from exc

        clean_promote_from = promote_from.strip() if promote_from and promote_from.strip() else None
        clean_base_branch = base_branch.strip() if base_branch and base_branch.strip() else None

        if spec_id is not None and spec_scope is not None:
            raise SpecValidationError(
                "Cannot specify both `spec_id` (`--id`) and `spec_scope` (`--scope`) "
                "simultaneously."
            )

        with self._lock:
            self.ensure_dirs()
            resolved_id = (
                spec_id.strip().upper()
                if spec_id
                else self._next_spec_id(
                    kind,
                    strategy=resolved_strategy,
                    owner=owner,
                    spec_scope=spec_scope,
                    prefix_override="PROMOTE" if clean_promote_from else None,
                )
            )
            existing_ids = {item.id for item in self.list_specs(include_archived=True)}
            if resolved_id in existing_ids:
                raise SpecValidationError(f"Spec ID {resolved_id} already exists")

            resolved_title = (
                title.strip()
                if title and title.strip()
                else clean_slug.replace("-", " ").capitalize()
            )
            if spec_review is not None:
                resolved_review = spec_review
            elif clean_promote_from is not None:
                resolved_review = False
            else:
                resolved_review = kind == SpecKind.FEAT

            try:
                spec = SpecContract(
                    id=resolved_id,
                    slug=clean_slug,
                    title=resolved_title,
                    kind=kind,
                    status=SpecStatus.DRAFT,
                    target_branch=target_branch,
                    base_branch=clean_base_branch,
                    promote_from=clean_promote_from,
                    wait_for_branch_specs=wait_for_branch_specs,
                    merge_strategy=resolved_merge_strategy,
                    integration_review=integration_review,
                    base_sync_strategy=resolved_base_sync,
                    depends_on=depends_on or [],
                    merge_after=merge_after or [],
                    backport_targets=backport_targets or [],
                    backport_of=backport_of,
                    spec_review=resolved_review,
                    spec_approved=False,
                    allowed_paths=allowed_paths or [],
                    authorized_protected_paths=authorized_protected_paths or [],
                    verify_cmd=verify_cmd,
                    fast_verify_cmd=fast_verify_cmd,
                    owner=owner,
                    reviewers=reviewers or [],
                    dispatch_mode=resolved_dispatch_mode,
                    coding_timeout_sec=coding_timeout_sec,
                    review_timeout_sec=review_timeout_sec,
                    max_coding_continuations=max_coding_continuations,
                    coding_model=coding_model,
                    coding_effort=coding_effort,  # type: ignore[arg-type]
                    review_model=review_model,
                    review_effort=review_effort,  # type: ignore[arg-type]
                    body_markdown=body_markdown
                    if body_markdown is not None
                    else default_spec_body(resolved_title),
                    archived=False,
                )
            except ValidationError as exc:
                raise SpecValidationError(
                    f"Spec validation failed for {resolved_id}: {exc}"
                ) from exc
            return self.save_spec(spec)

    def save_spec(self, spec: SpecContract) -> SpecContract:
        """Atomically write `spec` to its existing or canonical `spec.md` file path."""
        with self._lock:
            self.ensure_dirs()
            clean_slug = spec.slug or self._derive_safe_slug(spec)
            updated = spec.model_copy(update={"slug": clean_slug})
            dest_file = self._spec_file_for(updated)
            if dest_file.is_file():
                existing_id = self._read_frontmatter_id(dest_file)
                if existing_id is not None and existing_id != updated.id:
                    raise SpecValidationError(
                        f"Spec file {self._rel_path(dest_file)!r} already belongs to Spec "
                        f"{existing_id!r}, cannot overwrite with {updated.id!r}"
                    )
            _atomic_write_text(dest_file, render_spec_markdown(updated))
            return updated.model_copy(update={"file_path": self._rel_path(dest_file)})

    def restore_spec_raw(self, spec: SpecContract, original_raw: str) -> None:
        """Atomically restore raw `spec.md` content under the store lock."""
        with self._lock:
            dest_file = self._spec_file_for(spec)
            _atomic_write_text(dest_file, original_raw)

    def retarget_specs(
        self,
        spec_ids: list[str],
        *,
        target_branch: str,
        base_branch: str | None = None,
        config: ProjectConfig | None = None,
    ) -> list[SpecContract]:
        """Atomically retarget mutable pre-execution Specs onto `target_branch`."""
        if not spec_ids:
            raise SpecValidationError("Provide at least one Spec ID to retarget")

        clean_target = target_branch.strip()
        if not clean_target:
            raise SpecValidationError("target_branch cannot be empty")
        clean_base = (
            base_branch.strip() if base_branch is not None and base_branch.strip() else None
        )

        normalized_ids: list[str] = []
        seen_ids: set[str] = set()
        for raw_id in spec_ids:
            cleaned = raw_id.strip().upper()
            if not cleaned:
                raise SpecValidationError("Spec ID cannot be empty")
            if cleaned not in seen_ids:
                seen_ids.add(cleaned)
                normalized_ids.append(cleaned)

        with self._lock:
            all_specs = self.list_specs(include_archived=True)
            by_id = {item.id: item for item in all_specs}
            mutable_statuses = {
                SpecStatus.DRAFT,
                SpecStatus.REVIEW_REQUIRED,
                SpecStatus.READY,
                SpecStatus.NEEDS_HUMAN,
            }

            updated_by_id: dict[str, SpecContract] = {}
            for target_id in normalized_ids:
                spec = by_id.get(target_id)
                if spec is None:
                    raise SpecNotFoundError(f"Spec {target_id!r} not found under {self.specs_root}")
                if spec.is_promotion:
                    raise SpecValidationError(
                        f"Cannot retarget Promotion Spec {spec.id} "
                        f"(promote_from={spec.promote_from!r})"
                    )
                if spec.research is not None:
                    raise SpecValidationError(
                        f"Cannot retarget research-enabled SPIKE {spec.id}; "
                        "use the research workflow instead."
                    )
                if spec.archived or spec.status not in mutable_statuses:
                    raise SpecValidationError(
                        f"Cannot retarget Spec {spec.id} in status {spec.status.value!r}"
                    )

                payload = spec.model_dump()
                payload["target_branch"] = clean_target
                if base_branch is not None:
                    payload["base_branch"] = clean_base
                elif spec.base_branch == clean_target:
                    payload["base_branch"] = None
                try:
                    candidate = SpecContract.model_validate(payload)
                except ValidationError as exc:
                    raise SpecValidationError(
                        f"Spec validation failed for {spec.id}: {exc}"
                    ) from exc
                if config is not None and (
                    policy_error := validate_branch_policy_for_spec(config, candidate)
                ):
                    raise SpecValidationError(policy_error)
                updated_by_id[spec.id] = candidate

            candidate_all = [updated_by_id.get(item.id, item) for item in all_specs]
            graph_errors = self.validate_dependency_graph(candidate_all)
            if graph_errors:
                raise SpecValidationError("; ".join(graph_errors))

            originals: dict[Path, str] = {}
            saved: list[SpecContract] = []
            try:
                for target_id in normalized_ids:
                    updated_spec = updated_by_id[target_id]
                    dest_file = self._spec_file_for(updated_spec)
                    if dest_file.is_file():
                        originals[dest_file] = dest_file.read_text(encoding="utf-8")
                    saved.append(self.save_spec(updated_spec))
            except Exception:
                for path, raw_text in originals.items():
                    _atomic_write_text(path, raw_text)
                raise
            return saved

    def create_promotion_spec(
        self,
        *,
        promote_from: str,
        target_branch: str,
        kind: SpecKind = SpecKind.FEAT,
        title: str | None = None,
        slug: str | None = None,
        spec_id: str | None = None,
        depends_on: list[str] | None = None,
        merge_strategy: MergeStrategy | str | None = None,
        integration_review: bool = True,
        wait_for_branch_specs: bool = True,
        base_sync_strategy: BaseSyncStrategy | str = BaseSyncStrategy.TRIAL_MERGE,
        verify_cmd: str | None = None,
        fast_verify_cmd: str | None = None,
        owner: str | None = None,
        reviewers: list[str] | None = None,
        dispatch_mode: DispatchMode | str = DispatchMode.ANY,
        spec_review: bool | None = None,
        spec_id_strategy: SpecIdStrategy | str = SpecIdStrategy.SEQUENTIAL,
        spec_scope: str | None = None,
        body_markdown: str | None = None,
    ) -> SpecContract:
        """Create and persist a validated Promotion Spec for `promote_from` -> `target_branch`."""
        clean_promote_from = promote_from.strip()
        clean_target = target_branch.strip()
        if not clean_promote_from:
            raise SpecValidationError("promote_from cannot be empty")
        if not clean_target:
            raise SpecValidationError("target_branch cannot be empty")
        if clean_promote_from == clean_target:
            raise SpecValidationError(
                f"promote_from ({clean_promote_from!r}) "
                f"cannot equal target_branch ({clean_target!r})"
            )
        if kind == SpecKind.SPIKE:
            raise SpecValidationError(
                f"Promotion Spec cannot use kind 'spike' (promote_from={clean_promote_from!r})"
            )

        with self._lock:
            existing_specs = self.list_specs(include_archived=True)
            managed_ids = self.research_managed_ids()
            if depends_on is None:
                resolved_depends_on = sorted(
                    item.id
                    for item in existing_specs
                    if item.target_branch == clean_promote_from
                    and item.status != SpecStatus.CLOSED
                    and item.research is None
                    and item.id not in managed_ids
                )
            else:
                resolved_depends_on = list(depends_on)

            resolved_title = (
                title.strip()
                if title and title.strip()
                else f"Promote {clean_promote_from} into {clean_target}"
            )
            resolved_slug = (
                slugify(slug)
                if slug and slug.strip()
                else slugify(f"promote-{clean_promote_from}-to-{clean_target}")
            )
            resolved_body = (
                body_markdown
                if body_markdown is not None
                else (
                    "## Goal\n"
                    f"Promote integration branch `{clean_promote_from}` into `{clean_target}`.\n\n"
                    "## Scope & Non-Goals\n"
                    f"- In scope: Consolidate and verify changes merged into "
                    f"`{clean_promote_from}`.\n"
                    "- Out of scope: Unrelated changes outside the integration branch.\n\n"
                    "## Acceptance Criteria\n"
                    f"- [ ] All member Specs targeting `{clean_promote_from}` are merged.\n"
                    "- [ ] Holistic integration review and verification pass with exit code 0.\n"
                )
            )

            created = self.create_spec(
                kind=kind,
                slug=resolved_slug,
                title=resolved_title,
                target_branch=clean_target,
                promote_from=clean_promote_from,
                wait_for_branch_specs=wait_for_branch_specs,
                merge_strategy=merge_strategy,
                integration_review=integration_review,
                base_sync_strategy=base_sync_strategy,
                spec_id=spec_id,
                spec_id_strategy=spec_id_strategy,
                spec_scope=spec_scope,
                owner=owner,
                reviewers=reviewers,
                dispatch_mode=dispatch_mode,
                depends_on=resolved_depends_on,
                spec_review=spec_review,
                verify_cmd=verify_cmd,
                fast_verify_cmd=fast_verify_cmd,
                body_markdown=resolved_body,
            )
            graph_errors = self.validate_dependency_graph()
            if graph_errors:
                shutil.rmtree(self._spec_file_for(created).parent, ignore_errors=True)
                raise SpecValidationError("; ".join(graph_errors))
            return created

    def validate_dependency_graph(self, specs: list[SpecContract] | None = None) -> list[str]:
        """Validate `depends_on` references, transitive branch lineage, promotions, and cycles."""
        with self._lock:
            all_specs = specs if specs is not None else self.list_specs(include_archived=True)

        by_id = {spec.id: spec for spec in all_specs}
        errors: list[str] = []

        # 1. Derive parent_of(branch) and reject conflicting base_branch declarations
        explicit_bases: dict[str, list[tuple[str, str]]] = {}
        parent_of: dict[str, str] = {}
        parent_edge_specs: dict[str, list[str]] = {}

        for spec in all_specs:
            if spec.status == SpecStatus.CLOSED:
                continue
            if spec.base_branch is not None:
                explicit_bases.setdefault(spec.target_branch, []).append(
                    (spec.id, spec.base_branch)
                )

        for target_branch, entries in sorted(explicit_bases.items()):
            distinct_bases = sorted({base for _sid, base in entries})
            if len(distinct_bases) > 1:
                spec_ids = ", ".join(sid for sid, _base in entries)
                bases_text = ", ".join(distinct_bases)
                errors.append(
                    f"Conflicting base_branch values for target_branch {target_branch!r} "
                    f"({bases_text}) across specs: {spec_ids}"
                )
            else:
                parent_of[target_branch] = distinct_bases[0]
                parent_edge_specs.setdefault(target_branch, []).extend(
                    sid for sid, _base in entries
                )

        # 2. Reject duplicate or ambiguous active Promotion Specs sharing `promote_from`
        active_promos_by_pair: dict[tuple[str, str], list[str]] = {}
        active_promos_by_source: dict[str, dict[str, list[str]]] = {}
        for spec in all_specs:
            if (
                spec.is_promotion
                and spec.promote_from is not None
                and not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                pair_key = (spec.promote_from, spec.target_branch)
                active_promos_by_pair.setdefault(pair_key, []).append(spec.id)
                active_promos_by_source.setdefault(spec.promote_from, {}).setdefault(
                    spec.target_branch, []
                ).append(spec.id)

        for (src, dst), promo_ids in sorted(active_promos_by_pair.items()):
            if len(promo_ids) > 1:
                errors.append(
                    f"Duplicate active Promotion Specs for {src!r} -> {dst!r}: "
                    f"{', '.join(sorted(promo_ids))}"
                )

        for src, targets_map in sorted(active_promos_by_source.items()):
            if len(targets_map) > 1:
                targets_text = ", ".join(sorted(targets_map))
                all_ids = sorted(sid for ids in targets_map.values() for sid in ids)
                errors.append(
                    f"Ambiguous active Promotion Specs for promote_from {src!r} targeting "
                    f"multiple branches ({targets_text}): {', '.join(all_ids)}"
                )

        # Prefer active (non-archived, non-merged) unambiguous promotions before historical ones
        for spec in all_specs:
            if (
                spec.is_promotion
                and spec.promote_from is not None
                and not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
                and len(active_promos_by_source.get(spec.promote_from, {})) == 1
                and spec.promote_from not in parent_of
            ):
                parent_of[spec.promote_from] = spec.target_branch
                parent_edge_specs.setdefault(spec.promote_from, []).append(spec.id)

        for spec in all_specs:
            if spec.status == SpecStatus.CLOSED:
                continue
            if (
                spec.is_promotion
                and spec.promote_from is not None
                and spec.promote_from not in parent_of
            ):
                parent_of[spec.promote_from] = spec.target_branch
                parent_edge_specs.setdefault(spec.promote_from, []).append(spec.id)

        # 3. Detect `base_branch` / branch-lineage cycles via 3-color DFS on `parent_of`
        branch_color: dict[str, int] = {}
        branch_stack: list[str] = []

        def branch_dfs(branch: str) -> None:
            branch_color[branch] = 1
            branch_stack.append(branch)
            parent = parent_of.get(branch)
            if parent is not None:
                state = branch_color.get(parent, 0)
                if state == 1:
                    cycle_start = branch_stack.index(parent)
                    cycle_nodes = branch_stack[cycle_start:]
                    cycle_chain = " -> ".join([*cycle_nodes, parent])
                    involved_specs = sorted(
                        {sid for node in cycle_nodes for sid in parent_edge_specs.get(node, [])}
                    )
                    spec_suffix = f" (specs: {', '.join(involved_specs)})" if involved_specs else ""
                    errors.append(f"Branch lineage cycle detected: {cycle_chain}{spec_suffix}")
                elif state == 0 and parent in parent_of:
                    branch_dfs(parent)
            branch_stack.pop()
            branch_color[branch] = 2

        for branch in sorted(parent_of):
            if branch_color.get(branch, 0) == 0:
                branch_dfs(branch)

        def _is_ancestor_branch(ancestor: str, branch: str) -> bool:
            current: str | None = branch
            visited: set[str] = set()
            while current is not None and current not in visited:
                if current == ancestor:
                    return True
                visited.add(current)
                current = parent_of.get(current)
            return False

        # 4. Validate depends_on, merge_after, backport_of, and implicit promotion deadlocks
        managed_ids = self.research_managed_ids() if active_promos_by_source else set()
        errors.extend(validate_research_dependency_edges(all_specs))
        for spec in all_specs:
            spec_is_terminal = spec.archived or spec.status in {
                SpecStatus.CLOSED,
                SpecStatus.MERGED,
            }
            for dep_id in spec.depends_on:
                dep = by_id.get(dep_id)
                if dep is None:
                    errors.append(f"Spec {spec.id} depends on unknown Spec {dep_id}")
                    continue
                if dep.status == SpecStatus.CLOSED:
                    if not spec_is_terminal:
                        errors.append(f"Spec {spec.id} depends on closed Spec {dep_id}")
                    continue
                if spec_is_terminal:
                    continue
                if (
                    dep.is_promotion
                    and spec.research is None
                    and spec.id not in managed_ids
                    and dep.wait_for_branch_specs
                    and dep.promote_from == spec.target_branch
                    and not dep.archived
                    and dep.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
                ):
                    errors.append(
                        f"Implicit promotion deadlock: Spec {spec.id} "
                        f"(target_branch={spec.target_branch!r}) cannot depend on "
                        f"Promotion Spec {dep.id} (promote_from={dep.promote_from!r})"
                    )
                    continue

                t_a = dep.target_branch
                t_b = spec.target_branch
                compatible = (
                    t_a == t_b
                    or _is_ancestor_branch(t_a, t_b)
                    or (
                        spec.is_promotion
                        and spec.promote_from is not None
                        and _is_ancestor_branch(t_a, spec.promote_from)
                    )
                )
                if not compatible:
                    errors.append(
                        f"Spec {spec.id} (target_branch={t_b!r}) cannot depend on "
                        f"{dep.id} (target_branch={t_a!r}): incompatible branch lineage"
                    )

            for ma_id in spec.merge_after:
                ma_spec = by_id.get(ma_id)
                if ma_spec is None:
                    errors.append(f"Spec {spec.id} has merge_after unknown Spec {ma_id}")
                    continue
                if ma_spec.status == SpecStatus.CLOSED:
                    if not spec_is_terminal:
                        errors.append(f"Spec {spec.id} has merge_after closed Spec {ma_id}")
                    continue
                if spec_is_terminal:
                    continue
                if (
                    ma_spec.is_promotion
                    and spec.research is None
                    and spec.id not in managed_ids
                    and ma_spec.wait_for_branch_specs
                    and ma_spec.promote_from == spec.target_branch
                    and not ma_spec.archived
                    and ma_spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
                ):
                    errors.append(
                        f"Implicit promotion deadlock: Spec {spec.id} "
                        f"(target_branch={spec.target_branch!r}) cannot merge_after "
                        f"Promotion Spec {ma_spec.id} (promote_from={ma_spec.promote_from!r})"
                    )

            if spec.backport_of is not None and spec.backport_of not in by_id:
                errors.append(
                    f"Spec {spec.id} has backport_of referencing unknown Spec {spec.backport_of}"
                )

        # 5. 3-color DFS cycle detection across combined `depends_on ∪ merge_after`
        # plus implicit promotion edges (`PROMO -> member` for active promotions).
        implicit_promo_edges: dict[str, list[str]] = {}
        active_members_by_branch: dict[str, list[str]] = {}
        for spec in all_specs:
            if (
                not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
                and spec.research is None
                and spec.id not in managed_ids
            ):
                active_members_by_branch.setdefault(spec.target_branch, []).append(spec.id)
        for spec in all_specs:
            if (
                spec.is_promotion
                and spec.wait_for_branch_specs
                and spec.promote_from is not None
                and not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                implicit_promo_edges[spec.id] = sorted(
                    mid
                    for mid in active_members_by_branch.get(spec.promote_from, [])
                    if mid != spec.id
                )

        color: dict[str, int] = {spec_id: 0 for spec_id in by_id}
        stack: list[str] = []

        def _combined_neighbors(node_id: str) -> list[str]:
            node = by_id[node_id]
            seen_nb: set[str] = set()
            ordered: list[str] = []
            for nb in (
                *node.depends_on,
                *node.merge_after,
                *implicit_promo_edges.get(node_id, ()),
            ):
                if nb in by_id and nb not in seen_nb:
                    seen_nb.add(nb)
                    ordered.append(nb)
            return ordered

        def dfs(node_id: str) -> None:
            color[node_id] = 1
            stack.append(node_id)
            for dep_id in _combined_neighbors(node_id):
                dep_state = color[dep_id]
                if dep_state == 1:
                    cycle_start = stack.index(dep_id)
                    cycle_chain = " -> ".join([*stack[cycle_start:], dep_id])
                    errors.append(f"Dependency cycle detected: {cycle_chain}")
                elif dep_state == 0:
                    dfs(dep_id)
            stack.pop()
            color[node_id] = 2

        for spec_id in sorted(by_id):
            if color[spec_id] == 0:
                dfs(spec_id)

        return errors

    def check_spec(self, spec_id: str, *, config: ProjectConfig | None = None) -> list[str]:
        """Return a list of validation issues for `spec_id` (empty list means valid)."""
        with self._lock:
            all_specs = self.list_specs(include_archived=True)
            by_id = {item.id: item for item in all_specs}
            target = spec_id.strip().upper()
            if target not in by_id:
                raise SpecNotFoundError(f"Spec {target!r} not found")

            spec = by_id[target]
            issues: list[str] = []
            if not spec.body_markdown.strip():
                issues.append(f"Spec {spec.id} markdown body cannot be empty")
            if config is not None:
                policy_err = validate_branch_policy_for_spec(config, spec)
                if policy_err is not None:
                    issues.append(policy_err)

            graph_errors = self.validate_dependency_graph(all_specs)
            for err in graph_errors:
                if _exact_spec_id_in_text(spec.id, err):
                    issues.append(err)
            return issues

    def mark_ready(self, spec_id: str, *, config: ProjectConfig | None = None) -> SpecContract:
        """Transition a validated Spec to `review_required` (if unapproved) or `ready`."""
        with self._lock:
            issues = self.check_spec(spec_id, config=config)
            if issues:
                raise SpecValidationError("; ".join(issues))

            spec = self.get_spec(spec_id)
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                raise SpecValidationError(
                    f"Cannot mark terminal Spec {spec.id} (status={spec.status.value}) as ready"
                )
            if spec.status == SpecStatus.ACTIVE:
                raise SpecValidationError(f"Spec {spec.id} already has an active run")

            next_status = (
                SpecStatus.REVIEW_REQUIRED
                if (spec.spec_review and not spec.spec_approved)
                else SpecStatus.READY
            )
            return self.save_spec(spec.model_copy(update={"status": next_status}))

    def approve_spec(self, spec_id: str, *, config: ProjectConfig | None = None) -> SpecContract:
        """Record human spec approval and advance `draft`/`review_required` Spec to `ready`."""
        with self._lock:
            issues = self.check_spec(spec_id, config=config)
            if issues:
                raise SpecValidationError("; ".join(issues))

            spec = self.get_spec(spec_id)
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                raise SpecValidationError(
                    f"Cannot approve terminal Spec {spec.id} (status={spec.status.value})"
                )

            next_status = (
                SpecStatus.READY
                if spec.status in {SpecStatus.DRAFT, SpecStatus.REVIEW_REQUIRED}
                else spec.status
            )
            return self.save_spec(
                spec.model_copy(update={"spec_approved": True, "status": next_status})
            )

    def convert_spec(
        self,
        spec_id: str,
        *,
        to_kind: SpecKind,
        config: ProjectConfig | None = None,
    ) -> tuple[SpecContract, str]:
        """Convert a non-terminal `SPIKE` Spec into a mergeable kind under lock."""
        with self._lock:
            candidate, old_spec_sha = self.prepare_conversion(
                spec_id, to_kind=to_kind, config=config
            )
            return self.save_conversion(candidate), old_spec_sha

    def save_conversion(self, candidate: SpecContract) -> SpecContract:
        """Date the conversion at publication, after any remote handoff invalidation."""
        return self.save_spec(
            candidate.model_copy(update={"spike_converted_at": datetime.now(UTC).isoformat()})
        )

    def prepare_conversion(
        self,
        spec_id: str,
        *,
        to_kind: SpecKind,
        config: ProjectConfig | None = None,
    ) -> tuple[SpecContract, str]:
        """Validate only. Hold locked() through handoff invalidation and save_conversion()."""
        if to_kind == SpecKind.SPIKE:
            raise SpecValidationError(
                "Target conversion kind must be one of: feat, fix, perf, refactor."
            )
        with self._lock:
            all_specs = self.list_specs(include_archived=True)
            by_id = {item.id: item for item in all_specs}
            target = spec_id.strip().upper()
            if target not in by_id:
                raise SpecNotFoundError(f"Spec {target!r} not found under {self.specs_root}")
            spec = by_id[target]
            if spec.archived or spec.status in {SpecStatus.MERGED, SpecStatus.CLOSED}:
                raise SpecValidationError(
                    f"Cannot convert terminal Spec {spec.id} (status={spec.status.value})."
                )
            if spec.status == SpecStatus.ACTIVE:
                raise SpecValidationError(f"Cannot convert active Spec {spec.id}.")
            if spec.kind != SpecKind.SPIKE:
                raise SpecValidationError(
                    f"Spec {spec.id} has kind {spec.kind.value!r}; only 'spike' Specs can be "
                    "converted."
                )
            if spec.research is not None:
                raise SpecValidationError(
                    f"Cannot convert research-enabled SPIKE {spec.id}; use the research "
                    "decision workflow instead."
                )

            old_spec_sha = compute_spec_sha(spec)
            updates: dict[str, Any] = {
                "kind": to_kind,
                "converted_from_spike_sha": old_spec_sha,
            }
            if to_kind == SpecKind.FEAT or spec.spec_review:
                updates["spec_review"] = True
                updates["spec_approved"] = False
                if spec.status != SpecStatus.DRAFT:
                    updates["status"] = SpecStatus.REVIEW_REQUIRED
            elif spec.status == SpecStatus.NEEDS_HUMAN:
                updates["status"] = SpecStatus.READY

            candidate = spec.model_copy(update=updates)
            if config is not None:
                policy_err = validate_branch_policy_for_spec(config, candidate)
                if policy_err is not None:
                    raise SpecValidationError(policy_err)

            candidate_all = [candidate if item.id == spec.id else item for item in all_specs]
            graph_errors = [
                err
                for err in self.validate_dependency_graph(candidate_all)
                if _exact_spec_id_in_text(spec.id, err)
            ]
            if graph_errors:
                raise SpecValidationError("; ".join(graph_errors))

            return candidate, old_spec_sha

    def set_status(self, spec_id: str, status: SpecStatus) -> SpecContract:
        """Update `status` field in frontmatter while preserving all other contract fields."""
        with self._lock:
            spec = self.get_spec(spec_id)
            if spec.status == status:
                return spec
            return self.save_spec(spec.model_copy(update={"status": status}))

    def archive_spec(self, spec_id: str) -> SpecContract:
        """Mark `spec_id` as `merged` and move its actual folder from `active/` to `archive/`."""
        with self._lock:
            self.ensure_dirs()
            spec = self.get_spec(spec_id)
            existing_active = self._find_existing_spec_file(spec.id, archived=False)
            old_dir = (
                existing_active.parent
                if existing_active is not None
                else self._spec_file_for(spec).parent
            )

            archived_spec = spec.model_copy(update={"status": SpecStatus.MERGED, "archived": True})
            existing_archive = self._find_existing_spec_file(spec.id, archived=True)
            dest_file = (
                existing_archive
                if existing_archive is not None
                else self._canonical_spec_file_for(archived_spec)
            )
            dest_dir = dest_file.parent

            if not spec.archived and old_dir.is_dir() and old_dir != dest_dir:
                if dest_dir.is_symlink() or dest_dir.exists():
                    raise SpecValidationError(f"Archive destination already occupied: {dest_dir}")
                shutil.move(str(old_dir), str(dest_dir))

            return self.save_spec(archived_spec)

    def archive_closed_spec(self, spec_id: str) -> SpecContract:
        """Idempotently archive `spec_id` as `CLOSED` (never `MERGED`) under lock."""
        with self._lock:
            self.ensure_dirs()
            spec = self.get_spec(spec_id)
            if spec.status == SpecStatus.MERGED:
                raise SpecValidationError(f"Cannot archive MERGED Spec {spec.id} as CLOSED.")
            if spec.archived and spec.status == SpecStatus.CLOSED:
                return spec

            existing_active = self._find_existing_spec_file(spec.id, archived=False)
            old_dir = (
                existing_active.parent
                if existing_active is not None
                else self._spec_file_for(spec).parent
            )

            closed_spec = spec.model_copy(update={"status": SpecStatus.CLOSED, "archived": True})
            existing_archive = self._find_existing_spec_file(spec.id, archived=True)
            dest_file = (
                existing_archive
                if existing_archive is not None
                else self._canonical_spec_file_for(closed_spec)
            )
            dest_dir = dest_file.parent

            if not spec.archived and old_dir.is_dir() and old_dir != dest_dir:
                if dest_dir.is_symlink():
                    raise SpecValidationError(
                        f"Archive destination is a forbidden symlink: {dest_dir}"
                    )
                if dest_dir.exists():
                    raise SpecValidationError(f"Archive destination already occupied: {dest_dir}")
                shutil.move(str(old_dir), str(dest_dir))

            return self.save_spec(closed_spec)
