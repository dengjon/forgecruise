"""Comprehensive unit & regression tests for FIX-006 durable final audit & scoped findings."""

from __future__ import annotations

import concurrent.futures
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    MergeFreshnessPolicy,
    ProjectConfig,
    ReviewPolicyConfig,
    load_config,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._review_ops import (
    compute_final_audit_policy_digest,
    persist_annotated_findings,
)
from forgecruise.engine.convergence import ConvergenceConfig
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    FinalAuditStatus,
    FindingDelta,
    FindingSeverity,
    HandoffStage,
    NeedsHumanGate,
    ReviewCompletionStatus,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    ReviewScopePolicy,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
)
from forgecruise.projections import open_readonly_runtime_store
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
)
from forgecruise.runners._protocol import RunnerExecutionError, build_review_prompt
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import (
    LATEST_SCHEMA_VERSION,
    FinalAuditClaimOutcome,
    RuntimeStore,
)
from forgecruise.workspace import GitWorktreeSandbox


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_branch(repo: Path, branch: str, base: str = "main") -> None:
    _git(repo, "branch", branch, base)


def _commit_on_branch(repo: Path, branch: str, files: dict[str, str], msg: str) -> str:
    cur = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    try:
        _git(repo, "checkout", branch)
        for rel, content in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        _git(repo, "add", *files.keys())
        _git(repo, "commit", "-m", msg)
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", cur)


def _make_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    cfg: ProjectConfig | None = None,
    runner: Any = None,
    review_runner: Any = None,
    converge_runner: Any = None,
    converge_review_runner: Any = None,
    host: Any = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, MockRunner, LocalGitAdapter]:
    eff_cfg = cfg or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, eff_cfg), repo_root=repo)
    sandbox = GitWorktreeSandbox(repo, protected_paths=eff_cfg.protected_paths)
    eff_host = host or LocalGitAdapter(repo, store)
    eff_runner = runner or MockRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=eff_cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=eff_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        converge_review_runner=converge_review_runner,
        host=eff_host,
    )
    return engine, spec_store, eff_runner, eff_host


def _seed_run(store: RuntimeStore, run_id: str = "run-001", spec_id: str = "FIX-001") -> RunRecord:
    return store.create_run(
        RunRecord(
            id=run_id,
            spec_id=spec_id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name=f"fc/{spec_id}-branch",
            target_branch="main",
        )
    )


# ---------------------------------------------------------------------------
# 1. SQLite v3 -> v4 Migration, mode=ro Resilience, & Scoped Finding Replacement
# ---------------------------------------------------------------------------


def test_sqlite_v3_to_v4_migration_preserves_verified_runs_and_ro_pre_migration_safety(
    tmp_path: Path,
) -> None:
    assert LATEST_SCHEMA_VERSION >= 4
    db_path = tmp_path / "v3_runtime.db"

    # Bootstrap a real DB, then downgrade to a genuine v3 database (drop v4 table + set v3)
    with RuntimeStore(db_path) as st:
        _seed_run(st, "run-001", "FIX-001")
        st.record_verification("run-001", "fp-v3-preserved")

    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("DROP TABLE run_review_audit_state")
        raw.execute("PRAGMA user_version = 3;")
        raw.commit()
    finally:
        raw.close()

    # 1a. Direct RuntimeStore(read_only=True) on pre-v4 DB executes zero writes & returns defaults
    with RuntimeStore(db_path, read_only=True) as ro:
        assert ro.schema_version() == 3
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        state = ro.get_review_audit_state("run-001")
        ro._conn.set_trace_callback(None)  # noqa: SLF001
        assert state.run_id == "run-001"
        assert state.final_audit_status == FinalAuditStatus.NOT_REQUIRED
        assert state.had_tier1_truncation is False
        assert state.reviewed_tree_oids == {}
        assert ro.verification_matches("run-001", "fp-v3-preserved") is True
        assert all(
            not any(
                kw in sql.upper() for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN")
            )
            for sql in executed_sql
        )

    # 1b. projections.open_readonly_runtime_store() still surfaces migration_required cleanly
    ro_res = open_readonly_runtime_store(db_path)
    assert ro_res.status == "migration_required"
    assert ro_res.store is None
    assert (
        ro_res.error is not None
        and "v3" in ro_res.error
        and f"v{LATEST_SCHEMA_VERSION}" in ro_res.error
    )

    # 1c. Read-write open migrates v3 -> latest idempotently while preserving v3 `verified_runs`
    with RuntimeStore(db_path) as migrated:
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION
        assert migrated.verification_matches("run-001", "fp-v3-preserved") is True
        # Re-running migration is idempotent
        migrated._migrate_schema()  # noqa: SLF001
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION

    # 1d. After migration, open_readonly_runtime_store() succeeds
    ro_ok = open_readonly_runtime_store(db_path)
    assert ro_ok.status == "ok" and ro_ok.store is not None
    ro_ok.store.close()


