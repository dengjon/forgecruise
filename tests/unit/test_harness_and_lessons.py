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
    ReviewMode,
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
    assert snapshot.telemetry.reviewed_runs_count == 2
    assert snapshot.telemetry.first_pass_review_rate == 0.5
    assert snapshot.telemetry.verify_latency.p95_ms == 6200

    cluster_keys = {c.cluster_key for c in snapshot.clusters}
    assert "gate:path_boundary_violation" in cluster_keys
    assert "review:security" in cluster_keys

    categories = {s.category for s in snapshot.suggestions}
    assert {"boundary", "review_quality", "lessons"} <= categories
    assert "latency" not in categories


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
    assert [(req.review_mode, req.scoped_followup) for req in runner.review_calls] == [
        (ReviewMode.DISCOVERY, False),
        (ReviewMode.DISCOVERY, True),
    ]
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
    # Count strictly REFUTED_BY_VERIFIER (excluding DOWNGRADED_OUT_OF_SCOPE)
    assert report.findings_refuted_count == 2
    assert report.scope_downgraded_findings_count == 1
    assert report.blocking_findings_evaluated_count == 3
    # 2 verifier-refuted out of 3 evaluated in-scope blocking candidates = 0.6667
    assert report.false_positive_filter_rate == 0.6667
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

    # 1. Legacy unlabeled runs without TimelineSteps classify circuit breaker as `unknown`;
    # passing structured failed TimelineStep classifies deterministically by StepKind enum.
    from forgecruise.models import StepStatus, TimelineStep

    unlabeled_snap = build_harness_snapshot(runs=runs, findings=findings, lessons=[])
    assert "gate:circuit_breaker:unknown" in {c.cluster_key for c in unlabeled_snap.clusters}

    verify_step = TimelineStep(
        id="step-1",
        run_id="run-001",
        round_num=2,
        kind=StepKind.VERIFY,
        status=StepStatus.FAILED,
        summary="pytest failed",
    )
    legacy_snap = build_harness_snapshot(
        runs=runs, findings=findings, lessons=[], steps=[verify_step]
    )
    t = legacy_snap.telemetry
    assert t.total_runs == 5
    assert t.merged_runs == 1
    assert t.active_runs == 2
    assert t.needs_human_runs == 1
    assert t.aborted_runs == 1
    assert t.merged_runs + t.active_runs + t.needs_human_runs + t.aborted_runs == t.total_runs

    clusters_by_key = {c.cluster_key: c for c in legacy_snap.clusters}
    verify_cluster = clusters_by_key["gate:circuit_breaker:verify"]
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


def test_harness_cross_project_isolation_human_intervention_and_zero_samples() -> None:
    """Verify cross-project same-ID isolation, durable human_intervention_rate, and 0-samples."""
    # 1. Zero-sample semantics
    empty = compute_telemetry([], [])
    assert empty.total_runs == 0
    assert empty.reviewed_runs_count == 0
    assert empty.first_pass_review_rate == 0.0
    assert empty.human_intervened_runs_count == 0
    assert empty.human_intervention_rate == 0.0
    assert empty.blocking_findings_evaluated_count == 0
    assert empty.false_positive_filter_rate == 0.0

    # Zero-review & in-flight runs excluded from first_pass_review_rate denominator
    unreviewed_runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.CODING,
            branch_name="fc/FIX-001",
            target_branch="main",
            review_ms=500,  # transient -> excluded
        ),
        RunRecord(
            id="run-002",
            spec_id="FIX-002",
            phase=RunPhase.ABORTED,
            branch_name="fc/FIX-002",
            target_branch="main",
            review_ms=0,  # zero review_ms -> excluded
        ),
    ]
    unreviewed_report = compute_telemetry(unreviewed_runs, [])
    assert unreviewed_report.reviewed_runs_count == 0
    assert unreviewed_report.first_pass_review_rate == 0.0

    # 2. Cross-project same-ID (`run-001`) isolation & human-approved merged PR accounting
    runs = [
        RunRecord(
            id="run-001",
            project_id="alpha",
            spec_id="FEAT-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-001",
            target_branch="main",
            review_ms=300,
            had_human_intervention=True,  # Merged after human PR approval (needs_human_gate=None)
            needs_human_gate=None,
        ),
        RunRecord(
            id="run-001",
            project_id="beta",
            spec_id="FEAT-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-001",
            target_branch="main",
            review_ms=250,
            had_human_intervention=False,
            needs_human_gate=None,
        ),
    ]
    findings = [
        # Blocking round-0 finding belongs ONLY to beta/run-001 (must not penalize alpha/run-001)
        ReviewFinding(
            id="f-beta-1",
            run_id="run-001",
            project_id="beta",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            title="Beta secret leak",
            origin_finding_id="orig-1",
        ),
        # Same origin_finding_id recurring in round 1 of beta/run-001 -> deduplicated in clusters!
        ReviewFinding(
            id="f-beta-2",
            run_id="run-001",
            project_id="beta",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="security",
            title="Beta secret leak (still present)",
            origin_finding_id="orig-1",
        ),
        # Finding from excluded project gamma/run-001 -> completely ignored!
        ReviewFinding(
            id="f-gamma-1",
            run_id="run-001",
            project_id="gamma",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="correctness",
            title="Orphan gamma finding",
            origin_finding_id="orig-gamma",
        ),
    ]

    snap = build_harness_snapshot(runs=runs, findings=findings, lessons=[])
    assert snap.telemetry.total_runs == 2
    assert snap.telemetry.reviewed_runs_count == 2
    # alpha/run-001 passed round-0 cleanly; beta/run-001 failed round-0 -> 1/2 = 0.5
    assert snap.telemetry.first_pass_review_rate == 0.5
    # alpha/run-001 had_human_intervention=True even though phase=MERGED & gate cleared -> 1/2 = 0.5
    assert snap.telemetry.human_intervened_runs_count == 1
    assert snap.telemetry.human_intervention_rate == 0.5

    # Multi-round deduplication: orig-1 counted ONCE, gamma finding excluded completely
    clusters_by_key = {c.cluster_key: c for c in snap.clusters}
    assert set(clusters_by_key) == {"review:security"}
    assert clusters_by_key["review:security"].count == 1
    assert clusters_by_key["review:security"].project_id == "beta"


def test_diagnostics_structured_steps_and_shell_quoted_cli_hints() -> None:
    """Cluster by structured StepKind enums (no English regexes) and shell-quote CLI hints."""
    from forgecruise.models import StepStatus, TimelineStep

    runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-001",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            # Intentionally non-English reason so regex heuristics would fail
            status_reason="经过两轮自动修复仍然失败",
        ),
        RunRecord(
            id="run-002",
            spec_id="FIX-002",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-002",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason="legacy unlabeled failure",
        ),
    ]
    steps = [
        TimelineStep(
            id="s-1",
            run_id="run-001",
            round_num=2,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            summary="blocker remained",
        )
    ]
    snap = build_harness_snapshot(
        runs=runs,
        findings=[],
        lessons=[],
        steps=steps,
        cli_project_flag=" --project my proj;evil",
    )
    keys = {c.cluster_key for c in snap.clusters}
    assert "gate:circuit_breaker:review" in keys
    assert "gate:circuit_breaker:unknown" in keys
    for sug in snap.suggestions:
        assert "<ID>" not in sug.cli_command
        assert "'my proj;evil'" in sug.cli_command


