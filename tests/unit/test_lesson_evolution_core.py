"""Comprehensive unit tests for FEAT-069 Lesson evolution core contracts & health engine."""

from __future__ import annotations

import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from forgecruise.api.app import create_app
from forgecruise.config import (
    HandoffMode,
    LessonPolicyConfig,
    ProjectConfig,
    RunnerKind,
    load_config,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._conflict_resolve import resolve_merge_conflict
from forgecruise.harness.lesson_health import (
    LessonGitAuditResult,
    collect_lesson_git_audit,
    compute_lesson_health,
)
from forgecruise.harness.lessons import (
    SUPERSEDE_JOURNAL_FILENAME,
    FilesystemLessonStore,
    LessonInjector,
    LessonNotFoundError,
    LessonValidationError,
    render_lesson_prompt_block,
    render_lessons_prompt_section,
    select_lessons_within_budget,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonHealthFlag,
    LessonPriority,
    LessonStatus,
    ReviewFinding,
    RunDetail,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
)
from forgecruise.runners._protocol import build_coding_prompt
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from pydantic import ValidationError

_NEW_OPTIONAL_LESSON_FIELDS = (
    "priority",
    "target_categories",
    "target_cluster_keys",
    "proposed_replaces",
    "superseded_by",
    "promotion_target",
    "updated_at",
    "deprecated_at",
    "last_validated_at",
    "review_after_days",
)


def _make_lesson(
    lesson_id: str = "LES-001",
    *,
    status: LessonStatus = LessonStatus.ACTIVE,
    priority: LessonPriority = LessonPriority.NORMAL,
    path_globs: list[str] | None = None,
    applies_to_kinds: list[SpecKind] | None = None,
    title: str = "Keep checks strict",
    cue: str = "Editing core logic",
    guidance: str = "Verify invariants before mutating state.",
    counterexample: str = "",
    created_at: str = "2026-12-01T00:00:00Z",
    updated_at: str | None = None,
    deprecated_at: str | None = None,
    last_validated_at: str | None = None,
    review_after_days: int | None = None,
    target_categories: list[str] | None = None,
    target_cluster_keys: list[str] | None = None,
    proposed_replaces: list[str] | None = None,
    superseded_by: str | None = None,
    promotion_target: str | None = None,
) -> Lesson:
    return Lesson(
        id=lesson_id,
        title=title,
        status=status,
        priority=priority,
        applies_to_kinds=applies_to_kinds or [SpecKind.FEAT, SpecKind.FIX],
        path_globs=path_globs if path_globs is not None else ["app/**"],
        cue=cue,
        guidance=guidance,
        counterexample=counterexample,
        created_at=created_at,
        updated_at=updated_at,
        deprecated_at=deprecated_at,
        last_validated_at=last_validated_at,
        review_after_days=review_after_days,
        target_categories=target_categories or [],
        target_cluster_keys=target_cluster_keys or [],
        proposed_replaces=proposed_replaces or [],
        superseded_by=superseded_by,
        promotion_target=promotion_target,
    )


def _make_spec(
    spec_id: str = "FIX-001",
    *,
    kind: SpecKind = SpecKind.FIX,
    allowed_paths: list[str] | None = None,
) -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug="sample",
        title="Sample Spec",
        kind=kind,
        allowed_paths=allowed_paths if allowed_paths is not None else ["app/"],
        body_markdown="## Goal\nFix behavior.\n",
    )


# ---------------------------------------------------------------------------
# 1. OpenAPI Optionality, Legacy YAML Parity & Model Validators
# ---------------------------------------------------------------------------


def test_lesson_schema_openapi_optionality_and_12_legacy_yaml_shapes(tmp_path: Path) -> None:
    repo = tmp_path / "openapi-check-repo"
    repo.mkdir()
    save_config(repo, ProjectConfig(project_name="demo", runner=RunnerKind.MOCK))
    api_app = create_app(repo, web_dist_dir=tmp_path / "no-dist", poll_interval_sec=60.0)
    try:
        schema = api_app.openapi()
    finally:
        api_app.state.close()

    lesson_schema = schema["components"]["schemas"]["Lesson"]
    lesson_required = set(lesson_schema.get("required", []))
    lesson_props = lesson_schema["properties"]
    for field_name in _NEW_OPTIONAL_LESSON_FIELDS:
        assert field_name in lesson_props, f"Missing OpenAPI property {field_name}"
        assert field_name not in lesson_required, f"{field_name} must be optional in OpenAPI"
        assert "default" not in lesson_props[field_name] or (
            lesson_props[field_name]["default"] is None
        ), f"{field_name} must not emit a non-null OpenAPI default"

    status_enum = schema["components"]["schemas"]["LessonStatus"]["enum"]
    assert status_enum == ["candidate", "active", "deprecated", "archived"]

    harness_schema = schema["components"]["schemas"]["HarnessSnapshot"]
    assert "lesson_health" in harness_schema["properties"]
    assert "lesson_health" not in set(harness_schema.get("required", []))

    # Confirm generated web/src/api/schema.d.ts emits all new fields as optional (`?:`).
    schema_dts = Path(__file__).resolve().parents[2] / "web" / "src" / "api" / "schema.d.ts"
    dts_text = schema_dts.read_text(encoding="utf-8")
    for field_name in (*_NEW_OPTIONAL_LESSON_FIELDS, "lesson_health"):
        assert f"{field_name}?:" in dts_text, f"Expected optional TS property {field_name}?:"
    assert '"deprecated"' in dts_text

    # Reload all 12 production-style legacy YAML shapes (LES-001..LES-012) cleanly.
    lessons_dir = tmp_path / "specs" / "lessons"
    lessons_dir.mkdir(parents=True)
    for idx in range(1, 13):
        lid = f"LES-{idx:03d}"
        legacy_payload = {
            "id": lid,
            "title": f"Production lesson {idx}",
            "status": "active" if idx % 3 != 0 else "candidate",
            "applies_to_kinds": ["feat", "fix", "refactor", "perf"],
            "path_globs": ["forgecruise/**"] if idx % 2 == 0 else ["**"],
            "cue": f"Editing module {idx}",
            "guidance": f"Enforce invariant {idx}.",
            "counterexample": "" if idx % 2 == 0 else f"Run {idx} regression.",
            "source_run_id": f"run-{idx:03d}" if idx % 2 == 1 else None,
            "created_at": f"2026-12-{idx:02d}T10:00:00Z",
        }
        (lessons_dir / f"{lid}.yaml").write_text(
            yaml.safe_dump(legacy_payload, sort_keys=False), encoding="utf-8"
        )

    store = FilesystemLessonStore(lessons_dir)
    loaded = store.list_lessons(strict=True)
    assert [item.id for item in loaded] == [f"LES-{i:03d}" for i in range(1, 13)]
    assert all(item.priority == LessonPriority.NORMAL for item in loaded)

    # Re-saving a legacy lesson preserves all legacy keys and omits unset new metadata keys.
    store.save_lesson(loaded[0])
    saved_raw = yaml.safe_load((lessons_dir / "LES-001.yaml").read_text(encoding="utf-8"))
    for legacy_key in (
        "id",
        "title",
        "status",
        "applies_to_kinds",
        "path_globs",
        "cue",
        "guidance",
        "counterexample",
        "source_run_id",
        "created_at",
    ):
        assert legacy_key in saved_raw
    for new_key in _NEW_OPTIONAL_LESSON_FIELDS:
        assert new_key not in saved_raw


def test_lesson_field_validators_and_lineage_guards() -> None:
    les = _make_lesson(
        "LES-010",
        target_categories=[" Security ", "security", "Boundary", ""],
        target_cluster_keys=[" review:security ", "review:security", "step:verify:verify_failed"],
        proposed_replaces=["les-001", "LES-001", "LES-002"],
        superseded_by=" les-020 ",
        promotion_target="  tests/unit/test_security.py  ",
        review_after_days=90,
    )
    assert les.target_categories == ["security", "boundary"]
    assert les.target_cluster_keys == ["review:security", "step:verify:verify_failed"]
    assert les.proposed_replaces == ["LES-001", "LES-002"]
    assert les.superseded_by == "LES-020"
    assert les.promotion_target == "tests/unit/test_security.py"

    with pytest.raises(ValidationError):
        _make_lesson("LES-010", proposed_replaces=["LES-010"])
    with pytest.raises(ValidationError):
        _make_lesson("LES-010", superseded_by="LES-010")
    with pytest.raises(ValidationError):
        _make_lesson("LES-010", proposed_replaces=["BAD-1"])
    with pytest.raises(ValidationError):
        _make_lesson("LES-010", superseded_by="LES-1")
    with pytest.raises(ValidationError):
        _make_lesson("LES-010", promotion_target="   ")
    with pytest.raises(ValidationError):
        _make_lesson("LES-010", review_after_days=0)


# ---------------------------------------------------------------------------
# 2. Exact UTF-8 Byte Budget, Deterministic Ranking & Prompt Verbatim Parity
# ---------------------------------------------------------------------------


def test_budgeted_serialization_utf8_boundaries_and_deterministic_ranking(tmp_path: Path) -> None:
    # Multibyte Unicode: 3 UTF-8 bytes per CJK char, 4 bytes per emoji.
    unicode_big = _make_lesson(
        "LES-001",
        priority=LessonPriority.CORE,
        title="中文规则" * 10,
        cue="修改核心路径 🚀",
        guidance="严禁跳过验证步骤" * 12,
        counterexample="历史故障样例" * 8,
    )
    small_a = _make_lesson("LES-002", priority=LessonPriority.NORMAL, guidance="Keep small A.")
    small_b = _make_lesson("LES-003", priority=LessonPriority.LOW, guidance="Keep small B.")

    big_section_bytes = len(render_lessons_prompt_section([unicode_big]).encode("utf-8"))
    small_a_bytes = len(render_lessons_prompt_section([small_a]).encode("utf-8"))
    both_small_bytes = len(render_lessons_prompt_section([small_a, small_b]).encode("utf-8"))

    # Exact boundary: big_section_bytes - 1 skips unicode_big while packing smaller matching blocks!
    packed = select_lessons_within_budget(
        [unicode_big, small_a, small_b],
        max_lessons=8,
        max_bytes=max(both_small_bytes, big_section_bytes - 1),
    )
    assert [item.id for item in packed] == ["LES-002", "LES-003"]
    assert len(render_lessons_prompt_section(packed).encode("utf-8")) <= max(
        both_small_bytes, big_section_bytes - 1
    )

    # Exact fit for small_a only (one byte below both_small_bytes).
    packed_one = select_lessons_within_budget(
        [small_a, small_b],
        max_lessons=8,
        max_bytes=both_small_bytes - 1,
    )
    assert [item.id for item in packed_one] == ["LES-002"]
    assert len(render_lessons_prompt_section(packed_one).encode("utf-8")) == small_a_bytes

    # All oversize -> returns [].
    assert (
        select_lessons_within_budget(
            [unicode_big, small_a, small_b], max_lessons=8, max_bytes=small_a_bytes - 1
        )
        == []
    )

    # Configured >6144 max_injected_bytes works end-to-end without silent second-cap trimming.
    lessons_dir = tmp_path / "lessons"
    store = FilesystemLessonStore(lessons_dir)
    large_lessons: list[Lesson] = []
    for idx in range(1, 6):
        les = _make_lesson(
            f"LES-{idx:03d}",
            priority=LessonPriority.CORE,
            guidance="X" * 1600,
            path_globs=["app/**"],
        )
        store.save_lesson(les)
        large_lessons.append(les)

    # Large budget (12000 bytes > default 6144) fits all 5 lessons (~8500 bytes).
    big_policy = LessonPolicyConfig(max_injected_lessons=10, max_injected_bytes=12000)
    injector = LessonInjector(store, policy=big_policy)
    spec = _make_spec(allowed_paths=["app/"])
    selected = injector.select_for_coding(spec)
    assert len(selected) == 5
    rendered_section = render_lessons_prompt_section(selected)
    assert len(rendered_section.encode("utf-8")) > 6144
    assert len(rendered_section.encode("utf-8")) <= 12000

    # build_coding_prompt renders the supplied budgeted list verbatim with zero silent truncation.
    req = CodingRequest(run_id="run-1", spec=spec, worktree_path=tmp_path, base_sha="a" * 40)
    prompt = build_coding_prompt(req, selected)
    assert rendered_section in prompt

    # Deterministic ranking order: priority > specificity > recency > id ASC; strictly ACTIVE only.
    rank_dir = tmp_path / "rank-lessons"
    rank_store = FilesystemLessonStore(rank_dir)
    spec_deep = _make_spec(allowed_paths=["forgecruise/engine/_coding.py"])
    for les in (
        _make_lesson(
            "LES-010",
            status=LessonStatus.DEPRECATED,
            priority=LessonPriority.CORE,
            path_globs=["**"],
        ),
        _make_lesson(
            "LES-011",
            status=LessonStatus.CANDIDATE,
            priority=LessonPriority.CORE,
            path_globs=["**"],
        ),
        _make_lesson(
            "LES-012", status=LessonStatus.ARCHIVED, priority=LessonPriority.CORE, path_globs=["**"]
        ),
        _make_lesson(
            "LES-001", priority=LessonPriority.LOW, path_globs=["forgecruise/engine/_coding.py"]
        ),
        _make_lesson(
            "LES-002",
            priority=LessonPriority.NORMAL,
            path_globs=["**"],
            created_at="2026-12-20T00:00:00Z",
        ),
        _make_lesson(
            "LES-003",
            priority=LessonPriority.NORMAL,
            path_globs=["forgecruise/**"],
            created_at="2026-12-01T00:00:00Z",
        ),
        _make_lesson(
            "LES-004",
            priority=LessonPriority.NORMAL,
            path_globs=["forgecruise/engine/**"],
            created_at="2026-12-01T00:00:00Z",
        ),
        _make_lesson(
            "LES-005",
            priority=LessonPriority.NORMAL,
            path_globs=["forgecruise/engine/_coding.py"],
            created_at="2026-12-01T00:00:00Z",
        ),
        _make_lesson(
            "LES-006",
            priority=LessonPriority.CORE,
            path_globs=["**"],
            created_at="2026-12-01T00:00:00Z",
            last_validated_at="2026-12-25T00:00:00Z",
        ),
        _make_lesson(
            "LES-007",
            priority=LessonPriority.CORE,
            path_globs=["**"],
            created_at="2026-12-10T00:00:00Z",
        ),
        _make_lesson(
            "LES-008",
            priority=LessonPriority.CORE,
            path_globs=["**"],
            created_at="2026-12-10T00:00:00Z",
        ),
    ):
        rank_store.save_lesson(les)

    ordered = LessonInjector(
        rank_store, policy=LessonPolicyConfig(max_injected_lessons=20)
    ).select_for_coding(spec_deep)
    assert [item.id for item in ordered] == [
        "LES-006",  # CORE + ** + last_validated_at 2026-12-25 (newest)
        "LES-007",  # CORE + ** + created_at 2026-12-10 + id ASC
        "LES-008",  # CORE + ** + created_at 2026-12-10 + id ASC
        "LES-005",  # NORMAL + exact file
        "LES-004",  # NORMAL + deeper prefix forgecruise/engine/**
        "LES-003",  # NORMAL + shallower prefix forgecruise/**
        "LES-002",  # NORMAL + catch-all **
        "LES-001",  # LOW + exact file
    ]


