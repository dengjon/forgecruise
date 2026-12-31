"""Failure clustering and read-only Suggestion advisor over structured gate and step enums."""

from __future__ import annotations

import re
import shlex
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from forgecruise.config import LessonPolicyConfig
from forgecruise.engine._helpers import classify_runner_identity_relation
from forgecruise.harness.lesson_health import compute_lesson_health
from forgecruise.harness.telemetry import (
    compute_telemetry,
    filter_delivery_runs,
    filter_events_for_runs,
    filter_findings_for_runs,
)
from forgecruise.models import (
    LESSON_ID_PATTERN,
    CheckStatus,
    ClusterEvidence,
    EffectiveRunnerIdentity,
    FailureCluster,
    FindingDisposition,
    HarnessSnapshot,
    Lesson,
    LessonHealthFlag,
    LessonHealthSummary,
    LessonStatus,
    NeedsHumanGate,
    ResearchPortfolioSummary,
    ReviewFinding,
    RunPhase,
    RunRecord,
    RuntimeEvent,
    SpecContract,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    Suggestion,
    SuggestionSeverity,
    TelemetryReport,
    TimelineStep,
)
from forgecruise.projections import (
    LEGACY_RETRY_SUPERSEDED_REASON,
    RETRY_SUPERSEDED_SUFFIX,
    _sanitize_cli_project_flag,
    parse_iso_utc,
    redact_text,
)

_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+")

MAX_CLUSTER_EVIDENCE = 5
MAX_EVIDENCE_EXCERPT_CHARS = 400

EXPECTED_NON_FAILURE_GATES: frozenset[NeedsHumanGate] = frozenset(
    {
        NeedsHumanGate.SPEC_REVIEW_REQUIRED,
        NeedsHumanGate.AWAITING_PR_APPROVAL,
        NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
    }
)

_STEP_KIND_CLUSTER_MAP: dict[StepKind, tuple[str, str]] = {
    StepKind.VERIFY: ("gate:circuit_breaker:verify", "verification"),
    StepKind.REVIEW: ("gate:circuit_breaker:review", "review"),
    StepKind.MERGE: ("gate:circuit_breaker:merge", "merge"),
    StepKind.CODING: ("gate:circuit_breaker:coding", "coding"),
    StepKind.AUTOFIX: ("gate:circuit_breaker:autofix", "autofix"),
    StepKind.PATH_CHECK: ("gate:circuit_breaker:path_check", "boundary"),
    StepKind.PR_SYNC: ("gate:circuit_breaker:pr_sync", "pr_sync"),
    StepKind.RECOVERY: ("gate:circuit_breaker:recovery", "recovery"),
}

_STEP_KIND_CATEGORY_MAP: dict[StepKind, str] = {
    kind: cat for kind, (_gate_key, cat) in _STEP_KIND_CLUSTER_MAP.items()
}

_SKIP_STEP_INSPECTION_CODES: frozenset[str] = frozenset(
    {
        StepOutcomeCode.BOUNDARY_VIOLATION.value,
        StepOutcomeCode.REVIEW_BLOCKED.value,
    }
)


def _bound_redacted_excerpt(raw: str, max_chars: int = MAX_EVIDENCE_EXCERPT_CHARS) -> str:
    """Redact secrets before bounding an evidence excerpt to `max_chars` characters."""
    if not raw or max_chars <= 0:
        return ""
    cleaned = redact_text(raw).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - 3].rstrip()}..."


def _format_step_summary(step: TimelineStep) -> str:
    """Build a concise step failure summary carrying dual local+remote facets when both fail."""
    base = " ".join(step.summary.split()) or f"{step.kind.value} failed"
    if step.kind == StepKind.VERIFY:
        has_local_fail = step.local_exit_code is not None and step.local_exit_code != 0
        has_remote_fail = step.remote_checks_status == CheckStatus.FAILED
        if has_local_fail and has_remote_fail:
            return f"{base} (local_exit_code={step.local_exit_code}, remote_checks=failed)"
    return base


def _evidence_sort_key(
    *,
    occurred_at: str | None,
    project_id: str | None,
    run_id: str,
    seq: int,
    item_id: str,
) -> tuple[int, float, str, str, int, str]:
    """Deterministic newest-first sort key: timestamp, then `(run_uid, seq, item_id)`."""
    dt = parse_iso_utc(occurred_at)
    has_ts = 1 if dt is not None else 0
    ts_val = dt.timestamp() if dt is not None else 0.0
    return (has_ts, ts_val, (project_id or "").strip(), run_id, seq, item_id)


def _merged_evidence_sort_key(
    ev: ClusterEvidence,
) -> tuple[int, float, str, str, int, str, str]:
    """Deterministic newest-first sort key for merging `ClusterEvidence` across projects."""
    dt = parse_iso_utc(ev.occurred_at)
    has_ts = 1 if dt is not None else 0
    ts_val = dt.timestamp() if dt is not None else 0.0
    return (
        has_ts,
        ts_val,
        (ev.project_id or "").strip(),
        ev.run_id,
        ev.round_num if ev.round_num is not None else -1,
        ev.step_id or "",
        ev.summary,
    )


@dataclass
class _ClusterBucket:
    cluster_key: str
    category: str
    occurrence_count: int = 0
    attempts: set[tuple[str, str]] = field(default_factory=set)
    deliveries: set[tuple[str, str]] = field(default_factory=set)
    specs: set[str] = field(default_factory=set)
    projects: set[str] = field(default_factory=set)
    measured_ms: int = 0
    measured_count: int = 0
    sample_title: str = ""
    sample_reason: str = ""
    evidence_candidates: list[tuple[tuple[int, float, str, str, int, str], ClusterEvidence]] = (
        field(default_factory=list)
    )


def _strip_retry_superseded_suffix(raw: str) -> str:
    """Strip only a single trailing `' (superseded by human retry)'` suffix."""
    cleaned = raw.strip()
    if cleaned.endswith(RETRY_SUPERSEDED_SUFFIX):
        return cleaned[: -len(RETRY_SUPERSEDED_SUFFIX)].rstrip()
    return cleaned


def _is_placeholder_gate_reason(raw: str | None) -> bool:
    """Return True for empty/whitespace or bare legacy `'Superseded by human retry.'` reasons."""
    cleaned = (raw or "").strip()
    if not cleaned or cleaned == LEGACY_RETRY_SUPERSEDED_REASON:
        return True
    stripped = _strip_retry_superseded_suffix(cleaned)
    return not stripped or stripped == LEGACY_RETRY_SUPERSEDED_REASON


def _is_compatible_needs_human_event(
    run: RunRecord,
    event: RuntimeEvent,
    *,
    project_id: str | None = None,
) -> bool:
    """Check whether `event` is a compatible `run.needs_human` event for `run`."""
    if event.event_type != "run.needs_human" or run.needs_human_gate is None:
        return False
    ev_run_id = (event.run_id or "").strip()
    if not ev_run_id or ev_run_id != run.id.strip():
        return False

    run_proj = (run.project_id or project_id or "").strip()
    ev_proj = (event.project_id or "").strip()
    if ev_proj and ev_proj != run_proj:
        return False

    payload = event.payload if isinstance(event.payload, dict) else {}
    raw_gate = payload.get("gate")
    if raw_gate is not None:
        if not isinstance(raw_gate, str):
            return False
        norm_gate = raw_gate.strip().lower()
        if norm_gate and norm_gate != run.needs_human_gate.value:
            return False

    raw_rev = payload.get("pause_revision")
    if raw_rev is not None:
        if isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
            return False
        if run.pause_revision > 0 and raw_rev != run.pause_revision:
            return False

    return True


