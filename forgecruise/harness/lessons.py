"""Git-persisted engineering lessons store, candidate distiller, and Reviewer-isolated injector."""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from forgecruise.models import (
    Lesson,
    LessonStatus,
    RunDetail,
    SpecContract,
    StepKind,
    StepStatus,
    utc_now_iso,
)
from forgecruise.projections import redact_text
from forgecruise.workspace import match_repo_path_rule, paths_may_overlap

logger = logging.getLogger(__name__)

LES_ID_RE = re.compile(r"^LES-(\d+)$")
LES_FILENAME_RE = re.compile(r"^LES-(\d+)\.yaml$", re.IGNORECASE)


class LessonNotFoundError(KeyError):
    """Raised when a requested Lesson ID (`LES-NNN`) is not found in `specs/lessons/`."""


class LessonValidationError(ValueError):
    """Raised when a lesson YAML file fails schema validation."""


def _atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text via a sibling temp file + `os.replace`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{secrets.token_hex(6)}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _parent_dir_glob(rel_path: str) -> str:
    """Convert a changed repo-relative file path to an exact parent-directory glob."""
    clean = rel_path.strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    clean = clean.lstrip("/")
    if not clean:
        return "**"
    parent = Path(clean).parent.as_posix()
    if parent and parent != ".":
        return f"{parent}/**"
    return clean