# ---------------------------------------------------------------------------
# 3. Runner-Boundary Attribution Matrix (All 7 Execution Paths)
# ---------------------------------------------------------------------------


def test_runner_boundary_lesson_attribution_matrix(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_cmd = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git_cmd, "branch", "feat/matrix"], cwd=temp_repo, check=True)
    cfg = load_config(temp_repo).model_copy(
        update={
            "handoff_mode": HandoffMode.GIT_STATE,
            "lesson_policy": LessonPolicyConfig(max_injected_lessons=1, max_injected_bytes=6144),
        }
    )
    save_config(temp_repo, cfg)
    specs_root = specs_root_path(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root, repo_root=temp_repo)
    lesson_store = FilesystemLessonStore(specs_root / "lessons")
    les1 = lesson_store.save_lesson(
        _make_lesson("LES-001", priority=LessonPriority.CORE, path_globs=["app/**"])
    )
    les2 = lesson_store.save_lesson(
        _make_lesson("LES-002", priority=LessonPriority.NORMAL, path_globs=["app/**"])
    )

    # Path 1: FULL pre-call failure (missing protected target branch -> never reaches runner).
    spec_missing_branch = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="missing-branch",
        title="Missing branch pre-call failure",
        target_branch="release/does-not-exist",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_missing_branch.id)
    runner = MockRunner()
    injector = LessonInjector(lesson_store, policy=cfg.lesson_policy)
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
    run_pre_fail = engine.execute_spec(spec_missing_branch, active_lessons=[les1, les2])
    assert run_pre_fail.phase == RunPhase.NEEDS_HUMAN
    assert run_pre_fail.lessons_used == []
    started_evs = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "run.started" and ev.run_id == run_pre_fail.id
    ]
    assert started_evs and started_evs[0].payload.get("planned_lessons") == ["LES-001"]

    # Path 2: Coding runner boundary — explicit active_lessons re-budgeted,
    # semaphore cancel excludes, while failed runner call credits lessons.
    spec_code = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="coding-boundary",
        title="Coding boundary attribution",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_code.id)
    wt_path, base_sha = engine.sandbox.prepare_worktree(
        spec_code.id, f"fc/{spec_code.id}-{spec_code.slug}", "feat/matrix"
    )
    run_sem = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_code.id,
        phase=RunPhase.CODING,
        stage=RunStage.FULL,
        branch_name=f"fc/{spec_code.id}-{spec_code.slug}",
        target_branch="feat/matrix",
        worktree_path=str(wt_path),
        base_sha=base_sha,
        lessons_used=[],
    )
    runtime_store.create_run(run_sem)
    stop_ev = threading.Event()
    stop_ev.set()
    engine.runtime.agent_call_semaphore = threading.Semaphore(0)
    try:
        paused_sem, ok_sem = engine.coding_executor.run_coding(
            spec=spec_code,
            run=run_sem,
            worktree_path=wt_path,
            base_sha=base_sha,
            round_num=0,
            is_autofix=False,
            active_lessons=[les1, les2],
            prior_findings=[],
            verify_failure_output="",
            stop_event=stop_ev,
        )
    finally:
        engine.runtime.agent_call_semaphore = None
    assert not ok_sem
    assert paused_sem.lessons_used == []
    sem_steps = runtime_store.list_steps(run_sem.id)
    assert sem_steps and sem_steps[-1].lessons_injected == []

    # Failed runner call credits budgeted lesson (ONLY LES-001 due to max_injected_lessons=1).
    class _ExplodingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            self.coding_calls.append((request, list(lessons)))
            raise RuntimeError("runner crashed after prompt delivery")

    exploding = _ExplodingRunner()
    run_fail_call = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_code.id,
        phase=RunPhase.CODING,
        stage=RunStage.FULL,
        branch_name=f"fc/{spec_code.id}-{spec_code.slug}",
        target_branch="feat/matrix",
        worktree_path=str(wt_path),
        base_sha=base_sha,
        lessons_used=[],
    )
    runtime_store.create_run(run_fail_call)
    original_update = runtime_store.update_run

    def reject_attribution(record: RunRecord, **kwargs: Any) -> RunRecord:
        if record.lessons_used:
            raise ValueError("Refusing stale update of reclaimed run")
        return original_update(record, **kwargs)

    run_stale = run_fail_call.model_copy(update={"id": runtime_store.next_run_id()})
    runtime_store.create_run(run_stale)
    with monkeypatch.context() as patch:
        patch.setattr(runtime_store, "update_run", reject_attribution)
        paused_stale, ok_stale = engine.coding_executor.run_coding(
            spec=spec_code,
            run=run_stale,
            worktree_path=wt_path,
            base_sha=base_sha,
            round_num=0,
            is_autofix=False,
            active_lessons=[les1, les2],
            prior_findings=[],
            verify_failure_output="",
            runner=exploding,
        )
    assert not ok_stale and not exploding.coding_calls
    assert paused_stale.lessons_used == []
    assert runtime_store.list_steps(run_stale.id)[-1].lessons_injected == []

    paused_fail, ok_fail = engine.coding_executor.run_coding(
        spec=spec_code,
        run=run_fail_call,
        worktree_path=wt_path,
        base_sha=base_sha,
        round_num=0,
        is_autofix=False,
        active_lessons=[les1, les2],
        prior_findings=[],
        verify_failure_output="",
        runner=exploding,
    )
    assert not ok_fail
    assert [les.id for les in exploding.coding_calls[0][1]] == ["LES-001"]
    assert paused_fail.lessons_used == ["LES-001"]
    fail_steps = runtime_store.list_steps(run_fail_call.id)
    assert fail_steps[-1].lessons_injected == ["LES-001"]
    engine.sandbox.cleanup_worktree(wt_path)

    # Path 3: CONVERGE review-only run preserves imported handoff.lessons_used
    # without merging freshly selected lessons.
    spec_conv = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="converge-only",
        title="Converge review only",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_conv.id)
    branch_conv = f"fc/{spec_conv.id}-{spec_conv.slug}"
    wt_conv, _base_conv = engine.sandbox.prepare_worktree(spec_conv.id, branch_conv, "feat/matrix")
    (wt_conv / "app" / "conv_ok.py").write_text("X = 1\n", encoding="utf-8")
    head_conv = engine.sandbox.commit_all(wt_conv, "fix: converge candidate")
    engine.sandbox.cleanup_worktree(wt_conv)
    handoff_conv = HandoffEnvelope(
        project_id=cfg.project_name,
        spec_id=spec_conv.id,
        spec_sha="",
        executor_host=cfg.resolved_host_id(),
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch_conv,
        head_sha=head_conv,
        lessons_used=["LES-099"],
    )
    conv_runner = MockRunner()
    conv_engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg.model_copy(update={"handoff_mode": HandoffMode.NONE}),
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=conv_runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
        lesson_provider=lambda _s: [les1, les2],
    )
    conv_run = conv_engine.converge_spec(spec_conv, handoff=handoff_conv)
    assert conv_run.phase == RunPhase.MERGED
    assert conv_runner.coding_calls == []
    # Preserved imported LES-099; did NOT merge LES-001/LES-002 because zero local coding ran!
    assert conv_run.lessons_used == ["LES-099"]

    # Path 4: Boundary-approved Resume preserves prior run.lessons_used without re-crediting
    # when resumed convergence passes cleanly, and unions new IDs only when autofix executes.
    from forgecruise.engine._stages import run_boundary_resumed_spec

    spec_res = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="resume-check",
        title="Resume lesson preservation check",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_res = spec_store.mark_ready(spec_res.id)
    branch_res = f"fc/{spec_res.id}-{spec_res.slug}"
    wt_res, base_res = conv_engine.sandbox.prepare_worktree(spec_res.id, branch_res, "feat/matrix")
    (wt_res / "app" / "resumed_mod.py").write_text("OK = True\n", encoding="utf-8")
    head_res = conv_engine.sandbox.commit_all(wt_res, "fix: resumed candidate")
    run_res_clean = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_res.id,
        phase=RunPhase.CODING,
        stage=RunStage.FULL,
        branch_name=branch_res,
        target_branch="feat/matrix",
        worktree_path=str(wt_res),
        base_sha=base_res,
        head_sha=head_res,
        pause_revision=1,
        lessons_used=["LES-090"],
    )
    runtime_store.create_run(run_res_clean)
    runtime_store.append_event(
        "run.needs_human",
        "Paused for boundary approval",
        spec_id=spec_res.id,
        run_id=run_res_clean.id,
        payload={
            "pause_revision": 1,
            "publication_remote_sha": None,
            "publication_pr_number": None,
            "publication_pr_sha": None,
            "review_stage": "converge",
        },
    )
    res_clean_out = run_boundary_resumed_spec(
        conv_engine.runtime,
        conv_engine.coding_executor,
        conv_engine.convergence,
        conv_engine.merge_queue,
        conv_engine.promotion,
        spec=spec_res,
        run=run_res_clean,
        active_lessons=[les1],
    )
    assert res_clean_out.phase == RunPhase.MERGED
    assert conv_runner.coding_calls == []
    # Preserved prior LES-090; did NOT merge LES-001 because zero coding/autofix executed!
    assert res_clean_out.lessons_used == ["LES-090"]

    # Resumed run that triggers an Auto-Fix round unions newly injected LES-001 at runner boundary!
    spec_res2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="resume-autofix",
        title="Resume lesson autofix union check",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_res2 = spec_store.mark_ready(spec_res2.id)
    branch_res2 = f"fc/{spec_res2.id}-{spec_res2.slug}"
    resume_runner = MockRunner(
        {
            spec_res2.id: MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            title="Fix edge case",
                            detail="Handle empty input.",
                        )
                    ],
                    1: [],
                }
            )
        }
    )
    resume_engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg.model_copy(update={"handoff_mode": HandoffMode.NONE}),
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=resume_runner,
        host=LocalGitAdapter(temp_repo, runtime_store),
        lesson_provider=lambda _s: [les1],
    )
    wt_res2, base_res2 = resume_engine.sandbox.prepare_worktree(
        spec_res2.id, branch_res2, "feat/matrix"
    )
    (wt_res2 / "app" / "resumed_af.py").write_text("OK = 1\n", encoding="utf-8")
    head_res2 = resume_engine.sandbox.commit_all(wt_res2, "fix: resumed autofix candidate")
    run_res_af = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_res2.id,
        phase=RunPhase.CODING,
        stage=RunStage.FULL,
        branch_name=branch_res2,
        target_branch="feat/matrix",
        worktree_path=str(wt_res2),
        base_sha=base_res2,
        head_sha=head_res2,
        pause_revision=1,
        lessons_used=["LES-090"],
    )
    runtime_store.create_run(run_res_af)
    runtime_store.append_event(
        "run.needs_human",
        "Paused for boundary approval",
        spec_id=spec_res2.id,
        run_id=run_res_af.id,
        payload={
            "pause_revision": 1,
            "publication_remote_sha": None,
            "publication_pr_number": None,
            "publication_pr_sha": None,
            "review_stage": "converge",
        },
    )
    res_af_out = run_boundary_resumed_spec(
        resume_engine.runtime,
        resume_engine.coding_executor,
        resume_engine.convergence,
        resume_engine.merge_queue,
        resume_engine.promotion,
        spec=spec_res2,
        run=run_res_af,
        active_lessons=[les1],
    )
    assert res_af_out.phase == RunPhase.MERGED
    assert res_af_out.lessons_used == ["LES-090", "LES-001"]

    # Path 5: Conflict resolution — cancelled semaphore credits nothing;
    # failed call credits budgeted lesson.
    spec_cr = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conflict-attr",
        title="Conflict attribution test",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_cr.id)
    (temp_repo / "app" / "conflict_file.py").write_text("VAL = 'base'\n", encoding="utf-8")
    subprocess.run([*git_cmd, "add", "app/conflict_file.py"], cwd=temp_repo, check=True)
    subprocess.run([*git_cmd, "commit", "-m", "base conflict file"], cwd=temp_repo, check=True)
    subprocess.run([*git_cmd, "branch", "-f", "feat/matrix", "HEAD"], cwd=temp_repo, check=True)
    wt_cr, base_cr = conv_engine.sandbox.prepare_worktree(
        spec_cr.id, f"fc/{spec_cr.id}-{spec_cr.slug}", "feat/matrix"
    )
    (wt_cr / "app" / "conflict_file.py").write_text("VAL = 'branch'\n", encoding="utf-8")
    head_cr = conv_engine.sandbox.commit_all(wt_cr, "branch edit")
    # Advance feat/matrix with conflicting edit.
    subprocess.run([*git_cmd, "checkout", "feat/matrix"], cwd=temp_repo, check=True)
    (temp_repo / "app" / "conflict_file.py").write_text("VAL = 'target'\n", encoding="utf-8")
    subprocess.run([*git_cmd, "add", "app/conflict_file.py"], cwd=temp_repo, check=True)
    subprocess.run([*git_cmd, "commit", "-m", "target conflict edit"], cwd=temp_repo, check=True)
    target_sha_cr = subprocess.run(
        [*git_cmd, "rev-parse", "feat/matrix"],
        cwd=temp_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run([*git_cmd, "checkout", "main"], cwd=temp_repo, check=True)

    run_cr_cancel = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_cr.id,
        phase=RunPhase.IN_REVIEW,
        stage=RunStage.CONVERGE,
        branch_name=f"fc/{spec_cr.id}-{spec_cr.slug}",
        target_branch="feat/matrix",
        worktree_path=str(wt_cr),
        base_sha=base_cr,
        head_sha=head_cr,
        lessons_used=[],
    )
    runtime_store.create_run(run_cr_cancel)
    conv_engine.runtime.agent_call_semaphore = threading.Semaphore(0)
    try:
        cr_cancel = resolve_merge_conflict(
            conv_engine.runtime,
            spec=spec_cr,
            eval_spec=spec_cr,
            run=run_cr_cancel,
            worktree_path=wt_cr,
            target_sha=target_sha_cr,
            head_sha=head_cr,
            round_num=0,
            active_lessons=[les1, les2],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec_cr),
            coding_runner=exploding,
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            stop_event=stop_ev,
        )
    finally:
        conv_engine.runtime.agent_call_semaphore = None
    assert not cr_cancel.resolved
    assert cr_cancel.run.lessons_used == []
    assert all(s.lessons_injected == [] for s in runtime_store.list_steps(run_cr_cancel.id))

    # Failed conflict resolution runner call credits budgeted lesson at runner boundary!
    run_cr_fail = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_cr.id,
        phase=RunPhase.IN_REVIEW,
        stage=RunStage.CONVERGE,
        branch_name=f"fc/{spec_cr.id}-{spec_cr.slug}",
        target_branch="feat/matrix",
        worktree_path=str(wt_cr),
        base_sha=base_cr,
        head_sha=head_cr,
        lessons_used=[],
    )
    runtime_store.create_run(run_cr_fail)
    cr_fail = resolve_merge_conflict(
        conv_engine.runtime,
        spec=spec_cr,
        eval_spec=spec_cr,
        run=run_cr_fail,
        worktree_path=wt_cr,
        target_sha=target_sha_cr,
        head_sha=head_cr,
        round_num=0,
        active_lessons=[les1, les2],
        immutability_guard=SpecImmutabilityGuard(spec_store, spec_cr),
        coding_runner=exploding,
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
    )
    assert not cr_fail.resolved
    assert cr_fail.run.lessons_used == ["LES-001"]
    cr_steps = runtime_store.list_steps(run_cr_fail.id)
    assert any(s.kind == StepKind.RECOVERY and s.lessons_injected == ["LES-001"] for s in cr_steps)
    conv_engine.sandbox.cleanup_worktree(wt_cr)

    # Path 7: Crash recovery reconciles RunRecord.lessons_used from TimelineStep.lessons_injected!
    spec_crash = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="crash-reconcile",
        title="Crash recovery lesson reconciliation",
        target_branch="feat/matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_crash.id)
    crashed_run = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec_crash.id,
        phase=RunPhase.CODING,
        stage=RunStage.FULL,
        branch_name=f"fc/{spec_crash.id}-{spec_crash.slug}",
        target_branch="feat/matrix",
        lessons_used=[],
    )
    runtime_store.create_run(crashed_run)
    runtime_store.add_step(
        TimelineStep(
            id="step-crashed-1",
            run_id=crashed_run.id,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.RUNNING,
            summary="Interrupted mid-coding",
            lessons_injected=["LES-001"],
        )
    )
    recovered = conv_engine.reconcile_interrupted_runs()
    matched_rec = next(r for r in recovered if r.id == crashed_run.id)
    assert matched_rec.lessons_used == ["LES-001"]
    persisted_rec = runtime_store.get_run(crashed_run.id)
    assert persisted_rec is not None and persisted_rec.lessons_used == ["LES-001"]


