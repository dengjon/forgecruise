"""Git-persisted engineering lessons store, budgeted injector, and crash-safe lifecycle engine."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from forgecruise._safe_files import (
    MAX_NOFOLLOW_JSON_BYTES,
    atomic_write_bytes_nofollow,
    fsync_dir,
    read_bytes_nofollow,
    read_json_nofollow,
    validate_state_file_target,
)
from forgecruise.config import LessonPolicyConfig
from forgecruise.models import (
    LESSON_ID_PATTERN,
    FindingDisposition,
    Lesson,
    LessonPriority,
    LessonStatus,
    NeedsHumanGate,
    RunDetail,
    SpecContract,
    StepKind,
    StepStatus,
    is_anchored_non_global_glob,
    utc_now_iso,
)
from forgecruise.projections import parse_iso_utc, redact_text
from forgecruise.workspace import match_repo_path_rule, paths_may_overlap

logger = logging.getLogger(__name__)

LES_ID_RE = re.compile(r"^LES-(\d+)$")
LES_FILENAME_RE = re.compile(r"^LES-(\d+)\.yaml$", re.IGNORECASE)
LESSONS_PROMPT_SECTION_HEADER = "## Active Engineering Lessons"
SUPERSEDE_JOURNAL_FILENAME = ".supersede-tx.json"
MAX_DISTILL_CHANGE_CONTEXT_CHARS = 600

_PRIORITY_RANK: dict[LessonPriority, int] = {
    LessonPriority.CORE: 0,
    LessonPriority.NORMAL: 1,
    LessonPriority.LOW: 2,
}

_OPTIONAL_NEW_LESSON_DEFAULTS: dict[str, Any] = {
    "priority": LessonPriority.NORMAL.value,
    "target_categories": [],
    "target_cluster_keys": [],
    "proposed_replaces": [],
    "superseded_by": None,
    "promotion_target": None,
    "updated_at": None,
    "deprecated_at": None,
    "last_validated_at": None,
    "review_after_days": None,
    "provenance_spec_id": None,
    "provenance_audit_sha": None,
    "applicability_condition": None,
}

_STEP_KIND_CIRCUIT_BREAKER_KEY: dict[StepKind, str] = {
    StepKind.VERIFY: "gate:circuit_breaker:verify",
    StepKind.REVIEW: "gate:circuit_breaker:review",
    StepKind.MERGE: "gate:circuit_breaker:merge",
    StepKind.CODING: "gate:circuit_breaker:coding",
    StepKind.AUTOFIX: "gate:circuit_breaker:autofix",
    StepKind.PATH_CHECK: "gate:circuit_breaker:path_check",
    StepKind.PR_SYNC: "gate:circuit_breaker:pr_sync",
    StepKind.RECOVERY: "gate:circuit_breaker:recovery",
}


class LessonNotFoundError(KeyError):
    """Raised when a requested Lesson ID (`LES-NNN`) is not found in `specs/lessons/`."""


class LessonValidationError(ValueError):
    """Raised when a lesson YAML file, ID, path, or lifecycle transition fails validation."""


def validate_lesson_id(lesson_id: str) -> str:
    """Validate and normalize a canonical Lesson ID (`^LES-\\d{3,}$`)."""
    cleaned = lesson_id.strip().upper()
    if not LESSON_ID_PATTERN.fullmatch(cleaned):
        raise LessonValidationError(
            f"Invalid Lesson ID {lesson_id!r}; expected format 'LES-NNN' (e.g. 'LES-001')."
        )
    return cleaned


def render_lesson_prompt_block(lesson: Lesson) -> str:
    """Render one Lesson in the single canonical Coding / Auto-Fix prompt format."""
    lines = [
        f"### {lesson.id}: {lesson.title}",
        f"- Cue: {lesson.cue}",
        f"- Guidance: {lesson.guidance}",
    ]
    if lesson.applicability_condition:
        lines.append(f"- Applicability: {lesson.applicability_condition}")
    if lesson.counterexample:
        lines.append(f"- Counterexample to avoid: {lesson.counterexample}")
    return "\n".join(lines)


def render_lessons_prompt_section(lessons: Sequence[Lesson]) -> str:
    """Render the full `## Active Engineering Lessons` prompt section verbatim."""
    if not lessons:
        return ""
    blocks = [render_lesson_prompt_block(lesson) for lesson in lessons]
    return "\n".join([LESSONS_PROMPT_SECTION_HEADER, *blocks])


def select_lessons_within_budget(
    lessons: Sequence[Lesson],
    *,
    max_lessons: int,
    max_bytes: int,
) -> list[Lesson]:
    """Pack ranked lessons greedily within exact UTF-8 byte & count budgets.

    Measures the exact UTF-8 byte length of `render_lessons_prompt_section(candidate)`,
    including the `## Active Engineering Lessons` header, separators, newlines, and any
    optional counterexample. Skips any single oversize block and continues packing smaller
    matching blocks (returning `[]` if none fit).
    """
    if max_lessons <= 0 or max_bytes <= 0 or not lessons:
        return []
    selected: list[Lesson] = []
    seen_ids: set[str] = set()
    for lesson in lessons:
        if len(selected) >= max_lessons:
            break
        if lesson.id in seen_ids:
            continue
        candidate = [*selected, lesson]
        rendered = render_lessons_prompt_section(candidate)
        if len(rendered.encode("utf-8")) <= max_bytes:
            selected.append(lesson)
            seen_ids.add(lesson.id)
    return selected


def _serialize_lesson_yaml(lesson: Lesson) -> str:
    """Serialize a Lesson to deterministic YAML, omitting only unset new metadata fields."""
    # Never persist response-layer `project_id` into Git-tracked YAML files.
    payload = lesson.model_dump(mode="json", exclude={"project_id"})
    for field_name, default_val in _OPTIONAL_NEW_LESSON_DEFAULTS.items():
        if payload.get(field_name) == default_val:
            payload.pop(field_name, None)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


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


def _glob_specificity_key(raw_glob: str) -> tuple[int, int, int, int]:
    """Deterministic specificity key where smaller tuple = more specific.

    Ordering: exact file (0) < deeper static prefix (1) < pattern glob (2) < catch-all `**` (3).
    """
    cleaned = raw_glob.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    is_dir_prefix = cleaned.endswith("/")
    trimmed = cleaned.rstrip("/")
    if not trimmed or trimmed in {"**", "*", "**/*"}:
        return (3, 0, 0, 0)

    has_wildcard = any(ch in trimmed for ch in "*?[")
    parts = [part for part in trimmed.split("/") if part]
    if not has_wildcard and not is_dir_prefix:
        return (0, -len(parts), 0, -len(trimmed))

    static_parts: list[str] = []
    for part in parts:
        if any(ch in part for ch in "*?["):
            break
        static_parts.append(part)

    if static_parts:
        recursive_penalty = 1 if "**" in trimmed else 0
        return (1, -len(static_parts), recursive_penalty, -len(trimmed))

    return (2, 0, 0, -len(trimmed))


def _lesson_recency_key(lesson: Lesson) -> tuple[int, float]:
    """Sort key for recency (`last_validated_at or updated_at or created_at`, missing oldest)."""
    for raw_ts in (lesson.last_validated_at, lesson.updated_at, lesson.created_at):
        parsed = parse_iso_utc(raw_ts)
        if parsed is not None:
            return (0, -parsed.timestamp())
    return (1, 0.0)


def _apply_lesson_transition(
    lesson: Lesson,
    *,
    target_status: LessonStatus | None = None,
    promotion_target: str | None = None,
    superseded_by: str | None = None,
    validate: bool = False,
    now: str | None = None,
) -> Lesson:
    """Pure validated state-machine engine for all Lesson lifecycle transitions."""
    ts = (now or utc_now_iso()).strip()
    updates: dict[str, Any] = {}

    if validate:
        if lesson.status not in {LessonStatus.ACTIVE, LessonStatus.DEPRECATED}:
            raise LessonValidationError(
                f"Cannot validate lesson {lesson.id} in status {lesson.status.value!r}; "
                "only 'active' or 'deprecated' lessons can be validated."
            )
        if target_status is not None and target_status != lesson.status:
            raise LessonValidationError(
                f"Cannot combine validate=True with status change "
                f"{lesson.status.value!r} -> {target_status.value!r}."
            )
        return lesson.model_copy(update={"last_validated_at": ts, "updated_at": ts})

    if promotion_target is not None:
        clean_target = promotion_target.strip()
        if not clean_target:
            raise LessonValidationError(
                f"Cannot promote lesson {lesson.id}: promotion_target must be non-empty."
            )
        if lesson.status not in {LessonStatus.ACTIVE, LessonStatus.DEPRECATED}:
            raise LessonValidationError(
                f"Cannot promote lesson {lesson.id} from status {lesson.status.value!r}; "
                "only 'active' or 'deprecated' lessons can be promoted."
            )
        if target_status is not None and target_status != LessonStatus.ARCHIVED:
            raise LessonValidationError(
                f"Promoting lesson {lesson.id} must transition to 'archived', "
                f"got {target_status.value!r}."
            )
        return lesson.model_copy(
            update={
                "status": LessonStatus.ARCHIVED,
                "promotion_target": clean_target,
                "updated_at": ts,
            }
        )

    if superseded_by is not None:
        norm_sup = validate_lesson_id(superseded_by)
        if norm_sup == lesson.id:
            raise LessonValidationError(f"Lesson {lesson.id} cannot supersede itself.")
        if lesson.status == LessonStatus.ARCHIVED:
            raise LessonValidationError(
                f"Cannot supersede already-archived lesson {lesson.id} (terminal state)."
            )
        if lesson.superseded_by is not None:
            raise LessonValidationError(
                f"Lesson {lesson.id} is already superseded by {lesson.superseded_by}."
            )
        if target_status is not None and target_status != LessonStatus.ARCHIVED:
            raise LessonValidationError(
                f"Superseding lesson {lesson.id} must transition to 'archived', "
                f"got {target_status.value!r}."
            )
        return lesson.model_copy(
            update={
                "status": LessonStatus.ARCHIVED,
                "superseded_by": norm_sup,
                "updated_at": ts,
            }
        )

    if target_status is None:
        raise LessonValidationError(
            f"Transition for {lesson.id} requires target_status, validate, "
            "promotion_target, or superseded_by."
        )

    cur = lesson.status
    if cur == LessonStatus.ARCHIVED:
        raise LessonValidationError(
            f"Lesson {lesson.id} is archived (terminal) and cannot transition to "
            f"{target_status.value!r}."
        )

    if cur == LessonStatus.CANDIDATE:
        if target_status == LessonStatus.CANDIDATE:
            return lesson
        if target_status not in {LessonStatus.ACTIVE, LessonStatus.ARCHIVED}:
            raise LessonValidationError(
                f"Invalid lesson transition for {lesson.id}: "
                f"{cur.value!r} -> {target_status.value!r}."
            )
        updates["status"] = target_status
        updates["updated_at"] = ts
        return lesson.model_copy(update=updates)

    if cur == LessonStatus.ACTIVE:
        if target_status == LessonStatus.ACTIVE:
            return lesson
        if target_status == LessonStatus.DEPRECATED:
            updates["status"] = LessonStatus.DEPRECATED
            updates["deprecated_at"] = lesson.deprecated_at or ts
            updates["updated_at"] = ts
            return lesson.model_copy(update=updates)
        if target_status == LessonStatus.ARCHIVED:
            updates["status"] = LessonStatus.ARCHIVED
            updates["updated_at"] = ts
            return lesson.model_copy(update=updates)
        raise LessonValidationError(
            f"Invalid lesson transition for {lesson.id}: {cur.value!r} -> {target_status.value!r}."
        )

    if cur == LessonStatus.DEPRECATED:
        if target_status == LessonStatus.DEPRECATED:
            # Repeating `deprecate` is idempotent and preserves original `deprecated_at`.
            if lesson.deprecated_at is None:
                return lesson.model_copy(update={"deprecated_at": ts, "updated_at": ts})
            return lesson
        if target_status == LessonStatus.ACTIVE:
            updates["status"] = LessonStatus.ACTIVE
            updates["deprecated_at"] = None
            updates["updated_at"] = ts
            return lesson.model_copy(update=updates)
        if target_status == LessonStatus.ARCHIVED:
            # Preserve `deprecated_at` shadow-retirement history when archiving.
            updates["status"] = LessonStatus.ARCHIVED
            updates["updated_at"] = ts
            return lesson.model_copy(update=updates)
        raise LessonValidationError(
            f"Invalid lesson transition for {lesson.id}: {cur.value!r} -> {target_status.value!r}."
        )

    raise LessonValidationError(f"Unsupported lesson status {cur.value!r} for {lesson.id}.")


class FilesystemLessonStore:
    """Manage Git-tracked `<LES-ID>.yaml` records under `specs/lessons/` with nofollow guards."""

    def __init__(self, lessons_dir: Path, *, tx_dir: Path | None = None) -> None:
        self.lessons_dir = lessons_dir
        self._tx_dir = tx_dir
        self._writing = False
        self._lock = threading.RLock()

    def _validate_dir_safe(self, directory: Path, *, label: str = "lessons_dir") -> None:
        """Reject symlinked store or immediate parent directories."""
        if directory.is_symlink():
            raise LessonValidationError(f"Refusing to access symlinked {label}: {directory}")
        parent = directory.parent
        if (
            parent != directory
            and parent.is_symlink()
            and parent.as_posix() not in {"/tmp", "/var", "/private/tmp", "/private/var"}
        ):
            raise LessonValidationError(
                f"Refusing to traverse symlinked parent directory for {label}: {parent}"
            )
        if directory.exists() and not directory.is_dir():
            raise LessonValidationError(f"Expected directory for {label}, found file: {directory}")

    def ensure_dir(self) -> None:
        """Ensure `specs/lessons/` directory exists and is not a symlink."""
        self._validate_dir_safe(self.lessons_dir, label="lessons_dir")
        self.lessons_dir.mkdir(parents=True, exist_ok=True)
        self._validate_dir_safe(self.lessons_dir, label="lessons_dir")

    def _resolve_lesson_path(self, lesson_id: str) -> Path:
        norm_id = validate_lesson_id(lesson_id)
        self._validate_dir_safe(self.lessons_dir, label="lessons_dir")
        candidate = self.lessons_dir / f"{norm_id}.yaml"
        try:
            return validate_state_file_target(candidate, state_dir=self.lessons_dir)
        except ValueError as exc:
            raise LessonValidationError(str(exc)) from exc

    def _load_lesson_file_checked(self, path: Path) -> Lesson:
        """Load and validate a single lesson YAML file using O_NOFOLLOW containment checks."""
        self._validate_dir_safe(self.lessons_dir, label="lessons_dir")
        try:
            safe_path = validate_state_file_target(path, state_dir=self.lessons_dir)
        except ValueError as exc:
            raise LessonValidationError(str(exc)) from exc

        raw_bytes, exists, err = read_bytes_nofollow(safe_path)
        if err is not None:
            raise LessonValidationError(f"Unsafe or unreadable lesson file {path}: {err}")
        if not exists or raw_bytes is None:
            raise LessonNotFoundError(f"Lesson file {path} does not exist")
        return self._parse_lesson(safe_path, raw_bytes)

    @staticmethod
    def _parse_lesson(path: Path, raw_bytes: bytes) -> Lesson:
        try:
            text = raw_bytes.decode("utf-8")
            raw: Any = yaml.safe_load(text)
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise LessonValidationError(f"Invalid YAML in {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise LessonValidationError(f"Expected YAML mapping in {path}")
        try:
            lesson = Lesson.model_validate(raw)
        except ValidationError as exc:
            raise LessonValidationError(f"Invalid Lesson schema in {path}: {exc}") from exc
        if path.stem != lesson.id:
            raise LessonValidationError(
                f"Lesson filename {path.name!r} does not match lesson ID {lesson.id!r}"
            )
        return lesson

    @contextlib.contextmanager
    def _locked_writer(
        self,
        *,
        tx_dir: Path | None = None,
        for_supersede: bool = False,
    ) -> Iterator[Path]:
        """Acquire thread + cross-process `flock` on `lessons_dir` and recover pending journals."""
        with self._lock:
            self.ensure_dir()
            effective_tx_dir = tx_dir if tx_dir is not None else (self._tx_dir or self.lessons_dir)
            self._validate_dir_safe(effective_tx_dir, label="tx_dir")
            if effective_tx_dir != self.lessons_dir:
                effective_tx_dir.mkdir(parents=True, exist_ok=True)
                self._validate_dir_safe(effective_tx_dir, label="tx_dir")

            open_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                dir_fd = os.open(self.lessons_dir, open_flags)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LessonValidationError(
                        f"Refusing to open symlinked lessons_dir: {self.lessons_dir}"
                    ) from exc
                raise LessonValidationError(
                    f"Cannot lock lessons_dir {self.lessons_dir}: {exc}"
                ) from exc
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX)
                # Deterministically replay any interrupted supersede journal before mutating.
                checked_dirs: list[Path] = []
                for candidate_dir in (effective_tx_dir, self._tx_dir, self.lessons_dir):
                    if candidate_dir is not None and candidate_dir not in checked_dirs:
                        checked_dirs.append(candidate_dir)
                        self._recover_interrupted_journal_locked(
                            candidate_dir,
                            allow_foreign=not (for_supersede and candidate_dir == effective_tx_dir),
                        )
                self._writing = True
                try:
                    yield effective_tx_dir
                finally:
                    self._writing = False
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(dir_fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(dir_fd)

    def _write_lesson_bytes_locked(self, target_path: Path, data: bytes) -> None:
        """Write one lesson YAML file safely via O_NOFOLLOW atomic replace (hookable for tests)."""
        try:
            atomic_write_bytes_nofollow(
                target_path,
                data,
                state_dir=self.lessons_dir,
                file_mode=0o644,
                sync_dir=False,
            )
        except ValueError as exc:
            raise LessonValidationError(str(exc)) from exc

    def _journal_entries_locked(
        self,
        tx_dir: Path,
        *,
        allow_foreign: bool = True,
    ) -> list[tuple[Path, str, str]]:
        """Validate an interrupted `supersede` journal under the directory lock."""
        journal_path = tx_dir / SUPERSEDE_JOURNAL_FILENAME
        if not os.path.lexists(journal_path):
            return []
        try:
            safe_journal = validate_state_file_target(journal_path, state_dir=tx_dir)
        except ValueError as exc:
            raise LessonValidationError(f"Unsafe supersede journal {journal_path}: {exc}") from exc

        payload, exists, err = read_json_nofollow(safe_journal)
        if err is not None:
            raise LessonValidationError(
                f"Corrupt or unsafe supersede journal {safe_journal}: {err}"
            )
        if not exists or payload is None:
            return []

        if payload.get("op") != "supersede" or not isinstance(payload.get("files"), list):
            raise LessonValidationError(f"Malformed supersede journal at {safe_journal}")

        raw_lessons_dir = payload.get("lessons_dir")
        if not isinstance(raw_lessons_dir, str) or not raw_lessons_dir.strip():
            raise LessonValidationError(
                f"Malformed supersede journal at {safe_journal}: missing lessons_dir"
            )
        if Path(raw_lessons_dir).resolve() != self.lessons_dir.resolve():
            if allow_foreign:
                return []
            raise LessonValidationError(
                f"Refusing to overwrite foreign supersede journal at {safe_journal} "
                f"belonging to {raw_lessons_dir!r}"
            )

        entries: list[tuple[Path, str, str]] = []
        for raw_entry in payload["files"]:
            if not isinstance(raw_entry, dict):
                raise LessonValidationError(f"Malformed journal entry in {safe_journal}")
            raw_id = raw_entry.get("lesson_id")
            raw_fname = raw_entry.get("filename")
            before_text = raw_entry.get("before")
            after_text = raw_entry.get("after")
            if (
                not isinstance(raw_id, str)
                or not isinstance(raw_fname, str)
                or not isinstance(before_text, str)
                or not isinstance(after_text, str)
            ):
                raise LessonValidationError(f"Incomplete journal entry in {safe_journal}")
            norm_id = validate_lesson_id(raw_id)
            if raw_fname != f"{norm_id}.yaml":
                raise LessonValidationError(
                    f"Journal filename mismatch for {norm_id}: {raw_fname!r}"
                )
            target_path = self._resolve_lesson_path(norm_id)
            # Verify target exists and matches `before` or `after` (never resurrect or clobber).
            cur_bytes, cur_exists, cur_err = read_bytes_nofollow(target_path)
            if cur_err is not None:
                raise LessonValidationError(
                    f"Cannot recover {target_path} from supersede journal: {cur_err}"
                )
            if not cur_exists or cur_bytes is None:
                raise LessonValidationError(
                    f"Refusing to replay supersede journal onto missing lesson file {norm_id}"
                )
            cur_text = cur_bytes.decode("utf-8", errors="replace")
            if cur_text not in {before_text, after_text}:
                raise LessonValidationError(
                    f"Refusing to replay supersede journal onto externally modified {norm_id}"
                )
            entries.append((target_path, before_text, after_text))

        return entries

    def _recover_interrupted_journal_locked(
        self,
        tx_dir: Path,
        *,
        allow_foreign: bool = True,
    ) -> bool:
        entries = self._journal_entries_locked(tx_dir, allow_foreign=allow_foreign)
        if not entries:
            return False
        safe_journal = tx_dir / SUPERSEDE_JOURNAL_FILENAME
        # Deterministically replay `after` for every file in the committed journal.
        for target_path, _before_text, after_text in entries:
            self._write_lesson_bytes_locked(target_path, after_text.encode("utf-8"))
        fsync_dir(self.lessons_dir)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(safe_journal)
        fsync_dir(tx_dir)
        return True

    @contextlib.contextmanager
    def _read_snapshot(self) -> Iterator[dict[str, str]]:
        """Share the directory lock and project a committed journal without replaying it."""
        with self._lock:
            self._validate_dir_safe(self.lessons_dir, label="lessons_dir")
            if self._writing or not self.lessons_dir.is_dir():
                yield {}
                return
            fd = os.open(self.lessons_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                yield {
                    path.name: after
                    for directory in {self._tx_dir, self.lessons_dir}
                    if directory is not None
                    for path, _, after in self._journal_entries_locked(directory)
                }
            finally:
                os.close(fd)

    def list_lessons_with_errors(
        self,
        *,
        status: LessonStatus | None = None,
    ) -> tuple[list[Lesson], list[str]]:
        """Read-only: load valid `*.yaml` lessons sorted by ID while isolating corrupt files."""
        with self._read_snapshot() as pending:
            if not self.lessons_dir.is_dir():
                return [], []
            lessons: list[Lesson] = []
            errors: list[str] = []
            for path in sorted(self.lessons_dir.glob("*.yaml"), key=lambda p: p.name):
                try:
                    lesson = (
                        self._parse_lesson(path, pending[path.name].encode("utf-8"))
                        if path.name in pending
                        else self._load_lesson_file_checked(path)
                    )
                except (LessonValidationError, LessonNotFoundError) as exc:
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
        """Read-only: load valid `*.yaml` lessons sorted by ID (never mutates files)."""
        lessons, errors = self.list_lessons_with_errors(status=status)
        if strict and errors:
            raise LessonValidationError("; ".join(errors))
        return lessons

    def get_lesson(self, lesson_id: str) -> Lesson:
        """Read-only: fetch a single `Lesson` by validated ID without mutating files."""
        target = validate_lesson_id(lesson_id)
        # Single-file inspection returns the physical file, including during recovery.
        with self._read_snapshot():
            direct_path = self.lessons_dir / f"{target}.yaml"
            if os.path.lexists(direct_path):
                return self._load_lesson_file_checked(direct_path)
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
        target_path = self._resolve_lesson_path(lesson.id)
        rendered = _serialize_lesson_yaml(lesson)
        self._write_lesson_bytes_locked(target_path, rendered.encode("utf-8"))
        fsync_dir(self.lessons_dir)
        return lesson.model_copy(update={"project_id": None})

    def save_lesson(self, lesson: Lesson) -> Lesson:
        """Atomically write `lesson` as deterministic YAML under `specs/lessons/<ID>.yaml`."""
        with self._locked_writer():
            return self._save_lesson_locked(lesson)

    def transition_lesson(
        self,
        lesson_id: str,
        *,
        target_status: LessonStatus | None = None,
        promotion_target: str | None = None,
        superseded_by: str | None = None,
        validate: bool = False,
        now: str | None = None,
    ) -> Lesson:
        """Execute a validated single-lesson lifecycle transition atomically under lock."""
        if superseded_by is not None:
            raise LessonValidationError("Use supersede_lessons to validate the successor.")
        norm_id = validate_lesson_id(lesson_id)
        with self._locked_writer():
            lesson = self.get_lesson(norm_id)
            updated = _apply_lesson_transition(
                lesson,
                target_status=target_status,
                promotion_target=promotion_target,
                validate=validate,
                now=now,
            )
            if updated == lesson:
                return lesson.model_copy(update={"project_id": None})
            return self._save_lesson_locked(updated)

    def set_status(self, lesson_id: str, status: LessonStatus) -> Lesson:
        """Transition `lesson_id` through the validated lifecycle state machine."""
        return self.transition_lesson(lesson_id, target_status=status)

    def deprecate_lesson(self, lesson_id: str, *, now: str | None = None) -> Lesson:
        """Transition an `active` lesson into `deprecated` (idempotent on `deprecated`)."""
        return self.transition_lesson(
            lesson_id,
            target_status=LessonStatus.DEPRECATED,
            now=now,
        )

    def validate_lesson(self, lesson_id: str, *, now: str | None = None) -> Lesson:
        """Stamp `last_validated_at` and `updated_at` on an `active` or `deprecated` lesson."""
        return self.transition_lesson(lesson_id, validate=True, now=now)

    def promote_lesson(
        self,
        lesson_id: str,
        promotion_target: str,
        *,
        now: str | None = None,
    ) -> Lesson:
        """Archive an `active`/`deprecated` lesson after graduating it to a durable guardrail."""
        return self.transition_lesson(
            lesson_id,
            target_status=LessonStatus.ARCHIVED,
            promotion_target=promotion_target,
            now=now,
        )

    def supersede_lessons(
        self,
        old_ids: Sequence[str],
        new_id: str,
        *,
        activate_new: bool = True,
        tx_dir: Path | None = None,
        now: str | None = None,
    ) -> tuple[Lesson, list[Lesson]]:
        """Atomically supersede `old_ids` with `new_id` using a crash-safe durable journal."""
        norm_new_id = validate_lesson_id(new_id)
        norm_old_ids: list[str] = []
        seen_old: set[str] = set()
        for raw_old in old_ids:
            cleaned_old = validate_lesson_id(raw_old)
            if cleaned_old not in seen_old:
                seen_old.add(cleaned_old)
                norm_old_ids.append(cleaned_old)
        if not norm_old_ids:
            raise LessonValidationError("supersede_lessons requires at least one old lesson ID.")
        if norm_new_id in seen_old:
            raise LessonValidationError(f"Lesson {norm_new_id} cannot supersede itself.")

        ts = (now or utc_now_iso()).strip()
        with self._locked_writer(tx_dir=tx_dir, for_supersede=True) as effective_tx_dir:
            new_lesson = self.get_lesson(norm_new_id)
            old_lessons = [self.get_lesson(oid) for oid in norm_old_ids]

            if new_lesson.status in {LessonStatus.ARCHIVED, LessonStatus.DEPRECATED}:
                raise LessonValidationError(
                    f"Successor lesson {norm_new_id} is already retired "
                    f"(status={new_lesson.status.value!r})."
                )
            if new_lesson.superseded_by is not None:
                raise LessonValidationError(
                    f"Successor lesson {norm_new_id} is already superseded by "
                    f"{new_lesson.superseded_by}."
                )
            if not activate_new and new_lesson.status != LessonStatus.ACTIVE:
                raise LessonValidationError(
                    f"Successor lesson {norm_new_id} must already be 'active' when "
                    f"activate_new=False (current status={new_lesson.status.value!r})."
                )

            for old_lesson in old_lessons:
                if old_lesson.status == LessonStatus.ARCHIVED:
                    raise LessonValidationError(
                        f"Cannot supersede already-archived lesson {old_lesson.id}."
                    )
                if old_lesson.superseded_by is not None:
                    raise LessonValidationError(
                        f"Lesson {old_lesson.id} is already superseded by "
                        f"{old_lesson.superseded_by}."
                    )

            # Reject any lineage cycle across existing store lessons + proposed supersede edges.
            all_lessons = self.list_lessons(strict=False)
            lineage_map: dict[str, str | None] = {
                item.id: item.superseded_by for item in all_lessons
            }
            for oid in norm_old_ids:
                lineage_map[oid] = norm_new_id
            for start_id in (norm_new_id, *norm_old_ids):
                visited: set[str] = {start_id}
                cur = lineage_map.get(start_id)
                while cur is not None:
                    if cur in visited:
                        raise LessonValidationError(
                            f"Supersede lineage cycle detected involving {cur}."
                        )
                    visited.add(cur)
                    cur = lineage_map.get(cur)

            # Compute validated post-transition models via the single state machine.
            updated_new = (
                _apply_lesson_transition(new_lesson, target_status=LessonStatus.ACTIVE, now=ts)
                if (activate_new and new_lesson.status == LessonStatus.CANDIDATE)
                else new_lesson
            )
            updated_olds = [
                _apply_lesson_transition(
                    old_lesson,
                    target_status=LessonStatus.ARCHIVED,
                    superseded_by=norm_new_id,
                    now=ts,
                )
                for old_lesson in old_lessons
            ]

            # Build durable journal with exact `before` and `after` YAML payloads.
            tx_files: list[dict[str, str]] = []
            ordered_updates: list[tuple[Lesson, Lesson]] = []
            if updated_new != new_lesson:
                ordered_updates.append((new_lesson, updated_new))
            ordered_updates.extend(zip(old_lessons, updated_olds, strict=True))

            for _before_model, after_model in ordered_updates:
                target_path = self._resolve_lesson_path(after_model.id)
                before_bytes, exists, err = read_bytes_nofollow(target_path)
                if err is not None or not exists or before_bytes is None:
                    raise LessonValidationError(
                        f"Cannot read {target_path} before supersede transaction: {err}"
                    )
                before_text = before_bytes.decode("utf-8")
                after_text = _serialize_lesson_yaml(after_model)
                tx_files.append(
                    {
                        "lesson_id": after_model.id,
                        "filename": f"{after_model.id}.yaml",
                        "before": before_text,
                        "after": after_text,
                    }
                )

            journal_path = effective_tx_dir / SUPERSEDE_JOURNAL_FILENAME
            journal_payload = {
                "schema_version": 1,
                "tx_id": secrets.token_hex(8),
                "op": "supersede",
                "lessons_dir": str(self.lessons_dir.resolve()),
                "files": tx_files,
            }
            journal_bytes = (
                json.dumps(journal_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            if len(journal_bytes) > MAX_NOFOLLOW_JSON_BYTES:
                raise LessonValidationError(
                    f"Supersede journal exceeds recovery limit of {MAX_NOFOLLOW_JSON_BYTES} bytes."
                )
            try:
                atomic_write_bytes_nofollow(
                    journal_path,
                    journal_bytes,
                    state_dir=effective_tx_dir,
                    file_mode=0o600,
                    sync_dir=True,
                )
            except ValueError as exc:
                raise LessonValidationError(str(exc)) from exc

            for entry in tx_files:
                target_path = self._resolve_lesson_path(entry["lesson_id"])
                self._write_lesson_bytes_locked(target_path, entry["after"].encode("utf-8"))

            fsync_dir(self.lessons_dir)
            safe_journal = validate_state_file_target(journal_path, state_dir=effective_tx_dir)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(safe_journal)
            fsync_dir(effective_tx_dir)

            return (
                updated_new.model_copy(update={"project_id": None}),
                [item.model_copy(update={"project_id": None}) for item in updated_olds],
            )

    def distill_from_run(
        self,
        run_detail: RunDetail,
        spec: SpecContract,
        *,
        change_context: str | None = None,
        change_context_verified: bool = False,
    ) -> Lesson:
        """Deterministically distill a `candidate` Lesson from an Auto-Fix or failed Run.

        Holds the store lock across idempotency lookup, `next_lesson_id()`, and atomic save so
        concurrent distills never collide on IDs. Filters out refuted and out-of-scope findings,
        redacts complete raw text payloads before splitting or clipping (`LES-012`), and labels
        optional committed change-stat context honestly without claiming unverified diffs as
        proven fixes.
        """
        with self._locked_writer():
            for existing in self.list_lessons(strict=False):
                if existing.source_run_id == run_detail.id:
                    return existing

            excluded_dispositions = {
                FindingDisposition.REFUTED_BY_VERIFIER,
                FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            }
            blocking = [
                f
                for f in run_detail.findings
                if f.severity.blocks_merge
                and f.disposition == FindingDisposition.ACTIVE
                and f.disposition not in excluded_dispositions
            ]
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

            target_categories: list[str] = []
            target_cluster_keys: list[str] = []

            if blocking:
                primary = blocking[0]
                cat = primary.category.strip().lower()
                if cat:
                    target_categories = [cat]
                    target_cluster_keys = [f"review:{cat}"]
                safe_primary_title = redact_text(primary.title)
                safe_primary_detail = redact_text(primary.detail)
                title = f"Prevent {primary.category} regression: {safe_primary_title}"
                cue = f"Modifying {', '.join(path_globs)} for {spec.kind.value} tasks"
                guidance = (
                    safe_primary_detail
                    or f"Address '{safe_primary_title}' upfront before opening the Pull Request."
                )
                counterexample = (
                    f"Run {run_detail.id} ({spec.id}) triggered {primary.severity.value} "
                    f"review finding: {safe_primary_title}."
                )
            elif failed_verify:
                vstep = failed_verify[0]
                outcome = (vstep.outcome_code or "").strip().lower() or "unknown"
                target_cluster_keys = [f"step:{vstep.kind.value}:{outcome}"]
                if run_detail.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
                    target_cluster_keys.append("gate:circuit_breaker:verify")
                safe_summary = redact_text(vstep.summary)
                title = f"Verify contract command passes before submission ({spec.kind.value})"
                cue = f"Editing {', '.join(path_globs)}"
                guidance = (
                    f"Ensure local changes satisfy verification ({safe_summary}) on initial pass."
                )
                redacted_excerpt = redact_text(vstep.output_excerpt) if vstep.output_excerpt else ""
                non_empty_lines = [
                    line.strip() for line in redacted_excerpt.splitlines() if line.strip()
                ]
                excerpt_line = (non_empty_lines[0] if non_empty_lines else safe_summary)[:140]
                counterexample = f"Run {run_detail.id} failed verification: {excerpt_line}"
            else:
                if run_detail.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
                    target_cluster_keys = ["gate:path_boundary_violation"]
                elif run_detail.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
                    failed_steps = [s for s in run_detail.steps if s.status == StepStatus.FAILED]
                    if failed_steps:
                        last_failed = failed_steps[-1]
                        cb_key = _STEP_KIND_CIRCUIT_BREAKER_KEY.get(
                            last_failed.kind, "gate:circuit_breaker:unknown"
                        )
                        outcome = (last_failed.outcome_code or "").strip().lower() or "unknown"
                        target_cluster_keys = [cb_key, f"step:{last_failed.kind.value}:{outcome}"]
                    else:
                        target_cluster_keys = ["gate:circuit_breaker:unknown"]
                title = f"Preserve path and contract discipline on {spec.kind.value} changes"
                cue = f"Working within {', '.join(path_globs)}"
                guidance = (
                    redact_text(run_detail.status_reason)
                    or f"Follow {spec.id} boundaries strictly."
                )
                counterexample = f"Run {run_detail.id} required intervention on {spec.id}."

            # Redact complete raw change_context BEFORE splitting or truncating (LES-012).
            if change_context:
                redacted_ctx = redact_text(change_context).strip()
                if redacted_ctx:
                    if len(redacted_ctx) > MAX_DISTILL_CHANGE_CONTEXT_CHARS:
                        bounded_ctx = (
                            redacted_ctx[: MAX_DISTILL_CHANGE_CONTEXT_CHARS - 3].rstrip() + "..."
                        )
                    else:
                        bounded_ctx = redacted_ctx
                    if change_context_verified:
                        guidance = f"{guidance}\nVerified fix change summary:\n{bounded_ctx}"
                    else:
                        guidance = (
                            f"{guidance}\n"
                            f"Aggregate committed change context (unverified):\n{bounded_ctx}"
                        )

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
                target_categories=target_categories,
                target_cluster_keys=target_cluster_keys,
            )
            return self._save_lesson_locked(lesson)


def _matches_path_rule(rel_path: str, rule: str) -> bool:
    """Exact repo-relative path matching wrapper around `match_repo_path_rule`."""
    return match_repo_path_rule(rel_path, rule)


def is_research_derived_lesson(lesson: Lesson) -> bool:
    """Return True iff `lesson` carries research provenance metadata."""
    return (
        lesson.provenance_spec_id is not None
        or lesson.provenance_audit_sha is not None
        or lesson.applicability_condition is not None
    )


def _matching_globs_for_scope(
    allowed_paths: list[str],
    lesson_globs: list[str],
    *,
    changed_files: list[str] | None = None,
    allow_empty_scope_fallback: bool = True,
) -> list[str]:
    """Return lesson globs matching `changed_files` (if given) or `allowed_paths`."""
    clean_globs = [g.strip() for g in lesson_globs if g.strip()]
    if not clean_globs:
        return []
    if changed_files:
        clean_files = [f.strip() for f in changed_files if f.strip()]
        if clean_files:
            return [
                glob
                for glob in clean_globs
                if glob == "**"
                or any(_matches_path_rule(rel_path, glob) for rel_path in clean_files)
            ]
    clean_allowed = [p.strip() for p in allowed_paths if p and p.strip()]
    if not clean_allowed:
        return clean_globs if allow_empty_scope_fallback else []
    return [
        glob for glob in clean_globs if glob == "**" or paths_may_overlap(clean_allowed, [glob])
    ]


def _path_scope_matches(
    allowed_paths: list[str],
    lesson_globs: list[str],
    *,
    changed_files: list[str] | None = None,
) -> bool:
    """Match a lesson's `path_globs` against concrete `changed_files` or `allowed_paths`."""
    return bool(
        _matching_globs_for_scope(
            allowed_paths,
            lesson_globs,
            changed_files=changed_files,
        )
    )


