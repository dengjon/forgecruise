"""Unit tests for Harness telemetry, failure clustering, suggestions, and isolated lessons."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import load_config, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecKind,
    StepKind,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def test_harness_telemetry_clustering_and_suggestions() -> None:
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001",
            target_branch="feat/a",
            autofix_round=0,
            coding_ms=300,
            review_ms=200,
            verify_ms=800,
        ),
        RunRecord(
            id="run-002",
            spec_id="FIX-002",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-002",
            target_branch="feat/a",
            autofix_round=1,
            coding_ms=400,
            review_ms=350,
            autofix_ms=250,
            verify_ms=6200,
        ),
        RunRecord(
            id="run-003",
            spec_id="FIX-003",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-003",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason="Touched protected_paths without authorization: tests/test_core.py",
            coding_ms=220,
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-1",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            title="Unsanitized subprocess token",
            detail="Strip GH_TOKEN before invoking child command.",
        ),
        ReviewFinding(
            id="f-2",
            run_id="run-003",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="security",
            title="Exposed environment variable",
            detail="Filter sensitive keys.",
        ),
    ]
    candidate_lesson = Lesson(
        id="LES-001",
        title="Candidate lesson awaiting review",
        status=LessonStatus.CANDIDATE,
        cue="Subprocess invocation",
        guidance="Use build_sanitized_env().",
    )

    snapshot = build_harness_snapshot(
        runs=runs,
        findings=findings,
        lessons=[candidate_lesson],
    )

    assert snapshot.telemetry.total_runs == 3
    assert snapshot.telemetry.merged_runs == 2
    assert snapshot.telemetry.needs_human_runs == 1
    assert snapshot.telemetry.first_pass_review_rate == 0.3333
    assert snapshot.telemetry.verify_latency.p95_ms == 6200

    cluster_keys = {c.cluster_key for c in snapshot.clusters}
    assert "gate:path_boundary_violation" in cluster_keys
    assert "review:security" in cluster_keys

    categories = {s.category for s in snapshot.suggestions}
    assert {"boundary", "review_quality", "lessons", "latency"} <= categories


def test_lesson_injector_filters_active_and_preserves_reviewer_isolation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "branch", "feat/lessons"],
        cwd=temp_repo,
        check=True,
    )
    cfg = load_config(temp_repo)
    specs_root = specs_root_path(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=temp_repo)
    lesson_store = FilesystemLessonStore(specs_root / "lessons")

    # 1. Matching active lesson
    les_active = lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Active app-scoped lesson",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Modifying app services",
            guidance="Keep pure functions deterministic.",
            counterexample="Global mutable state breaks tests.",
        )
    )
    # 2. Candidate lesson (must NOT be injected)
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Unapproved candidate lesson",
            status=LessonStatus.CANDIDATE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Modifying app services",
            guidance="Pending approval.",
        )
    )
    # 3. Archived lesson (must NOT be injected)
    lesson_store.save_lesson(
        Lesson(
            id="LES-003",
            title="Retired archived lesson",
            status=LessonStatus.ARCHIVED,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Old guidance",
            guidance="Obsolete.",
        )
    )
    # 4. Active lesson for non-matching path glob (must NOT be injected)
    lesson_store.save_lesson(
        Lesson(
            id="LES-004",
            title="Web-only active lesson",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["web/**"],
            cue="Editing frontend",
            guidance="Regenerate OpenAPI types.",
        )
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="lesson-guided-fix",
        title="Fix greeting formatter with 1 autofix round",
        target_branch="feat/lessons",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runner = MockRunner(
        {
            spec.id: MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            title="Handle whitespace in greet()",
                            detail="Strip leading/trailing spaces.",
                        )
                    ],
                    1: [],
                }
            )
        }
    )
    injector = LessonInjector(lesson_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
        lesson_provider=injector.select_for_coding,
    )

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED

    # Verify both initial coding and autofix round received ONLY LES-001
    assert len(runner.coding_calls) == 2
    assert [item.id for item in runner.coding_calls[0][1]] == [les_active.id]
    assert [item.id for item in runner.coding_calls[1][1]] == [les_active.id]

    # Verify review calls and review timeline steps have ZERO lessons
    assert len(runner.review_calls) == 2
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    for step in detail.steps:
        if step.kind == StepKind.REVIEW:
            assert step.lessons_injected == []
        elif step.kind in {StepKind.CODING, StepKind.AUTOFIX}:
            assert step.lessons_injected == ["LES-001"]

    # Distill candidate lesson from run-001 and verify lifecycle transitions
    distilled = lesson_store.distill_from_run(detail, spec)
    assert distilled.id == "LES-005"
    assert distilled.status == LessonStatus.CANDIDATE
    assert distilled.source_run_id == detail.id
    # Idempotent second call returns the same distilled lesson
    assert lesson_store.distill_from_run(detail, spec).id == "LES-005"

    activated = lesson_store.set_status(distilled.id, LessonStatus.ACTIVE)
    assert activated.status == LessonStatus.ACTIVE
    archived = lesson_store.set_status(distilled.id, LessonStatus.ARCHIVED)
    assert archived.status == LessonStatus.ARCHIVED


def test_harness_telemetry_refuted_count_and_false_positive_filter_rate() -> None:
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FEAT-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-001",
            target_branch="main",
            review_ms=200,
        ),
        RunRecord(
            id="run-002",
            spec_id="FEAT-002",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-002",
            target_branch="main",
            autofix_round=1,
            review_ms=300,
        ),
    ]
    findings = [
        # 1. Refuted by verifier (originally MAJOR -> MINOR)
        ReviewFinding(
            id="f-1",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.MINOR,
            original_severity=FindingSeverity.MAJOR,
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            disposition_reason="Already guarded upstream.",
            title="False positive null deref",
        ),
        # 2. Downgraded out of scope (originally BLOCKER -> MINOR)
        ReviewFinding(
            id="f-2",
            run_id="run-002",
            round_num=1,
            severity=FindingSeverity.MINOR,
            original_severity=FindingSeverity.BLOCKER,
            disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            disposition_reason="Untouched file.",
            title="Out-of-scope gripe",
        ),
        # 3. Second finding refuted by Skeptic Verifier (originally MAJOR -> MINOR)
        ReviewFinding(
            id="f-3",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.MINOR,
            original_severity=FindingSeverity.MAJOR,
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            title="Verifier confirmed guard exists",
        ),
        # 4. Active blocking finding (remains MAJOR)
        ReviewFinding(
            id="f-4",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            disposition=FindingDisposition.ACTIVE,
            title="Real bug",
        ),
        # 5. Non-blocking nit (excluded from blocking denominator)
        ReviewFinding(
            id="f-5",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.NIT,
            disposition=FindingDisposition.ACTIVE,
            title="Style nit",
        ),
    ]

    report = compute_telemetry(runs, findings)
    assert report.findings_refuted_count == 3
    # 3 filtered blocking candidates out of 4 original blocking candidates = 0.75
    assert report.false_positive_filter_rate == 0.75
    # run-001 had only a refuted finding in round 0, so 1 of 2 reviewed runs passed first pass
    assert report.first_pass_review_rate == 0.5

    # Zero original blocking candidates yields 0.0 cleanly
    clean_report = compute_telemetry(runs[:1], [findings[4]])
    assert clean_report.findings_refuted_count == 0
    assert clean_report.false_positive_filter_rate == 0.0


def test_harness_active_runs_sample_title_and_resolved_suggestions() -> None:
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-001",
            target_branch="main",
            autofix_round=2,
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason=(
                "Verification failed after 2 autofix rounds. Full traceback follows.\n"
                "AssertionError: expected 200 got 500\n"
                "  at test_api.py:42"
            ),
            coding_ms=200,
            review_ms=100,
            verify_ms=400,
        ),
        RunRecord(
            id="run-002",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001",
            target_branch="main",
            autofix_round=0,
            coding_ms=180,
            review_ms=90,
            verify_ms=300,
        ),
        RunRecord(
            id="run-003",
            spec_id="FEAT-002",
            phase=RunPhase.CODING,
            branch_name="fc/FEAT-002",
            target_branch="main",
            coding_ms=150,
        ),
        RunRecord(
            id="run-004",
            spec_id="FEAT-003",
            phase=RunPhase.IN_REVIEW,
            branch_name="fc/FEAT-003",
            target_branch="main",
            coding_ms=140,
            review_ms=80,
        ),
        RunRecord(
            id="run-005",
            spec_id="FIX-004",
            phase=RunPhase.ABORTED,
            branch_name="fc/FIX-004",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason="Touched protected_paths without authorization: " + ("x" * 160),
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-10",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="correctness",
            title="Null dereference in cursor parser",
            detail="Guard empty cursor string before slicing and casting to int.",
        ),
        ReviewFinding(
            id="f-11",
            run_id="run-001",
            round_num=1,
            severity=FindingSeverity.MAJOR,
            category="correctness",
            title="Unhandled negative cursor value",
            detail="Clamp cursor >= 0 before issuing SQL query.",
        ),
    ]

    # 1. Legacy behavior when resolved_spec_ids is omitted: suggestions default to resolved=False
    legacy_snap = build_harness_snapshot(runs=runs, findings=findings, lessons=[])
    t = legacy_snap.telemetry
    assert t.total_runs == 5
    assert t.merged_runs == 1
    assert t.active_runs == 2
    assert t.needs_human_runs == 1
    assert t.aborted_runs == 1
    assert t.merged_runs + t.active_runs + t.needs_human_runs + t.aborted_runs == t.total_runs

    clusters_by_key = {c.cluster_key: c for c in legacy_snap.clusters}
    verify_cluster = clusters_by_key["gate:verify_exhausted"]
    assert verify_cluster.sample_title == "Verification failed after 2 autofix rounds."
    assert "AssertionError: expected 200 got 500" in verify_cluster.sample_reason

    review_cluster = clusters_by_key["review:correctness"]
    assert review_cluster.sample_title == "Null dereference in cursor parser"
    assert "Guard empty cursor string" in review_cluster.sample_reason

    boundary_cluster = clusters_by_key["gate:path_boundary_violation"]
    assert len(boundary_cluster.sample_title) <= 120
    assert boundary_cluster.sample_title.endswith("...")
    assert "\n" not in boundary_cluster.sample_title

    legacy_conv = next(s for s in legacy_snap.suggestions if s.category == "convergence")
    assert legacy_conv.resolved is False
    assert legacy_conv.severity.value == "high"

    # 2. When FIX-001 has since merged, convergence & review clusters for FIX-001 are resolved=True,
    # while boundary (FIX-004) and undistilled Auto-Fix remain resolved=False
    resolved_snap = build_harness_snapshot(
        runs=runs,
        findings=findings,
        lessons=[],
        resolved_spec_ids={"FIX-001"},
    )
    by_category = {s.category: s for s in resolved_snap.suggestions}
    assert by_category["convergence"].resolved is True
    assert by_category["convergence"].severity.value == "low"
    assert by_category["review_quality"].resolved is True
    assert by_category["boundary"].resolved is False
    assert by_category["lessons"].resolved is False

    # Zero active unresolved high-severity retry alerts remain
    active_high = [
        s for s in resolved_snap.suggestions if not s.resolved and s.severity.value == "high"
    ]
    assert active_high == []

    # Distilling a matching Lesson removes the undistilled Auto-Fix suggestion cleanly
    distilled_lesson = Lesson(
        id="LES-009",
        title="Guard cursor parsing",
        status=LessonStatus.ACTIVE,
        cue="Parsing cursor inputs",
        guidance="Validate cursor before casting.",
        source_run_id="run-001",
    )
    after_lesson_snap = build_harness_snapshot(
        runs=runs,
        findings=findings,
        lessons=[distilled_lesson],
        resolved_spec_ids={"FIX-001"},
    )
    assert not any(
        s.category == "lessons" and "Distill candidate lesson" in s.title
        for s in after_lesson_snap.suggestions
    )