class FilesystemLessonStore:
    """Manage Git-tracked `<LES-ID>.yaml` records under `specs/lessons/`."""

    def __init__(self, lessons_dir: Path) -> None:
        self.lessons_dir = lessons_dir
        self._lock = threading.RLock()

    def ensure_dir(self) -> None:
        """Ensure `specs/lessons/` directory exists."""
        self.lessons_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _load_lesson_file(path: Path) -> Lesson:
        try:
            raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
            raise LessonValidationError(f"Invalid YAML in {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise LessonValidationError(f"Expected YAML mapping in {path}")
        try:
            return Lesson.model_validate(raw)
        except ValidationError as exc:
            raise LessonValidationError(f"Invalid Lesson schema in {path}: {exc}") from exc

    def list_lessons_with_errors(
        self,
        *,
        status: LessonStatus | None = None,
    ) -> tuple[list[Lesson], list[str]]:
        """Load valid `*.yaml` lessons sorted by ID while isolating corrupt files."""
        with self._lock:
            if not self.lessons_dir.is_dir():
                return [], []
            lessons: list[Lesson] = []
            errors: list[str] = []
            for path in sorted(self.lessons_dir.glob("*.yaml"), key=lambda p: p.name):
                try:
                    lesson = self._load_lesson_file(path)
                except LessonValidationError as exc:
                    msg = str(exc)
                    logger.warning("Skipping invalid lesson file %s: %s", path, msg)
                    errors.append(msg)
                    continue
                if status is None or lesson.status == status:
                    lessons.append(lesson)
            return sorted(lessons, key=lambda item: item.id), errors

    def list_lessons(
        self,
        *,
        status: LessonStatus | None = None,
        strict: bool = False,
    ) -> list[Lesson]:
        """Load valid `*.yaml` lessons sorted by ID (isolating corrupt files unless `strict`)."""
        lessons, errors = self.list_lessons_with_errors(status=status)
        if strict and errors:
            raise LessonValidationError("; ".join(errors))
        return lessons

    def get_lesson(self, lesson_id: str) -> Lesson:
        """Fetch a single `Lesson` by ID or raise `LessonNotFoundError`/`LessonValidationError`."""
        target = lesson_id.strip().upper()
        with self._lock:
            direct_path = self.lessons_dir / f"{target}.yaml"
            if direct_path.is_file():
                lesson = self._load_lesson_file(direct_path)
                if lesson.id == target:
                    return lesson
            for lesson in self.list_lessons(strict=False):
                if lesson.id == target:
                    return lesson
        raise LessonNotFoundError(f"Lesson {target!r} not found in {self.lessons_dir}")

    def _next_lesson_id_locked(self) -> str:
        """Compute next sequential lesson ID (`LES-001`, ...) scanning valid lessons & filenames."""
        max_num = 0
        if self.lessons_dir.is_dir():
            for path in self.lessons_dir.glob("*.yaml"):
                fname_match = LES_FILENAME_RE.match(path.name)
                if fname_match:
                    max_num = max(max_num, int(fname_match.group(1)))
        for lesson in self.list_lessons(strict=False):
            match = LES_ID_RE.match(lesson.id)
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"LES-{max_num + 1:03d}"

    def next_lesson_id(self) -> str:
        """Return next sequential lesson ID (`LES-001`, `LES-002`, ...)."""
        with self._lock:
            return self._next_lesson_id_locked()

    def _save_lesson_locked(self, lesson: Lesson) -> Lesson:
        self.ensure_dir()
        path = self.lessons_dir / f"{lesson.id}.yaml"
        # Never persist response-layer `project_id` into Git-tracked YAML files.
        payload = lesson.model_dump(mode="json", exclude={"project_id"})
        rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        _atomic_write_text(path, rendered)
        return lesson.model_copy(update={"project_id": None})

    def save_lesson(self, lesson: Lesson) -> Lesson:
        """Atomically write `lesson` as clean deterministic YAML under `specs/lessons/<ID>.yaml`."""
        with self._lock:
            return self._save_lesson_locked(lesson)

    def set_status(self, lesson_id: str, status: LessonStatus) -> Lesson:
        """Transition `lesson_id` to `active`, `archived`, or `candidate` atomically."""
        with self._lock:
            lesson = self.get_lesson(lesson_id)
            updated = lesson.model_copy(update={"status": status})
            return self._save_lesson_locked(updated)

    def distill_from_run(self, run_detail: RunDetail, spec: SpecContract) -> Lesson:
        """Deterministically distill a `candidate` Lesson from an Auto-Fix or failed Run.

        Holds the store lock across idempotency lookup, `next_lesson_id()`, and atomic save so
        concurrent distills never collide on IDs.
        """
        with self._lock:
            for existing in self.list_lessons(strict=False):
                if existing.source_run_id == run_detail.id:
                    return existing

            blocking = [f for f in run_detail.findings if f.severity.blocks_merge]
            failed_verify = [
                step
                for step in run_detail.steps
                if step.kind == StepKind.VERIFY and step.status == StepStatus.FAILED
            ]

            if run_detail.changed_files:
                parent_globs: list[str] = []
                for rel in run_detail.changed_files:
                    glob = _parent_dir_glob(rel)
                    if glob not in parent_globs:
                        parent_globs.append(glob)
                path_globs = parent_globs[:3] or ["**"]
            elif spec.allowed_paths:
                path_globs = [
                    f"{p.rstrip('/')}/**" if not any(c in p for c in "*?.") else p
                    for p in spec.allowed_paths[:3]
                ]
            else:
                path_globs = ["**"]

            if blocking:
                primary = blocking[0]
                title = f"Prevent {primary.category} regression: {primary.title}"
                cue = f"Modifying {', '.join(path_globs)} for {spec.kind.value} tasks"
                guidance = (
                    primary.detail
                    or f"Address '{primary.title}' upfront before opening the Pull Request."
                )
                counterexample = (
                    f"Run {run_detail.id} ({spec.id}) triggered {primary.severity.value} "
                    f"review finding: {primary.title}."
                )
            elif failed_verify:
                vstep = failed_verify[0]
                title = f"Verify contract command passes before submission ({spec.kind.value})"
                cue = f"Editing {', '.join(path_globs)}"
                guidance = (
                    f"Ensure local changes satisfy verification ({vstep.summary}) on initial pass."
                )
                excerpt_line = (
                    redact_text(vstep.output_excerpt).splitlines()[0][:140]
                    if vstep.output_excerpt
                    else vstep.summary
                )
                counterexample = f"Run {run_detail.id} failed verification: {excerpt_line}"
            else:
                title = f"Preserve path and contract discipline on {spec.kind.value} changes"
                cue = f"Working within {', '.join(path_globs)}"
                guidance = run_detail.status_reason or f"Follow {spec.id} boundaries strictly."
                counterexample = f"Run {run_detail.id} required intervention on {spec.id}."

            lesson = Lesson(
                id=self._next_lesson_id_locked(),
                title=redact_text(title)[:140],
                status=LessonStatus.CANDIDATE,
                applies_to_kinds=[spec.kind],
                path_globs=path_globs,
                cue=redact_text(cue),
                guidance=redact_text(guidance),
                counterexample=redact_text(counterexample),
                source_run_id=run_detail.id,
                created_at=utc_now_iso(),
            )
            return self._save_lesson_locked(lesson)


def _matches_path_rule(rel_path: str, rule: str) -> bool:
    """Exact repo-relative path matching wrapper around `match_repo_path_rule`."""
    return match_repo_path_rule(rel_path, rule)


def _path_scope_matches(
    allowed_paths: list[str],
    lesson_globs: list[str],
    *,
    changed_files: list[str] | None = None,
) -> bool:
    """Match a lesson's `path_globs` against concrete `changed_files` or `allowed_paths`.

    - When concrete `changed_files` are supplied, performs exact per-file matching via
      `_matches_path_rule(file_path, glob)`.
    - When only Spec-level `allowed_paths` (directories/globs) are available, delegates to
      conservative `paths_may_overlap(allowed_paths, lesson_globs)`.
      Note: `paths_may_overlap()` intentionally treats recursive `**` globs conservatively
      (for instance, `**/*.ts` conservatively overlaps any directory prefix such as `web/src/`
      that could contain `.ts` files, while disjoint directory roots such as `forgecruise/` vs
      `web/**/*.ts` return False).
    """
    clean_globs = [g.strip() for g in lesson_globs if g.strip()]
    if not clean_globs:
        return False
    if "**" in clean_globs:
        return True
    if changed_files:
        clean_files = [f.strip() for f in changed_files if f.strip()]
        if clean_files:
            return any(
                _matches_path_rule(rel_path, glob)
                for rel_path in clean_files
                for glob in clean_globs
            )
    if not allowed_paths:
        return True
    return paths_may_overlap(allowed_paths, clean_globs)


class LessonInjector:
    """Selects scoped `active` lessons exclusively for Coding and Auto-Fix runs."""

    def __init__(self, lesson_store: FilesystemLessonStore) -> None:
        self.lesson_store = lesson_store

    def select_for_coding(
        self,
        spec: SpecContract,
        *,
        changed_files: list[str] | None = None,
    ) -> list[Lesson]:
        """Return matching `active` lessons for `spec` (skips `candidate`, `archived`, corrupt)."""
        active_lessons = self.lesson_store.list_lessons(status=LessonStatus.ACTIVE, strict=False)
        selected: list[Lesson] = []
        for lesson in active_lessons:
            if spec.kind not in lesson.applies_to_kinds:
                continue
            if not _path_scope_matches(
                spec.allowed_paths,
                lesson.path_globs,
                changed_files=changed_files,
            ):
                continue
            selected.append(lesson)
        return selected