def test_lessons_ts_matching_corrupt_yaml_isolation_parent_glob_and_concurrent_distill(
    tmp_path: Path,
) -> None:
    """Test **/*.ts matching, corrupt YAML isolation, parent globs, and concurrent distill."""
    from concurrent.futures import ThreadPoolExecutor

    from forgecruise.models import RunDetail, SpecContract, StepStatus, TimelineStep

    lessons_dir = tmp_path / "lessons"
    store = FilesystemLessonStore(lessons_dir)
    store.ensure_dir()

    # 1. Write a corrupt YAML file alongside valid lessons; must NEVER crash coding injection
    (lessons_dir / "LES-999.yaml").write_text(":::invalid: [yaml\n", encoding="utf-8")
    ts_lesson = store.save_lesson(
        Lesson(
            id="LES-001",
            title="Regenerate OpenAPI TS types",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FEAT, SpecKind.REFACTOR],
            path_globs=["web/**/*.ts"],
            cue="Editing TypeScript files under web/",
            guidance="Keep schema.d.ts synchronized.",
        )
    )
    any_ts_lesson = store.save_lesson(
        Lesson(
            id="LES-002",
            title="Avoid any in TypeScript",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FEAT, SpecKind.REFACTOR],
            path_globs=["**/*.ts"],
            cue="Editing any TypeScript file",
            guidance="Prefer strict typed interfaces.",
        )
    )

    loaded, errs = store.list_lessons_with_errors()
    assert [item.id for item in loaded] == [ts_lesson.id, any_ts_lesson.id]
    assert len(errs) == 1

    injector = LessonInjector(store)

    # 2. Positive & negative TypeScript matching (concrete changed_files AND spec allowed_paths)
    web_spec = SpecContract(
        id="REFACTOR-010",
        slug="ts-refactor",
        title="Update TS client",
        kind=SpecKind.REFACTOR,
        target_branch="main",
        allowed_paths=["web/src/"],
    )
    py_spec = SpecContract(
        id="REFACTOR-011",
        slug="py-refactor",
        title="Update Python backend",
        kind=SpecKind.REFACTOR,
        target_branch="main",
        allowed_paths=["forgecruise/"],
    )

    # Spec-scope overlap: web/src/ overlaps both web/**/*.ts and **/*.ts
    assert {item.id for item in injector.select_for_coding(web_spec)} == {"LES-001", "LES-002"}
    # Disjoint root: forgecruise/ does NOT match web/**/*.ts, and with concrete .py changed_files
    # matches NEITHER web/**/*.ts NOR **/*.ts!
    assert "LES-001" not in {item.id for item in injector.select_for_coding(py_spec)}
    assert injector.select_for_coding(py_spec, changed_files=["forgecruise/api/app.py"]) == []
    assert {
        item.id
        for item in injector.select_for_coding(web_spec, changed_files=["web/src/api/client.ts"])
    } == {"LES-001", "LES-002"}
    assert injector.select_for_coding(web_spec, changed_files=["web/src/styles/app.css"]) == []

    # 3. Distilled path globs use exact parent directory (web/src/views/**, not repo-wide web/**)
    sample_detail = RunDetail(
        id="run-010",
        spec_id=web_spec.id,
        phase=RunPhase.MERGED,
        branch_name="fc/REFACTOR-010",
        target_branch="main",
        autofix_round=1,
        changed_files=["web/src/views/BoardView.tsx"],
        steps=[
            TimelineStep(
                id="st-1",
                run_id="run-010",
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="npm run build failed",
            )
        ],
    )
    distilled = store.distill_from_run(sample_detail, web_spec)
    assert distilled.path_globs == ["web/src/views/**"]
    # Never persists project_id into Git-tracked YAML
    raw_yaml = (lessons_dir / f"{distilled.id}.yaml").read_text(encoding="utf-8")
    assert "project_id" not in raw_yaml

    # 4. Concurrent distill_from_run holds lock across next_lesson_id() + save (no ID collisions)
    concurrent_details = [
        RunDetail(
            id=f"run-conc-{idx}",
            spec_id=web_spec.id,
            phase=RunPhase.MERGED,
            branch_name=f"fc/REFACTOR-{idx}",
            target_branch="main",
            autofix_round=1,
            changed_files=[f"web/src/mod{idx}/index.ts"],
        )
        for idx in range(6)
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda d: store.distill_from_run(d, web_spec), concurrent_details))
    distilled_ids = [item.id for item in results]
    assert len(set(distilled_ids)) == 6


def test_harness_step_failure_clustering_advisories_and_deterministic_tiebreak() -> None:
    """Verify known step advisories, unknown inspection links, tie-breaking, and redaction."""
    from forgecruise.harness.diagnostics import merge_failure_clusters
    from forgecruise.models import (
        CheckStatus,
        ClusterEvidence,
        FailureCluster,
        HarnessSnapshot,
        StepOutcomeCode,
        StepStatus,
        TelemetryReport,
        TimelineStep,
    )
    from forgecruise.projections import redact_harness_snapshot

    runs = [
        RunRecord(
            id="run-001",
            project_id="proj-a",
            spec_id="FEAT-001",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FEAT-001",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason="Verify failed after 2 rounds",
            started_at="2026-12-26T10:00:00Z",
            updated_at="2026-12-26T10:05:00Z",
            finished_at="2026-12-26T10:05:00Z",
        ),
        RunRecord(
            id="run-002",
            project_id="proj-a",
            spec_id="FEAT-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FEAT-001",
            target_branch="main",
            started_at="2026-12-26T11:00:00Z",
            updated_at="2026-12-26T11:05:00Z",
            finished_at="2026-12-26T11:05:00Z",
        ),
        RunRecord(
            id="run-003",
            project_id="proj-a",
            spec_id="FEAT-002",
            phase=RunPhase.ABORTED,
            branch_name="fc/FEAT-002",
            target_branch="main",
            started_at="2026-12-26T12:00:00Z",
            updated_at="2026-12-26T12:05:00Z",
            finished_at="2026-12-26T12:05:00Z",
        ),
    ]

    steps = [
        # Known 1: verify_failed with dual local + remote failure -> counted ONCE with both facets
        TimelineStep(
            id="st-verify",
            run_id="run-001",
            seq=4,
            round_num=1,
            kind=StepKind.VERIFY,
            status=StepStatus.FAILED,
            summary="Verification failed",
            duration_ms=1200,
            output_excerpt="pytest failed with token ghp_secret1234567890",
            started_at="2026-12-26T10:04:00Z",
            finished_at="2026-12-26T10:05:00Z",
            outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            local_exit_code=1,
            remote_checks_status=CheckStatus.FAILED,
            duration_measured=True,
        ),
        # Known 2: pr_sync_error
        TimelineStep(
            id="st-prsync",
            run_id="run-001",
            seq=2,
            round_num=0,
            kind=StepKind.PR_SYNC,
            status=StepStatus.FAILED,
            summary="Failed to synchronize PR: 502",
            duration_ms=300,
            started_at="2026-12-26T10:02:00Z",
            finished_at="2026-12-26T10:02:01Z",
            outcome_code=StepOutcomeCode.PR_SYNC_ERROR.value,
            duration_measured=True,
        ),
        # Known 3: review_runner_error
        TimelineStep(
            id="st-rev",
            run_id="run-003",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            summary="Review CLI exited non-zero",
            duration_ms=450,
            started_at="2026-12-26T12:02:00Z",
            finished_at="2026-12-26T12:02:05Z",
            outcome_code=StepOutcomeCode.REVIEW_RUNNER_ERROR.value,
            duration_measured=True,
        ),
        # Known 4: coding_timeout (two ties at exact same timestamp to test (run_uid, seq, item_id))
        TimelineStep(
            id="st-timeout-a",
            run_id="run-003",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            summary="Coding timed out (earlier seq)",
            duration_ms=60000,
            started_at="2026-12-26T12:01:00Z",
            finished_at="2026-12-26T12:01:30Z",
            outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
            duration_measured=True,
        ),
        TimelineStep(
            id="st-timeout-b",
            run_id="run-003",
            seq=3,
            round_num=1,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            summary="Coding timed out (later seq)",
            duration_ms=60000,
            started_at="2026-12-26T12:01:00Z",
            finished_at="2026-12-26T12:01:30Z",
            outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
            duration_measured=True,
        ),
        # Known 5: coding_interrupted (unmeasured)
        TimelineStep(
            id="st-int",
            run_id="run-003",
            seq=4,
            round_num=1,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            summary="Coding interrupted by drain",
            duration_ms=0,
            started_at="2026-12-26T12:03:00Z",
            finished_at="2026-12-26T12:03:00Z",
            outcome_code=StepOutcomeCode.CODING_INTERRUPTED.value,
            duration_measured=False,
        ),
        # Legacy unknown step (outcome_code=None, duration_measured=False; zero regex inference!)
        TimelineStep(
            id="st-legacy",
            run_id="run-003",
            seq=5,
            round_num=1,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            summary="PR sync timeout error in legacy row",
            duration_ms=999,
            started_at="2026-12-26T12:04:00Z",
            finished_at="2026-12-26T12:04:01Z",
            outcome_code=None,
            duration_measured=False,
        ),
    ]

    snap_fwd = build_harness_snapshot(runs=runs, findings=[], lessons=[], steps=steps)
    snap_rev = build_harness_snapshot(
        runs=runs, findings=[], lessons=[], steps=list(reversed(steps))
    )
    # Deterministic tie-breaking independent of step ordering
    assert [c.model_dump() for c in snap_fwd.clusters] == [
        c.model_dump() for c in snap_rev.clusters
    ]

    by_key = {c.cluster_key: c for c in snap_fwd.clusters}
    # Non-mixing: gate and step clusters coexist separately
    assert "gate:circuit_breaker:verify" in by_key
    assert "step:verify:verify_failed" in by_key
    assert by_key["gate:circuit_breaker:verify"].count == 1
    assert by_key["gate:circuit_breaker:verify"].measured_count == 0

    verify_c = by_key["step:verify:verify_failed"]
    assert verify_c.occurrence_count == 1
    assert verify_c.affected_attempts == 1
    assert verify_c.affected_deliveries == 1
    assert verify_c.merged_deliveries == 1
    assert verify_c.measured_ms == 1200
    assert verify_c.measured_count == 1
    assert verify_c.latest_evidence[0].run_id == "run-001"
    assert "local_exit_code=1" in verify_c.latest_evidence[0].summary
    assert "remote_checks=failed" in verify_c.latest_evidence[0].summary
    assert "ghp_secret1234567890" not in verify_c.latest_evidence[0].excerpt

    # Tie-breaker selects higher seq (st-timeout-b before st-timeout-a)
    timeout_c = by_key["step:coding:coding_timeout"]
    assert timeout_c.occurrence_count == 2
    assert timeout_c.affected_attempts == 1
    assert timeout_c.measured_ms == 120000
    assert timeout_c.measured_count == 2
    assert [ev.step_id for ev in timeout_c.latest_evidence] == ["st-timeout-b", "st-timeout-a"]

    # Legacy unknown row: zero regex inference, unmeasured duration honest
    legacy_c = by_key["step:coding:unknown"]
    assert legacy_c.occurrence_count == 1
    assert legacy_c.measured_count == 0
    assert legacy_c.measured_ms == 0
    assert legacy_c.latest_evidence[0].outcome_code is None
    assert legacy_c.latest_evidence[0].duration_measured is False
    assert legacy_c.latest_evidence[0].duration_ms is None

    # All 5 known modes emit concrete advisories + unknown emits inspection-only LOW suggestion
    sug_by_cat = {s.category: s for s in snap_fwd.suggestions}
    assert {
        "verification",
        "pr_sync",
        "review_runner",
        "coding_timeout",
        "coding_interrupted",
        "step_inspection",
    } <= set(sug_by_cat)
    assert sug_by_cat["step_inspection"].severity.value == "low"
    assert "no automated root-cause guidance" in sug_by_cat["step_inspection"].action_hint

    # Cross-project cluster merging preserves ALL additive fields
    other_proj_verify = FailureCluster(
        cluster_key="step:verify:verify_failed",
        project_id="proj-b",
        category="verification",
        count=2,
        affected_specs=["FEAT-001", "FEAT-009"],
        sample_title="Verify failed on proj-b",
        sample_reason="Verify failed on proj-b",
        occurrence_count=2,
        affected_attempts=2,
        affected_deliveries=2,
        merged_deliveries=0,
        measured_ms=2500,
        measured_count=2,
        latest_evidence=[
            ClusterEvidence(
                project_id="proj-b",
                spec_id="FEAT-009",
                run_id="run-010",
                step_id="st-b-1",
                step_kind=StepKind.VERIFY,
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
                round_num=0,
                summary="Verify failed on proj-b",
                excerpt="Bearer raw_secret_token_999999",
                duration_ms=1500,
                duration_measured=True,
                occurred_at="2026-12-26T13:00:00Z",
            )
        ],
    )
    merged = merge_failure_clusters([verify_c, other_proj_verify])
    assert len(merged) == 1
    mc = merged[0]
    assert mc.project_id is None
    assert mc.count == 3
    assert mc.occurrence_count == 3
    assert mc.affected_attempts == 3
    assert mc.affected_deliveries == 3
    assert mc.merged_deliveries == 1
    assert mc.measured_ms == 3700
    assert mc.measured_count == 3
    assert mc.latest_evidence[0].run_id == "run-010"  # newer timestamp first
    assert mc.latest_evidence[1].run_id == "run-001"

    # Read-side redaction scrubs raw secrets inside latest_evidence.excerpt and summary
    redacted_snap = redact_harness_snapshot(
        HarnessSnapshot(telemetry=TelemetryReport(), clusters=merged)
    )
    assert "raw_secret_token_999999" not in redacted_snap.clusters[0].latest_evidence[0].excerpt
    assert "[REDACTED]" in redacted_snap.clusters[0].latest_evidence[0].excerpt


