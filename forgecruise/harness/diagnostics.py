"""Failure clustering and read-only Suggestion advisor over structured gate and step enums."""

from __future__ import annotations

import re
import shlex
from collections import defaultdict
from collections.abc import Mapping, Sequence

from forgecruise.harness.telemetry import compute_telemetry, filter_findings_for_runs
from forgecruise.models import (
    FailureCluster,
    FindingDisposition,
    HarnessSnapshot,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewFinding,
    RunRecord,
    StepKind,
    StepStatus,
    Suggestion,
    SuggestionSeverity,
    TelemetryReport,
    TimelineStep,
)
from forgecruise.projections import _sanitize_cli_project_flag

_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+")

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


def _summarize_gate_title(reason: str, fallback: str, *, max_len: int = 120) -> str:
    """Return a concise single-line title from the first non-empty sentence/line of `reason`."""
    first_line = next((line.strip() for line in reason.splitlines() if line.strip()), "")
    if not first_line:
        first_line = fallback
    first_sentence = _SENTENCE_BREAK_RE.split(first_line, maxsplit=1)[0].strip()
    cleaned = " ".join(first_sentence.split()) or fallback
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 3].rstrip()}..."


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

    return indexed


def cluster_failures(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    *,
    steps: Sequence[TimelineStep] | None = None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None = None,
    project_id: str | None = None,
) -> list[FailureCluster]:
    """Group recurring structured human-gate pauses and deduplicated blocking findings."""
    run_by_key = {_run_key(run.project_id, run.id): run for run in runs}
    failed_steps_by_run = _index_failed_steps_by_run(
        runs,
        steps=steps,
        steps_by_run=steps_by_run,
    )

    counts: dict[str, int] = defaultdict(int)
    categories: dict[str, str] = {}
    specs_by_key: dict[str, set[str]] = defaultdict(set)
    projects_by_key: dict[str, set[str]] = defaultdict(set)
    samples: dict[str, str] = {}
    sample_titles: dict[str, str] = {}

    for run in runs:
        rkey = _run_key(run.project_id, run.id)
        eff_proj = (run.project_id or project_id or "").strip()

        if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
            key = "gate:path_boundary_violation"
            counts[key] += 1
            categories[key] = "boundary"
            specs_by_key[key].add(run.spec_id)
            if eff_proj:
                projects_by_key[key].add(eff_proj)
            reason = run.status_reason or "Unauthorized path modification"
            samples.setdefault(key, reason)
            sample_titles.setdefault(
                key,
                _summarize_gate_title(reason, "Unauthorized path modification"),
            )
        elif run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
            failed_steps = failed_steps_by_run.get(rkey, [])
            if failed_steps:
                last_failed = failed_steps[-1]
                key, cat = _STEP_KIND_CLUSTER_MAP.get(
                    last_failed.kind,
                    ("gate:circuit_breaker:unknown", "unknown"),
                )
            else:
                key, cat = ("gate:circuit_breaker:unknown", "unknown")

            counts[key] += 1
            categories[key] = cat
            specs_by_key[key].add(run.spec_id)
            if eff_proj:
                projects_by_key[key].add(eff_proj)
            reason = run.status_reason or "Autofix rounds exhausted"
            samples.setdefault(key, reason)
            sample_titles.setdefault(
                key,
                _summarize_gate_title(reason, "Autofix rounds exhausted"),
            )

    # Deduplicate multi-round blocking findings per `(project_id, run_id, origin_finding_id)`.
    seen_finding_origins: set[tuple[str, str, str]] = set()
    for rkey, finding in filter_findings_for_runs(runs, findings):
        if finding.disposition != FindingDisposition.ACTIVE or not finding.severity.blocks_merge:
            continue
        origin_id = (finding.origin_finding_id or finding.id).strip()
        dedupe_key = (rkey[0], finding.run_id, origin_id)
        if dedupe_key in seen_finding_origins:
            continue
        seen_finding_origins.add(dedupe_key)

        key = f"review:{finding.category}"
        counts[key] += 1
        categories[key] = finding.category
        parent_run = run_by_key.get(rkey)
        if parent_run is not None:
            specs_by_key[key].add(parent_run.spec_id)
            eff_proj = (parent_run.project_id or project_id or "").strip()
            if eff_proj:
                projects_by_key[key].add(eff_proj)
        elif project_id and project_id.strip():
            projects_by_key[key].add(project_id.strip())
        samples.setdefault(key, f"{finding.title}: {finding.detail}".strip(": "))
        sample_titles.setdefault(key, " ".join(finding.title.split()) or finding.category)

    clusters: list[FailureCluster] = []
    for key, count in counts.items():
        cluster_projects = projects_by_key.get(key, set())
        cluster_proj_id = next(iter(cluster_projects)) if len(cluster_projects) == 1 else None
        clusters.append(
            FailureCluster(
                cluster_key=key,
                project_id=cluster_proj_id,
                category=categories[key],
                count=count,
                affected_specs=sorted(specs_by_key[key]),
                sample_title=sample_titles[key],
                sample_reason=samples[key],
            )
        )
    return sorted(clusters, key=lambda item: (-item.count, item.cluster_key))


def generate_suggestions(
    *,
    telemetry: TelemetryReport,
    clusters: list[FailureCluster],
    runs: list[RunRecord],
    lessons: list[Lesson],
    cli_project_flag: str = "",
    resolved_spec_ids: set[str] | None = None,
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
                    "Review diff scope; either narrow coding instructions or list specific "
                    "files in authorized_protected_paths before retrying."
                ),
                cli_command=cli_cmd,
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
        _add(
            category="lessons",
            severity=SuggestionSeverity.LOW,
            title=f"Review pending candidate lesson(s) ({len(candidates)} awaiting curation)",
            evidence=(
                f"Candidate lesson {first_cand.id} ({first_cand.title!r}) is currently inactive."
            ),
            action_hint="Inspect the YAML guidance in specs/lessons/ and activate or archive it.",
            cli_command=f"forgecruise lesson activate {shlex.quote(first_cand.id)}{safe_flag}",
        )

    return suggestions


def build_harness_snapshot(
    *,
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    lessons: list[Lesson],
    steps: Sequence[TimelineStep] | None = None,
    steps_by_run: Mapping[tuple[str, str] | str, Sequence[TimelineStep]] | None = None,
    cli_project_flag: str = "",
    resolved_spec_ids: set[str] | None = None,
    project_id: str | None = None,
) -> HarnessSnapshot:
    """Build complete read-only `HarnessSnapshot` combining KPIs, clusters, and advisories."""
    telemetry = compute_telemetry(runs, findings)
    clusters = cluster_failures(
        runs,
        findings,
        steps=steps,
        steps_by_run=steps_by_run,
        project_id=project_id,
    )
    suggestions = generate_suggestions(
        telemetry=telemetry,
        clusters=clusters,
        runs=runs,
        lessons=lessons,
        cli_project_flag=cli_project_flag,
        resolved_spec_ids=resolved_spec_ids,
    )
    return HarnessSnapshot(
        telemetry=telemetry,
        clusters=clusters,
        suggestions=suggestions,
        lessons=lessons,
    )
