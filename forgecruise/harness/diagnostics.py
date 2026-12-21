"""Failure clustering, latency bottleneck detection, and read-only Suggestion advisor."""

from __future__ import annotations

from collections import defaultdict

from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.models import (
    FailureCluster,
    HarnessSnapshot,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewFinding,
    RunRecord,
    Suggestion,
    SuggestionSeverity,
    TelemetryReport,
)


def cluster_failures(
    runs: list[RunRecord],
    findings: list[ReviewFinding],
) -> list[FailureCluster]:
    """Group recurring human-gate pauses and blocking review findings into clusters."""
    run_by_id = {run.id: run for run in runs}
    counts: dict[str, int] = defaultdict(int)
    categories: dict[str, str] = {}
    specs_by_key: dict[str, set[str]] = defaultdict(set)
    samples: dict[str, str] = {}

    for run in runs:
        if run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION:
            key = "gate:path_boundary_violation"
            counts[key] += 1
            categories[key] = "boundary"
            specs_by_key[key].add(run.spec_id)
            samples.setdefault(key, run.status_reason or "Unauthorized path modification")
        elif run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED:
            is_verify = "verification failed" in run.status_reason.lower()
            key = "gate:verify_exhausted" if is_verify else "gate:circuit_breaker_tripped"
            counts[key] += 1
            categories[key] = "verification" if is_verify else "convergence"
            specs_by_key[key].add(run.spec_id)
            samples.setdefault(key, run.status_reason or "Autofix rounds exhausted")

    for finding in findings:
        if not finding.severity.blocks_merge:
            continue
        key = f"review:{finding.category}"
        counts[key] += 1
        categories[key] = finding.category
        parent_run = run_by_id.get(finding.run_id)
        if parent_run is not None:
            specs_by_key[key].add(parent_run.spec_id)
        samples.setdefault(key, f"{finding.title}: {finding.detail}".strip(": "))

    clusters = [
        FailureCluster(
            cluster_key=key,
            category=categories[key],
            count=count,
            affected_specs=sorted(specs_by_key[key]),
            sample_reason=samples[key],
        )
        for key, count in counts.items()
    ]
    return sorted(clusters, key=lambda item: (-item.count, item.cluster_key))


def generate_suggestions(
    *,
    telemetry: TelemetryReport,
    clusters: list[FailureCluster],
    runs: list[RunRecord],
    lessons: list[Lesson],
    cli_project_flag: str = "",
) -> list[Suggestion]:
    """Produce deterministic read-only engineering improvement suggestions."""
    suggestions: list[Suggestion] = []

    def _add(
        *,
        category: str,
        severity: SuggestionSeverity,
        title: str,
        evidence: str,
        action_hint: str,
        cli_command: str,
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
            )
        )

    for cluster in clusters:
        if cluster.cluster_key == "gate:path_boundary_violation":
            target_spec = cluster.affected_specs[0] if cluster.affected_specs else "<ID>"
            _add(
                category="boundary",
                severity=(
                    SuggestionSeverity.HIGH if cluster.count >= 2 else SuggestionSeverity.MEDIUM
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
                cli_command=f"forgecruise spec show {target_spec}{cli_project_flag}",
            )
        elif cluster.cluster_key in {"gate:verify_exhausted", "gate:circuit_breaker_tripped"}:
            target_spec = cluster.affected_specs[0] if cluster.affected_specs else "<ID>"
            _add(
                category="convergence",
                severity=SuggestionSeverity.HIGH,
                title="Decompose stalled Specs or refine acceptance criteria",
                evidence=(
                    f"{cluster.count} run(s) tripped circuit breaker "
                    f"({', '.join(cluster.affected_specs)}): {cluster.sample_reason}"
                ),
                action_hint=(
                    "Inspect failing timeline steps; split multi-concern Specs using depends_on "
                    "or add concrete acceptance constraints before retrying."
                ),
                cli_command=f"forgecruise run retry {target_spec}{cli_project_flag}",
            )
        elif cluster.cluster_key.startswith("review:") and cluster.count >= 2:
            _add(
                category="review_quality",
                severity=SuggestionSeverity.MEDIUM,
                title=f"Codify recurring '{cluster.category}' review findings into a Lesson",
                evidence=(
                    f"{cluster.count} blocking '{cluster.category}' finding(s) recorded across "
                    f"{', '.join(cluster.affected_specs) or 'recent runs'}."
                ),
                action_hint=(
                    "Distill and activate a scoped lesson under specs/lessons/ so Coding runs "
                    "avoid repeating this pattern on round 0."
                ),
                cli_command=f"forgecruise lesson distill{cli_project_flag}",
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
            cli_command=f"forgecruise lesson distill --run {sample_run.id}{cli_project_flag}",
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
            action_hint=("Inspect the YAML guidance in specs/lessons/ and activate or archive it."),
            cli_command=f"forgecruise lesson activate {first_cand.id}{cli_project_flag}",
        )

    if telemetry.verify_latency.p95_ms >= 5000:
        _add(
            category="latency",
            severity=SuggestionSeverity.MEDIUM,
            title="Verification P95 latency exceeds 5s threshold",
            evidence=(
                f"verify_cmd P95 is {telemetry.verify_latency.p95_ms}ms "
                f"(P50={telemetry.verify_latency.p50_ms}ms)."
            ),
            action_hint=(
                "Set a targeted module-level verify_cmd in Spec frontmatter to accelerate "
                "Auto-Fix verification loops."
            ),
            cli_command=f"forgecruise harness report{cli_project_flag}",
        )

    return suggestions


def build_harness_snapshot(
    *,
    runs: list[RunRecord],
    findings: list[ReviewFinding],
    lessons: list[Lesson],
    cli_project_flag: str = "",
) -> HarnessSnapshot:
    """Build complete read-only `HarnessSnapshot` combining KPIs, clusters, and advisories."""
    telemetry = compute_telemetry(runs, findings)
    clusters = cluster_failures(runs, findings)
    suggestions = generate_suggestions(
        telemetry=telemetry,
        clusters=clusters,
        runs=runs,
        lessons=lessons,
        cli_project_flag=cli_project_flag,
    )
    return HarnessSnapshot(
        telemetry=telemetry,
        clusters=clusters,
        suggestions=suggestions,
        lessons=lessons,
    )