def test_harness_recovers_superseded_gate_reasons_events_steps_and_whole_payload_redaction() -> (
    None
):
    """FIX-031: recover gate reasons, match gate/revision/project, and redact whole payloads."""
    from forgecruise.harness.diagnostics import (
        cluster_failures,
        resolve_gate_failure_reason,
    )
    from forgecruise.models import RuntimeEvent, StepStatus, TimelineStep

    # 1. Same-gate different-revision matching (like run-142), project isolation, placeholder skip,
    #    and latest compatible event ID selection.
    run_142 = RunRecord(
        id="run-142",
        project_id="proj-a",
        spec_id="FEAT-042",
        phase=RunPhase.ABORTED,
        branch_name="fc/FEAT-042",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        pause_revision=2,
        status_reason="Superseded by human retry.",
    )
    # Legacy PATH_BOUNDARY_VIOLATION with missing payload keys (`payload={}`).
    run_boundary = RunRecord(
        id="run-143",
        project_id="proj-a",
        spec_id="FIX-043",
        phase=RunPhase.ABORTED,
        branch_name="fc/FIX-043",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        pause_revision=1,
        status_reason="Superseded by human retry.",
    )
    # Fallback to failed TimelineStep.summary ordered by seq when only mismatched events exist.
    run_step_fallback = RunRecord(
        id="run-144",
        project_id="proj-a",
        spec_id="FIX-044",
        phase=RunPhase.ABORTED,
        branch_name="fc/FIX-044",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        pause_revision=2,
        status_reason="Superseded by human retry.",
    )
    # Run with preserved suffix-appended status_reason containing an internal occurrence too.
    run_suffix = RunRecord(
        id="run-145",
        project_id="proj-a",
        spec_id="FIX-045",
        phase=RunPhase.ABORTED,
        branch_name="fc/FIX-045",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        pause_revision=1,
        status_reason=(
            "Review found (superseded by human retry) note in diff (superseded by human retry)"
        ),
    )

    events = [
        # Earlier revision (rev=1 != run.pause_revision=2) -> MUST be rejected.
        RuntimeEvent(
            id=10,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Stale pause revision 1 failure",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
        ),
        # Compatible lower event ID (id=15)
        RuntimeEvent(
            id=15,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Earlier rev-2 message",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 2},
        ),
        # Compatible highest non-placeholder event ID (id=20) with padded project_id -> WINNER!
        RuntimeEvent(
            id=20,
            project_id=" proj-a ",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Verify command exited 1 on test_billing.py",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 2},
        ),
        # Higher ID but bare placeholder message -> MUST be skipped.
        RuntimeEvent(
            id=25,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Superseded by human retry.",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 2},
        ),
        # Higher ID but explicit gate mismatch -> MUST be rejected.
        RuntimeEvent(
            id=30,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Mismatched gate message",
            payload={"gate": "path_boundary_violation", "pause_revision": 2},
        ),
        # Higher ID but explicit different project -> MUST be rejected.
        RuntimeEvent(
            id=40,
            project_id="proj-other",
            event_type="run.needs_human",
            spec_id="FEAT-042",
            run_id="run-142",
            message="Wrong project message",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 2},
        ),
        # Legacy event with missing payload metadata (`payload={}`) -> MUST be tolerated.
        RuntimeEvent(
            id=50,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FIX-043",
            run_id="run-143",
            message="Touched protected_paths without authorization: .github/workflows/ci.yml",
            payload={},
        ),
        # Only mismatched revision for run-144 -> falls back to failed TimelineStep.summary by seq.
        RuntimeEvent(
            id=60,
            project_id="proj-a",
            event_type="run.needs_human",
            spec_id="FIX-044",
            run_id="run-144",
            message="Wrong rev for run-144",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
        ),
    ]

    steps = [
        # Hydrated output_excerpt on run-142 VERIFY step MUST stay in ClusterEvidence.excerpt
        TimelineStep(
            id="st-142-v",
            run_id="run-142",
            seq=2,
            round_num=2,
            kind=StepKind.VERIFY,
            status=StepStatus.FAILED,
            summary="pytest failed",
            output_excerpt="HYDRATED_TRACEBACK: AssertionError in test_billing.py:88",
        ),
        # Unsorted failed steps for run-144: seq=3 MUST win over seq=1.
        TimelineStep(
            id="st-144-late",
            run_id="run-144",
            seq=3,
            round_num=2,
            kind=StepKind.MERGE,
            status=StepStatus.FAILED,
            summary="Merge conflict on forgecruise/engine/merge_queue.py",
            output_excerpt="",
        ),
        TimelineStep(
            id="st-144-early",
            run_id="run-144",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            summary="Earlier coding failure",
            output_excerpt="",
        ),
        TimelineStep(
            id="st-145-r",
            run_id="run-145",
            seq=1,
            round_num=1,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            summary="Blocking review finding remained",
            output_excerpt="",
        ),
    ]

    snap = build_harness_snapshot(
        runs=[run_142, run_boundary, run_step_fallback, run_suffix],
        findings=[],
        lessons=[],
        steps=steps,
        events=events,
    )
    by_key = {c.cluster_key: c for c in snap.clusters}

    # run-142 recovered from event id=20 & preserved hydrated step output_excerpt
    v_cluster = by_key["gate:circuit_breaker:verify"]
    assert v_cluster.sample_title == "Verify command exited 1 on test_billing.py"
    assert v_cluster.sample_reason == "Verify command exited 1 on test_billing.py"
    assert v_cluster.latest_evidence[0].summary == "Verify command exited 1 on test_billing.py"
    assert v_cluster.latest_evidence[0].excerpt == (
        "HYDRATED_TRACEBACK: AssertionError in test_billing.py:88"
    )

    # run-143 recovered from missing-payload event without corrupting "without authorization:"
    b_cluster = by_key["gate:path_boundary_violation"]
    assert (
        b_cluster.sample_title
        == "Touched protected_paths without authorization: .github/workflows/ci.yml"
    )
    assert ".github/workflows/ci.yml" in b_cluster.sample_reason
    assert ".github/workflows/ci.yml" in b_cluster.latest_evidence[0].excerpt

    # run-144 fell back to seq=3 failed step summary
    m_cluster = by_key["gate:circuit_breaker:merge"]
    assert m_cluster.sample_title == "Merge conflict on forgecruise/engine/merge_queue.py"
    assert m_cluster.latest_evidence[0].excerpt == (
        "Merge conflict on forgecruise/engine/merge_queue.py"
    )

    # run-145 stripped ONLY the trailing retry suffix (preserving internal occurrence)
    r_cluster = by_key["gate:circuit_breaker:review"]
    assert r_cluster.sample_title == "Review found (superseded by human retry) note in diff"

    # Suggestions evidence reflects recovered root causes, never bare legacy placeholder
    for sug in snap.suggestions:
        assert "Superseded by human retry." not in sug.evidence
    assert any("Verify command exited 1 on test_billing.py" in s.evidence for s in snap.suggestions)
    assert any(".github/workflows/ci.yml" in s.evidence for s in snap.suggestions)

    # 2. PATH_BOUNDARY_VIOLATION step fallback picks PATH_CHECK (ignoring non-PATH_CHECK later seq)
    run_path_fallback = RunRecord(
        id="run-146",
        spec_id="FIX-046",
        phase=RunPhase.ABORTED,
        branch_name="fc/FIX-046",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        status_reason="Superseded by human retry.",
    )
    path_reason = resolve_gate_failure_reason(
        run_path_fallback,
        events=[],
        failed_steps=[
            TimelineStep(
                id="st-p2",
                run_id="run-146",
                seq=2,
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="Unrelated verify step",
            ),
            TimelineStep(
                id="st-p1",
                run_id="run-146",
                seq=1,
                round_num=0,
                kind=StepKind.PATH_CHECK,
                status=StepStatus.FAILED,
                summary="Blocked unauthorized edit to .forgecruise/config.yaml",
            ),
        ],
    )
    assert path_reason == "Blocked unauthorized edit to .forgecruise/config.yaml"

    # 3. Multi-project same-run-ID isolation (untagged events must NOT bleed into tagged projects)
    mp_runs = [
        RunRecord(
            id="run-001",
            project_id="alpha",
            spec_id="FIX-001",
            phase=RunPhase.ABORTED,
            branch_name="fc/FIX-001",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason="Superseded by human retry.",
        ),
        RunRecord(
            id="run-001",
            project_id="beta",
            spec_id="FIX-002",
            phase=RunPhase.ABORTED,
            branch_name="fc/FIX-002",
            target_branch="main",
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason="Superseded by human retry.",
        ),
    ]
    mp_events = [
        RuntimeEvent(
            id=1,
            project_id="alpha",
            event_type="run.needs_human",
            spec_id="FIX-001",
            run_id="run-001",
            message="Alpha isolated failure",
            payload={"gate": "circuit_breaker_tripped"},
        ),
        RuntimeEvent(
            id=99,
            project_id=None,
            event_type="run.needs_human",
            spec_id="FIX-002",
            run_id="run-001",
            message="Untagged event must not leak",
            payload={},
        ),
    ]
    mp_clusters = {c.cluster_key: c for c in cluster_failures(mp_runs, [], events=mp_events)}
    assert mp_clusters["gate:circuit_breaker:unknown"].sample_title == "Alpha isolated failure"
    assert mp_clusters["gate:path_boundary_violation"].sample_title == (
        "Unauthorized path modification"
    )

    # 4. Whole-payload redaction before title/excerpt truncation on oversized (45k+ char) message
    #    with multiline PEM keys crossing both 120-char and 400-char boundaries.
    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_footer = "-----END " + "RSA PRIVATE KEY-----"
    pem_block = (
        f"{pem_header}\n"
        "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_1\n"
        "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_2\n"
        f"{pem_footer}"
    )
    oversized_msg = (
        "Key leak near title boundary "
        + ("a" * 60)
        + f" {pem_block} "
        + ("b" * 240)
        + f" {pem_block} "
        + ("c" * 45000)
    )
    run_secret = RunRecord(
        id="run-secret",
        spec_id="FIX-099",
        phase=RunPhase.ABORTED,
        branch_name="fc/FIX-099",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        pause_revision=1,
        status_reason="Superseded by human retry.",
    )
    secret_event = RuntimeEvent(
        id=70,
        event_type="run.needs_human",
        spec_id="FIX-099",
        run_id="run-secret",
        message=oversized_msg,
        payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
    )
    secret_snap = build_harness_snapshot(
        runs=[run_secret],
        findings=[],
        lessons=[],
        events=[secret_event],
    )
    sec_cluster = next(
        c for c in secret_snap.clusters if c.cluster_key == "gate:circuit_breaker:unknown"
    )
    assert len(sec_cluster.sample_title) <= 120
    assert len(sec_cluster.sample_reason) <= 400
    assert len(sec_cluster.latest_evidence[0].excerpt) <= 400
    for text in (
        sec_cluster.sample_title,
        sec_cluster.sample_reason,
        sec_cluster.latest_evidence[0].summary,
        sec_cluster.latest_evidence[0].excerpt,
        *[s.evidence for s in secret_snap.suggestions],
    ):
        assert "BEGIN RSA PRIVATE KEY" not in text
        assert "SUPER_SECRET_PEM_LINE" not in text
        assert "END RSA PRIVATE KEY" not in text
    assert "[REDACTED]" in sec_cluster.sample_title
    assert "[REDACTED]" in sec_cluster.latest_evidence[0].excerpt


