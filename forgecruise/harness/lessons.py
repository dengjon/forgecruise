"""Git-persisted engineering lessons store, candidate distiller, and Reviewer-isolated injector."""

from __future__ import annotations

import re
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
from forgecruise.workspace import match_repo_path_rule

LES_ID_RE = re.compile(r"^LES-(\d+)$")


class LessonNotFoundError(KeyError):
    """Raised when a requested Lesson ID (`LES-NNN`) is not found in `specs/lessons/`."""


class LessonValidationError(ValueError):
    """Raised when a lesson YAML file fails schema validation."""


class FilesystemLessonStore:
    """Manage Git-tracked `<LES-ID>.yaml` records under `specs/lessons/`."""

    def __init__(self, lessons_dir: Path) -> None:
        self.lessons_dir = lessons_dir

    def ensure_dir(self) -> None:
        """Ensure `specs/lessons/` directory exists."""
        self.lessons_dir.mkdir(parents=True, exist_ok=True)

    def list_lessons(self, *, status: LessonStatus | None = None) -> list[Lesson]:
        """Load and validate all `*.yaml` lessons sorted by ID."""
        if not self.lessons_dir.is_dir():
            return []
        lessons: list[Lesson] = []
        for path in sorted(self.lessons_dir.glob("*.yaml"), key=lambda p: p.name):
            try:
                raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                raise LessonValidationError(f"Invalid YAML in {path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise LessonValidationError(f"Expected YAML mapping in {path}")
            try:
                lesson = Lesson.model_validate(raw)
            except ValidationError as exc:
                raise LessonValidationError(f"Invalid Lesson schema in {path}: {exc}") from exc
            if status is None or lesson.status == status:
                lessons.append(lesson)
        return sorted(lessons, key=lambda item: item.id)

    def get_lesson(self, lesson_id: str) -> Lesson:
        """Fetch a single `Lesson` by ID or raise `LessonNotFoundError`."""
        target = lesson_id.strip().upper()
        for lesson in self.list_lessons():
            if lesson.id == target:
                return lesson
        raise LessonNotFoundError(f"Lesson {target!r} not found in {self.lessons_dir}")

    def next_lesson_id(self) -> str:
        """Return next sequential lesson ID (`LES-001`, `LES-002`, ...)."""
        max_num = 0
        for lesson in self.list_lessons():
            match = LES_ID_RE.match(lesson.id)
            if match:
                max_num = max(max_num, int(match.group(1)))
        return f"LES-{max_num + 1:03d}"

    def save_lesson(self, lesson: Lesson) -> Lesson:
        """Write `lesson` as clean deterministic YAML under `specs/lessons/<ID>.yaml`."""
        self.ensure_dir()
        path = self.lessons_dir / f"{lesson.id}.yaml"
        payload = lesson.model_dump(mode="json")
        rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        path.write_text(rendered, encoding="utf-8")
        return lesson

    def set_status(self, lesson_id: str, status: LessonStatus) -> Lesson:
        """Transition `lesson_id` to `active`, `archived`, or `candidate`."""
        lesson = self.get_lesson(lesson_id)
        updated = lesson.model_copy(update={"status": status})
        return self.save_lesson(updated)

    def distill_from_run(self, run_detail: RunDetail, spec: SpecContract) -> Lesson:
        """Deterministically distill a `candidate` Lesson from an Auto-Fix or failed Run."""
        for existing in self.list_lessons():
            if existing.source_run_id == run_detail.id:
                return existing

        blocking = [f for f in run_detail.findings if f.severity.blocks_merge]
        failed_verify = [
            step
            for step in run_detail.steps
            if step.kind == StepKind.VERIFY and step.status == StepStatus.FAILED
        ]

        if run_detail.changed_files:
            top_dirs: list[str] = []
            for rel in run_detail.changed_files:
                parts = Path(rel).parts
                glob = f"{parts[0]}/**" if len(parts) > 1 else rel
                if glob not in top_dirs:
                    top_dirs.append(glob)
            path_globs = top_dirs[:3]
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
                vstep.output_excerpt.splitlines()[0][:140]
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
            id=self.next_lesson_id(),
            title=title[:140],
            status=LessonStatus.CANDIDATE,
            applies_to_kinds=[spec.kind],
            path_globs=path_globs,
            cue=cue,
            guidance=guidance,
            counterexample=counterexample,
            source_run_id=run_detail.id,
            created_at=utc_now_iso(),
        )
        return self.save_lesson(lesson)


def _path_scope_matches(allowed_paths: list[str], lesson_globs: list[str]) -> bool:
    if not allowed_paths or "**" in lesson_globs:
        return True
    for allowed in allowed_paths:
        clean = allowed.strip().rstrip("/")
        probe_file = f"{clean}/_probe.py"
        for glob in lesson_globs:
            clean_glob = glob.strip()
            if (
                match_repo_path_rule(clean, clean_glob)
                or match_repo_path_rule(probe_file, clean_glob)
                or match_repo_path_rule(clean_glob.rstrip("/*"), allowed)
            ):
                return True
    return False


class LessonInjector:
    """Selects scoped `active` lessons exclusively for Coding and Auto-Fix runs."""

    def __init__(self, lesson_store: FilesystemLessonStore) -> None:
        self.lesson_store = lesson_store

    def select_for_coding(self, spec: SpecContract) -> list[Lesson]:
        """Return matching `active` lessons for `spec` (skips `candidate` and `archived`)."""
        active_lessons = self.lesson_store.list_lessons(status=LessonStatus.ACTIVE)
        selected: list[Lesson] = []
        for lesson in active_lessons:
            if spec.kind not in lesson.applies_to_kinds:
                continue
            if not _path_scope_matches(spec.allowed_paths, lesson.path_globs):
                continue
            selected.append(lesson)
        return selected