def test_transactional_scoped_finding_replacement_removes_stale_surplus_rows(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    engine, _spec_store, _runner, _host = _make_engine(temp_repo, runtime_store)
    _seed_run(runtime_store, "run-001", "FIX-001")

    def _f(idx: int, rnd: int, title: str, *, stage: str = "converge") -> ReviewFinding:
        return ReviewFinding(
            id=f"run-001-{stage}-r{rnd}-f{idx}",
            run_id="run-001",
            round_num=rnd,
            severity=FindingSeverity.MAJOR,
            category="correctness",
            file_path="app/a.py",
            line=idx,
            title=title,
            detail=f"detail {idx}",
        )

    # Round 0 persists 3 findings for `converge` and 1 for `dispatch_1` (underscore LIKE test)
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        0,
        [_f(1, 0, "Issue one"), _f(2, 0, "Issue two"), _f(3, 0, "Issue three")],
        stage="converge",
    )
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        0,
        [_f(1, 0, "Dispatch issue", stage="dispatch_1")],
        stage="dispatch_1",
    )
    assert len(runtime_store.list_findings("run-001", round_num=0)) == 4

    # Repeat Round 0 for `converge` with FEWER findings (3 -> 1): stale f2 & f3 MUST disappear
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        0,
        [_f(1, 0, "Issue one")],
        stage="converge",
    )
    r0_after = runtime_store.list_findings("run-001", round_num=0)
    assert {f.id for f in r0_after} == {"run-001-converge-r0-f1", "run-001-dispatch_1-r0-f1"}

    # Round 1 fixes everything (0 findings) -> replaces cleanly & updates Round 0 to FIXED in one tx
    persist_annotated_findings(engine.runtime, "run-001", 1, [], stage="converge")
    # Repeat Round 1 after adding 2 findings then clearing to 0 -> zero stale rows!
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        1,
        [_f(1, 1, "Temp A"), _f(2, 1, "Temp B")],
        stage="converge",
    )
    assert len(runtime_store.list_findings("run-001", round_num=1)) == 2
    persist_annotated_findings(engine.runtime, "run-001", 1, [], stage="converge")
    assert runtime_store.list_findings("run-001", round_num=1) == []

    # Verify LIKE wildcard `_` in `dispatch_1` did NOT match `dispatchX1`
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        0,
        [_f(1, 0, "Other stage issue", stage="dispatchX1")],
        stage="dispatchX1",
    )
    persist_annotated_findings(engine.runtime, "run-001", 0, [], stage="dispatch_1")
    remaining_ids = {f.id for f in runtime_store.list_findings("run-001", round_num=0)}
    assert "run-001-dispatchX1-r0-f1" in remaining_ids
    assert "run-001-dispatch_1-r0-f1" not in remaining_ids
    # Also verify delta update worked across rounds
    persist_annotated_findings(
        engine.runtime,
        "run-001",
        1,
        [_f(1, 1, "New round 1 note")],
        stage="converge",
    )
    r0_converge = next(
        f
        for f in runtime_store.list_findings("run-001", round_num=0)
        if f.id.endswith("-f1") and "-converge-" in f.id
    )
    assert r0_converge.delta == FindingDelta.FIXED


def test_claim_and_complete_final_audit_fencing_and_transitions(
    runtime_store: RuntimeStore,
) -> None:
    _seed_run(runtime_store, "run-001", "FIX-001")

    c1 = runtime_store.claim_final_audit(
        "run-001", head_sha="h1", base_sha="b1", policy_digest="p1"
    )
    assert c1.claimed is True
    assert c1.outcome == FinalAuditClaimOutcome.CLAIMED
    assert c1.revision == 1
    assert c1.state.final_audit_status == FinalAuditStatus.RUNNING

    # Second claim while RUNNING returns AMBIGUOUS_RUNNING (never relaunches blindly!)
    c_dup = runtime_store.claim_final_audit(
        "run-001", head_sha="h1", base_sha="b1", policy_digest="p1"
    )
    assert c_dup.claimed is False
    assert c_dup.outcome == FinalAuditClaimOutcome.AMBIGUOUS_RUNNING

    # Wrong revision / wrong head_sha completion is rejected
    assert (
        runtime_store.complete_final_audit(
            "run-001", status=FinalAuditStatus.COMPLETED, expected_revision=999
        )
        is None
    )
    assert (
        runtime_store.complete_final_audit(
            "run-001",
            status=FinalAuditStatus.COMPLETED,
            expected_revision=c1.revision,
            head_sha="wrong-head",
        )
        is None
    )

    # Matching revision completes cleanly
    done = runtime_store.complete_final_audit(
        "run-001",
        status=FinalAuditStatus.COMPLETED,
        expected_revision=c1.revision,
        head_sha="h1",
        base_sha="b1",
        policy_digest="p1",
    )
    assert done is not None
    assert done.final_audit_status == FinalAuditStatus.COMPLETED
    assert done.matches_certificate(head_sha="h1", base_sha="b1", policy_digest="p1") is True

    # Re-claiming on same (h1, b1, p1) returns ALREADY_COMPLETED_CURRENT
    c_same = runtime_store.claim_final_audit(
        "run-001", head_sha="h1", base_sha="b1", policy_digest="p1"
    )
    assert c_same.outcome == FinalAuditClaimOutcome.ALREADY_COMPLETED_CURRENT

    # Re-claiming on advanced head h2 returns ALREADY_COMPLETED_STALE and preserves h1!
    c_stale = runtime_store.claim_final_audit(
        "run-001", head_sha="h2", base_sha="b1", policy_digest="p1"
    )
    assert c_stale.outcome == FinalAuditClaimOutcome.ALREADY_COMPLETED_STALE
    assert c_stale.state.final_audit_head_sha == "h1"
    assert (
        c_stale.state.matches_certificate(head_sha="h2", base_sha="b1", policy_digest="p1") is False
    )


# ---------------------------------------------------------------------------
# 2. Trigger Matrix: Clean Round-0 Promotion, Truncation, Both, Opt-Out, Budgets, Incomplete
# ---------------------------------------------------------------------------