def test_projections_load_project_harness_data_recovers_missing_payload_needs_human_events(
    temp_repo: Path,
) -> None:
    """FIX-031: projections.py loads scoped run.needs_human events with missing payload keys."""
    from forgecruise.config import resolve_workspace
    from forgecruise.projections import (
        load_project_harness_data,
        open_readonly_runtime_store,
        query_project_harness_snapshot,
    )

    ctx = resolve_workspace(temp_repo)
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="legacy-event-payload",
        title="Legacy event recovery",
        target_branch="main",
        allowed_paths=["app/"],
    )
    with RuntimeStore(ctx.runtime_db) as store:
        store.create_run(
            RunRecord(
                id="run-legacy-1",
                spec_id=spec.id,
                phase=RunPhase.ABORTED,
                branch_name=f"fc/{spec.id}",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                pause_revision=1,
                status_reason="Superseded by human retry.",
            )
        )
        # Persist legacy run.needs_human event with empty `{}` payload (missing metadata).
        store.append_event(
            "run.needs_human",
            "Recovered legacy verify failure without payload keys",
            spec_id=spec.id,
            run_id="run-legacy-1",
            payload={},
        )

    ro_res = open_readonly_runtime_store(ctx.runtime_db)
    assert ro_res.status == "ok" and ro_res.store is not None
    try:
        data = load_project_harness_data(ctx, store=ro_res.store)
        assert any(
            ev.event_type == "run.needs_human" and ev.run_id == "run-legacy-1" for ev in data.events
        )
        snap = query_project_harness_snapshot(ctx, store=ro_res.store, redact=True)
        cluster = next(c for c in snap.clusters if c.cluster_key == "gate:circuit_breaker:unknown")
        assert cluster.sample_title == "Recovered legacy verify failure without payload keys"
        assert any(
            "Recovered legacy verify failure without payload keys" in s.evidence
            for s in snap.suggestions
        )
    finally:
        ro_res.store.close()


