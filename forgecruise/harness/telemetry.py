"""Harness run telemetry and stage latency percentile aggregation."""

from __future__ import annotations

import math

from forgecruise.models import (
    FindingDisposition,
    ReviewFinding,
    RunPhase,
    RunRecord,
    StageLatencyStats,
    TelemetryReport,
)

_REFUTED_DISPOSITIONS: frozenset[FindingDisposition] = frozenset(
    {
        FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
        FindingDisposition.REFUTED_BY_VERIFIER,
        FindingDisposition.REFUTED_BY_POC,
    }
)


def compute_percentiles(values: list[int]) -> StageLatencyStats:
    """Compute deterministic nearest-rank P50 and P95 latency statistics in milliseconds."""
    if not values:
        return StageLatencyStats(p50_ms=0, p95_ms=0)
    ordered = sorted(max(0, int(v)) for v in values)
    n = len(ordered)
    idx50 = max(0, min(n - 1, math.ceil(0.50 * n) - 1))
    idx95 = max(0, min(n - 1, math.ceil(0.95 * n) - 1))
    return StageLatencyStats(p50_ms=ordered[idx50], p95_ms=ordered[idx95])


def compute_telemetry(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
) -> TelemetryReport:
    """Aggregate execution KPIs and stage duration distributions across `runs`."""
    total_runs = len(runs)
    if total_runs == 0:
        return TelemetryReport()

    merged_runs = sum(1 for run in runs if run.phase == RunPhase.MERGED)
    active_runs = sum(1 for run in runs if run.phase.is_transient)
    needs_human_runs = sum(1 for run in runs if run.phase == RunPhase.NEEDS_HUMAN)
    aborted_runs = sum(1 for run in runs if run.phase == RunPhase.ABORTED)

    round0_blocking_runs = {
        finding.run_id
        for finding in findings
        if finding.round_num == 0 and finding.severity.blocks_merge
    }
    reviewed_runs = [
        run
        for run in runs
        if run.review_ms > 0
        or run.phase in {RunPhase.MERGED, RunPhase.VERIFYING}
        or any(f.run_id == run.id for f in findings)
    ]
    if reviewed_runs:
        first_pass_count = sum(1 for run in reviewed_runs if run.id not in round0_blocking_runs)
        first_pass_rate = round(first_pass_count / len(reviewed_runs), 4)
    else:
        first_pass_rate = 0.0

    avg_autofix = round(sum(run.autofix_round for run in runs) / total_runs, 2)
    intervened = sum(1 for run in runs if run.needs_human_gate is not None)
    intervention_rate = round(intervened / total_runs, 4)

    findings_refuted_count = sum(
        1 for finding in findings if finding.disposition in _REFUTED_DISPOSITIONS
    )
    original_blocking = [
        finding
        for finding in findings
        if (finding.original_severity or finding.severity).blocks_merge
    ]
    if original_blocking:
        filtered_blocking = sum(
            1
            for finding in original_blocking
            if finding.disposition in _REFUTED_DISPOSITIONS or not finding.severity.blocks_merge
        )
        false_positive_filter_rate = round(filtered_blocking / len(original_blocking), 4)
    else:
        false_positive_filter_rate = 0.0

    coding_samples = [run.coding_ms for run in runs if run.coding_ms > 0]
    review_samples = [run.review_ms for run in runs if run.review_ms > 0]
    autofix_samples = [run.autofix_ms for run in runs if run.autofix_ms > 0]
    verify_samples = [run.verify_ms for run in runs if run.verify_ms > 0]

    return TelemetryReport(
        total_runs=total_runs,
        merged_runs=merged_runs,
        active_runs=active_runs,
        needs_human_runs=needs_human_runs,
        aborted_runs=aborted_runs,
        first_pass_review_rate=first_pass_rate,
        avg_autofix_rounds=avg_autofix,
        human_intervention_rate=intervention_rate,
        findings_refuted_count=findings_refuted_count,
        false_positive_filter_rate=false_positive_filter_rate,
        coding_latency=compute_percentiles(coding_samples),
        review_latency=compute_percentiles(review_samples),
        autofix_latency=compute_percentiles(autofix_samples),
        verify_latency=compute_percentiles(verify_samples),
    )