# ---------------------------------------------------------------------------
# 4. State-Machine Transition Matrix, Containment & Supersede Crash Recovery
# ---------------------------------------------------------------------------


def test_lesson_state_machine_containment_and_distill_anchors(tmp_path: Path) -> None:
    lessons_dir = tmp_path / "specs" / "lessons"
    store = FilesystemLessonStore(lessons_dir)

    cand = store.save_lesson(_make_lesson("LES-001", status=LessonStatus.CANDIDATE))

    # Candidate cannot be deprecated, validated, or promoted.
    with pytest.raises(LessonValidationError):
        store.deprecate_lesson(cand.id)
    with pytest.raises(LessonValidationError):
        store.validate_lesson(cand.id)
    with pytest.raises(LessonValidationError):
        store.promote_lesson(cand.id, "tests/unit/test_guard.py")

    # candidate -> active -> deprecated (idempotent preserves deprecated_at) -> active (clears)
    act = store.set_status(cand.id, LessonStatus.ACTIVE)
    assert act.status == LessonStatus.ACTIVE and act.updated_at is not None

    with pytest.raises(LessonValidationError):
        store.set_status(cand.id, LessonStatus.CANDIDATE)

    dep1 = store.deprecate_lesson(cand.id, now="2026-12-10T00:00:00Z")
    assert dep1.status == LessonStatus.DEPRECATED
    assert dep1.deprecated_at == "2026-12-10T00:00:00Z"

    dep2 = store.deprecate_lesson(cand.id, now="2026-12-20T00:00:00Z")
    assert dep2.status == LessonStatus.DEPRECATED
    assert dep2.deprecated_at == "2026-12-10T00:00:00Z"  # Original preserved!

    val = store.validate_lesson(cand.id, now="2026-12-21T00:00:00Z")
    assert val.last_validated_at == "2026-12-21T00:00:00Z"
    assert val.updated_at == "2026-12-21T00:00:00Z"

    react = store.set_status(cand.id, LessonStatus.ACTIVE)
    assert react.status == LessonStatus.ACTIVE
    assert react.deprecated_at is None

    # deprecated -> archived preserves deprecated_at history, and archived is terminal!
    store.deprecate_lesson(cand.id, now="2026-12-22T00:00:00Z")
    arch = store.set_status(cand.id, LessonStatus.ARCHIVED)
    assert arch.status == LessonStatus.ARCHIVED
    assert arch.deprecated_at == "2026-12-22T00:00:00Z"

    for invalid_target in (LessonStatus.CANDIDATE, LessonStatus.ACTIVE, LessonStatus.DEPRECATED):
        with pytest.raises(LessonValidationError):
            store.set_status(cand.id, invalid_target)
    with pytest.raises(LessonValidationError):
        store.validate_lesson(cand.id)
    with pytest.raises(LessonValidationError):
        store.promote_lesson(cand.id, "ruff:E501")

    # promote_lesson requires non-empty promotion_target and transitions active -> archived.
    les_promo = store.save_lesson(_make_lesson("LES-002", status=LessonStatus.ACTIVE))
    with pytest.raises(LessonValidationError):
        store.promote_lesson(les_promo.id, "   ")
    promoted = store.promote_lesson(les_promo.id, "tests/unit/test_boundary.py")
    assert promoted.status == LessonStatus.ARCHIVED
    assert promoted.promotion_target == "tests/unit/test_boundary.py"

    # Supersede guards: self-ref, missing ID, retired successor, activate_new=False, cycles.
    store.save_lesson(_make_lesson("LES-003", status=LessonStatus.ACTIVE))
    les_cand = store.save_lesson(_make_lesson("LES-004", status=LessonStatus.CANDIDATE))
    with pytest.raises(LessonValidationError, match="supersede_lessons"):
        store.transition_lesson("LES-003", superseded_by="LES-999")
    assert store.get_lesson("LES-003").status == LessonStatus.ACTIVE
    with pytest.raises(LessonValidationError):
        store.supersede_lessons(["LES-003"], "LES-003")
    with pytest.raises(LessonNotFoundError):
        store.supersede_lessons(["LES-003"], "LES-999")
    with pytest.raises(LessonValidationError):
        store.supersede_lessons(["LES-003"], arch.id)
    with pytest.raises(LessonValidationError):
        store.supersede_lessons(["LES-003"], les_cand.id, activate_new=False)
    # Cycle check: LES-005 superseded by LES-003 -> LES-003 cannot be superseded by LES-005.
    store.save_lesson(_make_lesson("LES-005", status=LessonStatus.ACTIVE, superseded_by="LES-003"))
    with pytest.raises(LessonValidationError):
        store.supersede_lessons(["LES-003"], "LES-005")
    # Also reject malformed IDs and filename/ID mismatch.
    with pytest.raises(LessonValidationError):
        store.get_lesson("../LES-001")
    with pytest.raises(LessonValidationError):
        store.get_lesson("LES-1")
    (lessons_dir / "LES-099.yaml").write_text(
        yaml.safe_dump(_make_lesson("LES-098").model_dump(mode="json", exclude={"project_id"})),
        encoding="utf-8",
    )
    with pytest.raises(LessonValidationError):
        store.get_lesson("LES-099")
    (lessons_dir / "LES-099.yaml").unlink()

    # Symlink leaf and symlink directory containment rejection.
    outside = tmp_path / "outside.yaml"
    outside.write_text(
        yaml.safe_dump(_make_lesson("LES-088").model_dump(mode="json", exclude={"project_id"})),
        encoding="utf-8",
    )
    symlink_leaf = lessons_dir / "LES-088.yaml"
    symlink_leaf.symlink_to(outside)
    with pytest.raises(LessonValidationError):
        store.get_lesson("LES-088")
    symlink_leaf.unlink()

    symlink_dir = tmp_path / "symlink-lessons"
    symlink_dir.symlink_to(lessons_dir)
    symlink_store = FilesystemLessonStore(symlink_dir)
    with pytest.raises(LessonValidationError):
        symlink_store.list_lessons()

    # distill_from_run filters REFUTED_BY_VERIFIER and DOWNGRADED_OUT_OF_SCOPE first.
    run_detail = RunDetail(
        id="run-distill-1",
        spec_id="FIX-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-001",
        target_branch="main",
        changed_files=["app/auth.py"],
        findings=[
            ReviewFinding(
                id="f-refuted",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.BLOCKER,
                category="fake_refuted",
                title="Refuted finding",
                disposition=FindingDisposition.REFUTED_BY_VERIFIER,
            ),
            ReviewFinding(
                id="f-oos",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.MAJOR,
                category="fake_oos",
                title="Out of scope finding",
                disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
            ),
            ReviewFinding(
                id="f-real",
                run_id="run-distill-1",
                round_num=0,
                severity=FindingSeverity.MAJOR,
                category="Security",
                title="Missing token redaction",
                detail="Redact credentials before logging.",
                disposition=FindingDisposition.ACTIVE,
            ),
        ],
    )
    distilled = store.distill_from_run(run_detail, _make_spec())
    assert distilled.target_categories == ["security"]
    assert distilled.target_cluster_keys == ["review:security"]
    assert "Missing token redaction" in distilled.title


def test_supersede_rejects_oversized_journal_before_writing(tmp_path: Path) -> None:
    tx_dir = tmp_path / "state"
    store = FilesystemLessonStore(tmp_path / "lessons", tx_dir=tx_dir)
    old = store.save_lesson(_make_lesson("LES-001", guidance="测" * 180_000))
    new = store.save_lesson(_make_lesson("LES-002", status=LessonStatus.CANDIDATE))
    with pytest.raises(LessonValidationError, match="journal exceeds recovery limit"):
        store.supersede_lessons([old.id], new.id, activate_new=True)
    assert not (tx_dir / SUPERSEDE_JOURNAL_FILENAME).exists()
    assert store.get_lesson(old.id) == old
    assert store.get_lesson(new.id) == new


def test_supersede_interrupted_write_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lessons_dir = tmp_path / "specs" / "lessons"
    tx_dir = tmp_path / "state" / "lesson-tx"
    store = FilesystemLessonStore(lessons_dir, tx_dir=tx_dir)
    store.save_lesson(_make_lesson("LES-001", status=LessonStatus.ACTIVE, title="Old rule"))
    store.save_lesson(_make_lesson("LES-002", status=LessonStatus.CANDIDATE, title="New rule"))

    orig_write = FilesystemLessonStore._write_lesson_bytes_locked
    write_count = 0

    def _crash_on_second_write(self: FilesystemLessonStore, target_path: Path, data: bytes) -> None:
        nonlocal write_count
        write_count += 1
        if write_count == 2:
            raise RuntimeError("Simulated power loss between multi-file supersede writes")
        orig_write(self, target_path, data)

    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", _crash_on_second_write)
    with pytest.raises(RuntimeError, match="Simulated power loss"):
        store.supersede_lessons(["LES-001"], "LES-002", activate_new=True, tx_dir=tx_dir)

    journal_path = tx_dir / SUPERSEDE_JOURNAL_FILENAME
    assert journal_path.is_file()
    journal_before_ro = journal_path.read_text(encoding="utf-8")

    # Read-only readers MUST NEVER mutate files or remove the interrupted journal.
    ro_store = FilesystemLessonStore(lessons_dir, tx_dir=tx_dir)
    assert ro_store.get_lesson("LES-002").status == LessonStatus.ACTIVE
    assert ro_store.get_lesson("LES-001").status == LessonStatus.ACTIVE
    assert ro_store.get_lesson("LES-001").superseded_by is None
    assert len(ro_store.list_lessons(strict=True)) == 2
    with monkeypatch.context() as local:
        local.chdir(tmp_path)
        relative = FilesystemLessonStore(Path("specs/lessons"), tx_dir=tx_dir)
        assert [item.id for item in relative.list_lessons(status=LessonStatus.ACTIVE)] == [
            "LES-002"
        ]
    active = ro_store.list_lessons(status=LessonStatus.ACTIVE, strict=True)
    assert [lesson.id for lesson in active] == ["LES-002"]
    assert journal_path.is_file()
    assert journal_path.read_text(encoding="utf-8") == journal_before_ro

    # Restore normal writes; next locked writer deterministically replays journal & cleans up!
    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", orig_write)
    writer_store = FilesystemLessonStore(lessons_dir, tx_dir=tx_dir)
    writer_store.save_lesson(
        _make_lesson("LES-003", status=LessonStatus.CANDIDATE, title="Trigger recovery")
    )

    assert not journal_path.exists()
    recovered_old = writer_store.get_lesson("LES-001")
    recovered_new = writer_store.get_lesson("LES-002")
    assert recovered_new.status == LessonStatus.ACTIVE
    assert recovered_old.status == LessonStatus.ARCHIVED
    assert recovered_old.superseded_by == "LES-002"