def test_lesson_injector_excludes_deprecated_and_enforces_policy_budget(tmp_path: Path) -> None:
    """Deprecated lessons are excluded from coding injection and LessonPolicyConfig caps apply."""
    from forgecruise.config import LessonPolicyConfig
    from forgecruise.models import LessonPriority, SpecContract

    store = FilesystemLessonStore(tmp_path / "lessons")
    store.save_lesson(
        Lesson(
            id="LES-001",
            title="Core rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.CORE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Core cue",
            guidance="Core guidance",
        )
    )
    store.save_lesson(
        Lesson(
            id="LES-002",
            title="Normal rule",
            status=LessonStatus.ACTIVE,
            priority=LessonPriority.NORMAL,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Normal cue",
            guidance="Normal guidance",
        )
    )
    store.save_lesson(
        Lesson(
            id="LES-003",
            title="Deprecated shadow rule",
            status=LessonStatus.DEPRECATED,
            priority=LessonPriority.CORE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Deprecated cue",
            guidance="Should never be injected",
            deprecated_at="2026-12-20T00:00:00Z",
        )
    )
    spec = SpecContract(
        id="FIX-001",
        slug="budget-check",
        title="Budget check",
        kind=SpecKind.FIX,
        allowed_paths=["app/"],
    )
    injector = LessonInjector(
        store, policy=LessonPolicyConfig(max_injected_lessons=1, max_injected_bytes=6144)
    )
    selected = injector.select_for_coding(spec)
    assert [les.id for les in selected] == ["LES-001"]


def test_lesson_health_suggestions_are_template_only_with_zero_guidance_leak() -> None:
    """FEAT-070 M3: Lesson-health suggestions never interpolate cue/guidance/counterexample."""
    from datetime import UTC, datetime

    from forgecruise.config import LessonPolicyConfig
    from forgecruise.harness.diagnostics import generate_suggestions
    from forgecruise.models import (
        LessonHealthFlag,
        LessonHealthSummary,
        SpecContract,
        StepStatus,
        SuggestionSeverity,
        TelemetryReport,
        TimelineStep,
    )

    sentinels = (
        "SENTINEL_TITLE_SECRET_991",
        "SENTINEL_CUE_SECRET_992",
        "SENTINEL_GUIDANCE_SECRET_993",
        "SENTINEL_COUNTEREXAMPLE_SECRET_994",
    )

    fixed_now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
    lessons = [
        Lesson(
            id="LES-001",
            title=f"Rebound {sentinels[0]}",
            status=LessonStatus.DEPRECATED,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            target_categories=["security"],
            created_at="2026-10-01T00:00:00Z",
            deprecated_at="2026-12-01T00:00:00Z",
        ),
        Lesson(
            id="LES-002",
            title=f"Ineffective {sentinels[0]}",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            target_categories=["correctness"],
            created_at="2026-10-01T00:00:00Z",
        ),
        Lesson(
            id="LES-003",
            title=f"Graduation {sentinels[0]}",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            target_categories=["typing"],
            created_at="2026-10-01T00:00:00Z",
            review_after_days=7,
            last_validated_at="2026-11-01T00:00:00Z",
        ),
        Lesson(
            id="LES-004",
            title=f"SafeArchive {sentinels[0]}",
            status=LessonStatus.DEPRECATED,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["web/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            target_categories=["style"],
            created_at="2026-10-01T00:00:00Z",
            deprecated_at="2026-12-01T00:00:00Z",
        ),
        Lesson(
            id="LES-005",
            title=f"StaleCandidate {sentinels[0]}",
            status=LessonStatus.CANDIDATE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["docs/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            created_at="2026-10-01T00:00:00Z",
        ),
        Lesson(
            id="LES-006",
            title=f"Dormant {sentinels[0]}",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["ops/**"],
            cue=sentinels[1],
            guidance=sentinels[2],
            counterexample=sentinels[3],
            created_at="2026-10-01T00:00:00Z",
        ),
    ]

    spec_app = SpecContract(
        id="FIX-001", slug="app-fix", title="App fix", kind=SpecKind.FIX, allowed_paths=["app/"]
    )
    spec_web = SpecContract(
        id="FIX-002", slug="web-fix", title="Web fix", kind=SpecKind.FIX, allowed_paths=["web/"]
    )
    spec_ops = SpecContract(
        id="FIX-003", slug="ops-fix", title="Ops fix", kind=SpecKind.FIX, allowed_paths=["ops/"]
    )
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001-1",
            target_branch="main",
            changed_files=["app/core.py"],
            started_at="2026-12-10T00:00:00Z",
        ),
        RunRecord(
            id="run-002",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001-2",
            target_branch="main",
            changed_files=["app/core.py"],
            started_at="2026-12-11T00:00:00Z",
        ),
        RunRecord(
            id="run-003",
            spec_id="FIX-002",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-002-1",
            target_branch="main",
            changed_files=["web/index.ts"],
            started_at="2026-12-12T00:00:00Z",
        ),
        RunRecord(
            id="run-004",
            spec_id="FIX-003",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-003-1",
            target_branch="main",
            changed_files=["ops/job.py"],
            started_at="2026-12-13T00:00:00Z",
        ),
        RunRecord(
            id="run-005",
            spec_id="FIX-003",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-003-2",
            target_branch="main",
            changed_files=["ops/job.py"],
            started_at="2026-12-14T00:00:00Z",
        ),
    ]
    all_steps = [
        # run-001: LES-002 + LES-003 injected; review blocked on correctness + security (rebound)
        TimelineStep(
            id="st-1a",
            run_id="run-001",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            lessons_injected=["LES-002", "LES-003"],
            started_at="2026-12-10T00:01:00Z",
        ),
        TimelineStep(
            id="st-1b",
            run_id="run-001",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            summary="review",
            started_at="2026-12-10T00:02:00Z",
        ),
        # run-002: LES-002 + LES-003 injected; correctness recurs again (recurrence == 2 -> HIGH)
        TimelineStep(
            id="st-2a",
            run_id="run-002",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            lessons_injected=["LES-002", "LES-003"],
            started_at="2026-12-11T00:01:00Z",
        ),
        TimelineStep(
            id="st-2b",
            run_id="run-002",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            summary="review",
            started_at="2026-12-11T00:02:00Z",
        ),
        # run-003: clean web run after LES-004 deprecation (safe to archive)
        TimelineStep(
            id="st-3a",
            run_id="run-003",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            started_at="2026-12-12T00:01:00Z",
        ),
        TimelineStep(
            id="st-3b",
            run_id="run-003",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            summary="review",
            started_at="2026-12-12T00:02:00Z",
        ),
        # run-004 & run-005: eligible ops/ coding opportunities where LES-006 was never injected
        TimelineStep(
            id="st-4a",
            run_id="run-004",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            started_at="2026-12-13T00:01:00Z",
        ),
        TimelineStep(
            id="st-5a",
            run_id="run-005",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            started_at="2026-12-14T00:01:00Z",
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-sec",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="app/core.py",
            title="Rebound security bug",
            detail="FINDING_DETAIL_SECRET_995",
        ),
        ReviewFinding(
            id="f-corr-1",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path="app/core.py",
            title="Correctness issue 1",
            detail="FINDING_DETAIL_SECRET_996",
        ),
        ReviewFinding(
            id="f-corr-2",
            run_id="run-002",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path="app/core.py",
            title="Correctness issue 2",
            detail="FINDING_DETAIL_SECRET_997",
        ),
    ]
    policy = LessonPolicyConfig(
        ineffective_min_injections=2,
        ineffective_recurrence_rate=0.5,
        graduation_min_injections=2,
        deprecation_observation_runs=1,
        candidate_stale_days=10,
        dormant_min_runs=2,
    )

    snap = build_harness_snapshot(
        runs=runs,
        findings=findings,
        lessons=lessons,
        steps=[],  # failed_steps empty; all_steps passed separately (B3)
        all_steps=all_steps,
        specs_by_id={"FIX-001": spec_app, "FIX-002": spec_web, "FIX-003": spec_ops},
        lesson_policy=policy,
        cli_project_flag="--project my proj",
        evidence_scope="project",
        now=fixed_now,
    )

    health_by_id = {item.lesson_id: item for item in snap.lesson_health}
    assert LessonHealthFlag.DEPRECATED_REBOUND in health_by_id["LES-001"].flags
    assert LessonHealthFlag.INEFFECTIVE in health_by_id["LES-002"].flags
    assert LessonHealthFlag.GRADUATION_READY in health_by_id["LES-003"].flags
    assert LessonHealthFlag.REVIEW_DUE in health_by_id["LES-003"].flags
    assert LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE in health_by_id["LES-004"].flags
    assert LessonHealthFlag.CANDIDATE_STALE in health_by_id["LES-005"].flags
    assert LessonHealthFlag.DORMANT in health_by_id["LES-006"].flags

    lesson_suggestions = [s for s in snap.suggestions if s.category == "lessons"]
    for sug in lesson_suggestions:
        blob = f"{sug.title}\n{sug.evidence}\n{sug.action_hint}\n{sug.cli_command}"
        for sentinel in (*sentinels, "FINDING_DETAIL_SECRET_"):
            assert sentinel not in blob
        assert "--to " not in sug.cli_command
        assert "--project 'my proj'" in sug.cli_command

    by_title = {s.title: s for s in lesson_suggestions}
    rebound_sug = next(s for t, s in by_title.items() if "LES-001" in t and "rebounding" in t)
    assert rebound_sug.severity == SuggestionSeverity.HIGH
    assert rebound_sug.cli_command == "forgecruise lesson activate LES-001 --project 'my proj'"

    ineff_sug = next(s for t, s in by_title.items() if "LES-002" in t and "ineffective" in t)
    assert ineff_sug.severity == SuggestionSeverity.HIGH
    assert ineff_sug.cli_command == "forgecruise lesson audit --project 'my proj'"

    grad_sug = next(s for t, s in by_title.items() if "LES-003" in t and "graduation-ready" in t)
    assert grad_sug.severity == SuggestionSeverity.MEDIUM
    assert grad_sug.cli_command == "forgecruise lesson audit --project 'my proj'"

    review_due_sug = next(s for t, s in by_title.items() if "LES-003" in t and "Re-validate" in t)
    assert review_due_sug.severity == SuggestionSeverity.LOW
    assert review_due_sug.cli_command == "forgecruise lesson validate LES-003 --project 'my proj'"

    archive_sug = next(s for t, s in by_title.items() if "LES-004" in t and "Archive" in t)
    assert archive_sug.severity == SuggestionSeverity.LOW
    assert archive_sug.cli_command == "forgecruise lesson archive LES-004 --project 'my proj'"

    stale_sug = next(s for t, s in by_title.items() if "LES-005" in t and "stale" in t)
    assert stale_sug.severity == SuggestionSeverity.LOW
    assert stale_sug.cli_command == "forgecruise lesson audit --project 'my proj'"

    dormant_sug = next(s for t, s in by_title.items() if "LES-006" in t and "dormant" in t)
    assert dormant_sug.severity == SuggestionSeverity.LOW
    assert dormant_sug.cli_command == "forgecruise lesson deprecate LES-006 --project 'my proj'"

    # INEFFECTIVE with recurrence == 1 emits MEDIUM (not HIGH)
    med_sugs = generate_suggestions(
        telemetry=TelemetryReport(),
        clusters=[],
        runs=[],
        lessons=[],
        lesson_health=[
            LessonHealthSummary(
                lesson_id="LES-010",
                status=LessonStatus.ACTIVE,
                attribution_mode="anchored",
                evidence_scope="project",
                inject_runs_count=2,
                reviewed_inject_runs_count=2,
                reviewed_without_recurrence_count=1,
                recurrence_runs_count=1,
                recurrence_rate=0.5,
                prompt_bytes=120,
                flags=[LessonHealthFlag.INEFFECTIVE],
            )
        ],
    )
    assert len(med_sugs) == 1
    assert med_sugs[0].severity == SuggestionSeverity.MEDIUM


