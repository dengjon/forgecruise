"""Harness run telemetry and stage latency percentile aggregation."""

from __future__ import annotations

import math
from collections.abc import Collection, Sequence

from forgecruise.models import (
    FindingDisposition,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    RuntimeEvent,
    StageLatencyStats,
    TelemetryReport,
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


def compute_latency_sample_counts(runs: Sequence[RunRecord]) -> dict[str, int]:
    """Return positive-duration sample counts per stage aligned with `compute_telemetry`."""
    return {
        "coding": sum(1 for run in runs if run.coding_ms > 0),
        "review": sum(1 for run in runs if run.review_ms > 0),
        "autofix": sum(1 for run in runs if run.autofix_ms > 0),
        "verify": sum(1 for run in runs if run.verify_ms > 0),
    }


def _run_key(project_id: str | None, run_id: str) -> tuple[str, str]:
    return ((project_id or "").strip(), run_id)


def normalize_research_run_keys(
    research_run_keys: Collection[tuple[str | None, str]] | None,
) -> set[tuple[str, str]]:
    """Normalize `(project_id, run_id)` research-membership pairs for delivery filtering."""
    if not research_run_keys:
        return set()
    return {_run_key(proj_id, run_id) for proj_id, run_id in research_run_keys if run_id}


def is_research_run(
    run: RunRecord,
    *,
    research_run_keys: Collection[tuple[str | None, str]] | None = None,
    default_project_id: str | None = None,
) -> bool:
    """Return True iff `run` belongs to a research attempt across ANY phase.

    Uses durable `(project_id, run_id)` membership when supplied (catching `RESEARCHING`,
    `NEEDS_HUMAN`, `ABORTED`, and `RESEARCH_CLOSED`), and always excludes research-only
    phases/gates as defense-in-depth.
    """
    if run.phase in {RunPhase.RESEARCHING, RunPhase.RESEARCH_CLOSED}:
        return True
    if run.needs_human_gate == NeedsHumanGate.RESEARCH_DECISION_REQUIRED:
        return True
    if not research_run_keys:
        return False
    normalized = (
        research_run_keys
        if isinstance(research_run_keys, (set, frozenset))
        else normalize_research_run_keys(research_run_keys)
    )
    eff_proj = (run.project_id or default_project_id or "").strip()
    if (eff_proj, run.id) in normalized:
        return True
    return not run.project_id and ("", run.id) in normalized


def filter_delivery_runs(
    runs: Sequence[RunRecord],
    *,
    research_run_keys: Collection[tuple[str | None, str]] | None = None,
    default_project_id: str | None = None,
) -> list[RunRecord]:
    """Return only ordinary delivery runs, excluding all research runs across every phase."""
    normalized = normalize_research_run_keys(research_run_keys)
    return [
        run
        for run in runs
        if not is_research_run(
            run,
            research_run_keys=normalized,
            default_project_id=default_project_id,
        )
    ]


def _safe_nonneg_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return 0
    return 0


def filter_findings_for_runs(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
) -> list[tuple[tuple[str, str], ReviewFinding]]:
    """Filter `findings` strictly to included `(project_id, run_id)` pairs.

    Prevents cross-project same-ID (`run-001`) collisions and excludes orphaned findings
    belonging to runs outside the current scope.
    """
    if not runs or not findings:
        return []
    included_keys = {_run_key(run.project_id, run.id) for run in runs}
    distinct_projects = {(run.project_id or "").strip() for run in runs}
    single_project_id = next(iter(distinct_projects)) if len(distinct_projects) == 1 else None
    run_ids_only = {run.id for run in runs}

    matched: list[tuple[tuple[str, str], ReviewFinding]] = []
    for finding in findings:
        f_proj = (finding.project_id or "").strip()
        if f_proj:
            key = (f_proj, finding.run_id)
            if key in included_keys:
                matched.append((key, finding))
        elif single_project_id is not None:
            # Single-project caller with untagged findings: map cleanly onto that project.
            if finding.run_id in run_ids_only:
                matched.append(((single_project_id, finding.run_id), finding))
        else:
            # Multi-project run set: only match untagged findings against untagged runs.
            key = ("", finding.run_id)
            if key in included_keys:
                matched.append((key, finding))
    return matched


def filter_events_for_runs(
    runs: Sequence[RunRecord],
    events: Sequence[RuntimeEvent],
) -> list[tuple[tuple[str, str], RuntimeEvent]]:
    """Filter `events` strictly to included `(project_id, run_id)` pairs."""
    if not runs or not events:
        return []
    included_keys = {_run_key(run.project_id, run.id) for run in runs}
    distinct_projects = {(run.project_id or "").strip() for run in runs}
    single_project_id = next(iter(distinct_projects)) if len(distinct_projects) == 1 else None
    run_ids_only = {run.id for run in runs}

    matched: list[tuple[tuple[str, str], RuntimeEvent]] = []
    for event in events:
        if not event.run_id:
            continue
        e_proj = (event.project_id or "").strip()
        if e_proj:
            key = (e_proj, event.run_id)
            if key in included_keys:
                matched.append((key, event))
        elif single_project_id is not None:
            if event.run_id in run_ids_only:
                matched.append(((single_project_id, event.run_id), event))
        else:
            key = ("", event.run_id)
            if key in included_keys:
                matched.append((key, event))
    return matched


def compute_telemetry(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    *,
    events: Sequence[RuntimeEvent] | None = None,
    research_run_keys: Collection[tuple[str | None, str]] | None = None,
) -> TelemetryReport:
    """Aggregate honest execution KPIs and stage duration distributions across delivery `runs`."""
    delivery_runs = filter_delivery_runs(runs, research_run_keys=research_run_keys)
    total_runs = len(delivery_runs)
    if total_runs == 0:
        return TelemetryReport()

    included_findings_with_keys = filter_findings_for_runs(delivery_runs, findings)
    included_findings = [finding for _key, finding in included_findings_with_keys]

    merged_runs = sum(1 for run in delivery_runs if run.phase == RunPhase.MERGED)
    active_runs = sum(1 for run in delivery_runs if run.phase.is_transient)
    needs_human_runs = sum(1 for run in delivery_runs if run.phase == RunPhase.NEEDS_HUMAN)
    aborted_runs = sum(1 for run in delivery_runs if run.phase == RunPhase.ABORTED)

    round0_blocking_run_keys = {
        key
        for key, finding in included_findings_with_keys
        if finding.round_num == 0
        and finding.disposition == FindingDisposition.ACTIVE
        and finding.severity.blocks_merge
    }
    # Exclude zero-review runs (`review_ms == 0`) and in-flight transient runs from denominator.
    reviewed_runs = [
        run for run in delivery_runs if run.review_ms > 0 and not run.phase.is_transient
    ]
    reviewed_runs_count = len(reviewed_runs)
    if reviewed_runs_count > 0:
        first_pass_count = sum(
            1
            for run in reviewed_runs
            if _run_key(run.project_id, run.id) not in round0_blocking_run_keys
        )
        first_pass_rate = round(first_pass_count / reviewed_runs_count, 4)
    else:
        first_pass_rate = 0.0

    avg_autofix = round(sum(run.autofix_round for run in delivery_runs) / total_runs, 2)
    # Count durable `had_human_intervention` (falling back to current `needs_human_gate` for
    # legacy/fixture runs so merged PRs that required human approval remain counted).
    human_intervened_runs_count = sum(
        1 for run in delivery_runs if run.had_human_intervention or run.needs_human_gate is not None
    )
    intervention_rate = round(human_intervened_runs_count / total_runs, 4)

    # Count strictly `REFUTED_BY_VERIFIER` (excluding out-of-scope downgrades).
    findings_refuted_count = sum(
        1
        for finding in included_findings
        if finding.disposition == FindingDisposition.REFUTED_BY_VERIFIER
    )
    scope_downgraded_findings_count = sum(
        1
        for finding in included_findings
        if finding.disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
    )
    blocking_evaluated = [
        finding
        for finding in included_findings
        if finding.disposition != FindingDisposition.DOWNGRADED_OUT_OF_SCOPE
        and (finding.original_severity or finding.severity).blocks_merge
    ]
    blocking_findings_evaluated_count = len(blocking_evaluated)

    skeptic_invoked_findings = 0
    skeptic_confirmed = 0
    skeptic_refuted = 0
    skeptic_skipped_same_model = 0
    skeptic_skipped_unknown_model = 0
    has_skeptic_events = False

    if events is not None:
        for _rkey, ev in filter_events_for_runs(delivery_runs, events):
            payload = ev.payload if isinstance(ev.payload, dict) else {}
            if ev.event_type == "review.skeptic_verified":
                has_skeptic_events = True
                confirmed = _safe_nonneg_int(payload.get("confirmed", 0))
                refuted = _safe_nonneg_int(payload.get("refuted", 0))
                verdicts_total = _safe_nonneg_int(payload.get("verdicts_total", 0))
                raw_candidates = payload.get("candidates")
                if raw_candidates is not None:
                    invoked_n = _safe_nonneg_int(raw_candidates)
                else:
                    invoked_n = max(verdicts_total, confirmed + refuted)
                is_completed = payload.get("completed", True) is not False
                skeptic_invoked_findings += invoked_n
                if is_completed:
                    skeptic_confirmed += confirmed
                    skeptic_refuted += refuted
            elif ev.event_type == "review.skeptic_skipped":
                has_skeptic_events = True
                skip_reason = str(payload.get("skip_reason") or "").strip().lower()
                skipped_n = _safe_nonneg_int(payload.get("candidates", 0))
                if skip_reason == "same_model":
                    skeptic_skipped_same_model += skipped_n
                elif skip_reason in {"unknown_default", "unknown_model"}:
                    skeptic_skipped_unknown_model += skipped_n

    if has_skeptic_events:
        # Use completed Skeptic verdicts as the denominator so skipped or errored runs
        # never distort the refutation rate.
        skeptic_completed = skeptic_confirmed + skeptic_refuted
        if skeptic_completed > 0:
            false_positive_filter_rate = round(skeptic_refuted / skeptic_completed, 4)
        else:
            false_positive_filter_rate = 0.0
    elif blocking_findings_evaluated_count > 0:
        refuted_blocking = sum(
            1
            for finding in blocking_evaluated
            if finding.disposition == FindingDisposition.REFUTED_BY_VERIFIER
        )
        false_positive_filter_rate = round(refuted_blocking / blocking_findings_evaluated_count, 4)
    else:
        false_positive_filter_rate = 0.0

    coding_samples = [run.coding_ms for run in delivery_runs if run.coding_ms > 0]
    review_samples = [run.review_ms for run in delivery_runs if run.review_ms > 0]
    autofix_samples = [run.autofix_ms for run in delivery_runs if run.autofix_ms > 0]
    verify_samples = [run.verify_ms for run in delivery_runs if run.verify_ms > 0]

    return TelemetryReport(
        total_runs=total_runs,
        merged_runs=merged_runs,
        active_runs=active_runs,
        needs_human_runs=needs_human_runs,
        aborted_runs=aborted_runs,
        reviewed_runs_count=reviewed_runs_count,
        human_intervened_runs_count=human_intervened_runs_count,
        blocking_findings_evaluated_count=blocking_findings_evaluated_count,
        scope_downgraded_findings_count=scope_downgraded_findings_count,
        first_pass_review_rate=first_pass_rate,
        avg_autofix_rounds=avg_autofix,
        human_intervention_rate=intervention_rate,
        findings_refuted_count=findings_refuted_count,
        false_positive_filter_rate=false_positive_filter_rate,
        skeptic_invoked_findings=skeptic_invoked_findings,
        skeptic_confirmed=skeptic_confirmed,
        skeptic_refuted=skeptic_refuted,
        skeptic_skipped_same_model=skeptic_skipped_same_model,
        skeptic_skipped_unknown_model=skeptic_skipped_unknown_model,
        coding_latency=compute_percentiles(coding_samples),
        review_latency=compute_percentiles(review_samples),
        autofix_latency=compute_percentiles(autofix_samples),
        verify_latency=compute_percentiles(verify_samples),
    )
