"""Harness telemetry aggregation, diagnostics advisor, and Reviewer-isolated Git lessons."""

from forgecruise.harness.diagnostics import (
    build_harness_snapshot,
    cluster_failures,
    generate_suggestions,
    merge_failure_clusters,
)
from forgecruise.harness.lesson_health import (
    LessonGitAuditResult,
    collect_lesson_git_audit,
    compute_lesson_health,
)
from forgecruise.harness.lessons import (
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
    render_lesson_prompt_block,
    render_lessons_prompt_section,
    select_lessons_within_budget,
)
from forgecruise.harness.telemetry import (
    compute_latency_sample_counts,
    compute_percentiles,
    compute_telemetry,
)

__all__ = [
    "FilesystemLessonStore",
    "LessonGitAuditResult",
    "LessonInjector",
    "LessonNotFoundError",
    "LessonValidationError",
    "build_harness_snapshot",
    "cluster_failures",
    "collect_lesson_git_audit",
    "compute_latency_sample_counts",
    "compute_lesson_health",
    "compute_percentiles",
    "compute_telemetry",
    "generate_suggestions",
    "merge_failure_clusters",
    "render_lesson_prompt_block",
    "render_lessons_prompt_section",
    "select_lessons_within_budget",
]