# ---------------------------------------------------------------------------
# 5. Causal Attribution, Shadow Retirement & Opt-In Git Audit
# ---------------------------------------------------------------------------


def test_lesson_health_causal_attribution_and_shadow_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prove compute_lesson_health executes ZERO subprocesses!
    def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("compute_lesson_health must never spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    les_rev = _make_lesson(
        "LES-001",
        status=LessonStatus.ACTIVE,
        target_categories=["security"],
        review_after_days=30,
        created_at="2026-10-01T00:00:00Z",
    )
    les_unanchored = _make_lesson(
        "LES-002",
        status=LessonStatus.ACTIVE,
        created_at="2026-10-01T00:00:00Z",
    )
    les_verify = _make_lesson(
        "LES-003",
        status=LessonStatus.ACTIVE,
        target_cluster_keys=["step:verify:verify_failed"],
        created_at="2026-10-01T00:00:00Z",
    )
    les_stale_cand = _make_lesson(
        "LES-004",
        status=LessonStatus.CANDIDATE,
        created_at="2026-10-01T00:00:00Z",
    )

    # Run 1: round-0 finding BEFORE round-1 first injection -> NEVER counted as recurrence!
    r1 = RunRecord(
        id="run-001",
        spec_id="FIX-001",
        phase=RunPhase.MERGED,
        branch_name="fc/FIX-001",
        target_branch="main",
        lessons_used=["LES-001", "LES-002"],
        started_at="2026-12-01T10:00:00Z",
    )
    # Run 2: incomplete review excluded from reviewed_inject_runs_count.
    r2 = RunRecord(
        id="run-002",
        spec_id="FIX-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-001",
        target_branch="main",
        lessons_used=["LES-001"],
        started_at="2026-12-02T10:00:00Z",
    )
    # Run 3: ambiguous same-round retry (REVIEW r=0 before CODING r=0 injection) -> excluded.
    r3 = RunRecord(
        id="run-003",
        spec_id="FIX-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-001",
        target_branch="main",
        lessons_used=["LES-001"],
        started_at="2026-12-03T10:00:00Z",
    )
    # Run 4: real recurrence at round 0 after round-0 injection + refuted finding ignored.
    r4 = RunRecord(
        id="run-004",
        spec_id="FIX-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-001",
        target_branch="main",
        lessons_used=["LES-001", "LES-003"],
        started_at="2026-12-04T10:00:00Z",
    )
    # Run 5: legacy union-only run (lessons_used without step-level lessons_injected).
    r5 = RunRecord(
        id="run-005",
        spec_id="FIX-001",
        phase=RunPhase.MERGED,
        branch_name="fc/FIX-001",
        target_branch="main",
        lessons_used=["LES-001"],
        started_at="2026-12-05T10:00:00Z",
    )

    steps = [
        # Run 1: coding r=0 without LES-001 -> review r=0 blocked
        # -> autofix r=1 WITH LES-001 -> review r=1 passed
        TimelineStep(
            id="s1",
            run_id="run-001",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-002"],
            started_at="2026-12-01T10:00:00Z",
        ),
        TimelineStep(
            id="s2",
            run_id="run-001",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-01T10:01:00Z",
        ),
        TimelineStep(
            id="s3",
            run_id="run-001",
            seq=3,
            round_num=1,
            kind=StepKind.AUTOFIX,
            status=StepStatus.PASSED,
            summary="fix",
            lessons_injected=["LES-001"],
            started_at="2026-12-01T10:02:00Z",
        ),
        TimelineStep(
            id="s4",
            run_id="run-001",
            seq=4,
            round_num=1,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            outcome_code=StepOutcomeCode.PASSED.value,
            summary="pass",
            started_at="2026-12-01T10:03:00Z",
        ),
        # Run 2: incomplete review
        TimelineStep(
            id="s5",
            run_id="run-002",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-001"],
            started_at="2026-12-02T10:00:00Z",
        ),
        TimelineStep(
            id="s6",
            run_id="run-002",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_INCOMPLETE.value,
            summary="inc",
            started_at="2026-12-02T10:01:00Z",
        ),
        # Run 3: ambiguous same-round retry
        TimelineStep(
            id="s7",
            run_id="run-003",
            seq=1,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="pre-rev",
            started_at="2026-12-03T10:00:00Z",
        ),
        TimelineStep(
            id="s8",
            run_id="run-003",
            seq=2,
            round_num=0,
            kind=StepKind.RECOVERY,
            status=StepStatus.PASSED,
            summary="cr",
            lessons_injected=["LES-001"],
            started_at="2026-12-03T10:01:00Z",
        ),
        TimelineStep(
            id="s9",
            run_id="run-003",
            seq=3,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="post-rev",
            started_at="2026-12-03T10:02:00Z",
        ),
        # Run 4: real recurrence for LES-001 and LES-003
        TimelineStep(
            id="s10",
            run_id="run-004",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-001", "LES-003"],
            started_at="2026-12-04T10:00:00Z",
        ),
        TimelineStep(
            id="s11",
            run_id="run-004",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-04T10:01:00Z",
        ),
        TimelineStep(
            id="s12",
            run_id="run-004",
            seq=3,
            round_num=0,
            kind=StepKind.VERIFY,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            summary="verify fail",
            started_at="2026-12-04T10:02:00Z",
        ),
    ]
    findings = [
        # Round-0 finding on run-001 happened BEFORE round-1 injection of LES-001!
        ReviewFinding(
            id="f1",
            run_id="run-001",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            title="Pre-injection security bug",
        ),
        # Round-0 finding on run-003 is ambiguous same-round retry!
        ReviewFinding(
            id="f2",
            run_id="run-003",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="security",
            title="Ambiguous bug",
        ),
        # Refuted + out-of-scope on run-001 round-1 ignored!
        ReviewFinding(
            id="f3",
            run_id="run-001",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="security",
            title="Refuted",
            disposition=FindingDisposition.REFUTED_BY_VERIFIER,
        ),
        ReviewFinding(
            id="f4",
            run_id="run-001",
            round_num=1,
            severity=FindingSeverity.MAJOR,
            category="security",
            title="OOS",
            disposition=FindingDisposition.DOWNGRADED_OUT_OF_SCOPE,
        ),
        # Real active finding on run-004 round-0 after injection!
        ReviewFinding(
            id="f5",
            run_id="run-004",
            round_num=0,
            severity=FindingSeverity.MAJOR,
            category="security",
            file_path="app/auth.py",
            title="Post-injection recurrence",
        ),
    ]

    policy = LessonPolicyConfig(
        ineffective_min_injections=2,
        ineffective_recurrence_rate=0.5,
        candidate_stale_days=30,
        deprecation_observation_runs=2,
    )
    now_dt = datetime(2026, 12, 28, 0, 0, 0, tzinfo=UTC)
    # Pass duplicate r1 to verify (project_id, run_id, lesson_id) deduplication.
    summaries = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_rev, les_unanchored, les_verify, les_stale_cand],
            runs=[r1, r1, r2, r3, r4, r5],
            steps=steps,
            findings=findings,
            policy=policy,
            now=now_dt,
        )
    }

    s1 = summaries["LES-001"]
    assert s1.attribution_mode == "anchored"
    assert s1.inject_runs_count == 5  # r1 (deduped), r2, r3, r4, r5
    assert (
        s1.reviewed_inject_runs_count == 2
    )  # r1 (clean post-inj) + r4 (recurred); r2 inc, r3 ambig, r5 legacy
    assert s1.recurrence_runs_count == 1  # ONLY r4, NEVER r1 round-0!
    assert s1.reviewed_without_recurrence_count == 1
    assert s1.recurrence_rate == 0.5
    assert s1.prompt_bytes == len(render_lesson_prompt_block(les_rev).encode("utf-8"))
    assert LessonHealthFlag.INEFFECTIVE in s1.flags
    assert LessonHealthFlag.REVIEW_DUE in s1.flags

    s2 = summaries["LES-002"]
    assert s2.attribution_mode == "unanchored"
    assert s2.inject_runs_count == 1
    assert s2.reviewed_inject_runs_count == 1
    assert s2.recurrence_runs_count is None
    assert s2.reviewed_without_recurrence_count is None
    assert s2.recurrence_rate is None

    s3 = summaries["LES-003"]
    assert s3.reviewed_inject_runs_count == 1
    assert s3.recurrence_runs_count == 1
    assert s3.recurrence_rate == 1.0

    s4 = summaries["LES-004"]
    assert LessonHealthFlag.CANDIDATE_STALE in s4.flags

    # Shadow-retirement strict eligibility tests.
    les_dep = _make_lesson(
        "LES-010",
        status=LessonStatus.DEPRECATED,
        path_globs=["app/**"],
        applies_to_kinds=[SpecKind.FIX],
        target_categories=["security"],
        deprecated_at="2026-12-20T03:00:00Z",
    )
    les_dep_wild = _make_lesson(
        "LES-011",
        status=LessonStatus.DEPRECATED,
        path_globs=["**"],
        applies_to_kinds=[SpecKind.FIX],
        target_categories=["security"],
        deprecated_at="2026-12-20T03:00:00Z",
    )
    spec_ok = _make_spec("FIX-010", kind=SpecKind.FIX, allowed_paths=["app/"])
    spec_empty = _make_spec("FIX-011", kind=SpecKind.FIX, allowed_paths=[])
    specs_map = {"FIX-010": spec_ok, "FIX-011": spec_empty}

    dep_runs = [
        # Timezone trap: 10:00+08:00 == 02:00Z < 03:00Z -> MUST be excluded!
        RunRecord(
            id="dr-tz",
            spec_id="FIX-010",
            phase=RunPhase.MERGED,
            branch_name="fc/1",
            target_branch="main",
            changed_files=["app/a.py"],
            started_at="2026-12-20T10:00:00+08:00",
        ),
        # Missing spec contract -> MUST be excluded!
        RunRecord(
            id="dr-missing-spec",
            spec_id="FIX-999",
            phase=RunPhase.MERGED,
            branch_name="fc/2",
            target_branch="main",
            changed_files=["app/a.py"],
            started_at="2026-12-21T00:00:00Z",
        ),
        # Empty changed_files + empty allowed_paths -> NEVER matches even for "**".
        RunRecord(
            id="dr-empty-scope",
            spec_id="FIX-011",
            phase=RunPhase.MERGED,
            branch_name="fc/3",
            target_branch="main",
            changed_files=[],
            started_at="2026-12-21T01:00:00Z",
        ),
        # Inherited exposure in lessons_used -> disqualified!
        RunRecord(
            id="dr-exposed",
            spec_id="FIX-010",
            phase=RunPhase.MERGED,
            branch_name="fc/4",
            target_branch="main",
            changed_files=["app/a.py"],
            lessons_used=["LES-010", "LES-011"],
            started_at="2026-12-21T02:00:00Z",
        ),
        # Valid clean post-deprecate observation #1 (using changed_files).
        RunRecord(
            id="dr-ok-1",
            spec_id="FIX-010",
            phase=RunPhase.MERGED,
            branch_name="fc/5",
            target_branch="main",
            changed_files=["app/x.py"],
            started_at="2026-12-21T03:00:00Z",
        ),
        # Valid clean post-deprecate observation #2 (empty changed_files -> spec.allowed_paths).
        RunRecord(
            id="dr-ok-2",
            spec_id="FIX-010",
            phase=RunPhase.MERGED,
            branch_name="fc/6",
            target_branch="main",
            changed_files=[],
            started_at="2026-12-21T04:00:00Z",
        ),
    ]
    dep_steps = [
        TimelineStep(
            id=f"ds-{r.id}",
            run_id=r.id,
            seq=1,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            outcome_code=StepOutcomeCode.PASSED.value,
            summary="ok",
        )
        for r in dep_runs
    ]

    dep_health = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_dep, les_dep_wild],
            runs=dep_runs,
            steps=dep_steps,
            specs_by_id=specs_map,
            policy=policy,
            evidence_scope="project",
            now=now_dt,
        )
    }
    assert dep_health["LES-010"].post_deprecate_runs_count == 2
    assert dep_health["LES-010"].post_deprecate_recurrences == 0
    assert LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE in dep_health["LES-010"].flags
    # dr-empty-scope was NOT counted for LES-011 even though LES-011 has path_globs=["**"]!
    assert dep_health["LES-011"].post_deprecate_runs_count == 2

    # Suppress DEPRECATED_SAFE_TO_ARCHIVE on owner_filtered and unavailable scopes!
    for partial_scope in ("owner_filtered", "unavailable"):
        partial_res = compute_lesson_health(
            lessons=[les_dep],
            runs=dep_runs,
            steps=dep_steps,
            specs_by_id=specs_map,
            policy=policy,
            evidence_scope=partial_scope,
            now=now_dt,
        )[0]
        assert LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE not in partial_res.flags

    # Any rebound suppresses DEPRECATED_SAFE_TO_ARCHIVE and emits DEPRECATED_REBOUND.
    rebound_finding = ReviewFinding(
        id="f-rebound",
        run_id="dr-ok-2",
        round_num=0,
        severity=FindingSeverity.MAJOR,
        category="security",
        file_path="app/auth.py",
        title="Security rebound",
    )
    rebound_res = compute_lesson_health(
        lessons=[les_dep],
        runs=dep_runs,
        steps=dep_steps,
        findings=[rebound_finding],
        specs_by_id=specs_map,
        policy=policy,
        evidence_scope="project",
        now=now_dt,
    )[0]
    assert rebound_res.post_deprecate_recurrences == 1
    assert LessonHealthFlag.DEPRECATED_REBOUND in rebound_res.flags
    assert LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE not in rebound_res.flags


