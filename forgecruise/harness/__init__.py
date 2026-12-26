"""Harness telemetry aggregation, diagnostics advisor, and Reviewer-isolated Git lessons."""

from forgecruise.harness.diagnostics import (
    build_harness_snapshot,
    cluster_failures,
    generate_suggestions,
    merge_failure_clusters,
)
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector, LessonNotFoundError
from forgecruise.harness.telemetry import (
    compute_latency_sample_counts,
    compute_percentiles,
    compute_telemetry,
)

__all__ = [
    "FilesystemLessonStore",
    "LessonInjector",
    "LessonNotFoundError",
    "build_harness_snapshot",
    "cluster_failures",
    "compute_latency_sample_counts",
    "compute_percentiles",
    "compute_telemetry",
    "generate_suggestions",
    "merge_failure_clusters",
]
