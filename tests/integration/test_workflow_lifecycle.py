"""End-to-end integration tests across all 8 Stage 2 workflow lifecycle scenarios."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import ReviewPolicyConfig, load_config, runtime_db_path, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.harness.telemetry import compute_telemetry
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    FindingVerificationVerdict,
    NeedsHumanGate,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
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


def test_solo_mode_skips_redundant_converge_review_and_verify(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/solo-fast")
    engine, spec_store, runner = _build_engine(temp_repo, runtime_store)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="solo-no-dup",
        title="Solo mode avoids duplicate review and verify passes",
        target_branch="feat/solo-fast",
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


def test_decoupled_runners_session_continuity_ade_hooks_and_stage_primitives(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.config import WorkerRole
    from forgecruise.models import (
        CodingRequest,
        CodingResult,
        Lesson,
        LessonStatus,
        ReviewFinding,
        RunStage,
    )
    from forgecruise.review import ReadOnlyReviewViolationError

    _create_branch(temp_repo, "feat/ade-hooks")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    host = LocalGitAdapter(temp_repo, runtime_store)

    status_events: list[tuple[str, bool]] = []
    attached_refs: list[tuple[str, str]] = []

    class TrackingSandbox(GitWorktreeSandbox):
        def report_worktree_status(
            self,
            worktree_path: Path,
            *,
            status: str,
            comment: str = "",
            needs_attention: bool = False,
        ) -> None:
            status_events.append((status, needs_attention))

        def attach_worktree_reference(
            self,
            worktree_path: Path,
            *,
            url: str,
            kind: str = "pull_request",
        ) -> None:
            attached_refs.append((kind, url))

        def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
            return {
                "ade_provider": "orca",
                "ade_workspace_ref": f"repo::{worktree_path.name}",
            }

    coding_sessions: list[str | None] = []
    review_calls_seen: list[ReviewRequest] = []

    class SessionCodingRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            coding_sessions.append(request.session_ref)
            target = request.worktree_path / "app" / "feature.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            if request.round_num == 0:
                target.write_text("VALUE = 1\n", encoding="utf-8")
                return CodingResult(summary="Initial coding", session_ref="sess-coding-1")
            target.write_text("VALUE = 2\n", encoding="utf-8")
            return CodingResult(summary="Fixed coding", session_ref="sess-coding-1")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            raise AssertionError("Primary coding runner must not be called for review")

    class DedicatedReviewRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            raise AssertionError("Dedicated review runner must not be called for coding")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_calls_seen.append(request)
            assert not hasattr(request, "session_ref")
            assert not hasattr(request, "lessons")
            if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                return ReviewResult(
                    summary="Confirmed blocker",
                    verdicts=[
                        FindingVerificationVerdict(
                            finding_id=item.id,
                            confirmed=True,
                            rationale="VALUE is indeed 1.",
                        )
                        for item in request.prior_findings
                    ],
                )
            if request.round_num == 0:
                return ReviewResult(
                    summary="Round 0 blocker",
                    findings=[
                        ReviewFinding(
                            id=f"{request.run_id}-r0-f1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            file_path="app/feature.py",
                            line=1,
                            title="VALUE should be 2",
                            detail="Update VALUE to 2.",
                        )
                    ],
                )
            return ReviewResult(summary="Review passed", findings=[])

    lesson = Lesson(
        id="LES-001",
        title="Always set VALUE=2",
        status=LessonStatus.ACTIVE,
        cue="feature value",
        guidance="Prefer VALUE=2.",
    )
    sandbox = TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=SessionCodingRunner(),
        review_runner=DedicatedReviewRunner(),
        host=host,
        lesson_provider=lambda _spec: [lesson],
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="session-hooks",
        title="Verify session continuity and ADE hooks",
        target_branch="feat/ade-hooks",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # inspect_pending_work is side-effect-free and sees ready work for dispatch/all
    pending_all = engine.inspect_pending_work(worker_role=WorkerRole.ALL)
    assert len(pending_all) == 1
    assert pending_all[0]["spec_id"] == spec.id
    assert pending_all[0]["action"] == "dispatch"
    assert runtime_store.list_runs() == []

    runs = engine.tick(worker_role=WorkerRole.ALL)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED
    assert run.stage == RunStage.FULL
    assert run.coding_session_ref == "sess-coding-1"
    assert run.ade_provider == "orca"
    assert run.ade_workspace_ref is not None and run.ade_workspace_ref.startswith("repo::")
    assert coding_sessions == [None, "sess-coding-1"]
    # Round 0 review + Round 0 skeptic verify + Round 1 delta review
    assert len(review_calls_seen) == 3
    assert [c.review_mode for c in review_calls_seen] == [
        ReviewMode.FULL,
        ReviewMode.SKEPTIC_VERIFY,
        ReviewMode.DELTA_VERIFY,
    ]
    assert any(status == "in_progress" for status, _ in status_events)
    assert any(status == "in_review" for status, _ in status_events)
    assert any(status == "completed" for status, _ in status_events)
    assert len(attached_refs) == 1 and attached_refs[0][0] == "pull_request"

    # Reusable stage helpers on an external worktree + read-only worktree invariant
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="helper-check",
        title="Test reusable stage helpers",
        target_branch="feat/ade-hooks",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    wt_path, base_sha = sandbox.prepare_worktree(
        spec2.id, f"fc/{spec2.id}-{spec2.slug}", "feat/ade-hooks"
    )
    try:
        (wt_path / "app" / "helper.py").write_text("X = 1\n", encoding="utf-8")
        path_check = engine.check_worktree_paths(spec2, wt_path, base_sha=base_sha)
        assert path_check.passed is True
        assert "app/helper.py" in path_check.changed_files

        verify_res = engine.verify_worktree(spec2, wt_path, verify_cmd="python3 -c 'print(1)'")
        assert verify_res.succeeded is True

        sandbox.commit_all(wt_path, "fix: helper")
        clean_review = engine.review_worktree(
            spec2,
            wt_path,
            base_sha=base_sha,
            runner=MockRunner(),
            review_mode=ReviewMode.FULL,
        )
        assert clean_review.passed is True

        class MutatingReviewer:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                raise AssertionError("not used")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                (request.worktree_path / "app" / "helper.py").write_text("MUTATED\n")
                return ReviewResult(summary="mutated", findings=[])

        try:
            engine.review_worktree(spec2, wt_path, base_sha=base_sha, runner=MutatingReviewer())
        except ReadOnlyReviewViolationError:
            pass
        else:
            raise AssertionError("Expected ReadOnlyReviewViolationError")
    finally:
        sandbox.cleanup_worktree(wt_path)


def test_promotion_specs_routed_only_to_converge_and_skipped_on_dispatch_nodes(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.config import WorkerRole

    _create_branch(temp_repo, "feat/promo-routing")
    engine, spec_store, _ = _build_engine(temp_repo, runtime_store)

    member = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="member-one",
        title="Member task on integration branch",
        target_branch="feat/promo-routing",
        base_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(member.id)
    merged = engine.tick(worker_role=WorkerRole.ALL)
    assert len(merged) == 1 and merged[0].phase == RunPhase.MERGED

    promo = spec_store.create_promotion_spec(
        promote_from="feat/promo-routing",
        target_branch="main",
        depends_on=[member.id],
    )
    spec_store.mark_ready(promo.id)

    # Dispatch-only node MUST skip Promotion Spec
    assert engine.inspect_pending_work(worker_role=WorkerRole.DISPATCH) == []
    assert engine.tick(worker_role=WorkerRole.DISPATCH) == []

    # Converge node picks up Promotion Spec and runs through protected-branch Gate #4
    pending_conv = engine.inspect_pending_work(worker_role=WorkerRole.CONVERGE)
    assert len(pending_conv) == 1
    assert pending_conv[0]["spec_id"] == promo.id
    assert pending_conv[0]["action"] == "promotion"

    conv_runs = engine.tick(worker_role=WorkerRole.CONVERGE)
    assert len(conv_runs) == 1
    assert conv_runs[0].spec_id == promo.id
    assert conv_runs[0].phase == RunPhase.NEEDS_HUMAN
    assert conv_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