def test_trigger_matrix_clean_round0_promotion_and_integration_review_opt_out(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/clean-promo")
    _commit_on_branch(temp_repo, "feat/clean-promo", {"app/p.py": "P = 1\n"}, "feat: p")

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    # 2a. Clean Round-0 Promotion -> triggers exactly 1 FINAL_BLOCKER_AUDIT
    promo_on = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-clean-r0",
        target_branch="main",
        promote_from="feat/clean-promo",
        allowed_paths=["app/"],
        integration_review=True,
    )
    spec_store.mark_ready(promo_on.id)
    r_on = engine.tick(spec_id=promo_on.id)[0]
    assert r_on.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.FINAL_BLOCKER_AUDIT,
    ]
    assert runtime_store.get_review_audit_state(r_on.id).final_audit_status == (
        FinalAuditStatus.COMPLETED
    )

    # 2b. Explicit integration_review: false -> runs 0 reviews and 0 audits
    _commit_on_branch(temp_repo, "feat/clean-promo", {"app/p2.py": "P = 2\n"}, "feat: p2")
    runner.review_calls.clear()
    promo_off = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-opt-out",
        target_branch="main",
        promote_from="feat/clean-promo",
        allowed_paths=["app/"],
        integration_review=False,
    )
    spec_store.mark_ready(promo_off.id)
    r_off = engine.tick(spec_id=promo_off.id)[0]
    assert r_off.phase == RunPhase.MERGED
    assert runner.review_calls == []
    assert runtime_store.get_review_audit_state(r_off.id).final_audit_status == (
        FinalAuditStatus.NOT_REQUIRED
    )

    # 2b-ii. Policy knobs promotion_final_audit=False / final_audit_on_truncation=False & bounds
    with pytest.raises(ValueError):
        ReviewPolicyConfig(final_audit_max_subcalls=0)
    with pytest.raises(ValueError):
        ReviewPolicyConfig(final_audit_max_subcalls=13)

    _commit_on_branch(temp_repo, "feat/clean-promo", {"app/p3.py": "P = 3\n"}, "feat: p3")
    runner.review_calls.clear()
    cfg_no_promo_audit = cfg.model_copy(
        update={"review_policy": ReviewPolicyConfig(promotion_final_audit=False)}
    )
    engine2, spec_store2, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg_no_promo_audit, runner=runner
    )
    promo_no_audit = spec_store2.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-policy-off",
        target_branch="main",
        promote_from="feat/clean-promo",
        allowed_paths=["app/"],
        integration_review=True,
    )
    spec_store2.mark_ready(promo_no_audit.id)
    r_no_audit = engine2.tick(spec_id=promo_no_audit.id)[0]
    assert r_no_audit.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [ReviewMode.FULL]


def test_full_policy_clean_pass_with_truncation_and_opt_out_knob(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/full-trunc")
    big_file = "\n".join(f"F_{i:04d} = '{'f' * 70}'" for i in range(420)) + "\n"
    cfg_on = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "review_policy": ReviewPolicyConfig(
                scope_policy=ReviewScopePolicy.FULL,
                final_audit_on_truncation=True,
                skeptic_verifier_mode="off",
            ),
        }
    )

    def _truncated_full_handler(req: ReviewRequest) -> ReviewResult:
        if req.review_mode == ReviewMode.FULL:
            return ReviewResult(
                summary="Clean with reported truncation",
                findings=[],
                diff_coverage_ratio=0.6,
                tier1_coverage_ratio=0.6,
                truncated_bytes=4096,
                tier1_truncated_bytes=4096,
                truncated_files=list(req.changed_files),
            )
        return ReviewResult(summary="Final audit clean", findings=[])

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/full_big.py": big_file},
                review_handler=_truncated_full_handler,
            )
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg_on, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="full-policy-trunc",
        target_branch="feat/full-trunc",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED
    assert any(c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT for c in runner.review_calls)

    # Disabling final_audit_on_truncation suppresses audit on truncated normal Spec
    runner.review_calls.clear()
    cfg_off = cfg_on.model_copy(
        update={
            "review_policy": cfg_on.review_policy.model_copy(
                update={"final_audit_on_truncation": False}
            )
        }
    )
    runner2 = MockRunner(
        {
            "FIX-002": MockScenario(
                initial_files={"app/full_big2.py": big_file},
                review_handler=_truncated_full_handler,
            )
        }
    )
    engine2, spec_store2, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg_off, runner=runner2)
    spec2 = spec_store2.create_spec(
        kind=SpecKind.FIX,
        slug="full-policy-trunc-off",
        target_branch="feat/full-trunc",
        allowed_paths=["app/"],
    )
    spec_store2.mark_ready(spec2.id)
    run2 = engine2.tick(spec_id=spec2.id)[0]
    assert run2.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner2.review_calls] == [ReviewMode.FULL]