def resolve_gate_failure_reason(
    run: RunRecord,
    *,
    events: Sequence[RuntimeEvent] | None = None,
    failed_steps: Sequence[TimelineStep] | None = None,
    default: str | None = None,
    project_id: str | None = None,
) -> str:
    """Resolve and redact a run's gate failure reason, recovering legacy retry placeholders.

    Redacts the entire raw source string before stripping the trailing retry suffix so callers
    can safely extract titles or bounded excerpts without splitting multiline secrets.
    """
    if not _is_placeholder_gate_reason(run.status_reason):
        return _strip_retry_superseded_suffix(redact_text(run.status_reason))

    # 1. Latest compatible non-placeholder `run.needs_human` event `message` by event ID.
    if events and run.needs_human_gate is not None:
        best_event: RuntimeEvent | None = None
        for event in events:
            if not _is_compatible_needs_human_event(run, event, project_id=project_id):
                continue
            if _is_placeholder_gate_reason(event.message):
                continue
            if best_event is None or event.id >= best_event.id:
                best_event = event
        if best_event is not None:
            return _strip_retry_superseded_suffix(redact_text(best_event.message))

    # 2. Relevant failed TimelineStep.summary ordered by `seq`.
    if failed_steps:
        failed = [step for step in failed_steps if step.status == StepStatus.FAILED]
        if len(failed) > 1 and any(step.seq > 0 for step in failed):
            failed.sort(key=lambda step: (step.seq, step.started_at, step.id))
        candidate_step: TimelineStep | None = None
        if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
            path_steps = [step for step in failed if step.kind == StepKind.PATH_CHECK]
            candidate_step = path_steps[-1] if path_steps else None
        elif failed:
            candidate_step = failed[-1]
        if candidate_step is not None and not _is_placeholder_gate_reason(candidate_step.summary):
            return _strip_retry_superseded_suffix(redact_text(candidate_step.summary))

    # 3. Default fallback.
    if default is not None:
        return redact_text(default)
    if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
        return "Unauthorized path modification"
    if run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
        return "Autofix rounds exhausted"
    return f"Run ended in {run.phase.value}"


def _summarize_gate_title(reason: str, fallback: str, *, max_len: int = 120) -> str:
    """Return a concise single-line title from the first non-empty sentence/line of `reason`."""
    safe_reason = redact_text(reason)
    first_line = next((line.strip() for line in safe_reason.splitlines() if line.strip()), "")
    if not first_line:
        first_line = fallback
    first_sentence = _SENTENCE_BREAK_RE.split(first_line, maxsplit=1)[0].strip()
    cleaned = " ".join(first_sentence.split()) or fallback
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 3].rstrip()}..."


def _index_needs_human_events_by_run(
    runs: Sequence[RunRecord],
    events: Sequence[RuntimeEvent] | None,
    *,
    project_id: str | None = None,
) -> dict[tuple[str, str], list[RuntimeEvent]]:
    """Index `run.needs_human` events by normalized `(project_id, run_id)` without cross-leak."""
    if not runs or not events:
        return {}
    indexed: dict[tuple[str, str], list[RuntimeEvent]] = defaultdict(list)
    eff_key_to_rkey: dict[tuple[str, str], tuple[str, str]] = {}
    distinct_eff_projects: set[str] = set()
    for run in runs:
        rkey = _run_key(run.project_id, run.id)
        eff_proj = (run.project_id or project_id or "").strip()
        distinct_eff_projects.add(eff_proj)
        eff_key_to_rkey[(eff_proj, run.id.strip())] = rkey

    single_eff_project = (
        next(iter(distinct_eff_projects)) if len(distinct_eff_projects) == 1 else None
    )

    for event in events:
        if event.event_type != "run.needs_human":
            continue
        ev_run_id = (event.run_id or "").strip()
        if not ev_run_id:
            continue
        ev_proj = (event.project_id or "").strip()
        if ev_proj:
            target = eff_key_to_rkey.get((ev_proj, ev_run_id))
        elif single_eff_project is not None:
            target = eff_key_to_rkey.get((single_eff_project, ev_run_id))
        else:
            target = eff_key_to_rkey.get(("", ev_run_id))
        if target is not None:
            indexed[target].append(event)
    return indexed


def _run_key(project_id: str | None, run_id: str) -> tuple[str, str]:
    return ((project_id or "").strip(), run_id)


def _index_failed_steps_by_run(
    runs: Sequence[RunRecord],
    *,
    steps: Sequence[TimelineStep] | None = None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None = None,
) -> dict[tuple[str, str], list[TimelineStep]]:
    """Index failed timeline steps by `(project_id, run_id)` without altering `TimelineStep`."""
    indexed: dict[tuple[str, str], list[TimelineStep]] = defaultdict(list)
    distinct_projects = {(run.project_id or "").strip() for run in runs}
    single_project_id = next(iter(distinct_projects)) if len(distinct_projects) == 1 else None
    run_keys = {_run_key(run.project_id, run.id) for run in runs}

    if steps_by_run is not None:
        for raw_key, run_steps in steps_by_run.items():
            failed = [step for step in run_steps if step.status == StepStatus.FAILED]
            if not failed:
                continue
            if isinstance(raw_key, tuple):
                norm_key = ((raw_key[0] or "").strip(), raw_key[1])
                if norm_key in run_keys:
                    indexed[norm_key].extend(failed)
            else:
                if single_project_id is not None:
                    norm_key = (single_project_id, raw_key)
                    if norm_key in run_keys:
                        indexed[norm_key].extend(failed)
                else:
                    norm_key = ("", raw_key)
                    if norm_key in run_keys:
                        indexed[norm_key].extend(failed)

    if steps:
        for step in steps:
            if step.status != StepStatus.FAILED:
                continue
            if single_project_id is not None:
                norm_key = (single_project_id, step.run_id)
            else:
                norm_key = ("", step.run_id)
            if norm_key in run_keys:
                indexed[norm_key].append(step)

    for run_steps in indexed.values():
        if len(run_steps) > 1 and any(step.seq > 0 for step in run_steps):
            run_steps.sort(key=lambda step: (step.seq, step.started_at, step.id))

    return indexed