def test_collect_lesson_git_audit_uses_hook_and_fsmonitor_disabled_commands(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def _fake_git(argv: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[bytes]:
        assert cwd == tmp_path
        assert timeout == 5.0
        assert "-c" in argv and "core.hooksPath=/dev/null" in argv
        assert "core.fsmonitor=false" in argv
        calls.append(argv)
        if "ls-files" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"app/main.py\x00app/util.py\x00docs/readme.md\x00", stderr=b""
            )
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"25\n", stderr=b"")
        raise AssertionError(f"Unexpected git command: {argv}")

    l_zero = _make_lesson("LES-001", path_globs=["deleted_dir/**"])
    l_partial = _make_lesson("LES-002", path_globs=["app/**", "missing/**"])
    audit = collect_lesson_git_audit(
        tmp_path,
        [l_zero, l_partial],
        policy=LessonPolicyConfig(high_churn_commits=20, churn_window_days=90),
        git_runner=_fake_git,
        timeout_sec=5.0,
    )
    assert audit["LES-001"] == LessonGitAuditResult(
        matched_files_count=0,
        unmatched_globs=["deleted_dir/**"],
        churn_commits=0,
        repo_churn_commits=25,
    )
    assert audit["LES-002"] == LessonGitAuditResult(
        matched_files_count=2,
        unmatched_globs=["missing/**"],
        churn_commits=25,
        repo_churn_commits=25,
    )
    assert any("ls-files" in cmd and "-z" in cmd for cmd in calls)
    assert any("rev-list" in cmd and "--since=90.days.ago" in cmd for cmd in calls)

    health = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[l_zero, l_partial],
            runs=[],
            policy=LessonPolicyConfig(high_churn_commits=20),
            git_audit_by_lesson=audit,
        )
    }
    assert LessonHealthFlag.GLOB_ZERO_MATCH in health["LES-001"].flags
    assert LessonHealthFlag.GLOB_PARTIAL_MISS in health["LES-002"].flags
    assert LessonHealthFlag.HIGH_CODE_CHURN in health["LES-002"].flags


def test_lesson_health_dormant_and_graduation_ready_flags_respect_evidence_scope() -> None:
    les_dormant = _make_lesson(
        "LES-001",
        status=LessonStatus.ACTIVE,
        target_categories=["security"],
        created_at="2026-12-01T00:00:00Z",
    )
    les_grad = _make_lesson(
        "LES-002",
        status=LessonStatus.ACTIVE,
        target_categories=["security"],
        created_at="2026-12-01T00:00:00Z",
    )
    runs = [
        RunRecord(
            id=f"run-{i:03d}",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            branch_name=f"fc/FIX-{i}",
            target_branch="main",
            lessons_used=["LES-002"],
            started_at=f"2026-12-{i + 1:02d}T10:00:00Z",
        )
        for i in range(1, 5)
    ]
    steps = [
        step
        for r in runs
        for step in (
            TimelineStep(
                id=f"c-{r.id}",
                run_id=r.id,
                seq=1,
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.PASSED,
                summary="coded",
                lessons_injected=["LES-002"],
                started_at=r.started_at,
            ),
            TimelineStep(
                id=f"rv-{r.id}",
                run_id=r.id,
                seq=2,
                round_num=0,
                kind=StepKind.REVIEW,
                status=StepStatus.PASSED,
                outcome_code=StepOutcomeCode.PASSED.value,
                summary="passed",
                started_at=r.started_at,
            ),
        )
    ]
    spec_dormant = _make_spec("FIX-001", kind=SpecKind.FIX, allowed_paths=["app/"])
    policy = LessonPolicyConfig(dormant_min_runs=4, graduation_min_injections=4)
    proj_health = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_dormant, les_grad],
            runs=runs,
            steps=steps,
            specs_by_id={"FIX-001": spec_dormant},
            policy=policy,
            evidence_scope="project",
        )
    }
    assert LessonHealthFlag.DORMANT in proj_health["LES-001"].flags
    assert proj_health["LES-002"].reviewed_without_recurrence_count == 4
    assert proj_health["LES-002"].recurrence_rate == 0.0
    assert LessonHealthFlag.GRADUATION_READY in proj_health["LES-002"].flags

    # Both DORMANT and GRADUATION_READY must be suppressed under owner_filtered scope!
    filtered_health = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_dormant, les_grad],
            runs=runs,
            steps=steps,
            specs_by_id={"FIX-001": spec_dormant},
            policy=policy,
            evidence_scope="owner_filtered",
        )
    }
    assert LessonHealthFlag.DORMANT not in filtered_health["LES-001"].flags
    assert LessonHealthFlag.GRADUATION_READY not in filtered_health["LES-002"].flags


def test_lesson_health_coding_autofix_recovery_anchors_include_injected_step() -> None:
    """Regression for run-199-dispatch-r0-f1: idx == first_idx is observed and attributed."""
    from forgecruise.models import NeedsHumanGate

    les_coding = _make_lesson(
        "LES-001",
        status=LessonStatus.ACTIVE,
        target_cluster_keys=["gate:circuit_breaker:coding", "step:coding:coding_timeout"],
    )
    les_recovery = _make_lesson(
        "LES-002",
        status=LessonStatus.ACTIVE,
        target_cluster_keys=["step:recovery:conflict_resolve_failed"],
    )

    # Single-attempt CODING timeout + CIRCUIT_BREAKER_TRIPPED (idx == first_idx == 0).
    r_fail = RunRecord(
        id="run-fail",
        spec_id="FIX-001",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-001",
        target_branch="main",
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
        lessons_used=["LES-001"],
        started_at="2026-12-01T10:00:00Z",
    )
    # Single-attempt CODING pass (idx == first_idx == 0).
    r_pass = RunRecord(
        id="run-pass",
        spec_id="FIX-002",
        phase=RunPhase.MERGED,
        branch_name="fc/FIX-002",
        target_branch="main",
        lessons_used=["LES-001"],
        started_at="2026-12-02T10:00:00Z",
    )
    # Multi-attempt continuation: attempt 0 fails coding_timeout, attempt 1 passes -> recurrence!
    r_multi = RunRecord(
        id="run-multi",
        spec_id="FIX-003",
        phase=RunPhase.MERGED,
        branch_name="fc/FIX-003",
        target_branch="main",
        lessons_used=["LES-001"],
        started_at="2026-12-03T10:00:00Z",
    )
    # Single-attempt RECOVERY failure (idx == first_idx).
    r_rec = RunRecord(
        id="run-rec",
        spec_id="FIX-004",
        phase=RunPhase.NEEDS_HUMAN,
        branch_name="fc/FIX-004",
        target_branch="main",
        lessons_used=["LES-002"],
        started_at="2026-12-04T10:00:00Z",
    )
    steps = [
        TimelineStep(
            id="s-fail-0",
            run_id="run-fail",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
            summary="coding timed out",
            lessons_injected=["LES-001"],
        ),
        TimelineStep(
            id="s-pass-0",
            run_id="run-pass",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            outcome_code=StepOutcomeCode.PASSED.value,
            summary="coding passed",
            lessons_injected=["LES-001"],
        ),
        TimelineStep(
            id="s-multi-0",
            run_id="run-multi",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
            summary="attempt 0 timed out",
            lessons_injected=["LES-001"],
        ),
        TimelineStep(
            id="s-multi-1",
            run_id="run-multi",
            seq=2,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            outcome_code=StepOutcomeCode.PASSED.value,
            summary="attempt 1 passed",
            lessons_injected=["LES-001"],
        ),
        TimelineStep(
            id="s-rec-0",
            run_id="run-rec",
            seq=1,
            round_num=0,
            kind=StepKind.RECOVERY,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.CONFLICT_RESOLVE_FAILED.value,
            summary="conflict resolve failed",
            lessons_injected=["LES-002"],
        ),
    ]

    health = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_coding, les_recovery],
            runs=[r_fail, r_pass, r_multi, r_rec],
            steps=steps,
        )
    }
    h1 = health["LES-001"]
    assert h1.inject_runs_count == 3
    assert h1.reviewed_inject_runs_count == 3
    assert h1.recurrence_runs_count == 2  # r_fail + r_multi (attempt 0 timeout)
    assert h1.reviewed_without_recurrence_count == 1  # r_pass
    assert h1.recurrence_rate == round(2 / 3, 4)

    h2 = health["LES-002"]
    assert h2.inject_runs_count == 1
    assert h2.reviewed_inject_runs_count == 1
    assert h2.recurrence_runs_count == 1
    assert h2.recurrence_rate == 1.0


