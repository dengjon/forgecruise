"""End-to-end integration tests across all 8 Stage 2 workflow lifecycle scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import ReviewPolicyConfig, load_config, runtime_db_path, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CodingRequest,
    CodingResult,
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
)
from forgecruise.runners.codex import RunnerExecutionError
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
    bug_a = MockFindingSpec(
        severity=FindingSeverity.MAJOR,
        title="Unresolved race condition",
        detail="Still missing lock around shared state.",
        file_path="app/fc_fix_001.py",
        line=1,
    )
    bug_b = MockFindingSpec(
        severity=FindingSeverity.MAJOR,
        title="Missing retry bound",
        detail="Loop lacks upper retry limit.",
        file_path="app/fc_fix_001.py",
        line=2,
    )
    bug_c = MockFindingSpec(
        severity=FindingSeverity.MAJOR,
        title="Unclosed file handle",
        detail="Use context manager.",
        file_path="app/fc_fix_001.py",
        line=3,
    )
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: [bug_a, bug_b, bug_c],
                    1: [bug_a, bug_b],
                    2: [bug_a],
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


def test_frozen_delta_downgrades_out_of_scope_finding_and_converges_cleanly(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/delta-converge")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/a.py": "def calc() -> int:\n    return 1\n",
                    "app/b.py": "def helper() -> str:\n    return 'ok'\n",
                },
                autofix_files_by_round={
                    1: {"app/a.py": "def calc() -> int:\n    return 2\n"},
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/a.py",
                            line=2,
                            title="Wrong constant returned in calc()",
                            detail="Should return 2.",
                            evidence_trace="app/a.py:2 -> calc() -> returns 1 instead of 2",
                        )
                    ],
                    1: [
                        # Reviewer tries to move goalposts on untouched app/b.py
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/b.py",
                            line=1,
                            title="New speculative gripe on untouched file",
                            detail="Not in ledger and not modified by autofix delta.",
                        )
                    ],
                },
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="delta-converge",
        title="Converge despite out-of-scope reviewer finding",
        target_branch="feat/delta-converge",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 1

    # Round 0 ran FULL, Round 1 ran DELTA_VERIFY with exact delta_changed_files
    assert len(runner.review_calls) == 2
    assert runner.review_calls[0].review_mode == ReviewMode.FULL
    assert runner.review_calls[1].review_mode == ReviewMode.DELTA_VERIFY
    assert runner.review_calls[1].delta_changed_files == ["app/a.py"]
    assert len(runner.review_calls[1].prior_findings) == 1

    # Audit trail persisted in SQLite preserves original_severity and disposition
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    r1_findings = [f for f in detail.findings if f.round_num == 1]
    assert len(r1_findings) == 1
    assert r1_findings[0].severity == FindingSeverity.MINOR
    assert r1_findings[0].original_severity == FindingSeverity.MAJOR
    assert r1_findings[0].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE


def test_stagnant_or_oscillating_findings_trip_circuit_breaker_early(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/early-stop")
    persistent = [
        MockFindingSpec(
            severity=FindingSeverity.MAJOR,
            file_path="app/fc_fix_001.py",
            line=1,
            title="Unresolved race condition",
            detail="Still missing lock.",
        )
    ]
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: persistent,
                    1: persistent,
                    2: persistent,
                }
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stagnant-loop",
        title="Early circuit breaker on stagnant review loop",
        target_branch="feat/early-stop",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    # Trips immediately after round 1 without wasting autofix round 2
    assert runs[0].autofix_round == 1
    assert "Convergence guard tripped" in runs[0].status_reason
    assert len(runner.review_calls) == 2


def test_readonly_snapshot_guard_trips_circuit_breaker_on_mutating_reviewer(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/readonly-guard")

    class RogueReviewRunner(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            (request.worktree_path / "app" / "rogue.py").write_text("X = 1\n", encoding="utf-8")
            return ReviewResult(summary="Looks fine", findings=[])

    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, RogueReviewRunner())
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="rogue-reviewer",
        title="Catch worktree mutation during review",
        target_branch="feat/readonly-guard",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "mutated read-only worktree" in runs[0].status_reason


def test_promotion_review_uses_frozen_delta_scope_and_converges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/promo-delta")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/part_a.py": "A = 1\n",
                    "app/part_b.py": "B = 2\n",
                }
            ),
            "PROMOTE-001": MockScenario(
                autofix_files_by_round={1: {"app/part_a.py": "A = 10\n"}},
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/part_a.py",
                            line=1,
                            title="A must be >= 10",
                            detail="Increase A.",
                        )
                    ],
                    1: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/part_b.py",
                            line=1,
                            title="Out-of-scope promotion gripe on untouched part_b",
                            detail="Should be downgraded by frozen-delta guard.",
                        )
                    ],
                },
            ),
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner)

    member = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="promo-member",
        title="Member change on integration branch",
        target_branch="feat/promo-delta",
        allowed_paths=["app/part_a.py", "app/part_b.py"],
    )
    spec_store.mark_ready(member.id)
    assert engine.tick()[0].phase == RunPhase.MERGED

    promo = spec_store.create_promotion_spec(
        promote_from="feat/promo-delta",
        target_branch="main",
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick(spec_id=promo.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert runs[0].autofix_round == 1

    promo_reviews = [call for call in runner.review_calls if call.spec.id == promo.id]
    assert len(promo_reviews) == 2
    assert promo_reviews[0].review_mode == ReviewMode.FULL
    assert promo_reviews[1].review_mode == ReviewMode.DELTA_VERIFY
    assert promo_reviews[1].delta_changed_files == ["app/part_a.py"]

    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    r1_findings = [f for f in detail.findings if f.round_num == 1]
    assert len(r1_findings) == 1
    assert r1_findings[0].severity == FindingSeverity.MINOR
    assert r1_findings[0].original_severity == FindingSeverity.MAJOR
    assert r1_findings[0].disposition == FindingDisposition.DOWNGRADED_OUT_OF_SCOPE


def test_skeptic_verifier_refutes_false_positive_merges_cleanly_and_records_telemetry(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/skeptic-clean")
    cfg = load_config(temp_repo).model_copy(
        update={
            "review_policy": ReviewPolicyConfig(skeptic_verifier_mode="blocking_only"),
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/parser.py": "def parse(raw: str) -> str:\n    return raw.strip()\n"
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/parser.py",
                            line=2,
                            title="False positive crash on None",
                            detail="Claims raw may be None even though caller enforces str.",
                        )
                    ]
                },
                verifier_verdicts_by_round={
                    0: [
                        FindingVerificationVerdict(
                            finding_id="run-001-r0-f1",
                            confirmed=False,
                            rationale="Signature and caller guarantee non-null str.",
                        )
                    ]
                },
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="skeptic-filter",
        title="Filter false positive blocking finding before autofix",
        target_branch="feat/skeptic-clean",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 0

    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.SKEPTIC_VERIFY,
    ]

    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    assert len(detail.findings) == 1
    assert detail.findings[0].severity == FindingSeverity.MINOR
    assert detail.findings[0].original_severity == FindingSeverity.MAJOR
    assert detail.findings[0].disposition == FindingDisposition.REFUTED_BY_VERIFIER

    events = runtime_store.list_events()
    skeptic_events = [evt for evt in events if evt.event_type == "review.skeptic_verified"]
    assert len(skeptic_events) == 1
    assert skeptic_events[0].payload["confirmed"] == 0
    assert skeptic_events[0].payload["refuted"] == 1

    telemetry = compute_telemetry(
        runtime_store.list_runs(), runtime_store.list_findings(runs[0].id)
    )
    assert telemetry.findings_refuted_count == 1
    assert telemetry.false_positive_filter_rate == 1.0
    assert telemetry.first_pass_review_rate == 1.0


def test_sharded_round0_surfaces_early_and_late_defects_then_converges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/sharded-r0")
    cfg = load_config(temp_repo).model_copy(
        update={
            "review_policy": ReviewPolicyConfig(
                shard_large_diffs=True,
                shard_diff_threshold_bytes=8192,
                max_review_shards=4,
                max_parallel_shards=2,
            )
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)

    early_body = "\n".join(f"EARLY_{i} = {i}" for i in range(600)) + "\n"
    late_body = "\n".join(f"LATE_{i} = {i}" for i in range(600)) + "\n"
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/early_mod/a.py": early_body,
                    "app/late_mod/z.py": late_body,
                },
                autofix_files_by_round={
                    1: {
                        "app/early_mod/a.py": early_body + "FIXED_EARLY = True\n",
                        "app/late_mod/z.py": late_body + "FIXED_LATE = True\n",
                    }
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/early_mod/a.py",
                            line=1,
                            title="Bug in early module",
                            detail="Fix early module.",
                        ),
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/late_mod/z.py",
                            line=1,
                            title="Bug in late module",
                            detail="Fix late module.",
                        ),
                    ],
                    1: [],
                },
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sharded-large-diff",
        title="Catch defects across early and late files in Round 0",
        target_branch="feat/sharded-r0",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 1

    r0_calls = [c for c in runner.review_calls if c.round_num == 0]
    r1_calls = [c for c in runner.review_calls if c.round_num == 1]
    assert len(r0_calls) == 2
    assert all(c.review_mode == ReviewMode.SHARD for c in r0_calls)
    assert len(r1_calls) == 1
    assert r1_calls[0].review_mode == ReviewMode.DELTA_VERIFY

    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    r0_files = {f.file_path for f in detail.findings if f.round_num == 0}
    assert r0_files == {"app/early_mod/a.py", "app/late_mod/z.py"}


def test_coding_timeout_with_progress_continues_accumulates_ms_and_merges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/timeout-progress")
    cfg = load_config(temp_repo).model_copy(
        update={"coding_timeout_sec": 1800, "max_coding_continuations": 2}
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/feature.py": "def value() -> int:\n    return 42\n"},
                coding_duration_ms=75,
                coding_timeouts_before_success=1,
                coding_timeout_writes_progress=True,
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="timeout-with-progress",
        title="Continue after coding timeout with worktree progress",
        target_branch="feat/timeout-progress",
        allowed_paths=["app/"],
        coding_timeout_sec=1200,
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED
    # Attempt 0 (timed out, 75ms) + Attempt 1 (succeeded, 75ms)
    assert run.coding_ms == 150
    assert len(runner.coding_calls) == 2

    req0, _ = runner.coding_calls[0]
    req1, _ = runner.coding_calls[1]
    assert req0.timeout_sec == 1200
    assert req0.continuation_attempt == 0
    assert req0.continuation_context == ""
    assert req1.timeout_sec == 1200
    assert req1.continuation_attempt == 1
    assert "app/feature.py" in req1.continuation_context

    cont_events = [
        ev
        for ev in runtime_store.list_events(since_id=0)
        if ev.event_type == "run.coding_continuation"
    ]
    assert len(cont_events) == 1
    assert cont_events[0].payload["continuation_attempt"] == 1
    assert cont_events[0].payload["max_continuations"] == 2
    assert cont_events[0].payload["timeout_sec"] == 1200
    assert cont_events[0].payload["changed_files_count"] == 1


def test_coding_timeout_zero_progress_stalls_immediately_to_gate3(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/timeout-stalled")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                coding_duration_ms=60,
                coding_timeouts_before_success=2,
                coding_timeout_writes_progress=False,
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="timeout-stalled",
        title="Stalled agent must fail fast without continuation",
        target_branch="feat/timeout-stalled",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "stalled" in run.status_reason.lower()
    assert run.coding_ms == 60
    assert len(runner.coding_calls) == 1
    assert not any(
        ev.event_type == "run.coding_continuation" for ev in runtime_store.list_events(since_id=0)
    )


def test_coding_timeout_after_boundary_violation_triggers_gate2_without_continuation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/timeout-boundary")
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                coding_duration_ms=55,
                coding_timeouts_before_success=2,
                coding_timeout_violates_boundary_path="tests/unauthorized.py",
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="timeout-boundary",
        title="Boundary violation on timed-out turn halts at Gate 2",
        target_branch="feat/timeout-boundary",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert "tests/unauthorized.py" in run.status_reason
    assert len(runner.coding_calls) == 1
    assert not any(
        ev.event_type == "run.coding_continuation" for ev in runtime_store.list_events(since_id=0)
    )


def test_coding_timeout_budget_exhausted_and_zero_continuations_pause_cleanly(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/timeout-exhausted")
    cfg = load_config(temp_repo).model_copy(update={"max_coding_continuations": 1})
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/slow.py": "X = 1\n"},
                coding_duration_ms=50,
                coding_timeouts_before_success=5,
                coding_timeout_writes_progress=True,
            ),
            "FIX-002": MockScenario(
                initial_files={"app/no_cont.py": "Y = 2\n"},
                coding_duration_ms=50,
                coding_timeouts_before_success=2,
                coding_timeout_writes_progress=True,
            ),
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="budget-exhausted",
        title="Exhaust continuation budget",
        target_branch="feat/timeout-exhausted",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec1.id)

    runs1 = engine.tick(spec_id=spec1.id)
    assert len(runs1) == 1
    assert runs1[0].phase == RunPhase.NEEDS_HUMAN
    assert runs1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "2 attempt(s)" in runs1[0].status_reason
    assert "1 changed file(s) preserved" in runs1[0].status_reason
    assert runs1[0].coding_ms == 100
    assert len([c for c in runner.coding_calls if c[0].spec.id == "FIX-001"]) == 2

    # Per-Spec override max_coding_continuations=0 restores single-turn fail-fast
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="zero-continuations",
        title="Disable continuation via per-Spec override",
        target_branch="feat/timeout-exhausted",
        allowed_paths=["app/"],
        max_coding_continuations=0,
    )
    spec_store.mark_ready(spec2.id)

    runs2 = engine.tick(spec_id=spec2.id)
    assert len(runs2) == 1
    assert runs2[0].phase == RunPhase.NEEDS_HUMAN
    assert runs2[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "1 attempt(s)" in runs2[0].status_reason
    assert len([c for c in runner.coding_calls if c[0].spec.id == "FIX-002"]) == 1


def test_autofix_timeout_with_progress_continues_accumulates_autofix_ms_and_merges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/autofix-timeout")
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
                            file_path="app/calc.py",
                            line=2,
                            title="Wrong operator",
                            detail="Should add, not subtract.",
                        )
                    ],
                    1: [],
                },
                coding_duration_ms=80,
                autofix_timeouts_by_round={1: 1},
                coding_timeout_writes_progress=True,
            )
        }
    )
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="autofix-timeout-progress",
        title="Auto-fix timeout with progress continues and merges",
        target_branch="feat/autofix-timeout",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED
    assert run.autofix_round == 1
    assert run.coding_ms == 80
    # Auto-fix attempt 0 (timed out, 80ms) + attempt 1 (succeeded, 80ms)
    assert run.autofix_ms == 160
    autofix_calls = [req for req, _ in runner.coding_calls if req.is_autofix]
    assert [req.continuation_attempt for req in autofix_calls] == [0, 1]
    assert "app/calc.py" in autofix_calls[1].continuation_context


def test_non_timeout_coding_error_does_not_continue(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/non-timeout-error")

    class _ExplodingRunner(MockRunner):
        def run_coding(self, request, lessons):  # type: ignore[override]
            self.coding_calls.append((request, list(lessons)))
            target = request.worktree_path / "app/partial.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("X = 1\n", encoding="utf-8")
            raise RunnerExecutionError("missing API credentials")

    runner = _ExplodingRunner()
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="non-timeout-error",
        title="Non-timeout error never continues",
        target_branch="feat/non-timeout-error",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "missing API credentials" in runs[0].status_reason
    assert len(runner.coding_calls) == 1
    assert not any(
        ev.event_type == "run.coding_continuation" for ev in runtime_store.list_events(since_id=0)
    )


def test_per_spec_review_timeout_propagates_across_all_review_modes_with_strict_isolation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/review-timeout-prop")
    cfg = load_config(temp_repo).model_copy(
        update={
            "review_timeout_sec": 600,
            "review_policy": ReviewPolicyConfig(
                shard_large_diffs=True,
                shard_diff_threshold_bytes=8192,
                max_review_shards=4,
                max_parallel_shards=2,
                skeptic_verifier_mode="blocking_only",
            ),
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)

    big_a = "\n".join(f"VAL_A_{i} = 'payload_a_{i:04d}'" for i in range(240)) + "\n"
    big_b = "\n".join(f"VAL_B_{i} = 'payload_b_{i:04d}'" for i in range(240)) + "\n"
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/mod_a/a.py": big_a, "app/mod_b/b.py": big_b},
                autofix_files_by_round={1: {"app/mod_a/a.py": big_a + "FIXED = True\n"}},
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/mod_a/a.py",
                            line=1,
                            title="Real issue in mod_a",
                            detail="Needs fix.",
                        )
                    ],
                    1: [],
                },
            ),
            "FIX-002": MockScenario(
                initial_files={"app/small.py": "X = 1\n"},
                findings_by_round={0: []},
            ),
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    # Spec 1 exercises SHARD + SKEPTIC_VERIFY (round 0) and DELTA_VERIFY (round 1) with override
    spec1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="review-timeout-sharded",
        title="Propagate per-spec review timeout across SHARD, SKEPTIC_VERIFY, DELTA_VERIFY",
        target_branch="feat/review-timeout-prop",
        allowed_paths=["app/"],
        review_timeout_sec=1350,
    )
    spec_store.mark_ready(spec1.id)
    runs1 = engine.tick(spec_id=spec1.id)
    assert len(runs1) == 1
    assert runs1[0].phase == RunPhase.MERGED

    spec1_calls = [c for c in runner.review_calls if c.spec.id == "FIX-001"]
    modes_seen = {c.review_mode for c in spec1_calls}
    assert {ReviewMode.SHARD, ReviewMode.SKEPTIC_VERIFY, ReviewMode.DELTA_VERIFY} <= modes_seen
    assert all(c.timeout_sec == 1350 for c in spec1_calls)

    # Spec 2 exercises FULL review falling back to config.review_timeout_sec (600)
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="review-timeout-full",
        title="Propagate config review timeout into FULL review",
        target_branch="feat/review-timeout-prop",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    runs2 = engine.tick(spec_id=spec2.id)
    assert len(runs2) == 1
    assert runs2[0].phase == RunPhase.MERGED

    spec2_calls = [c for c in runner.review_calls if c.spec.id == "FIX-002"]
    assert len(spec2_calls) == 1
    assert spec2_calls[0].review_mode == ReviewMode.FULL
    assert spec2_calls[0].timeout_sec == 600

    # Strict Epistemic Isolation invariant across every captured ReviewRequest
    for req in runner.review_calls:
        assert not hasattr(req, "lessons")
        assert not hasattr(req, "session_ref")


def test_remote_ci_failure_with_passing_local_verify_forwards_logs_to_autofix_and_step(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/remote-ci-logs")

    class _RemoteCIFailOnceHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.pr_views = 0
            self.log_calls: list[tuple[int, str]] = []

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            self.pr_views += 1
            if self.pr_views == 1:
                return pr.model_copy(
                    update={
                        "checks_status": CheckStatus.FAILED,
                        "checks_summary": (
                            "Failed checks: Backend, Web Console & Repository Hygiene"
                        ),
                    }
                )
            return pr.model_copy(
                update={
                    "checks_status": CheckStatus.PASSED,
                    "checks_summary": "1 check(s) green",
                }
            )

        def get_failed_checks_log(
            self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
        ) -> str:
            _ = max_bytes
            self.log_calls.append((pr_number, head_sha))
            return (
                "[GitHub Actions run 4242 failed log]\n"
                "FAILED tests/test_ci.py::test_git_256 - exit status 128\n"
                "##[error]Process completed with exit code 1."
            )

    cfg = load_config(temp_repo).model_copy(
        update={"default_verify_cmd": "python3 -c \"print('137 passed in 1.23s')\""}
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _RemoteCIFailOnceHost(temp_repo, runtime_store)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/feature.py": "VAL = 1\n"},
                autofix_files_by_round={1: {"app/feature.py": "VAL = 2\n"}},
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="remote-ci-surface",
        title="Surface remote CI failure logs even when local verify passes",
        target_branch="feat/remote-ci-logs",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 1
    assert len(host.log_calls) == 1

    # Verify step 0 excerpt carries remote CI failure details instead of passing local stdout
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    failed_verify_steps = [
        s for s in detail.steps if s.kind == StepKind.VERIFY and s.status == StepStatus.FAILED
    ]
    assert len(failed_verify_steps) == 1
    excerpt = failed_verify_steps[0].output_excerpt
    assert "[Remote CI checks failed" in excerpt
    assert "Failed checks: Backend, Web Console & Repository Hygiene" in excerpt
    assert "FAILED tests/test_ci.py::test_git_256" in excerpt
    assert "137 passed" not in excerpt

    # Auto-Fix round 1 received remote CI failure summary + log in verify_failure_output
    autofix_reqs = [req for req, _ in runner.coding_calls if req.is_autofix]
    assert len(autofix_reqs) == 1
    assert "[Remote CI checks failed" in autofix_reqs[0].verify_failure_output
    assert "FAILED tests/test_ci.py::test_git_256" in autofix_reqs[0].verify_failure_output
    assert "137 passed" not in autofix_reqs[0].verify_failure_output


def test_verify_autofix_zero_worktree_changes_trips_gate3_immediately(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/verify-zero-diff")

    class _NoOpVerifyAutofixRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.is_autofix:
                self.coding_calls.append((request, list(lessons)))
                return CodingResult(
                    summary="No changes made during autofix",
                    output_log="Could not reproduce locally",
                    duration_ms=25,
                )
            return super().run_coding(request, lessons)

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_autofix_rounds": 3,
            "default_verify_cmd": "python3 -c \"import sys; print('FAILED test_a'); sys.exit(1)\"",
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = _NoOpVerifyAutofixRunner(
        {"FIX-001": MockScenario(initial_files={"app/mod.py": "X = 1\n"})}
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="zero-diff-autofix",
        title="Zero-diff verify autofix must trip Gate 3 immediately",
        target_branch="feat/verify-zero-diff",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert run.autofix_round == 1
    assert "zero worktree changes" in run.status_reason.lower()
    # Initial coding + 1 autofix only (never burned rounds 2 or 3)
    assert len(runner.coding_calls) == 2


def test_identical_repeated_verify_ci_failure_trips_gate3_early(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/verify-repeat-fp")

    class _AlwaysFailingRemoteCIHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.calls = 0

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            return pr.model_copy(
                update={
                    "checks_status": CheckStatus.FAILED,
                    "checks_summary": "Failed checks: verify",
                }
            )

        def get_failed_checks_log(
            self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
        ) -> str:
            _ = (pr_number, head_sha, max_bytes)
            self.calls += 1
            # Volatile timestamp, run ID, duration, and tmp path differ each round,
            # while the underlying failure is identical.
            return (
                f"[GitHub Actions run {5000 + self.calls} failed log]\n"
                f"2026-12-22T12:0{self.calls}:00.123456Z "
                f"FAILED tests/test_stable.py::test_invariant in {self.calls}.42s "
                f"(/tmp/pytest-of-ci/pytest-{self.calls}/test_invariant0)\n"
                "AssertionError: mismatch"
            )

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_autofix_rounds": 3,
            "default_verify_cmd": "python3 -c \"print('local ok')\"",
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _AlwaysFailingRemoteCIHost(temp_repo, runtime_store)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/mod.py": "V = 0\n"},
                autofix_files_by_round={
                    1: {"app/mod.py": "V = 1\n"},
                    2: {"app/mod.py": "V = 2\n"},
                    3: {"app/mod.py": "V = 3\n"},
                },
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="repeat-verify-fp",
        title="Repeated identical verify/CI failure trips Gate 3 early",
        target_branch="feat/verify-repeat-fp",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    # Trips at round 1 (after round 0 and round 1 produced identical failure fingerprint)
    assert run.autofix_round == 1
    assert "identical verification/ci failure repeated" in run.status_reason.lower()
    # Initial coding + 1 autofix round only (rounds 2 and 3 avoided)
    assert len(runner.coding_calls) == 2


def test_solo_mode_skips_duplicate_review_and_verify_when_profiles_match(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/solo-zero-dup")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="solo-fast-path",
        title="Zero duplicate review or verify on same commit in solo mode",
        target_branch="feat/solo-zero-dup",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert len(runner.review_calls) == 1
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    assert sum(1 for step in detail.steps if step.kind == StepKind.REVIEW) == 1
    assert sum(1 for step in detail.steps if step.kind == StepKind.VERIFY) == 1

    # Distinct converge_verify_cmd triggers authoritative Converge review & verify
    cfg_distinct = cfg.model_copy(
        update={
            "dispatch_verify_cmd": "python3 -c \"print('dispatch-fast')\"",
            "converge_verify_cmd": "pytest -q",
        }
    )
    runner2 = MockRunner()
    engine2 = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg_distinct,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner2,
        host=host,
    )
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="distinct-converge-verify",
        title="Run authoritative converge when verify profile differs",
        target_branch="feat/solo-zero-dup",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)

    runs2 = engine2.tick(spec_id=spec2.id)
    assert len(runs2) == 1
    assert runs2[0].phase == RunPhase.MERGED
    assert len(runner2.review_calls) == 2
    detail2 = runtime_store.get_run_detail(runs2[0].id)
    assert detail2 is not None
    assert sum(1 for step in detail2.steps if step.kind == StepKind.VERIFY) == 2


def test_poc_gate_refuted_finding_downgrades_and_merges_without_autofix(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.models import PocGateMode, PocProposal

    _create_branch(temp_repo, "feat/poc-refuted")
    cfg = load_config(temp_repo).model_copy(
        update={
            "prepend_worktree_pythonpath": True,
            "review_policy": ReviewPolicyConfig(
                skeptic_verifier_mode="off",
                poc_gate_mode=PocGateMode.BLOCKING_ONLY,
            ),
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/math_ops.py": "def safe_div(a: int, b: int) -> float:\n"
                    "    return 0.0 if b == 0 else a / b\n"
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            file_path="app/math_ops.py",
                            line=2,
                            title="Hallucinated ZeroDivisionError on b=0",
                            detail="Claims safe_div crashes when b is 0.",
                        )
                    ]
                },
                poc_proposals_by_round={
                    0: [
                        PocProposal(
                            finding_id="run-001-r0-f1",
                            repro_possible=True,
                            rel_test_path="tests/test_poc_safe_div.py",
                            test_code=(
                                "from app.math_ops import safe_div\n\n"
                                "def test_safe_div_zero():\n"
                                "    assert safe_div(10, 0) == 0.0\n"
                            ),
                            rationale="Verify behavior when b == 0.",
                        )
                    ]
                },
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="poc-refutes-false-positive",
        title="Refute false positive via passing PoC test",
        target_branch="feat/poc-refuted",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 0
    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.POC_GENERATION,
    ]

    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    assert len(detail.findings) == 1
    assert detail.findings[0].severity == FindingSeverity.MINOR
    assert detail.findings[0].original_severity == FindingSeverity.MAJOR
    assert detail.findings[0].disposition == FindingDisposition.REFUTED_BY_POC
    assert detail.findings[0].poc_status == "refuted"

    poc_events = [
        evt for evt in runtime_store.list_events() if evt.event_type == "review.poc_verified"
    ]
    assert len(poc_events) == 1
    assert poc_events[0].payload["refuted"] == 1
    assert poc_events[0].payload["confirmed"] == 0

    telemetry = compute_telemetry(
        runtime_store.list_runs(), runtime_store.list_findings(runs[0].id)
    )
    assert telemetry.findings_refuted_count == 1
    assert telemetry.first_pass_review_rate == 1.0


def test_poc_gate_confirmed_finding_injects_reproducer_into_autofix_and_converges(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.models import PocGateMode, PocProposal
    from forgecruise.runners.codex import build_coding_prompt

    _create_branch(temp_repo, "feat/poc-confirmed")
    cfg = load_config(temp_repo).model_copy(
        update={
            "prepend_worktree_pythonpath": True,
            "review_policy": ReviewPolicyConfig(
                skeptic_verifier_mode="off",
                poc_gate_mode=PocGateMode.BLOCKING_ONLY,
            ),
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)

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
                            category="correctness",
                            file_path="app/calc.py",
                            line=2,
                            title="add() subtracts instead of adding",
                            detail="Return a + b instead of a - b.",
                        )
                    ],
                    1: [],
                },
                poc_proposals_by_round={
                    0: [
                        PocProposal(
                            finding_id="run-001-r0-f1",
                            repro_possible=True,
                            rel_test_path="tests/test_poc_add.py",
                            test_code=(
                                "from app.calc import add\n\n"
                                "def test_add_repro():\n"
                                "    assert add(2, 3) == 5\n"
                            ),
                            rationale="Proves add(2, 3) returns -1 instead of 5.",
                        )
                    ]
                },
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="poc-confirmed-autofix",
        title="Confirm genuine bug via failing PoC and fix in Auto-Fix",
        target_branch="feat/poc-confirmed",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].autofix_round == 1

    # Confirmed finding persisted with poc_status and bounded excerpt
    detail = runtime_store.get_run_detail(runs[0].id)
    assert detail is not None
    r0_finding = detail.findings[0]
    assert r0_finding.disposition == FindingDisposition.CONFIRMED_BY_POC
    assert r0_finding.poc_status == "confirmed"
    assert "assert -1 == 5" in r0_finding.poc_test_excerpt

    # Auto-Fix CodingRequest received confirmed finding with PoC reproducer rendered in prompt
    autofix_calls = [req for req, _ in runner.coding_calls if req.is_autofix]
    assert len(autofix_calls) == 1
    assert autofix_calls[0].prior_findings[0].poc_status == "confirmed"
    rendered_prompt = build_coding_prompt(autofix_calls[0], [])
    assert "### Confirmed Failing PoC Reproducer" in rendered_prompt
    assert "tests/test_poc_add.py" in rendered_prompt
    assert "assert -1 == 5" in rendered_prompt

    # Ephemeral PoC test file was never leaked into the committed branch
    poc_events = [
        evt for evt in runtime_store.list_events() if evt.event_type == "review.poc_verified"
    ]
    assert len(poc_events) == 1
    assert poc_events[0].payload["confirmed"] == 1
    assert poc_events[0].payload["refuted"] == 0


def test_poc_gate_inconclusive_policy_keep_blocking_vs_downgrade(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.models import PocGateMode, PocInconclusivePolicy, PocProposal

    _create_branch(temp_repo, "feat/poc-inconclusive")
    spec_store = FilesystemSpecStore(
        specs_root_path(temp_repo, load_config(temp_repo)), repo_root=temp_repo
    )
    host = LocalGitAdapter(temp_repo, runtime_store)

    def _run_with_policy(
        spec_slug: str,
        spec_id_key: str,
        finding_id: str,
        policy_mode: PocInconclusivePolicy,
    ) -> RunRecord:
        cfg = load_config(temp_repo).model_copy(
            update={
                "max_autofix_rounds": 0,
                "max_dispatch_autofix_rounds": 0,
                "review_policy": ReviewPolicyConfig(
                    skeptic_verifier_mode="off",
                    poc_gate_mode=PocGateMode.BLOCKING_ONLY,
                    poc_inconclusive_policy=policy_mode,
                ),
            }
        )
        sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
        runner = MockRunner(
            {
                spec_id_key: MockScenario(
                    initial_files={"app/mod.py": "X = 1\n"},
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                category="correctness",
                                file_path="app/mod.py",
                                line=1,
                                title="Potential edge case",
                                detail="PoC has syntax error.",
                            )
                        ]
                    },
                    poc_proposals_by_round={
                        0: [
                            PocProposal(
                                finding_id=finding_id,
                                repro_possible=True,
                                rel_test_path="tests/test_poc_broken.py",
                                test_code="def test_broken(:\n    pass\n",
                                rationale="Broken syntax triggers inconclusive.",
                            )
                        ]
                    },
                )
            }
        )
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=runtime_store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=spec_slug,
            title=f"Inconclusive test ({policy_mode.value})",
            target_branch="feat/poc-inconclusive",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        return runs[0]

    # Default KEEP_BLOCKING: stays blocking -> Gate 3 with max_autofix_rounds=0
    run_keep = _run_with_policy(
        "inconclusive-keep",
        "FIX-001",
        "run-001-r0-f1",
        PocInconclusivePolicy.KEEP_BLOCKING,
    )
    assert run_keep.phase == RunPhase.NEEDS_HUMAN
    assert run_keep.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    detail_keep = runtime_store.get_run_detail(run_keep.id)
    assert detail_keep is not None
    assert detail_keep.findings[0].poc_status == "inconclusive"
    assert detail_keep.findings[0].severity == FindingSeverity.MAJOR

    # Strict DOWNGRADE: downgrades to minor -> merges cleanly in 0 autofix rounds
    run_down = _run_with_policy(
        "inconclusive-downgrade",
        "FIX-002",
        "run-002-r0-f1",
        PocInconclusivePolicy.DOWNGRADE,
    )
    assert run_down.phase == RunPhase.MERGED
    detail_down = runtime_store.get_run_detail(run_down.id)
    assert detail_down is not None
    assert detail_down.findings[0].poc_status == "inconclusive"
    assert detail_down.findings[0].severity == FindingSeverity.MINOR
    assert detail_down.findings[0].original_severity == FindingSeverity.MAJOR