def cluster_failures(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    *,
    steps: Sequence[TimelineStep] | None = None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None = None,
    events: Sequence[RuntimeEvent] | None = None,
    project_id: str | None = None,
    merged_spec_ids: set[str] | None = None,
    max_evidence: int = MAX_CLUSTER_EVIDENCE,
    research_run_keys: Collection[tuple[str | None, str]] | None = None,
) -> list[FailureCluster]:
    """Group non-mixing human-gate pauses, blocking findings, and failed timeline steps."""
    delivery_runs = filter_delivery_runs(
        runs,
        research_run_keys=research_run_keys,
        default_project_id=project_id,
    )
    run_by_key = {_run_key(run.project_id, run.id): run for run in delivery_runs}
    failed_steps_by_run = _index_failed_steps_by_run(
        delivery_runs,
        steps=steps,
        steps_by_run=steps_by_run,
    )
    needs_human_events_by_run = _index_needs_human_events_by_run(
        delivery_runs,
        events,
        project_id=project_id,
    )

    merged_deliveries_from_runs: set[tuple[str, str]] = set()
    for run in delivery_runs:
        if run.phase == RunPhase.MERGED:
            eff_proj = (run.project_id or project_id or "").strip()
            merged_deliveries_from_runs.add((eff_proj, run.spec_id.strip().upper()))
    merged_spec_ids_upper = (
        {spec_id.strip().upper() for spec_id in merged_spec_ids if spec_id.strip()}
        if merged_spec_ids
        else set()
    )

    buckets: dict[str, _ClusterBucket] = {}

    def _bucket(key: str, category: str) -> _ClusterBucket:
        existing = buckets.get(key)
        if existing is None:
            existing = _ClusterBucket(cluster_key=key, category=category)
            buckets[key] = existing
        return existing

    # 1. Human-gate pauses (`gate:*`) — counted strictly per gated delivery run.
    # Expected human decision pauses (`SPEC_REVIEW_REQUIRED`, `AWAITING_PR_APPROVAL`,
    # `RESEARCH_DECISION_REQUIRED`) never produce failure clusters.
    for run in delivery_runs:
        if run.needs_human_gate in EXPECTED_NON_FAILURE_GATES:
            continue
        rkey = _run_key(run.project_id, run.id)
        eff_proj = (run.project_id or project_id or "").strip()
        spec_upper = run.spec_id.strip().upper()
        failed_steps = failed_steps_by_run.get(rkey, [])
        occurred_at = run.finished_at or run.updated_at or run.started_at

        if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
            key = "gate:path_boundary_violation"
            bucket = _bucket(key, "boundary")
            bucket.occurrence_count += 1
            bucket.attempts.add((eff_proj, run.id))
            bucket.deliveries.add((eff_proj, spec_upper))
            bucket.specs.add(run.spec_id)
            if eff_proj:
                bucket.projects.add(eff_proj)
            reason = resolve_gate_failure_reason(
                run,
                events=needs_human_events_by_run.get(rkey, ()),
                failed_steps=failed_steps,
                default="Unauthorized path modification",
                project_id=eff_proj or None,
            )
            title = _summarize_gate_title(reason, "Unauthorized path modification")
            bounded_reason = _bound_redacted_excerpt(reason)
            if not bucket.sample_reason:
                bucket.sample_reason = bounded_reason
                bucket.sample_title = title
            path_steps = [s for s in failed_steps if s.kind == StepKind.PATH_CHECK]
            path_step = path_steps[-1] if path_steps else None
            ev_seq = path_step.seq if path_step is not None else -1
            ev = ClusterEvidence(
                project_id=eff_proj or None,
                spec_id=run.spec_id,
                run_id=run.id,
                step_id=path_step.id if path_step is not None else None,
                step_kind=StepKind.PATH_CHECK if path_step is not None else None,
                outcome_code=path_step.outcome_code if path_step is not None else None,
                round_num=path_step.round_num if path_step is not None else run.autofix_round,
                summary=title,
                excerpt=(
                    _bound_redacted_excerpt(path_step.output_excerpt)
                    if (path_step is not None and path_step.output_excerpt.strip())
                    else bounded_reason
                ),
                duration_ms=None,
                duration_measured=False,
                occurred_at=(
                    (path_step.finished_at or path_step.started_at or occurred_at)
                    if path_step is not None
                    else occurred_at
                ),
            )
            bucket.evidence_candidates.append(
                (
                    _evidence_sort_key(
                        occurred_at=ev.occurred_at,
                        project_id=eff_proj,
                        run_id=run.id,
                        seq=ev_seq,
                        item_id=path_step.id if path_step is not None else run.id,
                    ),
                    ev,
                )
            )
        elif run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
            last_failed: TimelineStep | None = None
            if failed_steps:
                last_failed = failed_steps[-1]
                key, cat = _STEP_KIND_CLUSTER_MAP.get(
                    last_failed.kind,
                    ("gate:circuit_breaker:unknown", "unknown"),
                )
            else:
                key, cat = ("gate:circuit_breaker:unknown", "unknown")

            bucket = _bucket(key, cat)
            bucket.occurrence_count += 1
            bucket.attempts.add((eff_proj, run.id))
            bucket.deliveries.add((eff_proj, spec_upper))
            bucket.specs.add(run.spec_id)
            if eff_proj:
                bucket.projects.add(eff_proj)
            reason = resolve_gate_failure_reason(
                run,
                events=needs_human_events_by_run.get(rkey, ()),
                failed_steps=failed_steps,
                default="Autofix rounds exhausted",
                project_id=eff_proj or None,
            )
            title = _summarize_gate_title(reason, "Autofix rounds exhausted")
            bounded_reason = _bound_redacted_excerpt(reason)
            if not bucket.sample_reason:
                bucket.sample_reason = bounded_reason
                bucket.sample_title = title
            ev_seq = last_failed.seq if last_failed is not None else -1
            ev = ClusterEvidence(
                project_id=eff_proj or None,
                spec_id=run.spec_id,
                run_id=run.id,
                step_id=last_failed.id if last_failed is not None else None,
                step_kind=last_failed.kind if last_failed is not None else None,
                outcome_code=last_failed.outcome_code if last_failed is not None else None,
                round_num=last_failed.round_num if last_failed is not None else run.autofix_round,
                summary=title,
                excerpt=(
                    _bound_redacted_excerpt(last_failed.output_excerpt)
                    if (last_failed is not None and last_failed.output_excerpt.strip())
                    else bounded_reason
                ),
                duration_ms=None,
                duration_measured=False,
                occurred_at=(
                    (last_failed.finished_at or last_failed.started_at or occurred_at)
                    if last_failed is not None
                    else occurred_at
                ),
            )
            bucket.evidence_candidates.append(
                (
                    _evidence_sort_key(
                        occurred_at=ev.occurred_at,
                        project_id=eff_proj,
                        run_id=run.id,
                        seq=ev_seq,
                        item_id=last_failed.id if last_failed is not None else run.id,
                    ),
                    ev,
                )
            )

    # 2. Deduplicated blocking findings (`review:<category>`) — strictly separate from gates/steps.
    seen_finding_origins: set[tuple[str, str, str]] = set()
    for rkey, finding in filter_findings_for_runs(delivery_runs, findings):
        if finding.disposition != FindingDisposition.ACTIVE or not finding.severity.blocks_merge:
            continue
        origin_id = (finding.origin_finding_id or finding.id).strip()
        dedupe_key = (rkey[0], finding.run_id, origin_id)
        if dedupe_key in seen_finding_origins:
            continue
        seen_finding_origins.add(dedupe_key)

        key = f"review:{finding.category}"
        bucket = _bucket(key, finding.category)
        bucket.occurrence_count += 1
        parent_run = run_by_key.get(rkey)
        eff_proj = (
            (parent_run.project_id or project_id or "").strip()
            if parent_run is not None
            else (project_id or "").strip()
        )
        bucket.attempts.add((eff_proj, finding.run_id))
        if parent_run is not None:
            bucket.specs.add(parent_run.spec_id)
            bucket.deliveries.add((eff_proj, parent_run.spec_id.strip().upper()))
        if eff_proj:
            bucket.projects.add(eff_proj)
        finding_title = " ".join(finding.title.split()) or finding.category
        finding_reason = f"{finding.title}: {finding.detail}".strip(": ")
        if not bucket.sample_reason:
            bucket.sample_reason = finding_reason
            bucket.sample_title = finding_title

        ev_occurred = (
            (parent_run.finished_at or parent_run.updated_at or parent_run.started_at)
            if parent_run is not None
            else None
        )
        ev = ClusterEvidence(
            project_id=eff_proj or None,
            spec_id=parent_run.spec_id if parent_run is not None else "",
            run_id=finding.run_id,
            step_id=None,
            step_kind=StepKind.REVIEW,
            outcome_code=None,
            round_num=finding.round_num,
            summary=finding_title,
            excerpt=_bound_redacted_excerpt(finding.detail or finding.title),
            duration_ms=None,
            duration_measured=False,
            occurred_at=ev_occurred,
        )
        bucket.evidence_candidates.append(
            (
                _evidence_sort_key(
                    occurred_at=ev_occurred,
                    project_id=eff_proj,
                    run_id=finding.run_id,
                    seq=finding.round_num,
                    item_id=finding.id,
                ),
                ev,
            )
        )

    # 3. Failed timeline steps (`step:<kind>:<outcome_code|unknown>`) — zero regex inference,
    #    coexisting separately from gate and finding clusters (never mixing counts).
    seen_step_ids: set[tuple[str, str, str]] = set()
    for rkey, failed_steps in failed_steps_by_run.items():
        parent_run = run_by_key.get(rkey)
        if parent_run is None:
            continue
        eff_proj = (parent_run.project_id or project_id or "").strip()
        spec_upper = parent_run.spec_id.strip().upper()
        for step in failed_steps:
            step_dedupe = (eff_proj, parent_run.id, step.id)
            if step_dedupe in seen_step_ids:
                continue
            seen_step_ids.add(step_dedupe)

            raw_code = (step.outcome_code or "").strip().lower()
            outcome_key = raw_code or "unknown"
            key = f"step:{step.kind.value}:{outcome_key}"
            cat = _STEP_KIND_CATEGORY_MAP.get(step.kind, step.kind.value)
            bucket = _bucket(key, cat)
            bucket.occurrence_count += 1
            bucket.attempts.add((eff_proj, parent_run.id))
            bucket.deliveries.add((eff_proj, spec_upper))
            bucket.specs.add(parent_run.spec_id)
            if eff_proj:
                bucket.projects.add(eff_proj)
            if step.duration_measured:
                bucket.measured_ms += max(0, int(step.duration_ms))
                bucket.measured_count += 1

            step_summary = _format_step_summary(step)
            ev_occurred = (
                step.finished_at
                or step.started_at
                or parent_run.finished_at
                or parent_run.updated_at
                or parent_run.started_at
            )
            ev = ClusterEvidence(
                project_id=eff_proj or None,
                spec_id=parent_run.spec_id,
                run_id=parent_run.id,
                step_id=step.id,
                step_kind=step.kind,
                outcome_code=step.outcome_code,
                round_num=step.round_num,
                summary=step_summary,
                excerpt=_bound_redacted_excerpt(step.output_excerpt),
                duration_ms=max(0, int(step.duration_ms)) if step.duration_measured else None,
                duration_measured=bool(step.duration_measured),
                occurred_at=ev_occurred,
            )
            bucket.evidence_candidates.append(
                (
                    _evidence_sort_key(
                        occurred_at=ev_occurred,
                        project_id=eff_proj,
                        run_id=parent_run.id,
                        seq=step.seq,
                        item_id=step.id,
                    ),
                    ev,
                )
            )

    ev_limit = max(1, int(max_evidence))
    clusters: list[FailureCluster] = []
    for key, bucket in buckets.items():
        sorted_evidence = sorted(
            bucket.evidence_candidates,
            key=lambda pair: pair[0],
            reverse=True,
        )
        latest_evidence = [ev for _, ev in sorted_evidence[:ev_limit]]

        if key.startswith("step:") and latest_evidence:
            sample_reason = latest_evidence[0].summary
            sample_title = _summarize_gate_title(
                sample_reason,
                f"{bucket.category} step failed",
            )
        else:
            sample_reason = bucket.sample_reason
            sample_title = bucket.sample_title

        merged_count = sum(
            1
            for (proj, spec_up) in bucket.deliveries
            if (proj, spec_up) in merged_deliveries_from_runs or spec_up in merged_spec_ids_upper
        )
        cluster_proj_id = next(iter(bucket.projects)) if len(bucket.projects) == 1 else None
        clusters.append(
            FailureCluster(
                cluster_key=key,
                project_id=cluster_proj_id,
                category=bucket.category,
                count=bucket.occurrence_count,
                affected_specs=sorted(bucket.specs),
                sample_title=sample_title,
                sample_reason=sample_reason,
                occurrence_count=bucket.occurrence_count,
                affected_attempts=len(bucket.attempts),
                affected_deliveries=len(bucket.deliveries),
                merged_deliveries=merged_count,
                measured_ms=bucket.measured_ms,
                measured_count=bucket.measured_count,
                latest_evidence=latest_evidence,
            )
        )
    return sorted(clusters, key=lambda item: (-item.count, item.cluster_key))