def test_supersede_journal_rejects_foreign_store_and_missing_target_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression for run-199-dispatch-r0-f2: foreign journals and deleted targets fail closed."""
    shared_tx_dir = tmp_path / "shared-tx"
    dir_a = tmp_path / "store_a" / "lessons"
    dir_b = tmp_path / "store_b" / "lessons"
    store_a = FilesystemLessonStore(dir_a, tx_dir=shared_tx_dir)
    store_b = FilesystemLessonStore(dir_b, tx_dir=shared_tx_dir)

    store_a.save_lesson(_make_lesson("LES-001", status=LessonStatus.ACTIVE, title="Store A old"))
    store_a.save_lesson(_make_lesson("LES-002", status=LessonStatus.CANDIDATE, title="Store A new"))
    store_b.save_lesson(_make_lesson("LES-010", status=LessonStatus.ACTIVE, title="Store B rule"))
    store_b.save_lesson(
        _make_lesson("LES-011", status=LessonStatus.CANDIDATE, title="Store B cand")
    )

    orig_write = FilesystemLessonStore._write_lesson_bytes_locked
    writes = 0

    def _crash_second(self: FilesystemLessonStore, target_path: Path, data: bytes) -> None:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise RuntimeError("Simulated crash in store A")
        orig_write(self, target_path, data)

    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", _crash_second)
    with pytest.raises(RuntimeError, match="Simulated crash in store A"):
        store_a.supersede_lessons(["LES-001"], "LES-002", activate_new=True, tx_dir=shared_tx_dir)
    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", orig_write)

    journal_path = shared_tx_dir / SUPERSEDE_JOURNAL_FILENAME
    assert journal_path.is_file()

    # 1. Store B single-file write skips store A's foreign journal without replay or unlink.
    store_b.save_lesson(_make_lesson("LES-012", status=LessonStatus.CANDIDATE, title="Store B 12"))
    assert journal_path.is_file()
    assert not (dir_b / "LES-001.yaml").exists()
    assert not (dir_b / "LES-002.yaml").exists()
    assert [les.id for les in store_b.list_lessons(strict=True)] == [
        "LES-010",
        "LES-011",
        "LES-012",
    ]

    # 2. Store B supersede_lessons must refuse to overwrite store A's pending foreign journal.
    with pytest.raises(LessonValidationError, match="foreign supersede journal"):
        store_b.supersede_lessons(["LES-010"], "LES-011", activate_new=True, tx_dir=shared_tx_dir)
    assert journal_path.is_file()

    # 3. Store A recovers its own journal cleanly!
    store_a.save_lesson(_make_lesson("LES-003", status=LessonStatus.CANDIDATE, title="Trigger A"))
    assert not journal_path.exists()
    assert store_a.get_lesson("LES-001").status == LessonStatus.ARCHIVED
    assert store_a.get_lesson("LES-001").superseded_by == "LES-002"
    assert store_a.get_lesson("LES-002").status == LessonStatus.ACTIVE

    # 4. Missing target file after crash must fail closed instead of silently resurrecting it.
    dir_c = tmp_path / "store_c" / "lessons"
    tx_c = tmp_path / "tx_c"
    store_c = FilesystemLessonStore(dir_c, tx_dir=tx_c)
    store_c.save_lesson(_make_lesson("LES-001", status=LessonStatus.ACTIVE, title="Store C old"))
    store_c.save_lesson(_make_lesson("LES-002", status=LessonStatus.CANDIDATE, title="Store C new"))

    writes = 0
    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", _crash_second)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        store_c.supersede_lessons(["LES-001"], "LES-002", activate_new=True, tx_dir=tx_c)
    monkeypatch.setattr(FilesystemLessonStore, "_write_lesson_bytes_locked", orig_write)

    # Externally delete LES-001.yaml before recovery runs.
    (dir_c / "LES-001.yaml").unlink()
    with pytest.raises(LessonValidationError, match="missing lesson file LES-001"):
        store_c.save_lesson(_make_lesson("LES-003", status=LessonStatus.CANDIDATE, title="Trigger"))
    assert not (dir_c / "LES-001.yaml").exists()
    assert (tx_c / SUPERSEDE_JOURNAL_FILENAME).is_file()


def test_collect_lesson_git_audit_pinned_ref_both_churn_paths_fallback_and_clean_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIX-038: pinned watch ref ls-tree + both churn paths, absent-ref fallback, and GIT_* env."""
    import json

    from forgecruise.cli.main import app as cli_app
    from forgecruise.harness.lesson_health import (
        _default_git_runner,
        resolve_lesson_audit_ref,
    )
    from typer.testing import CliRunner

    git_base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    watch_branch = "test/basic_func_v0.0.2"

    # 1. Real Git repo with stale local HEAD and leading origin/<watch_branch>.
    bare = tmp_path / "origin.git"
    bare.mkdir()
    subprocess.run([*git_base, "init", "--bare", "-b", watch_branch], cwd=bare, check=True)

    repo = tmp_path / "target"
    repo.mkdir()
    subprocess.run([*git_base, "init", "-b", watch_branch], cwd=repo, check=True)
    subprocess.run([*git_base, "config", "user.name", "Test Bot"], cwd=repo, check=True)
    subprocess.run([*git_base, "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "app").mkdir()
    (repo / "app" / "main.py").write_text("V = 1\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_base, "commit", "-m", "initial"], cwd=repo, check=True)
    subprocess.run([*git_base, "remote", "add", "origin", str(bare)], cwd=repo, check=True)
    subprocess.run([*git_base, "push", "-u", "origin", watch_branch], cwd=repo, check=True)
    base_sha = subprocess.run(
        [*git_base, "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()

    pusher = tmp_path / "pusher"
    subprocess.run(
        [*git_base, "clone", "-b", watch_branch, str(bare), str(pusher)],
        check=True,
        capture_output=True,
    )
    subprocess.run([*git_base, "config", "user.name", "Test Bot"], cwd=pusher, check=True)
    subprocess.run([*git_base, "config", "user.email", "test@example.com"], cwd=pusher, check=True)
    (pusher / "app" / "watch_only.py").write_text("W = 1\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=pusher, check=True)
    subprocess.run([*git_base, "commit", "-m", "add watch_only"], cwd=pusher, check=True)
    (pusher / "app" / "watch_only.py").write_text("W = 2\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=pusher, check=True)
    subprocess.run([*git_base, "commit", "-m", "update watch_only"], cwd=pusher, check=True)
    subprocess.run([*git_base, "push", "origin", watch_branch], cwd=pusher, check=True)
    watch_sha = subprocess.run(
        [*git_base, "rev-parse", "HEAD"], cwd=pusher, capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run([*git_base, "fetch", "origin", watch_branch], cwd=repo, check=True)

    assert not (repo / "app" / "watch_only.py").exists()
    resolved = resolve_lesson_audit_ref(repo, watch_branch=watch_branch, default_branch="main")
    assert resolved == watch_sha
    assert resolved != base_sha

    # Local-only repo with no remote (created before poisoning raw ambient GIT_*).
    local_only = tmp_path / "local-only"
    local_only.mkdir()
    subprocess.run([*git_base, "init", "-b", "main"], cwd=local_only, check=True)
    subprocess.run([*git_base, "config", "user.name", "Test Bot"], cwd=local_only, check=True)
    subprocess.run(
        [*git_base, "config", "user.email", "test@example.com"], cwd=local_only, check=True
    )
    (local_only / "readme.md").write_text("hi\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=local_only, check=True)
    subprocess.run([*git_base, "commit", "-m", "init"], cwd=local_only, check=True)

    # 2. Poison ambient GIT_* env vars: _default_git_runner must strip them and still succeed.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "nonexistent-wt"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "nonexistent-common"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "nonexistent-index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(tmp_path / "nonexistent-obj"))
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(tmp_path / "nonexistent-alt"))
    monkeypatch.setenv("GIT_NAMESPACE", "poison-ns")
    monkeypatch.setenv("GIT_SUPER_PREFIX", "poison/")
    monkeypatch.setenv("GIT_PREFIX", "poison/")
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "nonexistent-cfg"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath=/evil'")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")

    env_probe = _default_git_runner(
        [
            "python3",
            "-c",
            (
                "import json, os; "
                "print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('GIT_')}))"
            ),
        ],
        repo,
        5.0,
    )
    assert env_probe.returncode == 0
    seen_git_env = json.loads(env_probe.stdout.decode("utf-8"))
    for stripped_key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_SUPER_PREFIX",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
    ):
        assert stripped_key not in seen_git_env
    assert seen_git_env.get("GIT_TERMINAL_PROMPT") == "0"

    l_all = _make_lesson("LES-001", path_globs=["**"])
    l_explicit = _make_lesson("LES-002", path_globs=["app/main.py", "app/watch_only.py"])
    live_audit = collect_lesson_git_audit(
        repo,
        [l_all, l_explicit],
        policy=LessonPolicyConfig(churn_window_days=90),
        pinned_ref=resolved,
    )
    assert live_audit["LES-001"] == LessonGitAuditResult(
        matched_files_count=2, unmatched_globs=[], churn_commits=3, repo_churn_commits=3
    )
    assert live_audit["LES-002"] == LessonGitAuditResult(
        matched_files_count=2, unmatched_globs=[], churn_commits=3, repo_churn_commits=3
    )

    # 3. Verify exact commands for pinned_ref (ls-tree + both rev-list paths) and absent fallback.
    pinned_calls: list[list[str]] = []

    def _pinned_fake_git(
        argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        pinned_calls.append(list(argv))
        if "ls-tree" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"app/main.py\x00app/watch_only.py\x00", stderr=b""
            )
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"7\n", stderr=b"")
        raise AssertionError(f"Unexpected git command: {argv}")

    mock_audit = collect_lesson_git_audit(
        tmp_path,
        [l_all, l_explicit],
        policy=LessonPolicyConfig(churn_window_days=30),
        git_runner=_pinned_fake_git,
        pinned_ref=watch_sha,
    )
    assert mock_audit["LES-001"].churn_commits == 7
    assert mock_audit["LES-002"].churn_commits == 7
    assert any(
        cmd[-5:] == ["ls-tree", "-r", "-z", "--name-only", watch_sha] for cmd in pinned_calls
    )
    assert not any("ls-files" in cmd for cmd in pinned_calls)
    # Both `**` and explicit matched pathspecs must pass `watch_sha` (never `HEAD`) to rev-list.
    rev_calls = [cmd for cmd in pinned_calls if "rev-list" in cmd]
    assert len(rev_calls) == 2
    assert any(
        cmd[-4:] == ["rev-list", "--count", "--since=30.days.ago", watch_sha] for cmd in rev_calls
    )
    assert any(watch_sha in cmd and "--" in cmd and "app/watch_only.py" in cmd for cmd in rev_calls)
    assert all("HEAD" not in cmd for cmd in rev_calls)

    # Absent ref falls back cleanly to `ls-files -z` and `rev-list ... HEAD`.
    fallback_calls: list[list[str]] = []

    def _fallback_fake_git(
        argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        fallback_calls.append(list(argv))
        if "ls-tree" in argv:
            return subprocess.CompletedProcess(argv, 128, stdout=b"", stderr=b"Not a valid object")
        if "ls-files" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"app/main.py\x00", stderr=b"")
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"4\n", stderr=b"")
        raise AssertionError(f"Unexpected git command: {argv}")

    fb_audit = collect_lesson_git_audit(
        tmp_path,
        [l_all, l_explicit],
        policy=LessonPolicyConfig(churn_window_days=30),
        git_runner=_fallback_fake_git,
        pinned_ref="refs/remotes/origin/missing-branch",
    )
    assert fb_audit["LES-001"] == LessonGitAuditResult(
        matched_files_count=1, unmatched_globs=[], churn_commits=4, repo_churn_commits=4
    )
    assert fb_audit["LES-002"] == LessonGitAuditResult(
        matched_files_count=1,
        unmatched_globs=["app/watch_only.py"],
        churn_commits=4,
        repo_churn_commits=4,
    )
    assert any("ls-files" in cmd for cmd in fallback_calls)
    fb_rev_calls = [cmd for cmd in fallback_calls if "rev-list" in cmd]
    assert len(fb_rev_calls) == 2
    assert all("HEAD" in cmd for cmd in fb_rev_calls)

    # Local-only repo with no remote returns None from resolve_lesson_audit_ref even under poison.
    assert (
        resolve_lesson_audit_ref(local_only, watch_branch=watch_branch, default_branch="main")
        is None
    )

    # 4. CLI `forgecruise lesson audit` wires pinned ref resolution (`--ref` and default branch).
    cli_cfg = ProjectConfig(project_name="target", default_branch=watch_branch)
    save_config(repo, cli_cfg)
    cli_lesson_store = FilesystemLessonStore(specs_root_path(repo, cli_cfg) / "lessons")
    cli_lesson_store.save_lesson(l_explicit)
    cli_runner = CliRunner()

    res_default = cli_runner.invoke(cli_app, ["lesson", "audit", "--path", str(repo), "--json"])
    assert res_default.exit_code == 0, res_default.stdout
    default_lessons = {
        item["lesson_id"]: item for item in json.loads(res_default.stdout)["lessons"]
    }
    assert default_lessons["LES-002"]["matched_files_count"] == 2
    assert default_lessons["LES-002"]["unmatched_globs"] == []
    assert "glob_partial_miss" not in default_lessons["LES-002"]["flags"]

    res_ref = cli_runner.invoke(
        cli_app, ["lesson", "audit", "--path", str(repo), "--ref", watch_branch, "--json"]
    )
    assert res_ref.exit_code == 0, res_ref.stdout
    ref_lessons = {item["lesson_id"]: item for item in json.loads(res_ref.stdout)["lessons"]}
    assert ref_lessons["LES-002"]["matched_files_count"] == 2
    assert ref_lessons["LES-002"]["churn_commits"] == 3

    res_bad_ref = cli_runner.invoke(
        cli_app, ["lesson", "audit", "--path", str(repo), "--ref", "nonexistent-ref", "--json"]
    )
    assert res_bad_ref.exit_code == 2

    # 5. `--ref HEAD` must resolve local HEAD even when `refs/remotes/origin/HEAD` exists.
    import os

    subprocess.run(
        [
            *git_base,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            f"refs/remotes/origin/{watch_branch}",
        ],
        cwd=repo,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        check=True,
    )
    assert resolve_lesson_audit_ref(repo, watch_branch="HEAD", allow_direct_ref=True) == base_sha
    res_head = cli_runner.invoke(
        cli_app, ["lesson", "audit", "--path", str(repo), "--ref", "HEAD", "--json"]
    )
    assert res_head.exit_code == 0, res_head.stdout
    head_lessons = {item["lesson_id"]: item for item in json.loads(res_head.stdout)["lessons"]}
    assert head_lessons["LES-002"]["matched_files_count"] == 1
    assert head_lessons["LES-002"]["unmatched_globs"] == ["app/watch_only.py"]
    assert "glob_partial_miss" in head_lessons["LES-002"]["flags"]
    assert head_lessons["LES-002"]["churn_commits"] == 1


def test_lesson_health_prompt_bytes_includes_research_applicability_condition() -> None:
    """FEAT-087: compute_lesson_health.prompt_bytes reflects canonical applicability_condition."""
    res_lesson = Lesson(
        id="LES-087",
        title="Avoid falsified heuristic",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FEAT, SpecKind.FIX],
        path_globs=["app/service.py"],
        cue="Touching app/service.py",
        guidance="Do not disable batching.",
        counterexample="P99 latency regressed 2x in SPIKE-087.",
        created_at="2026-12-20T00:00:00Z",
        review_after_days=90,
        provenance_spec_id="SPIKE-087",
        provenance_audit_sha="c" * 64,
        applicability_condition="Applies when batch_size > 16 on synchronous IO paths.",
    )
    summary = compute_lesson_health(lessons=[res_lesson], runs=[], project_id="demo")[0]
    expected_bytes = len(render_lesson_prompt_block(res_lesson).encode("utf-8"))
    assert summary.prompt_bytes == expected_bytes
    assert summary.attribution_mode == "unanchored"


def test_fix_042_synthetic_lineage_candidate_scoped_security_and_archived_exclusion(
    tmp_path: Path,
) -> None:
    """FIX-042 AC1: Synthetic archived/successor/candidate/scoped-security cases (no op YAML)."""
    from forgecruise.harness.lessons import FilesystemLessonStore, LessonInjector

    store = FilesystemLessonStore(tmp_path / "lessons")
    les_002 = _make_lesson(
        "LES-002",
        status=LessonStatus.ARCHIVED,
        superseded_by="LES-023",
        path_globs=["forgecruise/workspace.py"],
        target_categories=["boundary"],
        created_at="2026-10-01T00:00:00Z",
    )
    les_023 = _make_lesson(
        "LES-023",
        status=LessonStatus.ACTIVE,
        path_globs=["forgecruise/workspace/**"],
        target_categories=["boundary"],
        created_at="2026-12-01T00:00:00Z",
    )
    les_022 = _make_lesson(
        "LES-022",
        status=LessonStatus.CANDIDATE,
        path_globs=["forgecruise/research/adapters/**"],
        target_categories=["boundary"],
        created_at="2026-12-01T00:00:00Z",
    )
    les_012 = _make_lesson(
        "LES-012",
        status=LessonStatus.ACTIVE,
        path_globs=["forgecruise/pr_report.py", "forgecruise/ops/**"],
        target_categories=["security"],
        created_at="2026-12-01T00:00:00Z",
    )
    archived_others = [
        _make_lesson(
            lid,
            status=LessonStatus.ARCHIVED,
            path_globs=["forgecruise/**"],
            target_categories=["correctness"],
            created_at="2026-09-01T00:00:00Z",
        )
        for lid in ("LES-004", "LES-005", "LES-018")
    ]
    all_lessons = [les_002, les_023, les_022, les_012, *archived_others]
    for item in all_lessons:
        store.save_lesson(item)

    # Active counts exclude candidate LES-022 and archived LES-002/004/005/018.
    active_ids = [item.id for item in store.list_lessons(status=LessonStatus.ACTIVE)]
    assert active_ids == ["LES-012", "LES-023"]

    # Candidate LES-022 is never injected for matching research adapter spec.
    injector = LessonInjector(store)
    research_spec = _make_spec(
        "FIX-022",
        kind=SpecKind.FIX,
        allowed_paths=["forgecruise/research/adapters/"],
    )
    assert [item.id for item in injector.select_for_coding(research_spec)] == []

    # Exposure on archived LES-002 does NOT transfer to active successor LES-023.
    # Widened LES-023 matches nested forgecruise/workspace/sub.py while old LES-002 glob would not.
    runs = [
        RunRecord(
            id="run-old-002",
            spec_id="FIX-002",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-002",
            target_branch="main",
            lessons_used=["LES-002"],
            started_at="2026-11-10T00:00:00Z",
        ),
        RunRecord(
            id="run-new-023",
            spec_id="FIX-023",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-023",
            target_branch="main",
            lessons_used=["LES-023"],
            started_at="2026-12-10T00:00:00Z",
        ),
        RunRecord(
            id="run-012-in-scope",
            spec_id="FIX-012",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-012",
            target_branch="main",
            lessons_used=["LES-012"],
            started_at="2026-12-11T00:00:00Z",
        ),
        RunRecord(
            id="run-012-outside-control",
            spec_id="FIX-013",
            phase=RunPhase.MERGED,
            branch_name="fc/FIX-013",
            target_branch="main",
            lessons_used=["LES-012"],
            started_at="2026-12-12T00:00:00Z",
        ),
    ]
    steps = [
        TimelineStep(
            id="s-002-c",
            run_id="run-old-002",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-002"],
            started_at="2026-11-10T00:01:00Z",
        ),
        TimelineStep(
            id="s-002-r",
            run_id="run-old-002",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-11-10T00:02:00Z",
        ),
        TimelineStep(
            id="s-023-c",
            run_id="run-new-023",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-023"],
            started_at="2026-12-10T00:01:00Z",
        ),
        TimelineStep(
            id="s-023-r",
            run_id="run-new-023",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-10T00:02:00Z",
        ),
        TimelineStep(
            id="s-012-in-c",
            run_id="run-012-in-scope",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-012"],
            started_at="2026-12-11T00:01:00Z",
        ),
        TimelineStep(
            id="s-012-in-r",
            run_id="run-012-in-scope",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-11T00:02:00Z",
        ),
        TimelineStep(
            id="s-012-out-c",
            run_id="run-012-outside-control",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-012"],
            started_at="2026-12-12T00:01:00Z",
        ),
        TimelineStep(
            id="s-012-out-r",
            run_id="run-012-outside-control",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-12T00:02:00Z",
        ),
    ]
    findings = [
        # Old LES-002 only matched forgecruise/workspace.py, NOT nested workspace/sub.py.
        ReviewFinding(
            id="f-002-nested",
            run_id="run-old-002",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="boundary",
            file_path="forgecruise/workspace/sub.py",
            title="Nested workspace boundary issue",
        ),
        # Active LES-023 widened to forgecruise/workspace/** DOES match workspace/sub.py.
        ReviewFinding(
            id="f-023-nested",
            run_id="run-new-023",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="boundary",
            file_path="forgecruise/workspace/sub.py",
            title="Nested workspace boundary recurrence",
        ),
        # Active LES-012 matches in-scope security finding...
        ReviewFinding(
            id="f-012-in",
            run_id="run-012-in-scope",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="forgecruise/ops/evaluator.py",
            title="Unredacted secret on failure path",
        ),
        # ...and ignores control security finding outside LES-012 path_globs.
        ReviewFinding(
            id="f-012-out",
            run_id="run-012-outside-control",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="forgecruise/cli/main.py",
            title="Unrelated CLI security finding",
        ),
    ]

    by_id = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=all_lessons,
            runs=runs,
            steps=steps,
            findings=findings,
            policy=LessonPolicyConfig(ineffective_min_injections=1, dormant_min_runs=1),
            now=datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC),
        )
    }

    assert by_id["LES-002"].inject_runs_count == 1
    assert by_id["LES-002"].recurrence_runs_count == 0
    assert by_id["LES-002"].flags == []
    assert by_id["LES-023"].inject_runs_count == 1  # No exposure transfer from LES-002
    assert by_id["LES-023"].recurrence_runs_count == 1
    assert LessonHealthFlag.INEFFECTIVE in by_id["LES-023"].flags

    assert by_id["LES-022"].status == LessonStatus.CANDIDATE
    assert by_id["LES-022"].inject_runs_count == 0
    assert LessonHealthFlag.DORMANT not in by_id["LES-022"].flags

    assert by_id["LES-012"].reviewed_inject_runs_count == 2
    assert by_id["LES-012"].recurrence_runs_count == 1  # ONLY in-scope run, not outside control!
    assert by_id["LES-012"].reviewed_without_recurrence_count == 1
    assert by_id["LES-012"].recurrence_rate == 0.5

    for archived_id in ("LES-004", "LES-005", "LES-018"):
        assert by_id[archived_id].status == LessonStatus.ARCHIVED
        assert by_id[archived_id].flags == []


def test_fix_042_shared_path_category_validation_dotfiles_wildcard_and_unknown_graduation() -> None:
    """FIX-042: Pre-normalization path rejection, dotfiles, ** scoping, and unknown-path safety."""
    from forgecruise.harness.lesson_health import (
        _classify_finding_review_anchors,
        _finding_matches_review_anchors,
        _validate_finding_file_path,
    )

    # 1. Strict pre-normalization path validation.
    for unsafe_path in (
        None,
        "",
        "   ",
        ".",
        "./",
        "/app/core.py",
        "//server/share/app/core.py",
        "\\app\\core.py",
        "\\\\server\\share\\app\\core.py",
        "C:\\app\\core.py",
        "c:/app/core.py",
        "D:app/core.py",
        "./C:/app/core.py",
        "../app/core.py",
        "app/../secret.py",
        "app/..",
        "app/\x00core.py",
        "app/core.py\n",
    ):
        assert _validate_finding_file_path(unsafe_path) is None, f"Must reject {unsafe_path!r}"

    # Leading dotfiles preserved cleanly.
    assert _validate_finding_file_path(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert _validate_finding_file_path("./.github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert _validate_finding_file_path(".env") == ".env"

    # 2. Shared matcher treats `**` as scoped (rejects missing/unsafe paths -> "unknown")
    # and never infers a category from path alone.
    dot_finding = ReviewFinding(
        id="f-dot",
        run_id="r1",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        category="security",
        file_path="./.github/workflows/ci.yml",
        title="Workflow injection",
    )
    assert _finding_matches_review_anchors(dot_finding, {"security"}, [".github/**"]) is True
    assert _finding_matches_review_anchors(dot_finding, {"security"}, ["**"]) is True
    assert _finding_matches_review_anchors(dot_finding, {"correctness"}, [".github/**"]) is False

    unsafe_finding = dot_finding.model_copy(update={"file_path": "/.github/workflows/ci.yml"})
    assert (
        _classify_finding_review_anchors(unsafe_finding, {"security"}, [".github/**"]) == "unknown"
    )
    assert _classify_finding_review_anchors(unsafe_finding, {"security"}, ["**"]) == "unknown"
    assert _finding_matches_review_anchors(unsafe_finding, {"security"}, ["**"]) is False

    missing_path_finding = dot_finding.model_copy(update={"file_path": None})
    assert _classify_finding_review_anchors(missing_path_finding, {"security"}, ["**"]) == "unknown"

    # 3. Unknown/missing file_path never fabricates active GRADUATION_READY or shadow graduation.
    les_active = _make_lesson(
        "LES-030",
        status=LessonStatus.ACTIVE,
        path_globs=["**"],
        target_categories=["security"],
        created_at="2026-12-01T00:00:00Z",
    )
    les_dep = _make_lesson(
        "LES-031",
        status=LessonStatus.DEPRECATED,
        path_globs=["app/**"],
        applies_to_kinds=[SpecKind.FIX],
        target_categories=["security"],
        deprecated_at="2026-12-10T00:00:00Z",
    )
    spec = _make_spec("FIX-030", kind=SpecKind.FIX, allowed_paths=["app/"])

    runs = [
        RunRecord(
            id="run-unk-active",
            spec_id="FIX-030",
            phase=RunPhase.MERGED,
            branch_name="fc/1",
            target_branch="main",
            changed_files=["app/auth.py"],
            lessons_used=["LES-030"],
            started_at="2026-12-11T00:00:00Z",
        ),
        RunRecord(
            id="run-unk-shadow",
            spec_id="FIX-030",
            phase=RunPhase.MERGED,
            branch_name="fc/2",
            target_branch="main",
            changed_files=["app/auth.py"],
            started_at="2026-12-12T00:00:00Z",
        ),
        RunRecord(
            id="run-inc-shadow",
            spec_id="FIX-030",
            phase=RunPhase.MERGED,
            branch_name="fc/3",
            target_branch="main",
            changed_files=["app/auth.py"],
            started_at="2026-12-13T00:00:00Z",
        ),
    ]
    steps = [
        TimelineStep(
            id="sa1",
            run_id="run-unk-active",
            seq=1,
            round_num=0,
            kind=StepKind.CODING,
            status=StepStatus.PASSED,
            summary="code",
            lessons_injected=["LES-030"],
            started_at="2026-12-11T00:01:00Z",
        ),
        TimelineStep(
            id="sa2",
            run_id="run-unk-active",
            seq=2,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-11T00:02:00Z",
        ),
        TimelineStep(
            id="ss1",
            run_id="run-unk-shadow",
            seq=1,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
            summary="blocked",
            started_at="2026-12-12T00:01:00Z",
        ),
        # Completed round 0 (clean) + incomplete round 1 (finding on round 1 must NOT rebound!)
        TimelineStep(
            id="si1",
            run_id="run-inc-shadow",
            seq=1,
            round_num=0,
            kind=StepKind.REVIEW,
            status=StepStatus.PASSED,
            outcome_code=StepOutcomeCode.PASSED.value,
            summary="clean r0",
            started_at="2026-12-13T00:01:00Z",
        ),
        TimelineStep(
            id="si2",
            run_id="run-inc-shadow",
            seq=2,
            round_num=1,
            kind=StepKind.REVIEW,
            status=StepStatus.FAILED,
            outcome_code=StepOutcomeCode.REVIEW_INCOMPLETE.value,
            summary="incomplete r1",
            started_at="2026-12-13T00:02:00Z",
        ),
    ]
    findings = [
        ReviewFinding(
            id="f-unk-a",
            run_id="run-unk-active",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path=None,
            title="Unknown path active",
        ),
        ReviewFinding(
            id="f-unk-s",
            run_id="run-unk-shadow",
            round_num=0,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="../escape.py",
            title="Traversal path shadow",
        ),
        # Finding on INCOMPLETE round 1 must be ignored by shadow rebound (completed-round identity)
        ReviewFinding(
            id="f-inc-r1",
            run_id="run-inc-shadow",
            round_num=1,
            severity=FindingSeverity.BLOCKER,
            category="security",
            file_path="app/auth.py",
            title="Incomplete round finding",
        ),
    ]
    policy = LessonPolicyConfig(graduation_min_injections=1, deprecation_observation_runs=2)
    by_id = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_active, les_dep],
            runs=runs,
            steps=steps,
            findings=findings,
            specs_by_id={"FIX-030": spec},
            policy=policy,
            evidence_scope="project",
        )
    }

    # Active lesson with unknown-path finding: NOT recurred AND NOT graduated!
    assert by_id["LES-030"].inject_runs_count == 1
    assert by_id["LES-030"].reviewed_inject_runs_count == 0
    assert by_id["LES-030"].recurrence_runs_count is None
    assert LessonHealthFlag.GRADUATION_READY not in by_id["LES-030"].flags

    # Deprecated lesson: unknown-path run excluded (not rebound, not clean);
    # incomplete round 1 finding excluded -> only run-inc-shadow round 0 counted (1 < 2).
    assert by_id["LES-031"].post_deprecate_runs_count == 1
    assert by_id["LES-031"].post_deprecate_recurrences == 0
    assert LessonHealthFlag.DEPRECATED_REBOUND not in by_id["LES-031"].flags
    assert LessonHealthFlag.DEPRECATED_SAFE_TO_ARCHIVE not in by_id["LES-031"].flags