def test_trigger_matrix_round1_truncation_and_both_triggers_single_audit(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.models import CodeAnchor, LedgerResolutionVerdict

    _create_branch(temp_repo, "feat/trunc-r1")
    big_file = "\n".join(f"LINE_{i:04d} = '{'x' * 70}'" for i in range(420)) + "\n"

    # 2c. Round >= 1 converged normal Spec with prior Tier-1 truncation -> 1 audit
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "review_policy": ReviewPolicyConfig(
                scope_policy=ReviewScopePolicy.FROZEN_DELTA,
                final_audit_on_truncation=True,
                skeptic_verifier_mode="off",
            ),
        }
    )

    def _r0_trunc_handler(req: ReviewRequest) -> ReviewResult:
        if req.review_mode == ReviewMode.FULL:
            return ReviewResult(
                summary="Found 1 issue with truncation",
                findings=[
                    ReviewFinding(
                        id=f"{req.run_id}-r0-f1",
                        run_id=req.run_id,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path="app/big.py",
                        line=421,
                        title="VAL must be 1",
                        detail="Fix VAL.",
                    )
                ],
                diff_coverage_ratio=0.5,
                tier1_coverage_ratio=0.5,
                truncated_bytes=4096,
                tier1_truncated_bytes=4096,
                truncated_files=["app/big.py"],
            )
        if req.review_mode == ReviewMode.LEDGER_AUDIT:
            return ReviewResult(
                summary="Resolved",
                ledger_resolutions=[
                    LedgerResolutionVerdict(
                        finding_id=f.id,
                        status="resolved",
                        rationale="VAL fixed to 1",
                        anchors=[
                            CodeAnchor(
                                side="head",
                                file_path="app/big.py",
                                start_line=421,
                                end_line=421,
                                quote="VAL = 1",
                            )
                        ],
                    )
                    for f in req.prior_findings
                ],
            )
        return ReviewResult(summary="Clean", findings=[])

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/big.py": big_file + "VAL = 0\n"},
                autofix_files_by_round={1: {"app/big.py": big_file + "VAL = 1\n"}},
                review_handler=_r0_trunc_handler,
            )
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="trunc-r1",
        target_branch="feat/trunc-r1",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED
    # 1 logical FINAL_BLOCKER_AUDIT at Round 1
    r1_audits = [c for c in runner.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT]
    assert len(r1_audits) == 1
    assert {c.round_num for c in r1_audits} == {1}
    assert [
        c.review_mode
        for c in runner.review_calls
        if c.review_mode != ReviewMode.FINAL_BLOCKER_AUDIT
    ] == [ReviewMode.FULL, ReviewMode.LEDGER_AUDIT, ReviewMode.DELTA_ATTACK]
    audit_started = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "review.final_audit_started" and ev.run_id == run.id
    ]
    assert len(audit_started) == 1
    assert runtime_store.get_review_audit_state(run.id).had_tier1_truncation is True

    # 2d. BOTH triggers (Promotion + prior Tier-1 truncation) STILL run exactly 1 logical audit
    _create_branch(temp_repo, "feat/both-triggers")
    _commit_on_branch(temp_repo, "feat/both-triggers", {"app/huge_promo.py": big_file}, "feat: big")
    runner.review_calls.clear()
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-both",
        target_branch="main",
        promote_from="feat/both-triggers",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo.id)
    runner.register_scenario(
        promo.id,
        MockScenario(
            review_handler=lambda req: (
                ReviewResult(
                    summary="Clean with truncation",
                    findings=[],
                    diff_coverage_ratio=0.5,
                    tier1_coverage_ratio=0.5,
                    truncated_bytes=4096,
                    tier1_truncated_bytes=4096,
                    truncated_files=["app/huge_promo.py"],
                )
                if req.review_mode == ReviewMode.FULL
                else ReviewResult(summary="Final audit clean", findings=[])
            )
        ),
    )
    p_run = engine.tick(spec_id=promo.id)[0]
    assert p_run.phase == RunPhase.MERGED
    promo_audit_started = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "review.final_audit_started" and ev.run_id == p_run.id
    ]
    assert len(promo_audit_started) == 1
    final_audit_calls = [
        c for c in runner.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT
    ]
    assert len(final_audit_calls) == 1
    assert runtime_store.get_review_audit_state(p_run.id).had_tier1_truncation is True