def merge_failure_clusters(
    clusters: Sequence[FailureCluster],
    *,
    max_evidence: int = MAX_CLUSTER_EVIDENCE,
) -> list[FailureCluster]:
    """Merge per-project `FailureCluster` records across disjoint projects preserving all fields."""
    if not clusters:
        return []
    grouped: dict[str, list[FailureCluster]] = defaultdict(list)
    for cluster in clusters:
        grouped[cluster.cluster_key].append(cluster)

    ev_limit = max(1, int(max_evidence))
    merged: list[FailureCluster] = []
    for key, items in grouped.items():
        first = items[0]
        projects = {item.project_id for item in items if item.project_id}
        affected_specs = sorted({spec for item in items for spec in item.affected_specs})
        combined_evidence = [ev for item in items for ev in item.latest_evidence]
        combined_evidence.sort(key=_merged_evidence_sort_key, reverse=True)
        latest_evidence = combined_evidence[:ev_limit]

        total_count = sum(item.count for item in items)
        total_occurrences = sum(
            item.occurrence_count if item.occurrence_count > 0 else item.count for item in items
        )
        total_attempts = sum(item.affected_attempts for item in items)
        total_deliveries = sum(item.affected_deliveries for item in items)
        total_merged = sum(item.merged_deliveries for item in items)
        total_measured_ms = sum(item.measured_ms for item in items)
        total_measured_count = sum(item.measured_count for item in items)

        if key.startswith("step:") and latest_evidence:
            sample_reason = latest_evidence[0].summary
            sample_title = _summarize_gate_title(
                sample_reason,
                first.sample_title or f"{first.category} step failed",
            )
        else:
            sample_title = first.sample_title
            sample_reason = first.sample_reason

        merged.append(
            FailureCluster(
                cluster_key=key,
                project_id=next(iter(projects)) if len(projects) == 1 else None,
                category=first.category,
                count=total_count,
                affected_specs=affected_specs,
                sample_title=sample_title,
                sample_reason=sample_reason,
                occurrence_count=total_occurrences,
                affected_attempts=total_attempts,
                affected_deliveries=total_deliveries,
                merged_deliveries=total_merged,
                measured_ms=total_measured_ms,
                measured_count=total_measured_count,
                latest_evidence=latest_evidence,
            )
        )
    return sorted(merged, key=lambda item: (-item.count, item.cluster_key))


@dataclass(frozen=True)
class DiagnosticAdvisory:
    """Shared read-only advisory emitted by both `doctor` and Harness diagnostics."""

    code: str
    category: str
    severity: SuggestionSeverity
    title: str
    evidence: str
    action_hint: str
    cli_command: str