def test_fix_042_denoised_dormant_opportunities_research_hygiene_and_mixed_projects() -> None:
    """FIX-042: Dormancy counts only eligible same-project coding opportunities."""
    from forgecruise.models import NeedsHumanGate
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
    )

    les_scoped = _make_lesson(
        "LES-040",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FIX],
        path_globs=["ops/**"],
        created_at="2026-12-01T00:00:00Z",
    ).model_copy(update={"project_id": "alpha"})
    les_research = Lesson(
        id="LES-041",
        project_id="alpha",
        title="Research-derived rule",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FIX],
        path_globs=["ops/worker.py"],
        cue="Editing ops/worker.py",
        guidance="Keep worker synchronous.",
        created_at="2026-12-01T00:00:00Z",
        review_after_days=5,  # expires 2026-12-06T00:00:00Z
        provenance_spec_id="SPIKE-001",
        provenance_audit_sha="a" * 64,
        applicability_condition="When worker pool > 4.",
    )
    les_bad_ts = _make_lesson(
        "LES-042",
        status=LessonStatus.ACTIVE,
        applies_to_kinds=[SpecKind.FIX],
        path_globs=["ops/**"],
        created_at="not-a-timestamp",
    ).model_copy(update={"project_id": "alpha"})

    spec_ops = _make_spec("FIX-401", kind=SpecKind.FIX, allowed_paths=["ops/"])
    spec_web = _make_spec("FIX-402", kind=SpecKind.FIX, allowed_paths=["web/"])
    spec_feat = _make_spec("FEAT-403", kind=SpecKind.FEAT, allowed_paths=["ops/"])
    spec_empty = _make_spec("FIX-404", kind=SpecKind.FIX, allowed_paths=[])
    spec_research = SpecContract(
        id="SPIKE-009",
        slug="research-spike",
        title="Research spike",
        kind=SpecKind.SPIKE,
        spec_review=True,
        allowed_paths=["ops/"],
        research=ResearchContract(
            question="Can worker batching reduce latency?",
            backend="sandbox",
            policy_sha="a" * 64,
            budget=ResearchBudget(wall_seconds=60),
            task=FeasibilityTask(
                baseline_h0="Synchronous processing",
                intervention_h1="Async batching",
                falsifier="Latency increases > 5%",
                evaluation_plan_sha="b" * 64,
            ),
        ),
    )

    # Non-eligible noise runs that must NEVER trigger DORMANT:
    noise_runs = [
        # 1. Exact created_at timestamp (not strictly after!)
        RunRecord(
            id="r-exact-ts",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/1",
            target_branch="main",
            started_at="2026-12-01T00:00:00Z",
        ),
        # 2. Invalid run timestamp
        RunRecord(
            id="r-bad-ts",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/2",
            target_branch="main",
            started_at="invalid-date",
        ),
        # 3. Unknown spec
        RunRecord(
            id="r-unknown-spec",
            project_id="alpha",
            spec_id="FIX-499",
            phase=RunPhase.MERGED,
            branch_name="fc/3",
            target_branch="main",
            started_at="2026-12-02T00:00:00Z",
        ),
        # 4. Wrong allowed_paths (even if changed_files touched ops/!)
        RunRecord(
            id="r-wrong-scope",
            project_id="alpha",
            spec_id="FIX-402",
            phase=RunPhase.MERGED,
            branch_name="fc/4",
            target_branch="main",
            changed_files=["ops/worker.py"],
            started_at="2026-12-02T01:00:00Z",
        ),
        # 5. Wrong kind (FEAT vs FIX)
        RunRecord(
            id="r-wrong-kind",
            project_id="alpha",
            spec_id="FEAT-403",
            phase=RunPhase.MERGED,
            branch_name="fc/5",
            target_branch="main",
            started_at="2026-12-02T02:00:00Z",
        ),
        # 6. Research decision alone (no injection opportunity)
        RunRecord(
            id="r-research-decision",
            project_id="alpha",
            spec_id="SPIKE-009",
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.RESEARCH_DECISION_REQUIRED,
            branch_name="fc/6",
            target_branch="main",
            started_at="2026-12-02T03:00:00Z",
        ),
        # 7. Review-only run with no CODING/AUTOFIX/RECOVERY step
        RunRecord(
            id="r-no-coding-step",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/7",
            target_branch="main",
            started_at="2026-12-02T04:00:00Z",
        ),
        # 8. Different project (beta) run
        RunRecord(
            id="r-other-proj",
            project_id="beta",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/8",
            target_branch="main",
            started_at="2026-12-02T05:00:00Z",
        ),
        # 9. Empty allowed_paths (no empty-scope fallback for research-derived LES-041!)
        RunRecord(
            id="r-empty-scope",
            project_id="alpha",
            spec_id="FIX-404",
            phase=RunPhase.MERGED,
            branch_name="fc/9",
            target_branch="main",
            started_at="2026-12-03T00:00:00Z",
        ),
        # 10. Post-expiry run for research-derived LES-041 (Dec 10 > Dec 6 expiry)
        RunRecord(
            id="r-post-expiry",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/10",
            target_branch="main",
            started_at="2026-12-10T00:00:00Z",
        ),
    ]
    noise_steps = [
        TimelineStep(
            id=f"ns-{r.id}",
            run_id=r.id,
            seq=1,
            round_num=0,
            kind=(
                StepKind.REVIEW
                if r.id == "r-no-coding-step"
                else (StepKind.RECOVERY if r.id == "r-research-decision" else StepKind.CODING)
            ),
            status=StepStatus.PASSED,
            summary="step",
            started_at=r.started_at,
        )
        for r in noise_runs
    ]

    specs_map = {
        ("alpha", "FIX-401"): spec_ops,
        ("alpha", "FIX-402"): spec_web,
        ("alpha", "FEAT-403"): spec_feat,
        ("alpha", "FIX-404"): spec_empty,
        ("alpha", "SPIKE-009"): spec_research,
        ("beta", "FIX-401"): spec_ops,
    }
    policy = LessonPolicyConfig(dormant_min_runs=2)

    # With only noise + 1 post-expiry run + 1 empty-scope run:
    # - LES-040 (normal lesson) sees r-empty-scope + r-post-expiry = 2 eligible runs -> DORMANT
    # - LES-041 (research lesson) sees 0 eligible runs (r-empty-scope has no empty-scope fallback;
    #   r-post-expiry is after Dec 6 expiry!) -> NOT DORMANT!
    # - LES-042 (invalid created_at) -> skipped -> NOT DORMANT!
    res1 = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_scoped, les_research, les_bad_ts],
            runs=noise_runs,
            steps=noise_steps,
            specs_by_id=specs_map,
            policy=policy,
            evidence_scope="project",
        )
    }
    assert LessonHealthFlag.DORMANT in res1["LES-040"].flags
    assert LessonHealthFlag.DORMANT not in res1["LES-041"].flags
    assert LessonHealthFlag.DORMANT not in res1["LES-042"].flags

    # Without r-empty-scope and r-post-expiry, NONE of the noise runs trigger DORMANT for LES-040.
    pure_noise = [r for r in noise_runs if r.id not in {"r-empty-scope", "r-post-expiry"}]
    pure_noise_steps = [s for s in noise_steps if s.run_id in {r.id for r in pure_noise}]
    res_noise = {
        s.lesson_id: s
        for s in compute_lesson_health(
            lessons=[les_scoped],
            runs=pure_noise,
            steps=pure_noise_steps,
            specs_by_id=specs_map,
            policy=LessonPolicyConfig(dormant_min_runs=1),
            evidence_scope="project",
        )
    }
    assert LessonHealthFlag.DORMANT not in res_noise["LES-040"].flags

    # Adding 2 pre-expiry eligible ops/ runs triggers DORMANT for research-derived LES-041!
    eligible_res_runs = [
        RunRecord(
            id="r-res-1",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/res1",
            target_branch="main",
            started_at="2026-12-03T00:00:00Z",
        ),
        RunRecord(
            id="r-res-2",
            project_id="alpha",
            spec_id="FIX-401",
            phase=RunPhase.MERGED,
            branch_name="fc/res2",
            target_branch="main",
            started_at="2026-12-04T00:00:00Z",
        ),
    ]
    eligible_res_steps = [
        TimelineStep(
            id=f"rs-{r.id}",
            run_id=r.id,
            seq=1,
            round_num=0,
            kind=StepKind.AUTOFIX,
            status=StepStatus.PASSED,
            summary="autofix",
            started_at=r.started_at,
        )
        for r in eligible_res_runs
    ]
    res2 = compute_lesson_health(
        lessons=[les_research],
        runs=eligible_res_runs,
        steps=eligible_res_steps,
        specs_by_id=specs_map,
        policy=policy,
        evidence_scope="project",
    )[0]
    assert LessonHealthFlag.DORMANT in res2.flags