@pytest.mark.parametrize("case", ["max_rounds_zero", "round_at_limit", "autofix_disabled"])
def test_final_audit_blocker_respects_budget_with_zero_bonus_round(
    temp_repo: Path, runtime_store: RuntimeStore, case: str
) -> None:
    _create_branch(temp_repo, f"feat/budget-{case}")
    _commit_on_branch(temp_repo, f"feat/budget-{case}", {"app/b.py": "B = 0\n"}, "feat: b")

    if case == "max_rounds_zero":
        cfg_upd: dict[str, Any] = {
            "protected_branches": [],
            "max_autofix_rounds": 0,
            "promotion_autofix": True,
        }
        findings_by_round: dict[int, list[MockFindingSpec]] = {0: []}
    elif case == "round_at_limit":
        cfg_upd = {
            "protected_branches": [],
            "max_autofix_rounds": 1,
            "promotion_autofix": True,
        }
        findings_by_round = {
            0: [
                MockFindingSpec(
                    severity=FindingSeverity.MAJOR,
                    file_path="app/b.py",
                    line=1,
                    title="Initial issue",
                    detail="Fix B.",
                )
            ],
            1: [],
        }
    else:
        cfg_upd = {
            "protected_branches": [],
            "max_autofix_rounds": 2,
            "promotion_autofix": False,
        }
        findings_by_round = {0: []}

    cfg = load_config(temp_repo).model_copy(update=cfg_upd)
    runner = MockRunner(
        {
            "PROMOTE-001": MockScenario(
                findings_by_round=findings_by_round,
                autofix_files_by_round={1: {"app/b.py": "B = 1\n"}},
                final_audit_findings=[
                    MockFindingSpec(
                        severity=FindingSeverity.BLOCKER,
                        file_path="app/b.py",
                        line=1,
                        title="Critical blocker discovered by final audit",
                        detail="Must pause immediately with zero bonus round.",
                        evidence_trace="app/b.py:1 -> failure",
                    )
                ],
            )
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug=f"promo-{case}",
        target_branch="main",
        promote_from=f"feat/budget-{case}",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo.id)

    run = engine.tick(spec_id=promo.id)[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    expected_round = 1 if case == "round_at_limit" else 0
    assert run.autofix_round == expected_round
    assert len(runner.coding_calls) == expected_round
    # record_verification MUST NOT have been invoked
    assert not runtime_store.verification_matches(
        run.id, engine.runtime.verification_fingerprint(promo, run.head_sha, "converge")
    )


@pytest.mark.parametrize("failure_mode", ["incomplete_status", "runner_exception"])
def test_final_audit_incomplete_or_malformed_persists_incomplete_and_pauses_fail_closed(
    temp_repo: Path, runtime_store: RuntimeStore, failure_mode: str
) -> None:
    _create_branch(temp_repo, f"feat/inc-{failure_mode}")
    _commit_on_branch(temp_repo, f"feat/inc-{failure_mode}", {"app/i.py": "I = 1\n"}, "feat: i")

    def _handler(req: ReviewRequest) -> ReviewResult:
        if req.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT:
            if failure_mode == "incomplete_status":
                return ReviewResult(
                    summary="Audit timed out",
                    findings=[],
                    completion_status=ReviewCompletionStatus.INCOMPLETE,
                    incomplete_reason="Simulated incomplete audit",
                )
            raise RunnerExecutionError("Malformed JSON in FINAL_BLOCKER_AUDIT")
        return ReviewResult(summary="Clean", findings=[])

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner({"PROMOTE-001": MockScenario(review_handler=_handler)})
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug=f"promo-{failure_mode}",
        target_branch="main",
        promote_from=f"feat/inc-{failure_mode}",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo.id)

    run = engine.tick(spec_id=promo.id)[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    state = runtime_store.get_review_audit_state(run.id)
    assert state.final_audit_status == FinalAuditStatus.INCOMPLETE
    assert not runtime_store.verification_matches(
        run.id, engine.runtime.verification_fingerprint(promo, run.head_sha, "converge")
    )


def test_final_audit_subcall_cap_prompt_format_and_readonly_worktree_guard(
    temp_repo: Path,
) -> None:
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt_path, base_sha = sandbox.prepare_worktree("FIX-090", "fc/FIX-090-subcalls", "main")
    try:
        # Create 4 large Tier-1 files exceeding 16 KB each so sharding is required
        chunk_body = "\n".join(f"V_{i:03d} = '{'q' * 75}'" for i in range(260)) + "\n"
        for name in ("a.py", "b.py", "c.py", "d.py"):
            (wt_path / "app" / name).write_text(chunk_body, encoding="utf-8")
        head_sha = sandbox.commit_all(wt_path, "feat: add 4 large files")
        diff_text = sandbox.get_diff(wt_path, base_sha)

        spec = SpecContract(
            id="FIX-090",
            title="Subcall cap and readonly guard",
            kind=SpecKind.FIX,
            target_branch="main",
            allowed_paths=["app/"],
        )
        policy = ReviewPolicyConfig(
            final_audit_max_subcalls=2,
            skeptic_verifier_mode="off",
        )
        runner = MockRunner()
        orch = ReviewOrchestrator(sandbox=sandbox, runner=runner, policy=policy)
        res = orch.execute_review(
            run_id="run-090",
            spec=spec,
            worktree_path=wt_path,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            diff_text=diff_text,
            changed_files=["app/a.py", "app/b.py", "app/c.py", "app/d.py"],
            review_mode=ReviewMode.FINAL_BLOCKER_AUDIT,
            omitted_tier1_files=["app/d.py"],
        )
        assert res.completion_status == ReviewCompletionStatus.COMPLETE
        # Single pinned-ref FINAL_BLOCKER_AUDIT call covering all files and focus file
        assert len(runner.review_calls) == 1
        assert runner.review_calls[0].review_mode == ReviewMode.FINAL_BLOCKER_AUDIT
        assert "app/d.py" in runner.review_calls[0].changed_files
        assert "app/d.py" in runner.review_calls[0].omitted_tier1_files
        prompt = build_review_prompt(runner.review_calls[0])
        assert "Final Blocker Audit" in prompt
        assert "app/d.py" in prompt

        # Read-only worktree mutation during FINAL_BLOCKER_AUDIT raises ReadOnlyReviewViolationError
        class _MutatingAuditor(MockRunner):
            def run_review(self, request: ReviewRequest, **kwargs: Any) -> ReviewResult:
                (request.worktree_path / "app" / "sneaky.py").write_text("X = 1\n")
                return ReviewResult(summary="mutated", findings=[])

        mut_orch = ReviewOrchestrator(sandbox=sandbox, runner=_MutatingAuditor(), policy=policy)
        with pytest.raises(ReadOnlyReviewViolationError):
            mut_orch.execute_review(
                run_id="run-091",
                spec=spec,
                worktree_path=wt_path,
                base_sha=base_sha,
                head_sha=head_sha,
                round_num=0,
                diff_text=diff_text,
                changed_files=["app/a.py"],
                review_mode=ReviewMode.FINAL_BLOCKER_AUDIT,
            )
    finally:
        sandbox.cleanup_worktree(wt_path)


# ---------------------------------------------------------------------------
# 3. Re-Entry & Crash Matrix (Pre-Dispatch, Mid-RUNNING, Stages, Drift, Concurrency)
# ---------------------------------------------------------------------------


def test_crash_matrix_before_dispatch_vs_mid_running_and_reconciler_fresh_run(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/crash-matrix")
    _commit_on_branch(temp_repo, "feat/crash-matrix", {"app/c.py": "C = 1\n"}, "feat: c")

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-crash",
        target_branch="main",
        promote_from="feat/crash-matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo.id)

    # 3a. Crash BEFORE dispatch (status PENDING): re-entry claims & executes 1 audit cleanly
    pre_run = runtime_store.create_run(
        RunRecord(
            id="run-010",
            spec_id=promo.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name="feat/crash-matrix",
            target_branch="main",
        )
    )
    runtime_store.mark_final_audit_pending(pre_run.id)
    res_pre = engine.promotion.execute_promotion(promo, claimed_run=pre_run)
    assert res_pre.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.FINAL_BLOCKER_AUDIT,
    ]

    # 3b. Crash MID-RUNNING (lingering RUNNING claim on same run_id): fail-closed, 0 runner calls!
    _commit_on_branch(temp_repo, "feat/crash-matrix", {"app/c2.py": "C = 2\n"}, "feat: c2")
    promo2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-mid-running",
        target_branch="main",
        promote_from="feat/crash-matrix",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo2.id)
    mid_run = runtime_store.create_run(
        RunRecord(
            id="run-011",
            spec_id=promo2.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name="feat/crash-matrix",
            target_branch="main",
            pr_number=None,
        )
    )
    runtime_store.claim_final_audit(
        mid_run.id, head_sha="some-head", base_sha="some-base", policy_digest="some-policy"
    )
    runner.review_calls.clear()
    res_mid = engine.promotion.execute_promotion(promo2, claimed_run=mid_run)
    assert res_mid.phase == RunPhase.NEEDS_HUMAN
    assert res_mid.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "RUNNING" in res_mid.status_reason
    # Never blindly relaunched external reviewer or auto-passed!
    assert runner.review_calls == []

    # 3c. Pre-PR reconciler.py abort still allocates a fresh run_id cleanly without touching it
    crashed_pre_pr = runtime_store.create_run(
        RunRecord(
            id="run-012",
            spec_id=promo2.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name="feat/crash-matrix",
            target_branch="main",
            pr_number=None,
        )
    )
    runtime_store.claim_final_audit(
        crashed_pre_pr.id, head_sha="h", base_sha="b", policy_digest="p"
    )
    recovered = engine.reconcile_interrupted_runs()
    assert any(r.id == "run-012" and r.phase == RunPhase.ABORTED for r in recovered)
    runner.review_calls.clear()
    fresh = engine.tick(spec_id=promo2.id)[0]
    assert fresh.id != "run-012"
    assert fresh.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [
        ReviewMode.FULL,
        ReviewMode.FINAL_BLOCKER_AUDIT,
    ]


def test_dispatch_to_converge_stage_reentry_no_double_spend_and_restores_state(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Mismatched dispatch/converge profiles share run_id without double-spending final audit."""
    _create_branch(temp_repo, "feat/stage-reentry")
    big_file = "\n".join(f"S_{i:04d} = '{'m' * 70}'" for i in range(420)) + "\n"

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "dispatch_verify_cmd": "true",
            "converge_verify_cmd": "pytest -q",
            "review_policy": ReviewPolicyConfig(
                final_audit_on_truncation=True,
                skeptic_verifier_mode="off",
            ),
        }
    )
    dispatch_runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/big_stage.py": big_file},
                review_handler=lambda req: (
                    ReviewResult(
                        summary="Clean with truncation",
                        findings=[],
                        diff_coverage_ratio=0.5,
                        tier1_coverage_ratio=0.5,
                        truncated_bytes=4096,
                        tier1_truncated_bytes=4096,
                        truncated_files=["app/big_stage.py"],
                    )
                    if req.review_mode == ReviewMode.FULL
                    else ReviewResult(summary="Audit clean", findings=[])
                ),
            )
        }
    )
    converge_review_runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_runner,
        review_runner=dispatch_runner,
        converge_runner=dispatch_runner,
        converge_review_runner=converge_review_runner,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stage-reentry",
        target_branch="feat/stage-reentry",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED

    # Dispatch ran 1 logical FINAL_BLOCKER_AUDIT (bounded subcalls); Converge ran 0 (no double)
    dispatch_audits = [
        c for c in dispatch_runner.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT
    ]
    converge_audits = [
        c
        for c in converge_review_runner.review_calls
        if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT
    ]
    audit_started = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "review.final_audit_started" and ev.run_id == run.id
    ]
    assert len(audit_started) == 1
    assert 1 <= len(dispatch_audits) <= cfg.review_policy.final_audit_max_subcalls
    assert len(converge_audits) == 0
    state = runtime_store.get_review_audit_state(run.id)
    assert state.final_audit_status == FinalAuditStatus.COMPLETED
    assert state.had_tier1_truncation is True
    assert len(state.reviewed_tree_oids) >= 1


def test_converge_stage_resume_blocks_skip_on_running_or_stale_audit_certificate(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/conv-resume")
    branch = "fc/FIX-001-conv-resume"
    _create_branch(temp_repo, branch, "feat/conv-resume")
    head_sha = _commit_on_branch(temp_repo, branch, {"app/r.py": "R = 1\n"}, "feat: r")

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conv-resume",
        target_branch="feat/conv-resume",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    pr = host.ensure_pull_request(
        spec=spec,
        branch_name=branch,
        target_branch="feat/conv-resume",
        head_sha=head_sha,
        body="pr",
    )

    # 3d. Lingering RUNNING claim blocks verified-PR resume fail-closed
    run_running = runtime_store.create_run(
        RunRecord(
            id="run-020",
            spec_id=spec.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name=branch,
            target_branch="feat/conv-resume",
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=head_sha,
        )
    )
    runtime_store.claim_final_audit(
        run_running.id, head_sha=head_sha, base_sha="b0", policy_digest="p0"
    )
    res_running = engine.converge_spec(
        spec, claimed_run=run_running, pr=pr, resume_verified_head_sha=head_sha
    )
    assert res_running.phase == RunPhase.NEEDS_HUMAN
    assert res_running.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert runner.review_calls == []

    # 3e. COMPLETED audit on OLD head_sha invalidates skip_initial_local_checks -> fresh review!
    run_stale = runtime_store.create_run(
        RunRecord(
            id="run-021",
            spec_id=spec.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name=branch,
            target_branch="feat/conv-resume",
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=head_sha,
        )
    )
    c = runtime_store.claim_final_audit(
        run_stale.id, head_sha="older-sha", base_sha="older-base", policy_digest="p0"
    )
    runtime_store.complete_final_audit(
        run_stale.id, status=FinalAuditStatus.COMPLETED, expected_revision=c.revision
    )
    res_stale = engine.converge_spec(
        spec, claimed_run=run_stale, pr=pr, resume_verified_head_sha=head_sha
    )
    assert res_stale.phase == RunPhase.MERGED
    # Fresh review RAN because old audited_head_sha did not match current head_sha!
    assert [call.review_mode for call in runner.review_calls] == [ReviewMode.FULL]
    # And stored final_audit_head_sha was preserved (not blindly transferred to new head_sha)!
    assert runtime_store.get_review_audit_state(run_stale.id).final_audit_head_sha == "older-sha"


def test_base_drift_invalidates_old_audited_head_sha_and_requires_fresh_delta_verification(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Base drift in `_drift.py` preserves old audited_head_sha and runs fresh delta review."""
    _create_branch(temp_repo, "feat/drift-base")
    big_file = "\n".join(f"D_{i:04d} = '{'d' * 70}'" for i in range(420)) + "\n"

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "review_policy": ReviewPolicyConfig(
                final_audit_on_truncation=True,
                skeptic_verifier_mode="off",
            ),
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/big_drift.py": (
                        big_file
                        + "from app.service import greet\n\n"
                        + "def call_greet() -> str:\n    return greet('x')\n"
                    )
                },
                autofix_files_by_round={
                    1: {
                        "app/big_drift.py": (
                            big_file
                            + "from app.service import greet\n\n"
                            + "def call_greet() -> str:\n    return greet('x', '!')\n"
                        )
                    }
                },
                review_handler=lambda req: (
                    ReviewResult(
                        summary="Clean with truncation",
                        findings=[],
                        diff_coverage_ratio=0.5,
                        tier1_coverage_ratio=0.5,
                        truncated_bytes=4096,
                        tier1_truncated_bytes=4096,
                        truncated_files=["app/big_drift.py"],
                    )
                    if req.review_mode == ReviewMode.FULL
                    else ReviewResult(summary="Clean", findings=[])
                ),
            )
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="drift-audit-invalidate",
        target_branch="feat/drift-base",
        allowed_paths=["app/"],
        verify_cmd='python3 -c "from app.big_drift import call_greet; assert call_greet()"',
    )
    spec_store.mark_ready(spec.id)

    # Advance target branch `feat/drift-base` right BEFORE merge_queue.land() to trigger _drift.py
    orig_land = engine.merge_queue.land
    drifted = False

    def _drift_before_first_land(*args: Any, **kwargs: Any) -> Any:
        nonlocal drifted
        if not drifted:
            drifted = True
            _commit_on_branch(
                temp_repo,
                "feat/drift-base",
                {
                    "app/service.py": (
                        "def greet(name: str, suffix: str) -> str:\n"
                        '    return f"hi {name}{suffix}"\n'
                    )
                },
                "feat: breaking greet signature on target branch",
            )
        return orig_land(*args, **kwargs)

    engine.merge_queue.land = _drift_before_first_land  # type: ignore[method-assign]
    run = engine.tick(spec_id=spec.id)[0]
    assert run.phase == RunPhase.MERGED
    assert run.autofix_round == 1

    # Round 0 ran FULL + 1 logical FINAL_BLOCKER_AUDIT; post-drift Round 1 ran DELTA_ATTACK only
    audit_started = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "review.final_audit_started" and ev.run_id == run.id
    ]
    assert len(audit_started) == 1
    non_audit_modes = [
        c.review_mode
        for c in runner.review_calls
        if c.review_mode != ReviewMode.FINAL_BLOCKER_AUDIT
    ]
    assert non_audit_modes == [ReviewMode.FULL, ReviewMode.DELTA_ATTACK]
    audit_rounds = {
        c.round_num for c in runner.review_calls if c.review_mode == ReviewMode.FINAL_BLOCKER_AUDIT
    }
    assert audit_rounds == {0}

    state = runtime_store.get_review_audit_state(run.id)
    assert state.final_audit_status == FinalAuditStatus.COMPLETED
    assert state.final_audit_head_sha is not None
    assert state.final_audit_head_sha != run.head_sha
    assert state.final_audit_base_sha != run.base_sha
    policy_digest = compute_final_audit_policy_digest(engine.runtime, spec=spec, stage="converge")
    assert (
        state.matches_certificate(
            head_sha=run.head_sha, base_sha=run.base_sha, policy_digest=policy_digest
        )
        is False
    )
    assert len(state.reviewed_tree_oids) >= 2