def collect_review_and_coverage_advisories(
    *,
    runs: Sequence[RunRecord],
    findings: Sequence[ReviewFinding],
    events: Sequence[RuntimeEvent] = (),
    coding_identity: EffectiveRunnerIdentity | None = None,
    review_identity: EffectiveRunnerIdentity | None = None,
    cli_project_flag: str = "",
) -> tuple[list[DiagnosticAdvisory], float | None]:
    """Build non-fatal read-only advisories for runner diversity, Round-1+ passes, and Tier-1 gaps.

    Returns `(advisories, observed_min_tier1_coverage)` where `observed_min_tier1_coverage` is
    `None` whenever historical Tier-1 coverage ratios are unknown (never fabricating `1.0`).
    """
    advisories: list[DiagnosticAdvisory] = []
    safe_flag = _sanitize_cli_project_flag(cli_project_flag)

    # 1. Exact same known (runner_kind, model) for coding and review.
    if (
        coding_identity is not None
        and review_identity is not None
        and coding_identity.runner_kind.strip().lower() != "mock"
        and classify_runner_identity_relation(coding_identity, review_identity) == "same_model"
    ):
        runner_name = redact_text(coding_identity.runner_kind)
        model_name = redact_text(coding_identity.requested_model or "")
        advisories.append(
            DiagnosticAdvisory(
                code="same_model_coding_review",
                category="review_diversity",
                severity=SuggestionSeverity.MEDIUM,
                title="Configure a heterogeneous review_runner or review_model",
                evidence=(
                    f"Coding and Independent Review both resolve to {runner_name}/{model_name} "
                    "(identity_certainty=known)."
                ),
                action_hint=(
                    "Set a distinct review_runner or review_model in project configuration to "
                    "reduce same-model blind spots while preserving strict 0-Lessons Epistemic "
                    "Reviewer Isolation."
                ),
                cli_command=f"forgecruise doctor{safe_flag}",
            )
        )

    # 2. Observed Tier-1 coverage truncation events (never fabricating 1.0 when unknown).
    included_events = filter_events_for_runs(runs, events)
    tier1_trunc_events: list[RuntimeEvent] = []
    observed_ratios: list[float] = []
    for _rkey, ev in included_events:
        if ev.event_type != "review.coverage_truncated":
            continue
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        t1_bytes = payload.get("tier1_truncated_bytes", 0)
        if isinstance(t1_bytes, int) and not isinstance(t1_bytes, bool) and t1_bytes > 0:
            tier1_trunc_events.append(ev)
        raw_ratio = payload.get("tier1_coverage_ratio")
        if isinstance(raw_ratio, (int, float)) and not isinstance(raw_ratio, bool):
            observed_ratios.append(float(raw_ratio))

    observed_min_tier1_coverage: float | None = min(observed_ratios) if observed_ratios else None

    if len(tier1_trunc_events) >= 2:
        affected_specs = sorted({ev.spec_id for ev in tier1_trunc_events if ev.spec_id})
        spec_list = ", ".join(affected_specs[:5]) if affected_specs else "recent runs"
        cov_label = (
            f"{observed_min_tier1_coverage * 100.0:.1f}%"
            if observed_min_tier1_coverage is not None
            else "unknown (None)"
        )
        fail_closed_hit = any(
            isinstance(ev.payload, dict) and bool(ev.payload.get("fail_closed"))
            for ev in tier1_trunc_events
        )
        advisories.append(
            DiagnosticAdvisory(
                code="recurring_tier1_coverage_truncation",
                category="review_coverage",
                severity=SuggestionSeverity.HIGH if fail_closed_hit else SuggestionSeverity.MEDIUM,
                title="Mitigate recurring Tier-1 review diff truncation",
                evidence=(
                    f"{len(tier1_trunc_events)} review.coverage_truncated event(s) reported "
                    f"uncovered Tier-1 bytes across {spec_list} "
                    f"(min observed Tier-1 coverage: {cov_label})."
                ),
                action_hint=(
                    "Decompose oversized Specs into smaller PRs or tune "
                    "review_policy.max_review_shards / max_coverage_recovery_shards."
                ),
                cli_command=f"forgecruise harness diagnose{safe_flag}",
            )
        )

    # 3. Persistent zero-finding Round-1+ passes across historical multi-round runs.
    run_list = list(runs)
    multi_round_runs = [
        run
        for run in run_list
        if run.autofix_round >= 1 and run.review_ms > 0 and not run.phase.is_transient
    ]
    if len(multi_round_runs) >= 3:
        included_findings = filter_findings_for_runs(run_list, list(findings))
        r1_plus_run_keys = {rkey for rkey, finding in included_findings if finding.round_num >= 1}
        zero_r1_runs = [
            run
            for run in multi_round_runs
            if _run_key(run.project_id, run.id) not in r1_plus_run_keys
        ]
        if len(zero_r1_runs) == len(multi_round_runs):
            cov_note = (
                f"min observed Tier-1 coverage={observed_min_tier1_coverage * 100.0:.1f}%"
                if observed_min_tier1_coverage is not None
                else "historical coverage=None (unknown)"
            )
            advisories.append(
                DiagnosticAdvisory(
                    code="persistent_zero_finding_round1_plus",
                    category="review_quality",
                    severity=SuggestionSeverity.MEDIUM,
                    title="Audit persistent zero-finding Round-1+ review passes",
                    evidence=(
                        f"{len(zero_r1_runs)}/{len(multi_round_runs)} historical multi-round "
                        f"run(s) recorded zero findings in Round 1+ passes ({cov_note})."
                    ),
                    action_hint=(
                        "Inspect Round-1+ LEDGER_AUDIT and DELTA_ATTACK behavior or configure "
                        "a heterogeneous review_runner / review_model."
                    ),
                    cli_command=f"forgecruise doctor{safe_flag}",
                )
            )

    return advisories, observed_min_tier1_coverage


