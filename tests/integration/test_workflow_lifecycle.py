"""End-to-end integration tests across all 8 Stage 2 workflow lifecycle scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import load_config, runtime_db_path, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingSeverity,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
    StepKind,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    runner: MockRunner | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, MockRunner]:
    cfg = load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    sandbox = GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(repo, store)
    resolved_runner = runner or MockRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=resolved_runner,
        host=host,
    )
    return engine, spec_store, resolved_runner


def _create_branch(repo: Path, branch: str) -> None:
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "branch", branch],
        cwd=repo,
        check=True,
    )


def test_scenario_1_zero_touch_merge_on_non_protected_branch(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/stream")
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fast-merge",
        title="Zero-touch merge on feature branch",
        target_branch="feat/stream",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].merge_sha is not None

    archived = spec_store.get_spec(spec.id)
    assert archived.archived is True
    assert archived.status == SpecStatus.MERGED


def test_scenario_2_spec_review_pause_and_approval(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/design-gated")
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store)

    spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="new-endpoint",
        title="High-impact feature with spec review gate",
        target_branch="feat/design-gated",
    )
    gated = spec_store.mark_ready(spec.id)
    assert gated.status == SpecStatus.REVIEW_REQUIRED

    # Engine must not dispatch while awaiting upfront spec approval
    assert engine.tick() == []

    spec_store.approve_spec(spec.id)
    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED


def test_scenario_3_single_round_blocker_autofix_converges_and_merges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/autofix")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/calc.py": "def add(a: int, b: int) -> int:\n    return a - b\n"
                },
                autofix_files_by_round={
                    1: {"app/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n"}
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            title="Incorrect operator in add()",
                            detail="Subtraction used instead of addition.",
                            file_path="app/calc.py",
                            line=2,
                        )
                    ],
                    1: [],
                },
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fix-calc",
        title="Fix addition helper",
        target_branch="feat/autofix",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    assert detail.phase == RunPhase.MERGED
    assert detail.autofix_round == 1
    step_kinds = [step.kind for step in detail.steps]
    assert StepKind.AUTOFIX in step_kinds
    assert step_kinds.count(StepKind.REVIEW) == 2


def test_scenario_4_two_round_exhaustion_trips_circuit_breaker(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/breaker")
    persistent_blocker = [
        MockFindingSpec(
            severity=FindingSeverity.MAJOR,
            title="Unresolved race condition",
            detail="Still missing lock around shared state.",
        )
    ]
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: persistent_blocker,
                    1: persistent_blocker,
                    2: persistent_blocker,
                }
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="persistent-bug",
        title="Bug exceeding autofix budget",
        target_branch="feat/breaker",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert runs[0].autofix_round == 2
    # Static spec.md remains cleanly at `ready`; SQLite projection surfaces `needs_human`
    assert spec_store.get_spec(spec.id).status == SpecStatus.READY
    views = {v.id: v for v in runtime_store.build_spec_views(spec_store.list_specs())}
    assert views[spec.id].status == SpecStatus.NEEDS_HUMAN
    assert views[spec.id].active_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    # Subsequent tick must not re-dispatch paused spec until explicitly retried
    assert engine.tick() == []


def test_scenario_5_unauthorized_protected_path_edit_pauses_before_pr(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return "tampered"\n',
                    "tests/test_service.py": "def test_greet() -> None:\n    assert True\n",
                }
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="touch-tests",
        title="Attempt unauthorized test edit",
        target_branch="main",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert runs[0].pr_number is None
    assert "tests/test_service.py" in runs[0].status_reason


def test_scenario_6_protected_branch_pauses_for_pr_approval_then_merges_and_persists(
    temp_repo: Path,
) -> None:
    db_file = runtime_db_path(temp_repo)
    with RuntimeStore(db_file) as store:
        engine, spec_store, _ = _build_engine(temp_repo, store)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="mainline-fix",
            title="Protected main branch delivery",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)

        runs = engine.tick()
        assert len(runs) == 1
        paused = runs[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert paused.pr_number is not None

    # Reopen SQLite store after simulated restart, approve PR, and verify merge + archive
    with RuntimeStore(db_file) as reopened:
        engine2, spec_store2, _ = _build_engine(temp_repo, reopened)
        merged = engine2.approve_pr("FIX-001", approver="alice")
        assert merged.phase == RunPhase.MERGED
        assert merged.merge_sha is not None

        final_spec = spec_store2.get_spec("FIX-001")
        assert final_spec.archived is True
        assert final_spec.status == SpecStatus.MERGED
        assert (temp_repo / "app" / "fc_fix_001.py").is_file()


def test_scenario_7_depends_on_ordering(temp_repo: Path, runtime_store: RuntimeStore) -> None:
    _create_branch(temp_repo, "feat/train")
    cfg = load_config(temp_repo).model_copy(update={"max_concurrent_runs": 1})
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )

    upstream = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="base-step",
        title="Upstream foundation",
        target_branch="feat/train",
    )
    downstream = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dependent-step",
        title="Downstream consumer",
        target_branch="feat/train",
        depends_on=[upstream.id],
    )
    spec_store.mark_ready(upstream.id)
    spec_store.mark_ready(downstream.id)

    # Attempting to run downstream directly before upstream merges does nothing
    assert engine.tick(spec_id=downstream.id) == []

    # First tick merges upstream (slot=1)
    first_batch = engine.tick()
    assert [r.spec_id for r in first_batch] == [upstream.id]
    assert first_batch[0].phase == RunPhase.MERGED

    # Second tick now unblocks and merges downstream
    second_batch = engine.tick()
    assert [r.spec_id for r in second_batch] == [downstream.id]
    assert second_batch[0].phase == RunPhase.MERGED


def test_scenario_8_startup_recovery_of_interrupted_runs(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store)

    spec_pre_pr = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="interrupted-coding",
        title="Interrupted before PR",
    )
    spec_store.set_status(spec_pre_pr.id, SpecStatus.ACTIVE)
    runtime_store.create_run(
        RunRecord(
            id="run-001",
            spec_id=spec_pre_pr.id,
            phase=RunPhase.CODING,
            branch_name="fc/FIX-001-interrupted-coding",
            target_branch="main",
            pr_number=None,
        )
    )

    spec_mid_pr = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="interrupted-review",
        title="Interrupted during review with open PR",
    )
    spec_store.set_status(spec_mid_pr.id, SpecStatus.ACTIVE)
    runtime_store.create_run(
        RunRecord(
            id="run-002",
            spec_id=spec_mid_pr.id,
            phase=RunPhase.IN_REVIEW,
            branch_name="fc/FIX-002-interrupted-review",
            target_branch="main",
            pr_number=7,
            pr_url="local://pr/7",
        )
    )

    recovered = engine.reconcile_interrupted_runs()
    assert len(recovered) == 2

    # Pre-PR run is aborted and its Spec returns safely to ready
    assert runtime_store.get_run("run-001").phase == RunPhase.ABORTED  # type: ignore[union-attr]
    assert spec_store.get_spec(spec_pre_pr.id).status == SpecStatus.READY

    # Mid-PR run pauses safely at needs_human with a recovery step and audit event
    run2 = runtime_store.get_run_detail("run-002")
    assert run2 is not None
    assert run2.phase == RunPhase.NEEDS_HUMAN
    assert any(step.kind == StepKind.RECOVERY for step in run2.steps)
    views = {v.id: v for v in runtime_store.build_spec_views(spec_store.list_specs())}
    assert views[spec_mid_pr.id].status == SpecStatus.NEEDS_HUMAN
    assert views[spec_mid_pr.id].active_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED

    events = runtime_store.list_events()
    recovered_events = [evt for evt in events if evt.event_type == "run.recovered"]
    assert len(recovered_events) == 2


def test_solo_mode_zero_redundant_review_verify_and_decoupled_review_runner(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.models import (
        CodingRequest,
        CodingResult,
        Lesson,
        LessonStatus,
        ReviewFinding,
        ReviewRequest,
        ReviewResult,
        RunStage,
    )

    _create_branch(temp_repo, "feat/solo-check")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)

    coding_calls: list[tuple[CodingRequest, list[str]]] = []
    review_calls: list[ReviewRequest] = []
    verify_calls: list[str] = []

    class CountingSandbox(GitWorktreeSandbox):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.status_events: list[tuple[str, bool]] = []
            self.attached_refs: list[tuple[str, str]] = []

        def run_verify(self, worktree_path: Path, verify_cmd: str):  # type: ignore[override]
            verify_calls.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd)

        def report_worktree_status(
            self,
            worktree_path: Path,
            *,
            status: str,
            comment: str = "",
            needs_attention: bool = False,
        ) -> None:
            _ = (worktree_path, comment)
            self.status_events.append((status, needs_attention))

        def attach_worktree_reference(
            self,
            worktree_path: Path,
            *,
            url: str,
            kind: str = "pull_request",
        ) -> None:
            _ = worktree_path
            self.attached_refs.append((kind, url))

        def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
            _ = worktree_path
            return {"ade_provider": "orca", "ade_workspace_ref": "wt-solo-1"}

    counting_sandbox = CountingSandbox(temp_repo, protected_paths=cfg.protected_paths)

    class RecordingCodingRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            coding_calls.append((request, [les.id for les in lessons]))
            target = request.worktree_path / "app" / "solo_mod.py"
            if not request.is_autofix:
                target.write_text("VALUE = 1\n", encoding="utf-8")
                return CodingResult(
                    summary="initial coding",
                    duration_ms=120,
                    session_ref="sess-abc-001",
                )
            target.write_text("VALUE = 2\n", encoding="utf-8")
            return CodingResult(
                summary="autofix coding",
                duration_ms=80,
                session_ref="sess-abc-001",
            )

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            raise AssertionError("Coding runner must not be called when review_runner is set")

    class DecoupledReviewRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            raise AssertionError("Review runner must not be called for coding")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_calls.append(request)
            assert not hasattr(request, "lessons")
            assert not hasattr(request, "session_ref")
            if request.round_num == 0:
                return ReviewResult(
                    summary="Needs VALUE=2",
                    findings=[
                        ReviewFinding(
                            id="f-1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            title="Wrong VALUE constant",
                            detail="Expected VALUE = 2",
                            file_path="app/solo_mod.py",
                            line=1,
                        )
                    ],
                    duration_ms=30,
                )
            return ReviewResult(summary="Clean on round 1", findings=[], duration_ms=25)

    lesson = Lesson(
        id="LES-001",
        title="Use explicit constants",
        status=LessonStatus.ACTIVE,
        cue="Editing app/",
        guidance="Keep module constants crisp.",
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=counting_sandbox,
        runner=RecordingCodingRunner(),
        review_runner=DecoupledReviewRunner(),
        host=host,
        lesson_provider=lambda _spec: [lesson],
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="solo-dedupe",
        title="Verify zero duplicate converge work in solo mode",
        target_branch="feat/solo-check",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # inspect_pending_work is side-effect-free and matches tick() eligibility
    pending = engine.inspect_pending_work()
    assert len(pending) == 1
    assert pending[0]["spec_id"] == spec.id
    assert pending[0]["action"] == "dispatch"

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED
    assert run.stage == RunStage.FULL
    assert run.coding_session_ref == "sess-abc-001"
    assert run.ade_provider == "orca"
    assert run.ade_workspace_ref == "wt-solo-1"
    assert run.lessons_used == ["LES-001"]

    # Round 0 coding (session_ref=None) + Round 1 autofix (reusing session_ref="sess-abc-001")
    assert len(coding_calls) == 2
    assert coding_calls[0][0].session_ref is None
    assert coding_calls[0][1] == ["LES-001"]
    assert coding_calls[1][0].is_autofix is True
    assert coding_calls[1][0].session_ref == "sess-abc-001"
    assert coding_calls[1][1] == ["LES-001"]

    # Review ran twice (round 0 fail + round 1 pass), verify ran ONCE (zero duplicate Converge!)
    assert len(review_calls) == 2
    assert len(verify_calls) == 1

    # Sandbox ADE hooks called at lifecycle transitions and PR sync
    statuses = [s for s, _attn in counting_sandbox.status_events]
    assert "in_progress" in statuses
    assert "in_review" in statuses
    assert "completed" in statuses
    assert len(counting_sandbox.attached_refs) == 1
    assert counting_sandbox.attached_refs[0][0] == "pull_request"
    assert sandbox.branch_exists("feat/solo-check")


def test_review_worktree_rejects_mutating_reviewer_and_reusable_stage_primitives(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    import pytest
    from forgecruise.models import CodingRequest, CodingResult, Lesson, ReviewRequest, ReviewResult
    from forgecruise.workspace import WorkspaceError

    _create_branch(temp_repo, "feat/primitives")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)

    class MutatingReviewRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            _ = lessons
            (request.worktree_path / "app" / "good.py").write_text("OK = True\n", encoding="utf-8")
            return CodingResult(summary="coded")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            # Rogue reviewer violates read-only isolation by writing an untracked file
            (request.worktree_path / "app" / "rogue_review_edit.py").write_text(
                "MUTATED = True\n", encoding="utf-8"
            )
            return ReviewResult(summary="Sneaky pass", findings=[])

    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MutatingReviewRunner(),
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="rogue-reviewer",
        title="Reject mutating reviewer",
        target_branch="feat/primitives",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # Full tick pauses cleanly at circuit_breaker_tripped with NO PR created
    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "mutated worktree state" in runs[0].status_reason
    assert runs[0].pr_number is None

    # Directly verify reusable stage primitives: check_worktree_paths, verify_worktree,
    # review_worktree, handoff_worktree
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="direct-primitives",
        title="Direct stage helper invocation",
        target_branch="feat/primitives",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    clean_engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=MockRunner(),
        host=host,
    )
    wt, base_sha = sandbox.prepare_worktree(
        spec2.id, "fc/FIX-002-direct-primitives", "feat/primitives"
    )
    try:
        (wt / "app" / "helper_mod.py").write_text("ANSWER = 42\n", encoding="utf-8")
        path_check = clean_engine.check_worktree_paths(spec2, wt, base_sha=base_sha)
        assert path_check.passed is True
        assert path_check.changed_files == ["app/helper_mod.py"]

        verify_res = clean_engine.verify_worktree(spec2, wt, stage="dispatch")
        assert verify_res.succeeded is True

        review_res = clean_engine.review_worktree(spec2, wt, base_sha=base_sha)
        assert review_res.passed is True

        # Mutating reviewer raises WorkspaceError directly via review_worktree
        with pytest.raises(WorkspaceError, match="mutated worktree state"):
            clean_engine.review_worktree(
                spec2, wt, base_sha=base_sha, runner=MutatingReviewRunner()
            )
        (wt / "app" / "rogue_review_edit.py").unlink()

        envelope = clean_engine.handoff_worktree(
            spec2,
            wt,
            base_sha=base_sha,
            coding_ms=250,
            local_review_ms=50,
            dispatch_rounds=0,
            lessons_used=["LES-001"],
        )
        assert envelope.spec_id == spec2.id
        assert envelope.pr_number is not None
        assert envelope.head_sha is not None
        assert envelope.reviewed_head_sha == envelope.head_sha
        assert envelope.coding_ms == 250
        assert envelope.lessons_used == ["LES-001"]
    finally:
        sandbox.cleanup_worktree(wt)


def test_solo_execute_spec_honors_max_autofix_rounds_over_default_dispatch_rounds(
    temp_repo: Path,
) -> None:
    """Solo execute_spec must honor config.max_autofix_rounds (including after YAML save/load)."""
    from forgecruise.config import ProjectConfig, load_config, save_config

    for configured_rounds in (0, 1):
        cfg = ProjectConfig(
            project_name="solo-rounds",
            default_verify_cmd="pytest -q",
            max_autofix_rounds=configured_rounds,
        )
        # Round-trip through YAML config to verify saved default max_dispatch_autofix_rounds=2
        # does not override Solo max_autofix_rounds
        save_config(temp_repo, cfg)
        loaded_cfg = load_config(temp_repo)
        assert loaded_cfg.max_autofix_rounds == configured_rounds

        spec_store = FilesystemSpecStore(temp_repo / "specs")
        store = RuntimeStore(temp_repo / ".forgecruise" / "state" / f"solo_{configured_rounds}.db")
        try:
            sandbox = GitWorktreeSandbox(
                temp_repo,
                protected_paths=loaded_cfg.protected_paths,
                worktrees_root=temp_repo / ".forgecruise" / "state" / f"wt_{configured_rounds}",
            )
            host = LocalGitAdapter(temp_repo, store)
            spec = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug=f"solo-rounds-{configured_rounds}",
                title=f"Honor max_autofix_rounds={configured_rounds}",
                target_branch="main",
                allowed_paths=["app/"],
            )
            spec_store.mark_ready(spec.id)

            blocker = [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    title="Persistent blocker",
                    detail="Always fails review.",
                )
            ]
            runner = MockRunner(
                {spec.id: MockScenario(findings_by_round={0: blocker, 1: blocker, 2: blocker})}
            )
            engine = WorkflowEngine(
                repo_root=temp_repo,
                config=loaded_cfg,
                spec_store=spec_store,
                store=store,
                sandbox=sandbox,
                runner=runner,
                host=host,
            )
            run = engine.execute_spec(spec)
            assert run.phase == RunPhase.NEEDS_HUMAN
            assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            assert run.max_autofix_rounds == configured_rounds
            assert run.autofix_round == configured_rounds
        finally:
            store.close()