def test_concurrent_runs_sharing_convergence_loop_have_zero_state_crosstalk(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Two concurrent runs sharing one `ConvergenceLoop` keep durable audit state isolated."""
    _create_branch(temp_repo, "feat/conc-a")
    _create_branch(temp_repo, "feat/conc-b")
    _commit_on_branch(temp_repo, "feat/conc-a", {"app/ca.py": "A = 1\n"}, "feat: a")
    _commit_on_branch(temp_repo, "feat/conc-b", {"app/cb.py": "B = 1\n"}, "feat: b")

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    promo_a = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-conc-a",
        target_branch="main",
        promote_from="feat/conc-a",
        allowed_paths=["app/ca.py"],
    )
    fix_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fix-conc-b",
        target_branch="feat/conc-b",
        allowed_paths=["app/cb.py"],
    )
    spec_store.mark_ready(promo_a.id)
    spec_store.mark_ready(fix_b.id)

    wt_a, base_a, _ = engine.sandbox.prepare_promotion_worktree(promo_a.id, "feat/conc-a", "main")
    wt_b, base_b = engine.sandbox.prepare_worktree(fix_b.id, "fc/FIX-001-conc-b", "feat/conc-b")
    (wt_b / "app" / "cb.py").write_text("B = 2\n", encoding="utf-8")

    run_a = _seed_run(runtime_store, "run-101", promo_a.id)
    run_b = _seed_run(runtime_store, "run-102", fix_b.id)

    def _run_one(spec: SpecContract, run: RunRecord, wt: Path, base: str, commit0: bool) -> Any:
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=1,
            verify_cmd="true",
            coding_runner=runner,
            review_runner=runner,
            sync_pr=False,
            check_remote_ci=False,
            commit_round0=commit0,
            post_review_comments=False,
        )
        return engine.convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base,
            cfg=conv_cfg,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec),
        )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(_run_one, promo_a, run_a, wt_a, base_a, False)
            fut_b = pool.submit(_run_one, fix_b, run_b, wt_b, base_b, True)
            out_a = fut_a.result()
            out_b = fut_b.result()

        assert out_a.passed is True
        assert out_b.passed is True

        # Promotion run_a ran FINAL_BLOCKER_AUDIT; normal run_b ran 0 audits (NOT_REQUIRED)
        state_a = runtime_store.get_review_audit_state(run_a.id)
        state_b = runtime_store.get_review_audit_state(run_b.id)
        assert state_a.final_audit_status == FinalAuditStatus.COMPLETED
        assert state_a.final_audit_head_sha == out_a.head_sha
        assert state_b.final_audit_status == FinalAuditStatus.NOT_REQUIRED
        assert state_b.final_audit_head_sha is None
        assert set(state_a.reviewed_tree_oids).isdisjoint(set(state_b.reviewed_tree_oids))

        modes_a = [c.review_mode for c in runner.review_calls if c.run_id == run_a.id]
        modes_b = [c.review_mode for c in runner.review_calls if c.run_id == run_b.id]
        assert modes_a == [ReviewMode.FULL, ReviewMode.FINAL_BLOCKER_AUDIT]
        assert modes_b == [ReviewMode.FULL]
    finally:
        engine.sandbox.cleanup_worktree(wt_a)
        engine.sandbox.cleanup_worktree(wt_b)


def test_final_audit_clean_pass_with_tier1_truncation_preserves_warning_in_pr_comment(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """A passing final audit reporting residual truncation preserves its warning in PR comments."""
    _create_branch(temp_repo, "feat/warn-promo")
    _commit_on_branch(
        temp_repo,
        "feat/warn-promo",
        {"app/promo.py": "".join(f"LINE_{idx:04d} = '{'v' * 40}'\n" for idx in range(450))},
        "feat: promo large file",
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "review_policy": ReviewPolicyConfig(
                promotion_final_audit=True,
                final_audit_max_subcalls=1,
            ),
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "PROMOTE-001": MockScenario(
                final_audit_result=ReviewResult(
                    summary=(
                        "Final audit passed. WARNING: Review diff coverage truncated "
                        "(Tier-1 50.0%)."
                    ),
                    findings=[],
                    diff_coverage_ratio=0.5,
                    tier1_coverage_ratio=0.5,
                    truncated_bytes=2048,
                    tier1_truncated_bytes=2048,
                    truncated_files=["app/promo.py"],
                    output_log="final audit truncated",
                    duration_ms=10,
                )
            )
        }
    )
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    posted_comments: list[str] = []
    orig_post = host.post_comment

    def _recording_post(*, pr_number: int, body: str) -> None:
        posted_comments.append(body)
        orig_post(pr_number=pr_number, body=body)

    host.post_comment = _recording_post  # type: ignore[method-assign]
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-warn-comment",
        target_branch="main",
        promote_from="feat/warn-promo",
        allowed_paths=["app/promo.py"],
    )
    spec_store.mark_ready(promo.id)
    run = engine.execute_promotion(promo)
    assert run.phase == RunPhase.MERGED
    assert run.pr_number is not None
    assert any(
        "Final blocker audit passed with coverage warning:" in c and "WARNING:" in c
        for c in posted_comments
    )