def test_fix_042_repo_relative_churn_batching_dedup_literal_pathspecs_and_incomplete_unknown(
    tmp_path: Path,
) -> None:
    """FIX-042: Repo-relative churn threshold, byte-bounded dedup batching, literal pathspecs."""
    git_base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    repo = tmp_path / "churn-repo"
    repo.mkdir()
    subprocess.run([*git_base, "init", "-b", "main"], cwd=repo, check=True)
    subprocess.run([*git_base, "config", "user.name", "Test Bot"], cwd=repo, check=True)
    subprocess.run([*git_base, "config", "user.email", "test@example.com"], cwd=repo, check=True)

    # Create files including literal bracket characters `[id]` that would break glob pathspecs.
    (repo / "app" / "[id]").mkdir(parents=True)
    (repo / "app" / "alpha_file.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "app" / "beta_file.py").write_text("B = 1\n", encoding="utf-8")
    (repo / "app" / "[id]" / "page.py").write_text("P = 1\n", encoding="utf-8")
    (repo / "other").mkdir()
    (repo / "other" / "noise.py").write_text("N = 1\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_base, "commit", "-m", "c1 shared across all"], cwd=repo, check=True)

    # Commit 2 touches BOTH alpha_file.py and beta_file.py (must deduplicate to 1, not 2!).
    (repo / "app" / "alpha_file.py").write_text("A = 2\n", encoding="utf-8")
    (repo / "app" / "beta_file.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_base, "commit", "-m", "c2 shared app files"], cwd=repo, check=True)

    # Commit 3 touches only other/noise.py (increases global repo commits to 3, not app churn).
    (repo / "other" / "noise.py").write_text("N = 2\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_base, "commit", "-m", "c3 other only"], cwd=repo, check=True)

    # Commit 4 touches only app/[id]/page.py.
    (repo / "app" / "[id]" / "page.py").write_text("P = 2\n", encoding="utf-8")
    subprocess.run([*git_base, "add", "."], cwd=repo, check=True)
    subprocess.run([*git_base, "commit", "-m", "c4 bracket path"], cwd=repo, check=True)

    les_app = _make_lesson("LES-050", path_globs=["app/**"])
    les_all = _make_lesson("LES-051", path_globs=["**"])

    # Force multiple byte-bounded batches (max_batch_bytes=25 puts each path in its own batch!).
    live_audit = collect_lesson_git_audit(
        repo,
        [les_app, les_all],
        policy=LessonPolicyConfig(churn_window_days=90),
        pinned_ref="HEAD",
        max_batch_bytes=25,
    )
    # App touched in c1, c2, c4 -> exactly 3 deduplicated commits (not 5!). Global = 4.
    assert live_audit["LES-050"].matched_files_count == 3
    assert live_audit["LES-050"].churn_commits == 3
    assert live_audit["LES-050"].repo_churn_commits == 4
    assert live_audit["LES-051"].churn_commits == 4
    assert live_audit["LES-051"].repo_churn_commits == 4

    # Verify global rev-list --count is executed ONCE per audit window, and multi-batch
    # deduplicates commit IDs with --literal-pathspecs and sanitized git flags.
    seen_cmds: list[list[str]] = []
    sha1, sha2, sha3 = "1" * 40, "2" * 40, "3" * 40

    def _multi_batch_git(
        argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        assert "-c" in argv and "core.hooksPath=/dev/null" in argv
        assert "core.fsmonitor=false" in argv
        seen_cmds.append(list(argv))
        if "ls-files" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"app/a.py\x00app/b.py\x00other/c.py\x00", stderr=b""
            )
        if "rev-list" in argv and "--count" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"100\n", stderr=b"")
        if "rev-list" in argv and "app/a.py" in argv:
            assert "--literal-pathspecs" in argv
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{sha1}\n{sha2}\n".encode(), stderr=b""
            )
        if "rev-list" in argv and "app/b.py" in argv:
            assert "--literal-pathspecs" in argv
            return subprocess.CompletedProcess(
                argv, 0, stdout=f"{sha2}\n{sha3}\n".encode(), stderr=b""
            )
        raise AssertionError(f"Unexpected git cmd: {argv}")

    mock_audit = collect_lesson_git_audit(
        tmp_path,
        [les_app, les_all],
        policy=LessonPolicyConfig(churn_window_days=90),
        git_runner=_multi_batch_git,
        max_batch_bytes=12,
    )
    global_count_cmds = [
        c for c in seen_cmds if "rev-list" in c and "--count" in c and "--" not in c
    ]
    assert len(global_count_cmds) == 1
    assert mock_audit["LES-050"].churn_commits == 3  # {sha1, sha2, sha3} deduplicated!
    assert mock_audit["LES-050"].repo_churn_commits == 100
    assert mock_audit["LES-051"].churn_commits == 100

    # Incomplete Git results (batch failure or output cap exceeded) -> unknown (None), never 0!
    def _failing_batch_git(
        argv: list[str], cwd: Path, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        if "ls-files" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"app/a.py\x00app/b.py\x00", stderr=b""
            )
        if "rev-list" in argv and "--count" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"100\n", stderr=b"")
        if "app/a.py" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{sha1}\n".encode(), stderr=b"")
        return subprocess.CompletedProcess(argv, 128, stdout=b"", stderr=b"fatal")

    incomplete_audit = collect_lesson_git_audit(
        tmp_path,
        [les_app],
        git_runner=_failing_batch_git,
        max_batch_bytes=12,
    )
    assert incomplete_audit["LES-050"].churn_commits is None

    cap_exceeded_audit = collect_lesson_git_audit(
        tmp_path,
        [les_app],
        git_runner=_multi_batch_git,
        max_batch_bytes=12,
        max_output_bytes=50,  # smaller than 2 x 40-char SHAs
    )
    assert cap_exceeded_audit["LES-050"].churn_commits is None

    # Repository-relative HIGH_CODE_CHURN threshold: max(threshold, ceil(fraction * repo_churn)).
    # 1. fraction=0.0 (backward-compatible default): 25 >= 20 -> flagged even without repo_churn.
    h_compat = compute_lesson_health(
        lessons=[les_app],
        runs=[],
        policy=LessonPolicyConfig(high_churn_commits=20, high_churn_min_repo_fraction=0.0),
        git_audit_by_lesson={
            "LES-050": LessonGitAuditResult(
                matched_files_count=2, churn_commits=25, repo_churn_commits=None
            )
        },
    )[0]
    assert LessonHealthFlag.HIGH_CODE_CHURN in h_compat.flags
    assert h_compat.churn_commits == 25

    # 2. fraction=0.25, repo_churn=200 -> threshold=max(20, 50)=50 -> 25 NOT flagged, 50 flagged.
    h_denoised = compute_lesson_health(
        lessons=[les_app],
        runs=[],
        policy=LessonPolicyConfig(high_churn_commits=20, high_churn_min_repo_fraction=0.25),
        git_audit_by_lesson={
            "LES-050": LessonGitAuditResult(
                matched_files_count=2, churn_commits=25, repo_churn_commits=200
            )
        },
    )[0]
    assert LessonHealthFlag.HIGH_CODE_CHURN not in h_denoised.flags

    h_flagged = compute_lesson_health(
        lessons=[les_app],
        runs=[],
        policy=LessonPolicyConfig(high_churn_commits=20, high_churn_min_repo_fraction=0.25),
        git_audit_by_lesson={
            "LES-050": LessonGitAuditResult(
                matched_files_count=2, churn_commits=50, repo_churn_commits=200
            )
        },
    )[0]
    assert LessonHealthFlag.HIGH_CODE_CHURN in h_flagged.flags

    # 3. Ceil boundary: fraction=0.25, repo_churn=81 -> ceil(20.25)=21 (20 no, 21 yes).
    for commits, should_flag in ((20, False), (21, True)):
        h_ceil = compute_lesson_health(
            lessons=[les_app],
            runs=[],
            policy=LessonPolicyConfig(high_churn_commits=20, high_churn_min_repo_fraction=0.25),
            git_audit_by_lesson={
                "LES-050": LessonGitAuditResult(
                    matched_files_count=2, churn_commits=commits, repo_churn_commits=81
                )
            },
        )[0]
        assert (LessonHealthFlag.HIGH_CODE_CHURN in h_ceil.flags) is should_flag

    # 4. fraction > 0 with unknown repo_churn_commits -> NOT flagged (unknown != 0).
    h_unknown_repo = compute_lesson_health(
        lessons=[les_app],
        runs=[],
        policy=LessonPolicyConfig(high_churn_commits=20, high_churn_min_repo_fraction=0.25),
        git_audit_by_lesson={
            "LES-050": LessonGitAuditResult(
                matched_files_count=2, churn_commits=99, repo_churn_commits=None
            )
        },
    )[0]
    assert LessonHealthFlag.HIGH_CODE_CHURN not in h_unknown_repo.flags