def _research_lesson_passes_hygiene(lesson: Lesson, *, now_utc: datetime) -> bool:
    """Enforce strict pre-ranking hygiene for research-derived negative lessons."""
    if lesson.status != LessonStatus.ACTIVE:
        return False
    if lesson.superseded_by is not None:
        return False
    if (
        not lesson.provenance_spec_id
        or not lesson.provenance_audit_sha
        or not lesson.applicability_condition
        or not lesson.applicability_condition.strip()
    ):
        return False
    if lesson.review_after_days is None or lesson.review_after_days < 1:
        return False
    if not lesson.path_globs or not all(
        is_anchored_non_global_glob(glob) for glob in lesson.path_globs
    ):
        return False
    anchor_raw = lesson.last_validated_at or lesson.created_at
    anchor_dt = parse_iso_utc(anchor_raw)
    if anchor_dt is None:
        return False
    expiry_dt = anchor_dt + timedelta(days=int(lesson.review_after_days))
    return now_utc <= expiry_dt


_LessonRankKey = tuple[int, tuple[int, int, int, int], tuple[int, float], str]


class LessonInjector:
    """Selects ranked, budgeted `active` lessons exclusively for Coding and Auto-Fix runs."""

    def __init__(
        self,
        lesson_store: FilesystemLessonStore,
        *,
        policy: LessonPolicyConfig | None = None,
    ) -> None:
        self.lesson_store = lesson_store
        self.policy = policy or LessonPolicyConfig()

    def select_for_coding(
        self,
        spec: SpecContract,
        *,
        changed_files: list[str] | None = None,
        now_utc: datetime | None = None,
    ) -> list[Lesson]:
        """Return deterministically ranked & budgeted `active` lessons for `spec`."""
        effective_now = now_utc if now_utc is not None else datetime.now(UTC)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=UTC)
        active_lessons = self.lesson_store.list_lessons(status=LessonStatus.ACTIVE, strict=False)
        candidates: list[tuple[_LessonRankKey, Lesson]] = []
        for lesson in active_lessons:
            if lesson.superseded_by is not None:
                continue
            if spec.kind not in lesson.applies_to_kinds:
                continue
            is_research = is_research_derived_lesson(lesson)
            if is_research and not _research_lesson_passes_hygiene(lesson, now_utc=effective_now):
                continue
            matched_globs = _matching_globs_for_scope(
                spec.allowed_paths,
                lesson.path_globs,
                changed_files=changed_files,
                allow_empty_scope_fallback=not is_research,
            )
            if not matched_globs:
                continue
            specificity = min(_glob_specificity_key(g) for g in matched_globs)
            rank_key = (
                _PRIORITY_RANK.get(lesson.priority, 1),
                specificity,
                _lesson_recency_key(lesson),
                lesson.id,
            )
            candidates.append((rank_key, lesson))

        candidates.sort(key=lambda pair: pair[0])
        ranked = [lesson for _, lesson in candidates]
        return select_lessons_within_budget(
            ranked,
            max_lessons=self.policy.max_injected_lessons,
            max_bytes=self.policy.max_injected_bytes,
        )
