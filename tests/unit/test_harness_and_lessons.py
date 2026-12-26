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