def test_lesson_health_suggestions_suppressed_under_owner_filtered_and_unavailable_scope() -> None:
    """FEAT-070 M2: Partial/unavailable evidence suppresses retirement & graduation advisories."""
    from datetime import UTC, datetime

    from forgecruise.config import LessonPolicyConfig
    from forgecruise.harness.diagnostics import generate_suggestions
    from forgecruise.models import (
        LessonHealthFlag,
        LessonHealthSummary,
        SpecContract,
        StepStatus,
        TelemetryReport,
        TimelineStep,
    )

    fixed_now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
    lessons = [
        Lesson(
            id="LES-001",
            title="Graduating rule",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Cue",
            guidance="Guidance",
            target_categories=["typing"],
            created_at="2026-10-01T00:00:00Z",
            review_after_days=7,
            last_validated_at="2026-11-01T00:00:00Z",
        ),
        Lesson(
            id="LES-002",
            title="Dormant rule",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["ops/**"],
            cue="Cue",
            guidance="Guidance",
            created_at="2026-10-01T00:00:00Z",
        ),
        Lesson(
            id="LES-003",
            title="Deprecated clean rule",
            status=LessonStatus.DEPRECATED,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["app/**"],
            cue="Cue",
            guidance="Guidance",
            target_categories=["style"],
            created_at="2026-10-01T00:00:00Z",
            deprecated_at="2026-12-01T00:00:00Z",
        ),
    ]
    spec = SpecContract(
        id="FIX-001", slug="app-fix", title="App fix", kind=SpecKind.FIX, allowed_paths=["app/"]
    )
    runs = [
        RunRecord(
            id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001",
            target_branch="main",
            changed_files=["app/core.py"],
            started_at="2026-12-10T00:00:00Z",
        ),
    ]
    all_steps = [
        TimelineStep(
            id="st-1",
            run_id="run-001",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="coding",
            lessons_injected=["LES-001"],
            started_at="2026-12-10T00:01:00Z",
        ),
        TimelineStep(
            id="st-2",
            run_id="run-001",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            summary="review",
            started_at="2026-12-10T00:02:00Z",
        ),
    ]
    policy = LessonPolicyConfig(
        graduation_min_injections=1,
        dormant_min_runs=1,
        deprecation_observation_runs=1,
    )

    owner_snap = build_harness_snapshot(
        runs=runs,
        findings=[],
        lessons=lessons,
        all_steps=all_steps,
        specs_by_id={"FIX-001": spec},
        lesson_policy=policy,
        evidence_scope="owner_filtered",
        now=fixed_now,
    )
    assert all(h.evidence_scope == "owner_filtered" for h in owner_snap.lesson_health)
    owner_titles = [s.title for s in owner_snap.suggestions]
    assert not any("graduation-ready" in t for t in owner_titles)
    assert not any("dormant" in t for t in owner_titles)
    assert not any("Archive shadow-retired" in t for t in owner_titles)
    assert any("Re-validate active lesson LES-001" in t for t in owner_titles)

    # Defense-in-depth: even synthetic non-project summaries cannot trigger global suggestions
    synthetic_sugs = generate_suggestions(
        telemetry=TelemetryReport(),
        clusters=[],
        runs=[],
        lessons=[],
        lesson_health=[
            LessonHealthSummary(
                lesson_id="LES-099",
                status=LessonStatus.ACTIVE,
                attribution_mode="anchored",
                evidence_scope="unavailable",
                inject_runs_count=10,
                reviewed_inject_runs_count=10,
                recurrence_runs_count=5,
                recurrence_rate=0.5,
                post_deprecate_runs_count=5,
                post_deprecate_recurrences=2,
                prompt_bytes=100,
                flags=[
                    LessonHealthFlag.DEPRECATED_REBOUND,
                    LessonHealthFlag.INEFFECTIVE,
                    LessonHealthFlag.GRADUATION_READY,
                    LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE,
                    LessonHealthFlag.DORMANT,
                ],
            )
        ],
    )
    assert synthetic_sugs == []


