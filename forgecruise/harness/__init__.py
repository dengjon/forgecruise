"""Harness telemetry aggregation, diagnostics advisor, and Reviewer-isolated Git lessons."""

from forgecruise.harness.architecture import build_architecture_snapshot
from forgecruise.harness.diagnostics import (
    build_harness_snapshot,
    cluster_failures,
    generate_suggestions,
)
from forgecruise.harness.evidence import (
    build_evidence_brief,
    classify_path_layer,
    enrich_diff_stats,
    extract_failure_highlights,
    parse_unified_diff_stats,
    render_evidence_brief_markdown,
    smart_excerpt,
)
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector, LessonNotFoundError
from forgecruise.harness.structural_diff import compute_structural_diff
from forgecruise.harness.telemetry import compute_percentiles, compute_telemetry

__all__ = [
    "FilesystemLessonStore",
    "LessonInjector",
    "LessonNotFoundError",
    "build_architecture_snapshot",
    "build_evidence_brief",
    "build_harness_snapshot",
    "classify_path_layer",
    "cluster_failures",
    "compute_percentiles",
    "compute_structural_diff",
    "compute_telemetry",
    "enrich_diff_stats",
    "extract_failure_highlights",
    "generate_suggestions",
    "parse_unified_diff_stats",
    "render_evidence_brief_markdown",
    "smart_excerpt",
]