def generate_suggestions(
    *,
    telemetry: TelemetryReport,
    clusters: list[FailureCluster],
    runs: list[RunRecord],
    lessons: list[Lesson],
    lesson_health: Sequence[LessonHealthSummary] = (),
    cli_project_flag: str = "",
    resolved_spec_ids: set[str] | None = None,
    findings: Sequence[ReviewFinding] = (),
    events: Sequence[RuntimeEvent] = (),
    coding_identity: EffectiveRunnerIdentity | None = None,
    review_identity: EffectiveRunnerIdentity | None = None,
) -> list[Suggestion]:
    """Produce deterministic, shell-safe read-only engineering improvement suggestions."""
    _ = telemetry  # Kept in signature for API parity; no hardcoded latency nagging.
    suggestions: list[Suggestion] = []
    safe_flag = _sanitize_cli_project_flag(cli_project_flag)
    resolved_ids = (
        {spec_id.strip().upper() for spec_id in resolved_spec_ids if spec_id.strip()}
        if resolved_spec_ids
        else set()
    )

    def _add(
        *,
        category: str,
        severity: SuggestionSeverity,
        title: str,
        evidence: str,
        action_hint: str,
        cli_command: str,
        resolved: bool = False,
    ) -> None:
        idx = len(suggestions) + 1
        suggestions.append(
            Suggestion(
                id=f"SUG-{idx:03d}",
                category=category,
                severity=severity,
                title=title,
                evidence=evidence,
                action_hint=action_hint,
                cli_command=cli_command,
                resolved=resolved,
            )
        )

    for cluster in clusters:
        all_resolved = bool(
            resolved_ids
            and cluster.affected_specs
            and all(spec_id.strip().upper() in resolved_ids for spec_id in cluster.affected_specs)
        )
        unresolved_specs = [
            spec_id
            for spec_id in cluster.affected_specs
            if spec_id.strip().upper() not in resolved_ids
        ]
        target_spec: str | None = (
            unresolved_specs[0]
            if unresolved_specs
            else (cluster.affected_specs[0] if cluster.affected_specs else None)
        )

        if cluster.cluster_key == "gate:path_boundary_violation":
            cli_cmd = (
                f"forgecruise spec show {shlex.quote(target_spec)}{safe_flag}"
                if target_spec is not None
                else f"forgecruise spec list{safe_flag}"
            )
            _add(
                category="boundary",
                severity=(
                    SuggestionSeverity.LOW
                    if all_resolved
                    else (
                        SuggestionSeverity.HIGH if cluster.count >= 2 else SuggestionSeverity.MEDIUM
                    )
                ),
                title="Tighten or authorize explicit path boundaries on paused Specs",
                evidence=(
                    f"{cluster.count} run(s) paused on path_boundary_violation "
                    f"({', '.join(cluster.affected_specs)}): {cluster.sample_reason}"
                ),
                action_hint=(
                    "Review diff scope; for waivable pauses run "
                    "`forgecruise run approve-boundary <SPEC_ID> --sha <FULL_SHA>` on the owner "
                    "host to resume losslessly, or narrow coding instructions / list explicit "
                    "files in authorized_protected_paths before retrying."
                ),
                cli_command=cli_cmd,
                resolved=all_resolved,
            )
        elif cluster.cluster_key == "review:test_integrity":
            _add(
                category="test_integrity",
                severity=(
                    SuggestionSeverity.LOW
                    if all_resolved
                    else (
                        SuggestionSeverity.HIGH if cluster.count >= 2 else SuggestionSeverity.MEDIUM
                    )
                ),
                title="Harden test integrity guardrails and audit verification controls",
                evidence=(
                    f"{cluster.count} blocking 'test_integrity' finding(s) recorded across "
                    f"{', '.join(cluster.affected_specs) or 'recent runs'}: "
                    f"{cluster.sample_reason}"
                ),
                action_hint=(
                    "Audit modified/deleted tests and verification control files (`conftest.py`, "
                    "`pyproject.toml`, `vite.config.*`, etc.) for deselected tests or weakened "
                    "assertions; distill a Coding Lesson or set "
                    "`boundary_policy.test_integrity_mode: hard` if violations recur."
                ),
                cli_command=f"forgecruise lesson distill{safe_flag}",
                resolved=all_resolved,
            )
        elif cluster.cluster_key == "review:scope_drift":
            _add(
                category="scope_drift",
                severity=SuggestionSeverity.LOW if all_resolved else SuggestionSeverity.MEDIUM,
                title="Curb advisory scope drift and dot-omission typo paths",
                evidence=(
                    f"{cluster.count} blocking 'scope_drift' finding(s) recorded across "
                    f"{', '.join(cluster.affected_specs) or 'recent runs'}: "
                    f"{cluster.sample_reason}"
                ),
                action_hint=(
                    "Keep Spec `allowed_paths` focused on target modules, clean up unrelated "
                    "drive-by refactors or undotted typo directories (e.g. `github/` instead of "
                    "`.github/`), or set `boundary_policy.allowed_paths_mode: hard` for strict "
                    "gating."
                ),
                cli_command=f"forgecruise harness diagnose{safe_flag}",
                resolved=all_resolved,
            )
        elif cluster.cluster_key.startswith("gate:circuit_breaker"):
            cli_cmd = (
                f"forgecruise run retry {shlex.quote(target_spec)}{safe_flag}"
                if target_spec is not None
                else f"forgecruise run status{safe_flag}"
            )
            _add(
                category="convergence",
                severity=SuggestionSeverity.LOW if all_resolved else SuggestionSeverity.HIGH,
                title="Decompose stalled Specs or refine acceptance criteria",
                evidence=(
                    f"{cluster.count} run(s) tripped circuit breaker "
                    f"({', '.join(cluster.affected_specs)}): {cluster.sample_reason}"
                ),
                action_hint=(
                    "Inspect failing timeline steps; split multi-concern Specs using depends_on "
                    "or add concrete acceptance constraints before retrying."
                ),
                cli_command=cli_cmd,
                resolved=all_resolved,
            )
        elif cluster.cluster_key.startswith("review:") and cluster.count >= 2:
            _add(
                category="review_quality",
                severity=SuggestionSeverity.LOW if all_resolved else SuggestionSeverity.MEDIUM,
                title=f"Codify recurring '{cluster.category}' review findings into a Lesson",
                evidence=(
                    f"{cluster.count} blocking '{cluster.category}' finding(s) recorded across "
                    f"{', '.join(cluster.affected_specs) or 'recent runs'}."
                ),
                action_hint=(
                    "Distill and activate a scoped lesson under specs/lessons/ so Coding runs "
                    "avoid repeating this pattern on round 0."
                ),
                cli_command=f"forgecruise lesson distill{safe_flag}",
                resolved=all_resolved,
            )
        elif cluster.cluster_key.startswith("step:"):
            parts = cluster.cluster_key.split(":", 2)
            step_kind_str = parts[1] if len(parts) >= 2 else "step"
            outcome_key = parts[2] if len(parts) == 3 else "unknown"
            occ = cluster.occurrence_count or cluster.count
            latest_ev = cluster.latest_evidence[0] if cluster.latest_evidence else None
            ev_parts = [
                f"{occ} occurrence(s) across {cluster.affected_attempts} attempt(s) "
                f"and {cluster.affected_deliveries} delivery(ies)"
            ]
            if cluster.merged_deliveries > 0:
                ev_parts.append(f"({cluster.merged_deliveries} later merged)")
            if cluster.measured_count > 0:
                ev_parts.append(
                    f"[{cluster.measured_ms}ms across {cluster.measured_count} measured]"
                )
            if cluster.affected_specs:
                ev_parts.append(f"on {', '.join(cluster.affected_specs[:5])}")
            if latest_ev is not None:
                ev_parts.append(f"(latest failing attempt: {latest_ev.run_id})")
            step_evidence = " ".join(ev_parts)
            if cluster.sample_reason:
                step_evidence = f"{step_evidence}: {cluster.sample_reason}"

            spec_show_cmd = (
                f"forgecruise spec show {shlex.quote(target_spec)}{safe_flag}"
                if target_spec is not None
                else f"forgecruise run status{safe_flag}"
            )
            if outcome_key == StepOutcomeCode.PR_SYNC_ERROR.value:
                _add(
                    category="pr_sync",
                    severity=(
                        SuggestionSeverity.LOW
                        if all_resolved
                        else (SuggestionSeverity.HIGH if occ >= 2 else SuggestionSeverity.MEDIUM)
                    ),
                    title="Verify Git remote connectivity, credentials, and PR host health",
                    evidence=step_evidence,
                    action_hint=(
                        "Run `forgecruise doctor` to verify Git push credentials, remote "
                        "reachability, and PR host permissions; inspect the failing attempt's "
                        "PR sync error before retrying."
                    ),
                    cli_command=f"forgecruise doctor{safe_flag}",
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.REVIEW_RUNNER_ERROR.value:
                _add(
                    category="review_runner",
                    severity=(
                        SuggestionSeverity.LOW
                        if all_resolved
                        else (SuggestionSeverity.HIGH if occ >= 2 else SuggestionSeverity.MEDIUM)
                    ),
                    title="Diagnose Independent Review runner execution errors",
                    evidence=step_evidence,
                    action_hint=(
                        "Verify the configured review_runner binary, auth/quota, and structured "
                        "output health via `forgecruise doctor`; inspect the failing review "
                        "step output (Reviewer isolation remains strictly unchanged)."
                    ),
                    cli_command=f"forgecruise doctor{safe_flag}",
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.CODING_TIMEOUT.value:
                _add(
                    category="coding_timeout",
                    severity=(
                        SuggestionSeverity.LOW
                        if all_resolved
                        else (SuggestionSeverity.HIGH if occ >= 2 else SuggestionSeverity.MEDIUM)
                    ),
                    title="Scope down timed-out Specs or adjust coding_timeout_sec",
                    evidence=step_evidence,
                    action_hint=(
                        "Inspect the timed-out attempt's timeline and diff; split oversized "
                        "Specs with `depends_on` or increase `coding_timeout_sec` / "
                        "`max_coding_continuations` for legitimately long tasks."
                    ),
                    cli_command=spec_show_cmd,
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.CODING_INTERRUPTED.value:
                _add(
                    category="coding_interrupted",
                    severity=SuggestionSeverity.LOW if all_resolved else SuggestionSeverity.MEDIUM,
                    title="Audit interrupted coding attempts and worker drain/abort signals",
                    evidence=step_evidence,
                    action_hint=(
                        "Check daemon drain/abort events and host stability for the interrupted "
                        "coding attempt; inspect the failing run status before retrying."
                    ),
                    cli_command=f"forgecruise run status{safe_flag}",
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.VERIFY_TIMEOUT.value:
                _add(
                    category="verify_timeout",
                    severity=(
                        SuggestionSeverity.LOW
                        if all_resolved
                        else (SuggestionSeverity.HIGH if occ >= 2 else SuggestionSeverity.MEDIUM)
                    ),
                    title=(
                        "Investigate verification timeouts or adjust verify timeout / idle limits"
                    ),
                    evidence=step_evidence,
                    action_hint=(
                        "Inspect whether the timed-out verification step hung silently (idle "
                        "watchdog) or hit the wall-clock ceiling; fix deadlocked tests or adjust "
                        "`verify_idle_timeout_sec` / `verify_timeout_sec`."
                    ),
                    cli_command=spec_show_cmd,
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.VERIFY_TRANSIENT_INFRA.value:
                _add(
                    category="verification",
                    severity=SuggestionSeverity.LOW if all_resolved else SuggestionSeverity.MEDIUM,
                    title="Check verification infrastructure before retrying",
                    evidence=step_evidence,
                    action_hint=(
                        "Inspect the transient error and retry count in the failing step. "
                        "Check network, proxy and dependency registry availability before retrying."
                    ),
                    cli_command=spec_show_cmd,
                    resolved=all_resolved,
                )
            elif outcome_key == StepOutcomeCode.VERIFY_FAILED.value:
                _add(
                    category="verification",
                    severity=(
                        SuggestionSeverity.LOW
                        if all_resolved
                        else (SuggestionSeverity.HIGH if occ >= 2 else SuggestionSeverity.MEDIUM)
                    ),
                    title="Investigate failing verification commands and remote CI checks",
                    evidence=step_evidence,
                    action_hint=(
                        "Inspect the failing `fast_verify_cmd` or `verify_cmd` exit status and "
                        "any remote CI results. Reproduce locally and stabilize flaky tests "
                        "or tighten Spec acceptance criteria."
                    ),
                    cli_command=spec_show_cmd,
                    resolved=all_resolved,
                )
            elif outcome_key not in _SKIP_STEP_INSPECTION_CODES:
                # Unknown or unmapped step failures: emit a plain inspection link only
                # (never infer root-cause guidance via regex heuristics).
                label = (
                    f"unclassified '{step_kind_str}'"
                    if outcome_key == "unknown"
                    else f"'{step_kind_str}' ({outcome_key})"
                )
                _add(
                    category="step_inspection",
                    severity=SuggestionSeverity.LOW,
                    title=f"Inspect {label} step failure(s)",
                    evidence=step_evidence,
                    action_hint=(
                        "Inspect the failing attempt timeline directly in the Runs view or via "
                        "CLI; no automated root-cause guidance is inferred for this failure mode."
                    ),
                    cli_command=f"forgecruise run status{safe_flag}",
                    resolved=all_resolved,
                )

    distilled_sources = {lesson.source_run_id for lesson in lessons if lesson.source_run_id}
    undistilled_autofix = [
        run for run in runs if run.autofix_round > 0 and run.id not in distilled_sources
    ]
    if undistilled_autofix:
        sample_run = undistilled_autofix[0]
        _add(
            category="lessons",
            severity=SuggestionSeverity.MEDIUM,
            title="Distill candidate lesson from multi-round Auto-Fix repair",
            evidence=(
                f"{len(undistilled_autofix)} run(s) required Auto-Fix repairs "
                f"(latest: {sample_run.id} on {sample_run.spec_id}) without a recorded lesson."
            ),
            action_hint=(
                "Extract a candidate lesson YAML from the repair trajectory and activate it "
                "after engineer review."
            ),
            cli_command=f"forgecruise lesson distill --run {shlex.quote(sample_run.id)}{safe_flag}",
            resolved=False,
        )

    candidates = [lesson for lesson in lessons if lesson.status == LessonStatus.CANDIDATE]
    if candidates:
        first_cand = candidates[0]
        cand_id = first_cand.id.strip().upper()
        if LESSON_ID_PATTERN.fullmatch(cand_id):
            _add(
                category="lessons",
                severity=SuggestionSeverity.LOW,
                title=f"Review pending candidate lesson(s) ({len(candidates)} awaiting curation)",
                evidence=(
                    f"Candidate lesson {cand_id} is currently inactive ({len(candidates)} pending)."
                ),
                action_hint=(
                    "Inspect the YAML guidance in specs/lessons/ and activate or archive it."
                ),
                cli_command=f"forgecruise lesson activate {shlex.quote(cand_id)}{safe_flag}",
            )

    # Template-only read-only lesson-health suggestions: strictly built from validated Lesson IDs,
    # fixed templates, counts, and flags so zero lesson guidance bodies can ever leak indirectly
    # into 0-Lessons Evaluator briefs.
    for summary in sorted(lesson_health, key=lambda item: (item.project_id or "", item.lesson_id)):
        lesson_id = summary.lesson_id.strip().upper()
        if not LESSON_ID_PATTERN.fullmatch(lesson_id):
            continue
        quoted_id = shlex.quote(lesson_id)
        flag_set = set(summary.flags)

        if (
            LessonHealthFlag.DEPRECATED_REBOUND in flag_set
            and summary.evidence_scope != "unavailable"
        ):
            rebounds = summary.post_deprecate_recurrences or 0
            _add(
                category="lessons",
                severity=SuggestionSeverity.HIGH,
                title=f"Re-activate or refine rebounding deprecated lesson {lesson_id}",
                evidence=(
                    f"Deprecated lesson {lesson_id} recorded {rebounds} post-deprecation "
                    f"recurrence(s) across {summary.post_deprecate_runs_count} scoped run(s) "
                    f"(scope={summary.evidence_scope})."
                ),
                action_hint=(
                    "Re-activate this lesson or run `forgecruise lesson audit` to inspect and "
                    "refine its guidance."
                ),
                cli_command=f"forgecruise lesson activate {quoted_id}{safe_flag}",
                resolved=False,
            )

        if LessonHealthFlag.INEFFECTIVE in flag_set and summary.evidence_scope != "unavailable":
            recur = summary.recurrence_runs_count or 0
            reviewed = summary.reviewed_inject_runs_count
            rate_pct = round((summary.recurrence_rate or 0.0) * 100)
            _add(
                category="lessons",
                severity=SuggestionSeverity.HIGH if recur >= 2 else SuggestionSeverity.MEDIUM,
                title=f"Audit ineffective active lesson {lesson_id}",
                evidence=(
                    f"Active lesson {lesson_id} recurred in {recur}/{reviewed} observed injected "
                    f"run(s) ({rate_pct}% recurrence rate, scope={summary.evidence_scope})."
                ),
                action_hint=(
                    "Run `forgecruise lesson audit` to inspect recurrence metrics and refine, "
                    "supersede, or graduate this lesson."
                ),
                cli_command=f"forgecruise lesson audit{safe_flag}",
                resolved=False,
            )

        if LessonHealthFlag.GRADUATION_READY in flag_set and summary.evidence_scope == "project":
            _add(
                category="lessons",
                severity=SuggestionSeverity.MEDIUM,
                title=f"Audit graduation-ready lesson {lesson_id} for guardrail promotion",
                evidence=(
                    f"Active lesson {lesson_id} recorded 0 recurrences across "
                    f"{summary.reviewed_inject_runs_count} observed injected run(s) "
                    "(scope=project)."
                ),
                action_hint=(
                    "Run `forgecruise lesson audit` to evaluate whether this lesson should be "
                    "promoted into a deterministic lint, test, or CI guard."
                ),
                cli_command=f"forgecruise lesson audit{safe_flag}",
                resolved=False,
            )

        if (
            LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE in flag_set
            and summary.evidence_scope == "project"
        ):
            _add(
                category="lessons",
                severity=SuggestionSeverity.LOW,
                title=f"Archive shadow-retired lesson {lesson_id}",
                evidence=(
                    f"Deprecated lesson {lesson_id} recorded 0 recurrences across "
                    f"{summary.post_deprecate_runs_count} post-deprecation scoped run(s) "
                    "(scope=project)."
                ),
                action_hint=(
                    "Archive this retired lesson now that shadow-retirement observation completed "
                    "without rebound."
                ),
                cli_command=f"forgecruise lesson archive {quoted_id}{safe_flag}",
                resolved=False,
            )

        if LessonHealthFlag.CANDIDATE_STALE in flag_set:
            _add(
                category="lessons",
                severity=SuggestionSeverity.LOW,
                title=f"Triage stale candidate lesson {lesson_id}",
                evidence=(
                    f"Candidate lesson {lesson_id} has remained uncurated beyond the configured "
                    f"stale-candidate window (prompt={summary.prompt_bytes} B)."
                ),
                action_hint=(
                    "Run `forgecruise lesson audit` and either activate or archive this stale "
                    "candidate lesson."
                ),
                cli_command=f"forgecruise lesson audit{safe_flag}",
                resolved=False,
            )

        if LessonHealthFlag.DORMANT in flag_set and summary.evidence_scope == "project":
            _add(
                category="lessons",
                severity=SuggestionSeverity.LOW,
                title=f"Review dormant active lesson {lesson_id}",
                evidence=(
                    f"Active lesson {lesson_id} has been dormant across recent runs "
                    f"({summary.inject_runs_count} total injection(s), scope=project)."
                ),
                action_hint=(
                    "Run `forgecruise lesson audit` to verify path globs or deprecate this "
                    "dormant lesson for shadow retirement."
                ),
                cli_command=f"forgecruise lesson deprecate {quoted_id}{safe_flag}",
                resolved=False,
            )

        if LessonHealthFlag.REVIEW_DUE in flag_set:
            _add(
                category="lessons",
                severity=SuggestionSeverity.LOW,
                title=f"Re-validate active lesson {lesson_id} due for review",
                evidence=(
                    f"Active lesson {lesson_id} exceeded its configured review_after_days "
                    f"interval ({summary.inject_runs_count} injection(s), "
                    f"prompt={summary.prompt_bytes} B)."
                ),
                action_hint=(
                    "Inspect this lesson and run `forgecruise lesson validate` if still accurate, "
                    "or deprecate/supersede it."
                ),
                cli_command=f"forgecruise lesson validate {quoted_id}{safe_flag}",
                resolved=False,
            )

    advisories, _min_cov = collect_review_and_coverage_advisories(
        runs=runs,
        findings=findings,
        events=events,
        coding_identity=coding_identity,
        review_identity=review_identity,
        cli_project_flag=cli_project_flag,
    )
    for adv in advisories:
        _add(
            category=adv.category,
            severity=adv.severity,
            title=adv.title,
            evidence=adv.evidence,
            action_hint=adv.action_hint,
            cli_command=adv.cli_command,
            resolved=False,
        )

    return suggestions


def _compute_snapshot_lesson_health(
    *,
    lessons: Sequence[Lesson],
    runs: Sequence[RunRecord],
    findings: Sequence[ReviewFinding],
    all_steps: Sequence[TimelineStep] | None,
    steps: Sequence[TimelineStep] | None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None,
    specs_by_id: Mapping[str, SpecContract] | None,
    lesson_policy: LessonPolicyConfig | None,
    project_id: str | None,
    evidence_scope: Literal["project", "owner_filtered", "unavailable"],
    now: datetime | None,
) -> list[LessonHealthSummary]:
    """Compute zero-subprocess lesson health, isolating distinct projects when mixed."""
    if not lessons:
        return []

    def project_key(value: str | None) -> str:
        return (value or project_id or "").strip()

    projects = {project_key(les.project_id) for les in lessons}
    projects.update(project_key(run.project_id) for run in runs)
    projects.update(project_key(f.project_id) for f in findings if f.project_id)
    projects.update(project_key(k[0]) for k in steps_by_run or () if isinstance(k, tuple))
    if len(projects) > 1:
        summaries: list[LessonHealthSummary] = []
        lessons_by_proj: dict[str, list[Lesson]] = defaultdict(list)
        for les in lessons:
            lessons_by_proj[project_key(les.project_id)].append(les)
        run_projects: dict[str, set[str]] = defaultdict(set)
        for run in runs:
            run_projects[run.id].add(project_key(run.project_id))
        for proj_key in sorted(lessons_by_proj):
            proj_runs = [run for run in runs if project_key(run.project_id) == proj_key]
            # Unqualified evidence is safe only when the run ID identifies one project.
            unique_ids = {run.id for run in proj_runs if len(run_projects[run.id]) == 1}
            proj_findings = [
                f
                for f in findings
                if (
                    project_key(f.project_id) == proj_key
                    if f.project_id
                    else f.run_id in unique_ids
                )
            ]
            proj_steps: list[TimelineStep] = []
            if steps_by_run is not None:
                for raw_key, seq in steps_by_run.items():
                    if isinstance(raw_key, tuple):
                        if project_key(raw_key[0]) == proj_key:
                            proj_steps.extend(seq)
                    elif raw_key in unique_ids:
                        proj_steps.extend(seq)
            else:
                flat_steps = all_steps if all_steps is not None else steps or ()
                proj_steps.extend(step for step in flat_steps if step.run_id in unique_ids)
            summaries.extend(
                compute_lesson_health(
                    lessons=lessons_by_proj[proj_key],
                    runs=proj_runs,
                    steps=proj_steps,
                    findings=proj_findings,
                    specs_by_id=specs_by_id,
                    policy=lesson_policy,
                    project_id=proj_key or None,
                    evidence_scope=evidence_scope,
                    now=now,
                )
            )
        return summaries

    if all_steps is not None:
        health_steps: Sequence[TimelineStep] = all_steps
    elif steps is not None:
        health_steps = steps
    elif steps_by_run is not None:
        health_steps = [step for seq in steps_by_run.values() for step in seq]
    else:
        health_steps = ()

    return compute_lesson_health(
        lessons=lessons,
        runs=runs,
        steps=health_steps,
        findings=findings,
        specs_by_id=specs_by_id,
        policy=lesson_policy,
        project_id=project_id,
        evidence_scope=evidence_scope,
        now=now,
    )


def build_harness_snapshot(
    *,
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    lessons: list[Lesson],
    steps: Sequence[TimelineStep] | None = None,
    all_steps: Sequence[TimelineStep] | None = None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None = None,
    events: Sequence[RuntimeEvent] | None = None,
    specs_by_id: Mapping[str, SpecContract] | None = None,
    lesson_policy: LessonPolicyConfig | None = None,
    coding_identity: EffectiveRunnerIdentity | None = None,
    review_identity: EffectiveRunnerIdentity | None = None,
    cli_project_flag: str = "",
    resolved_spec_ids: set[str] | None = None,
    merged_spec_ids: set[str] | None = None,
    project_id: str | None = None,
    evidence_scope: Literal["project", "owner_filtered", "unavailable"] = "project",
    now: datetime | None = None,
    research_run_keys: Collection[tuple[str | None, str]] | None = None,
    research_portfolio: ResearchPortfolioSummary | None = None,
) -> HarnessSnapshot:
    """Build complete read-only `HarnessSnapshot` with KPIs, clusters, health, and advisories."""
    delivery_runs = filter_delivery_runs(
        runs,
        research_run_keys=research_run_keys,
        default_project_id=project_id,
    )
    telemetry = compute_telemetry(
        delivery_runs,
        findings,
        events=events,
        research_run_keys=research_run_keys,
    )
    clusters = cluster_failures(
        delivery_runs,
        findings,
        steps=steps,
        steps_by_run=steps_by_run,
        events=events,
        project_id=project_id,
        merged_spec_ids=merged_spec_ids,
        research_run_keys=research_run_keys,
    )
    lesson_health = _compute_snapshot_lesson_health(
        lessons=lessons,
        runs=delivery_runs,
        findings=findings,
        all_steps=all_steps,
        steps=steps,
        steps_by_run=steps_by_run,
        specs_by_id=specs_by_id,
        lesson_policy=lesson_policy,
        project_id=project_id,
        evidence_scope=evidence_scope,
        now=now,
    )
    suggestions = generate_suggestions(
        telemetry=telemetry,
        clusters=clusters,
        runs=delivery_runs,
        lessons=lessons,
        lesson_health=lesson_health,
        cli_project_flag=cli_project_flag,
        resolved_spec_ids=resolved_spec_ids,
        findings=findings,
        events=events or (),
        coding_identity=coding_identity,
        review_identity=review_identity,
    )
    return HarnessSnapshot(
        telemetry=telemetry,
        clusters=clusters,
        suggestions=suggestions,
        lessons=lessons,
        lesson_health=lesson_health,
        research_portfolio=research_portfolio,
    )