def test_build_harness_snapshot_multi_project_lesson_health_isolation() -> None:
    """FEAT-070 M2: Colliding (project_id, lesson_id)/(project_id, run_id) stay isolated."""
    from forgecruise.models import StepStatus, TimelineStep

    lessons = [
        Lesson(
            id="LES-001",
            project_id="alpha",
            title="Alpha lesson",
            status=LessonStatus.ACTIVE,
            target_categories=["security"],
            cue="Alpha cue",
            guidance="Alpha guidance",
        ),
        Lesson(
            id="LES-001",
            project_id="beta",
            title="Beta lesson",
            status=LessonStatus.ACTIVE,
            target_categories=["security"],
            cue="Beta cue",
            guidance="Beta guidance",
        ),
    ]
    runs = [
        RunRecord(
            id="run-001",
            project_id="alpha",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001",
            target_branch="main",
            started_at="2026-12-20T00:00:00Z",
        ),
        RunRecord(
            id="run-001",
            project_id="beta",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-001",
            target_branch="main",
            started_at="2026-12-20T00:00:00Z",
        ),
    ]
    steps_by_run = {
        ("alpha", "run-001"): [
            TimelineStep(
                id="st-a1",
                run_id="run-001",
                seq=1,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.PASSED,
                summary="coding",
                lessons_injected=["LES-001"],
            ),
            TimelineStep(
                id="st-a2",
                run_id="run-001",
                seq=2,
                round_num=0,
                kind=StepKind.REVIEW,
                status=StepStatus.PASSED,
                summary="review",
            ),
        ],
        ("beta", "run-001"): [
            TimelineStep(
                id="st-b1",
                run_id="run-001",
                seq=1,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.PASSED,
                summary="coding",
                lessons_injected=["LES-001"],
            ),
            TimelineStep(
                id="st-b2",
                run_id="run-001",
                seq=2,
                round_num=0,
                kind=StepKind.REVIEW,
                status=StepStatus.PASSED,
                summary="review",
            ),
        ],
    }
    findings = [
        ReviewFinding(
            id="f-beta",
            project_id="beta",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="app/auth.py",
            title="Beta recurrence only",
        )
    ]

    snap = build_harness_snapshot(
        runs=runs,
        findings=findings,
        lessons=lessons,
        steps_by_run=steps_by_run,
    )
    by_proj = {(h.project_id, h.lesson_id): h for h in snap.lesson_health}
    assert by_proj[("alpha", "LES-001")].inject_runs_count == 1
    assert by_proj[("alpha", "LES-001")].recurrence_runs_count == 0
    assert by_proj[("beta", "LES-001")].inject_runs_count == 1
    assert by_proj[("beta", "LES-001")].recurrence_runs_count == 1

    # Only alpha has a lesson. Beta's step and legacy run union must not count for alpha.
    beta = runs[1].model_copy(update={"lessons_used": ["LES-001"]})
    isolated = build_harness_snapshot(
        runs=[beta],
        findings=findings,
        lessons=lessons[:1],
        steps_by_run={("beta", beta.id): steps_by_run[("beta", beta.id)]},
    )
    assert isolated.lesson_health[0].inject_runs_count == 0
    assert isolated.lesson_health[0].recurrence_runs_count is None

    mixed = build_harness_snapshot(
        runs=[runs[0], beta], findings=findings, lessons=lessons[:1], steps_by_run=steps_by_run
    )
    assert mixed.lesson_health[0] == by_proj[("alpha", "LES-001")]

    # Unknown/missing finding file_path never falsely attributes recurrence or clean graduation.
    unknown_path_snap = build_harness_snapshot(
        runs=runs,
        findings=[findings[0].model_copy(update={"file_path": None})],
        lessons=lessons,
        steps_by_run=steps_by_run,
    )
    unknown_by_proj = {(h.project_id, h.lesson_id): h for h in unknown_path_snap.lesson_health}
    assert unknown_by_proj[("beta", "LES-001")].reviewed_inject_runs_count == 0
    assert unknown_by_proj[("beta", "LES-001")].recurrence_runs_count is None


def test_distill_from_run_filters_refuted_and_labels_change_context_honestly(
    tmp_path: Path,
) -> None:
    """Verify FEAT-071 dual-signal distillation, finding filtering, and LES-012 redaction."""
    from forgecruise.models import RunDetail, SpecContract, SpecStatus

    store = FilesystemLessonStore(tmp_path / "lessons")
    spec = SpecContract(
        id="FIX-071",
        slug="distill-test",
        title="Distill test",
        kind=SpecKind.FIX,
        status=SpecStatus.READY,
        target_branch="main",
        allowed_paths=["forgecruise/harness/lessons.py"],
        body_markdown="## Goal\nTest distill.\n",
    )

    pem_header = "-----BEGIN " + "PRIVATE KEY-----"
    pem_footer = "-----END " + "PRIVATE KEY-----"
    secret_pem = f"{pem_header}\nMIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8=\nLEAK_SECRET\n{pem_footer}"

    # 1. Refuted & out-of-scope findings MUST be ignored in favor of the active blocker;
    #    change_context_verified=False labels neutrally as unverified aggregate context.
    detail_unverified = RunDetail(
        id="run-distill-1",
        spec_id="FIX-071",
        phase=RunPhase.MERGED,
        branch_name="fc/fix-071",
        target_branch="main",
        autofix_round=1,
        changed_files=["forgecruise/harness/lessons.py"],
        findings=[
            ReviewFinding(
                id="f-refuted",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.BLOCKER,
                category="security",
                title="False positive refuted by skeptic",
                disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            ),
            ReviewFinding(
                id="f-oos",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.BLOCKER,
                category="scope",
                title="Out of scope downgraded",
                disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            ),
            ReviewFinding(
                id="f-real",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.MAJOR,
                category="correctness",
                title="Handle empty excerpt lines",
                detail="Skip blank lines before indexing excerpt.",
                disposition=FindingDisposition.ACTIVE,
            ),
        ],
    )
    stat_with_secret = (
        f" forgecruise/harness/lessons.py | 12 ++++++------\n"
        f" 1 file changed, 6 insertions(+), 6 deletions(-)\n"
        f"{'A' * 550}\n{secret_pem}"
    )
    les_unverified = store.distill_from_run(
        detail_unverified,
        spec,
        change_context=stat_with_secret,
        change_context_verified=False,
    )
    assert "Handle empty excerpt lines" in les_unverified.title
    assert "False positive" not in les_unverified.title
    assert "Out of scope" not in les_unverified.title
    assert "Aggregate committed change context (unverified):" in les_unverified.guidance
    assert "Verified fix" not in les_unverified.guidance
    assert "forgecruise/harness/lessons.py | 12" in les_unverified.guidance
    assert "LEAK_SECRET" not in les_unverified.guidance
    assert pem_header not in les_unverified.guidance

    # 2. change_context_verified=True labels as verified fix change summary
    detail_verified = detail_unverified.model_copy(update={"id": "run-distill-2"})
    les_verified = store.distill_from_run(
        detail_verified,
        spec,
        change_context=" forgecruise/harness/lessons.py | 4 ++--\n 1 file changed",
        change_context_verified=True,
    )
    assert "Verified fix change summary:" in les_verified.guidance
    assert "unverified" not in les_verified.guidance.lower()

    # 3. Missing/None change_context falls back cleanly to idempotent baseline distillation
    detail_fallback = detail_unverified.model_copy(update={"id": "run-distill-3"})
    les_fallback = store.distill_from_run(detail_fallback, spec, change_context=None)
    assert "change context" not in les_fallback.guidance.lower()
    assert "change summary" not in les_fallback.guidance.lower()
    assert store.distill_from_run(detail_fallback, spec).id == les_fallback.id


