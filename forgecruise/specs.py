"""Unified Markdown + YAML Spec parser, validator, and filesystem store."""

from __future__ import annotations

import os
import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from pydantic import ValidationError

from forgecruise.config import SpecIdStrategy
from forgecruise.models import (
    BaseSyncStrategy,
    DispatchMode,
    MergeStrategy,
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
    "slugify",
]


class SpecValidationError(ValueError):
    """Raised when a Spec file has invalid frontmatter, markdown body, or dependency edges."""


class SpecNotFoundError(KeyError):
    """Raised when a requested Spec ID does not exist in active or archived storage."""


def slugify(text: str) -> str:
    """Convert arbitrary text into a clean lowercase kebab-case slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    if not cleaned:
        raise SpecValidationError(f"Cannot derive a non-empty slug from {text!r}")
    return cleaned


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


def parse_spec_markdown(
    raw: str,
    *,
    slug: str = "",
    file_path: str = "",
    archived: bool = False,
) -> SpecContract:
    """Parse a Markdown document with YAML frontmatter into a validated `SpecContract`."""
    normalized = raw.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise SpecValidationError(
            f"Spec file {file_path or '<memory>'} must start with YAML frontmatter delimiter '---'"
        )

    closing_idx = normalized.find("\n---\n", 4)
    if closing_idx == -1:
        if normalized.endswith("\n---"):
            yaml_block = normalized[4:-4]
            body = ""
        else:
            msg = f"Spec file {file_path or '<memory>'} lacks closing frontmatter delimiter '---'"
            raise SpecValidationError(msg)
    else:
        yaml_block = normalized[4:closing_idx]
        body = normalized[closing_idx + 5 :].lstrip("\n")

    try:
        loaded: Any = yaml.safe_load(yaml_block)
    except yaml.YAMLError as exc:
        raise SpecValidationError(
            f"Invalid YAML frontmatter in {file_path or '<memory>'}: {exc}"
        ) from exc

    if not isinstance(loaded, dict):
        raise SpecValidationError(
            f"Frontmatter in {file_path or '<memory>'} must be a YAML mapping"
        )

    payload: dict[str, Any] = dict(loaded)
    payload["slug"] = slug
    payload["body_markdown"] = body.rstrip() + ("\n" if body.strip() else "")
    payload["file_path"] = file_path
    payload["archived"] = archived

    try:
        return SpecContract.model_validate(payload)
    except ValidationError as exc:
        raise SpecValidationError(
            f"Spec validation failed for {file_path or '<memory>'}: {exc}"
        ) from exc


def _derive_spec_scope(owner: str | None) -> str:
    """Derive a valid `[A-Z0-9]{2,8}` scope token from `owner` initials/handle or UTC `YYMM`."""
    if owner and owner.strip():
        tokens: list[str] = [str(tok) for tok in re.findall(r"[A-Za-z0-9]+", owner.strip()) if tok]
        if len(tokens) >= 2:
            initials = "".join(tok[0] for tok in tokens).upper()[:8]
            if len(initials) >= 2:
                return initials
        elif len(tokens) == 1:
            single = tokens[0].upper()[:8]
            if len(single) >= 2:
                return single
    return datetime.now(UTC).strftime("%y%m")


def render_spec_markdown(spec: SpecContract) -> str:
    """Render a `SpecContract` back into deterministic YAML frontmatter + Markdown."""
    frontmatter_dict = spec.to_frontmatter().model_dump(mode="json")
    if frontmatter_dict.get("base_branch") is None:
        frontmatter_dict.pop("base_branch", None)
    if frontmatter_dict.get("promote_from") is None:
        frontmatter_dict.pop("promote_from", None)
    if frontmatter_dict.get("wait_for_branch_specs", True) is True:
        frontmatter_dict.pop("wait_for_branch_specs", None)
    if frontmatter_dict.get("merge_strategy") is None:
        frontmatter_dict.pop("merge_strategy", None)
    if frontmatter_dict.get("integration_review", True) is True:
        frontmatter_dict.pop("integration_review", None)
    if frontmatter_dict.get("base_sync_strategy") == BaseSyncStrategy.TRIAL_MERGE.value:
        frontmatter_dict.pop("base_sync_strategy", None)
    if not frontmatter_dict.get("spec_approved"):
        frontmatter_dict.pop("spec_approved", None)
    if frontmatter_dict.get("owner") is None:
        frontmatter_dict.pop("owner", None)
    if not frontmatter_dict.get("reviewers"):
        frontmatter_dict.pop("reviewers", None)
    if frontmatter_dict.get("dispatch_mode") == DispatchMode.ANY.value:
        frontmatter_dict.pop("dispatch_mode", None)
    if frontmatter_dict.get("coding_timeout_sec") is None:
        frontmatter_dict.pop("coding_timeout_sec", None)
    if frontmatter_dict.get("review_timeout_sec") is None:
        frontmatter_dict.pop("review_timeout_sec", None)
    if frontmatter_dict.get("max_coding_continuations") is None:
        frontmatter_dict.pop("max_coding_continuations", None)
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


class FilesystemSpecStore:
    """Git-native Spec store backed by `specs/active/` and `specs/archive/`."""

    def __init__(self, specs_root: Path, *, repo_root: Path | None = None) -> None:
        self.specs_root = specs_root
        self.repo_root = repo_root or specs_root.parent
        self.active_dir = self.specs_root / "active"
        self.archive_dir = self.specs_root / "archive"
        self.lessons_dir = self.specs_root / "lessons"
        self._lock = threading.RLock()

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Acquire the store's reentrant lock for compound read/sync operations."""
        with self._lock:
            yield

    def ensure_dirs(self) -> None:
        """Ensure `active/`, `archive/`, and `lessons/` subdirectories exist."""
        with self._lock:
            self.active_dir.mkdir(parents=True, exist_ok=True)
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            self.lessons_dir.mkdir(parents=True, exist_ok=True)

    def _rel_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.repo_root).as_posix()
        except ValueError:
            return path.as_posix()

    def _scan_bucket(self, bucket_dir: Path, *, archived: bool) -> list[SpecContract]:
        if not bucket_dir.is_dir():
            return []
        found: list[SpecContract] = []
        for entry in sorted(bucket_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            spec_file = entry / "spec.md"
            if not spec_file.is_file():
                continue
            raw = spec_file.read_text(encoding="utf-8")
            spec = parse_spec_markdown(
                raw,
                file_path=self._rel_path(spec_file),
                archived=archived,
            )
            prefix = f"{spec.id}-"
            if entry.name == spec.id:
                derived_slug = slugify(spec.title)
            elif entry.name.startswith(prefix):
                derived_slug = entry.name[len(prefix) :]
            else:
                raise SpecValidationError(
                    f"Directory {entry.name!r} does not match Spec ID {spec.id!r}"
                )
            found.append(spec.model_copy(update={"slug": derived_slug}))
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
        prefix_override: str | None = None,
    ) -> str:
        prefix = prefix_override.upper() if prefix_override else kind.value.upper()
        if strategy == SpecIdStrategy.SCOPED:
            prefix = f"{prefix}-{_derive_spec_scope(owner)}"
        max_num = 0
        pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
        for spec in self.list_specs(include_archived=True):
            match = pattern.match(spec.id)
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"{prefix}-{max_num + 1:03d}"

    def _spec_file_for(self, spec: SpecContract) -> Path:
        bucket = self.archive_dir if spec.archived else self.active_dir
        slug_part = spec.slug or slugify(spec.title)
        return bucket / f"{spec.id}-{slug_part}" / "spec.md"

    def resolve_spec_path(self, spec: SpecContract) -> Path:
        """Return the absolute filesystem path for `spec.md`."""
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
        owner: str | None = None,
        reviewers: list[str] | None = None,
        dispatch_mode: DispatchMode | str = DispatchMode.ANY,
        depends_on: list[str] | None = None,
        spec_review: bool | None = None,
        allowed_paths: list[str] | None = None,
        authorized_protected_paths: list[str] | None = None,
        verify_cmd: str | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        max_coding_continuations: int | None = None,
        body_markdown: str | None = None,
    ) -> SpecContract:
        """Create and persist a new draft Spec contract under `specs/active/`."""
        self.ensure_dirs()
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

        resolved_id = (
            spec_id.strip().upper()
            if spec_id
            else self._next_spec_id(
                kind,
                strategy=resolved_strategy,
                owner=owner,
                prefix_override="PROMOTE" if clean_promote_from else None,
            )
        )
        existing_ids = {item.id for item in self.list_specs(include_archived=True)}
        if resolved_id in existing_ids:
            raise SpecValidationError(f"Spec ID {resolved_id} already exists")

        resolved_title = (
            title.strip() if title and title.strip() else clean_slug.replace("-", " ").capitalize()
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
                spec_review=resolved_review,
                spec_approved=False,
                allowed_paths=allowed_paths or [],
                authorized_protected_paths=authorized_protected_paths or [],
                verify_cmd=verify_cmd,
                owner=owner,
                reviewers=reviewers or [],
                dispatch_mode=resolved_dispatch_mode,
                coding_timeout_sec=coding_timeout_sec,
                review_timeout_sec=review_timeout_sec,
                max_coding_continuations=max_coding_continuations,
                body_markdown=body_markdown
                if body_markdown is not None
                else default_spec_body(resolved_title),
                archived=False,
            )
        except ValidationError as exc:
            raise SpecValidationError(f"Spec validation failed for {resolved_id}: {exc}") from exc
        return self.save_spec(spec)

    def save_spec(self, spec: SpecContract) -> SpecContract:
        """Atomically write `spec` to its canonical `spec.md` file path."""
        with self._lock:
            self.ensure_dirs()
            clean_slug = spec.slug or slugify(spec.title)
            updated = spec.model_copy(update={"slug": clean_slug})
            dest_file = self._spec_file_for(updated)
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
                    f"Cannot retarget Promotion Spec {spec.id} (promote_from={spec.promote_from!r})"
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
                raise SpecValidationError(f"Spec validation failed for {spec.id}: {exc}") from exc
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
        owner: str | None = None,
        reviewers: list[str] | None = None,
        dispatch_mode: DispatchMode | str = DispatchMode.ANY,
        spec_review: bool | None = None,
        spec_id_strategy: SpecIdStrategy | str = SpecIdStrategy.SEQUENTIAL,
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

        existing_specs = self.list_specs(include_archived=True)
        if depends_on is None:
            resolved_depends_on = sorted(
                item.id
                for item in existing_specs
                if item.target_branch == clean_promote_from and item.status != SpecStatus.CLOSED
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
                f"- In scope: Consolidate and verify changes merged into `{clean_promote_from}`.\n"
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
            owner=owner,
            reviewers=reviewers,
            dispatch_mode=dispatch_mode,
            depends_on=resolved_depends_on,
            spec_review=spec_review,
            verify_cmd=verify_cmd,
            body_markdown=resolved_body,
        )
        graph_errors = self.validate_dependency_graph()
        if graph_errors:
            shutil.rmtree(self._spec_file_for(created).parent, ignore_errors=True)
            raise SpecValidationError("; ".join(graph_errors))
        return created

    def validate_dependency_graph(self, specs: list[SpecContract] | None = None) -> list[str]:
        """Validate `depends_on` references, branch lineage, promotions, and dependency cycles."""
        all_specs = specs if specs is not None else self.list_specs(include_archived=True)
        by_id = {spec.id: spec for spec in all_specs}
        errors: list[str] = []

        # 1. Derive parent_of(branch) and reject conflicting base_branch declarations
        explicit_bases: dict[str, list[tuple[str, str]]] = {}
        parent_of: dict[str, str] = {}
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

        # Prefer active (non-archived, non-merged) Promotion Specs before historical archived ones
        for spec in all_specs:
            if (
                spec.is_promotion
                and spec.promote_from is not None
                and not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                parent_of.setdefault(spec.promote_from, spec.target_branch)

        for spec in all_specs:
            if spec.status == SpecStatus.CLOSED:
                continue
            if spec.is_promotion and spec.promote_from is not None:
                parent_of.setdefault(spec.promote_from, spec.target_branch)

        # 2. Reject duplicate active (non-merged, non-closed) Promotion Specs for same branch pair
        active_promotions: dict[tuple[str, str], list[str]] = {}
        for spec in all_specs:
            if (
                spec.is_promotion
                and spec.promote_from is not None
                and not spec.archived
                and spec.status not in {SpecStatus.MERGED, SpecStatus.CLOSED}
            ):
                key = (spec.promote_from, spec.target_branch)
                active_promotions.setdefault(key, []).append(spec.id)

        for (src, dst), promo_ids in sorted(active_promotions.items()):
            if len(promo_ids) > 1:
                errors.append(
                    f"Duplicate active Promotion Specs for {src!r} -> {dst!r}: "
                    f"{', '.join(sorted(promo_ids))}"
                )

        # 3. Validate depends_on existence, closed targets, and branch compatibility
        for spec in all_specs:
            for dep_id in spec.depends_on:
                dep = by_id.get(dep_id)
                if dep is None:
                    errors.append(f"Spec {spec.id} depends on unknown Spec {dep_id}")
                elif dep.status == SpecStatus.CLOSED and spec.status not in {
                    SpecStatus.CLOSED,
                    SpecStatus.MERGED,
                }:
                    errors.append(f"Spec {spec.id} depends on closed Spec {dep_id}")
                elif spec.status != SpecStatus.CLOSED:
                    t_a = dep.target_branch
                    t_b = spec.target_branch
                    compatible = (
                        t_a == t_b
                        or parent_of.get(t_b) == t_a
                        or (spec.is_promotion and spec.promote_from == t_a)
                    )
                    if not compatible:
                        errors.append(
                            f"Spec {spec.id} (target_branch={t_b!r}) cannot depend on "
                            f"{dep.id} (target_branch={t_a!r}): incompatible branch lineage"
                        )

        # 4. 3-color DFS cycle detection: 0=unvisited, 1=visiting, 2=visited
        color: dict[str, int] = {spec_id: 0 for spec_id in by_id}
        stack: list[str] = []

        def dfs(node_id: str) -> None:
            color[node_id] = 1
            stack.append(node_id)
            for dep_id in by_id[node_id].depends_on:
                if dep_id not in by_id:
                    continue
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

    def check_spec(self, spec_id: str) -> list[str]:
        """Return a list of validation issues for `spec_id` (empty list means valid)."""
        all_specs = self.list_specs(include_archived=True)
        by_id = {item.id: item for item in all_specs}
        target = spec_id.strip().upper()
        if target not in by_id:
            raise SpecNotFoundError(f"Spec {target!r} not found")

        spec = by_id[target]
        issues: list[str] = []
        if not spec.body_markdown.strip():
            issues.append(f"Spec {spec.id} markdown body cannot be empty")

        graph_errors = self.validate_dependency_graph(all_specs)
        for err in graph_errors:
            if spec.id in err or "Dependency cycle" in err:
                issues.append(err)
        return issues

    def mark_ready(self, spec_id: str) -> SpecContract:
        """Transition a validated Spec to `review_required` (if unapproved) or `ready`."""
        issues = self.check_spec(spec_id)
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

    def approve_spec(self, spec_id: str) -> SpecContract:
        """Record human spec approval and advance `draft`/`review_required` Spec to `ready`."""
        issues = self.check_spec(spec_id)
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

    def set_status(self, spec_id: str, status: SpecStatus) -> SpecContract:
        """Update `status` field in frontmatter while preserving all other contract fields."""
        with self._lock:
            spec = self.get_spec(spec_id)
            if spec.status == status:
                return spec
            return self.save_spec(spec.model_copy(update={"status": status}))

    def archive_spec(self, spec_id: str) -> SpecContract:
        """Mark `spec_id` as `merged` and move its folder from `active/` to `archive/`."""
        with self._lock:
            self.ensure_dirs()
            spec = self.get_spec(spec_id)
            old_file = self._spec_file_for(spec)
            old_dir = old_file.parent

            archived_spec = spec.model_copy(update={"status": SpecStatus.MERGED, "archived": True})
            dest_file = self._spec_file_for(archived_spec)
            dest_dir = dest_file.parent

            if not spec.archived and old_dir.is_dir() and old_dir != dest_dir:
                if dest_dir.exists():
                    shutil.rmtree(dest_dir)
                dest_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_dir), str(dest_dir))

            return self.save_spec(archived_spec)