def test_verify_timeout_classified_in_diagnostics_and_harness_brief() -> None:
    """FEAT-073: StepOutcomeCode.VERIFY_TIMEOUT maps cleanly in diagnostics & harness_brief."""
    from forgecruise.harness.diagnostics import build_harness_snapshot
    from forgecruise.models import StepOutcomeCode, StepStatus, TimelineStep
    from forgecruise.ops.harness_brief import _TRANSIENT_OUTCOME_CODES

    assert StepOutcomeCode.VERIFY_TIMEOUT.value in _TRANSIENT_OUTCOME_CODES

    run = RunRecord(
        id="run-vto-1",
        spec_id="FEAT-073",
        phase=RunPhase.NEEDS_HUMAN,
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        status_reason=(
            "Verification paused due to verification idle timeout (no output activity) "
            "(pytest -q); Auto-Fix skipped."
        ),
        branch_name="fc/FEAT-073",
        target_branch="main",
    )
    step = TimelineStep(
        id="step-vto-1",
        run_id="run-vto-1",
        round_num=0,
        kind=StepKind.VERIFY,
        status=StepStatus.FAILED,
        outcome_code=StepOutcomeCode.VERIFY_TIMEOUT.value,
        summary="Local verification timed out (idle: verification idle timeout, exit=124)",
        output_excerpt="Verification timed out after 1800s of inactivity (idle watchdog)",
        duration_ms=1800_000,
        duration_measured=True,
        local_exit_code=124,
    )
    snap = build_harness_snapshot(
        runs=[run],
        steps=[step],
        findings=[],
        events=[],
        lessons=[],
    )
    assert any(c.cluster_key == "step:verify:verify_timeout" for c in snap.clusters)
    vto_suggestions = [s for s in snap.suggestions if s.category == "verify_timeout"]
    assert len(vto_suggestions) == 1
    assert "verify_idle_timeout_sec" in vto_suggestions[0].action_hint


def test_research_decision_required_is_not_a_failure_cluster_or_convergence_failure() -> None:
    from forgecruise.harness.diagnostics import EXPECTED_NON_FAILURE_GATES, cluster_failures

    run = RunRecord(
        id="run-res-1",
        spec_id="SPIKE-083",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/SPIKE-083-bench",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
        status_reason="Evidence bundle ready for human synthesis decision.",
    )
    clusters = cluster_failures([run], [])
    assert clusters == []
    assert NeedsHumanGate.RESEARCH_DECISION_REQUIRED in EXPECTED_NON_FAILURE_GATES


def test_research_lesson_prompt_rendering_redaction_and_legacy_yaml_stability(
    tmp_path: Path,
) -> None:
    """FEAT-087: applicability_condition renders in prompt block, redacts, and omits on legacy."""
    from forgecruise.harness.lessons import render_lesson_prompt_block
    from forgecruise.projections import redact_lesson

    lessons_dir = tmp_path / "lessons"
    store = FilesystemLessonStore(lessons_dir)

    legacy = Lesson(
        id="LES-001",
        title="Legacy rule",
        status=LessonStatus.ACTIVE,
        path_globs=["app/**"],
        cue="Editing app",
        guidance="Keep behavior deterministic.",
        created_at="2026-12-01T00:00:00Z",
    )
    store.save_lesson(legacy)
    legacy_yaml = (lessons_dir / "LES-001.yaml").read_text(encoding="utf-8")
    assert "provenance_spec_id" not in legacy_yaml
    assert "applicability_condition" not in legacy_yaml
    assert "- Applicability:" not in render_lesson_prompt_block(legacy)

    fake_pat = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"
    research_les = Lesson(
        id="LES-002",
        title="Avoid falsified retry heuristic",
        status=LessonStatus.ACTIVE,
        path_globs=["app/service.py"],
        cue="Editing app/service.py",
        guidance="Do not bypass backoff.",
        counterexample="Throughput dropped 40% in SPIKE-009.",
        created_at="2026-12-01T00:00:00Z",
        review_after_days=90,
        provenance_spec_id="SPIKE-009",
        provenance_audit_sha="a" * 64,
        applicability_condition=f"Applies under high contention ({fake_pat})",
    )
    redacted = redact_lesson(research_les)
    assert fake_pat not in (redacted.applicability_condition or "")
    assert "- Applicability:" in render_lesson_prompt_block(redacted)


def test_delivery_telemetry_and_clusters_exclude_research_runs_across_all_phases() -> None:
    """Durable (project_id, run_id) research membership isolates delivery KPIs across all phases."""
    from forgecruise.harness.diagnostics import build_harness_snapshot, cluster_failures
    from forgecruise.harness.telemetry import compute_telemetry, filter_delivery_runs
    from forgecruise.models import (
        FindingSeverity,
        ResearchPortfolioSummary,
        ReviewFinding,
        StepKind,
        StepOutcomeCode,
        StepStatus,
        TimelineStep,
    )

    delivery_alpha = RunRecord(
        id="run-001",
        project_id="alpha",
        spec_id="FEAT-001",
        phase=RunPhase.MERGED,
        branch_name="fc/FEAT-001",
        target_branch="main",
        coding_ms=1000,
        review_ms=500,
        verify_ms=300,
    )
    # Same run_id in beta, but owned by a research attempt that ended in NEEDS_HUMAN/ABORTED
    research_beta_needs_human = RunRecord(
        id="run-001",
        project_id="beta",
        spec_id="SPIKE-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/research-SPIKE-001",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        status_reason="Research infra abort",
        coding_ms=9000,
        review_ms=9000,
    )
    research_alpha_aborted = RunRecord(
        id="run-002",
        project_id="alpha",
        spec_id="SPIKE-002",
        phase=RunPhase.ABORTED,
        branch_name="fc/research-SPIKE-002",
        target_branch="main",
    )
    research_alpha_live = RunRecord(
        id="run-003",
        project_id="alpha",
        spec_id="SPIKE-003",
        phase=RunPhase.RESEARCHING,
        branch_name="fc/research-SPIKE-003",
        target_branch="main",
    )
    research_alpha_closed = RunRecord(
        id="run-004",
        project_id="alpha",
        spec_id="SPIKE-004",
        phase=RunPhase.RESEARCH_CLOSED,
        branch_name="fc/research-SPIKE-004",
        target_branch="main",
    )

    all_runs = [
        delivery_alpha,
        research_beta_needs_human,
        research_alpha_aborted,
        research_alpha_live,
        research_alpha_closed,
    ]
    research_keys = {
        ("beta", "run-001"),
        ("alpha", "run-002"),
        ("alpha", "run-003"),
        ("alpha", "run-004"),
    }
    findings = [
        ReviewFinding(
            id="f-beta-res",
            project_id="beta",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="correctness",
            title="Should be excluded",
        )
    ]
    steps_by_run = {
        ("beta", "run-001"): [
            TimelineStep(
                id="s-beta-res",
                run_id="run-001",
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="Research verify error",
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            )
        ]
    }

    filtered = filter_delivery_runs(all_runs, research_run_keys=research_keys)
    assert [(r.project_id, r.id) for r in filtered] == [("alpha", "run-001")]

    telemetry = compute_telemetry(all_runs, findings, research_run_keys=research_keys)
    assert telemetry.total_runs == 1
    assert telemetry.merged_runs == 1
    assert telemetry.needs_human_runs == 0
    assert telemetry.aborted_runs == 0
    assert telemetry.active_runs == 0
    assert telemetry.first_pass_review_rate == 1.0

    clusters = cluster_failures(
        all_runs, findings, steps_by_run=steps_by_run, research_run_keys=research_keys
    )
    assert clusters == []

    portfolio = ResearchPortfolioSummary(total_attempts=4, invalid_veto_count=1)
    snap = build_harness_snapshot(
        runs=all_runs,
        findings=findings,
        lessons=[],
        steps_by_run=steps_by_run,
        research_run_keys=research_keys,
        research_portfolio=portfolio,
    )
    assert snap.telemetry.total_runs == 1
    assert snap.clusters == []
    assert snap.research_portfolio == portfolio
