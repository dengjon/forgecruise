"""Unit & regression tests for retired FINAL_BLOCKER_AUDIT compatibility and mode=ro safety."""

from __future__ import annotations

import concurrent.futures
import sqlite3
import subprocess
import warnings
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
    evaluate_pre_round_audit_guard,
    execute_review_step,
    guard_final_audit_before_land,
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
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    utc_now_iso,
)
from forgecruise.projections import open_readonly_runtime_store
from forgecruise.review import (
    ReadOnlyReviewViolationError,
    ReviewOrchestrator,
)
from forgecruise.runners.mock import MockRunner, MockScenario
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


def _seed_historical_audit_row(
    store: RuntimeStore,
    run_id: str,
    *,
    status: str,
    head_sha: str | None = None,
    base_sha: str | None = None,
    policy_digest: str | None = None,
    had_tier1_truncation: bool = False,
    claim_revision: int = 1,
) -> None:
    """Insert a historical `run_review_audit_state` row simulating a pre-REFACTOR-010 DB."""
    with store._write_tx():  # noqa: SLF001
        store._conn.execute(  # noqa: SLF001
            """
            INSERT OR REPLACE INTO run_review_audit_state (
                run_id, final_audit_status, final_audit_head_sha,
                final_audit_base_sha, final_audit_policy_digest,
                had_tier1_truncation, reviewed_tree_oids_json,
                omitted_tier1_files_json, omitted_tier1_intervals_json,
                claim_revision, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                status,
                head_sha,
                base_sha,
                policy_digest,
                int(had_tier1_truncation),
                "{}",
                "[]",
                "{}",
                claim_revision,
                utc_now_iso(),
            ),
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
        migrated._migrate_schema()  # noqa: SLF001
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION

    # 1d. After migration, open_readonly_runtime_store() succeeds
    ro_ok = open_readonly_runtime_store(db_path)
    assert ro_ok.status == "ok" and ro_ok.store is not None
    ro_ok.store.close()


def test_historical_review_audit_state_rows_decode_safely_in_mode_ro_and_refuse_cas_writes(
    tmp_path: Path,
) -> None:
    """Historical SQLite `run_review_audit_state` rows decode in `mode=ro` with zero writes."""
    db_path = tmp_path / "historical_audit.db"
    with RuntimeStore(db_path) as rw:
        for run_id, raw_status, head_sha in (
            ("run-running", "running", "h-run"),
            ("run-incomplete", "incomplete", "h-inc"),
            ("run-pending", "pending", None),
            ("run-completed", "completed", "h-done"),
            ("run-corrupt", "corrupt_unknown_status", "h-bad"),
        ):
            _seed_run(rw, run_id, "FIX-001")
            _seed_historical_audit_row(
                rw,
                run_id,
                status=raw_status,
                head_sha=head_sha,
                base_sha="b1",
                policy_digest="p1",
                had_tier1_truncation=(run_id == "run-completed"),
                claim_revision=2,
            )

        # Retired CAS claim/complete methods never write new transitions
        c_run = rw.claim_final_audit(
            "run-running", head_sha="h1", base_sha="b1", policy_digest="p1"
        )
        assert c_run.claimed is False
        assert c_run.outcome == FinalAuditClaimOutcome.AMBIGUOUS_RUNNING

        c_inc = rw.claim_final_audit(
            "run-incomplete", head_sha="h1", base_sha="b1", policy_digest="p1"
        )
        assert c_inc.claimed is False
        assert c_inc.outcome == FinalAuditClaimOutcome.PRIOR_INCOMPLETE

        with pytest.raises(RuntimeError, match="retired"):
            rw.claim_final_audit("run-pending", head_sha="h1", base_sha="b1", policy_digest="p1")
        with pytest.raises(RuntimeError, match="retired"):
            rw.complete_final_audit(
                "run-running", status=FinalAuditStatus.COMPLETED, expected_revision=2
            )

    # Read-only mode (`mode=ro`) decodes all historical rows cleanly with zero writes
    ro_res = open_readonly_runtime_store(db_path)
    assert ro_res.status == "ok" and ro_res.store is not None
    try:
        ro = ro_res.store
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        st_running = ro.get_review_audit_state("run-running")
        st_incomplete = ro.get_review_audit_state("run-incomplete")
        st_pending = ro.get_review_audit_state("run-pending")
        st_completed = ro.get_review_audit_state("run-completed")
        st_corrupt = ro.get_review_audit_state("run-corrupt")
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        assert st_running.final_audit_status == FinalAuditStatus.RUNNING
        assert st_running.claim_revision == 2
        assert st_incomplete.final_audit_status == FinalAuditStatus.INCOMPLETE
        assert st_pending.final_audit_status == FinalAuditStatus.PENDING
        assert st_completed.final_audit_status == FinalAuditStatus.COMPLETED
        assert st_completed.had_tier1_truncation is True
        assert st_completed.matches_certificate(
            head_sha="h-done", base_sha="b1", policy_digest="p1"
        )
        # Unrecognized historical status fails closed to INCOMPLETE (never NOT_REQUIRED/COMPLETED)
        assert st_corrupt.final_audit_status == FinalAuditStatus.INCOMPLETE
        assert all(
            not any(
                kw in sql.upper() for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN")
            )
            for sql in executed_sql
        )
    finally:
        ro_res.store.close()


@pytest.mark.parametrize("legacy_status", [FinalAuditStatus.RUNNING, FinalAuditStatus.INCOMPLETE])
def test_historical_running_and_incomplete_audit_rows_fail_closed_across_all_guards(
    temp_repo: Path, runtime_store: RuntimeStore, legacy_status: FinalAuditStatus
) -> None:
    """Legacy `RUNNING` / `INCOMPLETE` SQLite audit rows never auto-pass any review/land guard."""
    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"legacy-{legacy_status.value}",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    run = _seed_run(runtime_store, f"run-legacy-{legacy_status.value}", spec.id)
    _seed_historical_audit_row(
        runtime_store,
        run.id,
        status=legacy_status.value,
        head_sha="a" * 40,
        base_sha="b" * 40,
        policy_digest="legacy-digest",
        claim_revision=3,
    )

    conv_cfg = ConvergenceConfig(
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        max_autofix_rounds=1,
        verify_cmd="true",
        coding_runner=runner,
        review_runner=runner,
        sync_pr=False,
        check_remote_ci=False,
    )

    # 1. evaluate_pre_round_audit_guard pauses fail-closed and blocks skip_local
    paused_pre, allow_skip = evaluate_pre_round_audit_guard(
        engine.runtime,
        spec=spec,
        run=run,
        head_sha="a" * 40,
        base_sha="b" * 40,
        cfg=conv_cfg,
        skip_local=True,
    )
    assert paused_pre is not None
    assert paused_pre.phase == RunPhase.NEEDS_HUMAN
    assert paused_pre.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert allow_skip is False

    # 2. execute_review_step pauses fail-closed with zero runner calls
    status_str, paused_rev, findings, _ = execute_review_step(
        engine.runtime,
        spec=spec,
        eval_spec=spec,
        run=run,
        worktree_path=temp_repo,
        base_sha="b" * 40,
        head_sha="a" * 40,
        last_diff="",
        changed_files=["app/service.py"],
        round_num=0,
        stage="converge",
        review_label="Review",
        review_runner=runner,
        prev_head_sha=None,
        frozen_ledger=[],
        current_pr=None,
        post_review_comments=False,
        handoff_stage=HandoffStage.CONVERGE,
    )
    assert status_str == "paused"
    assert paused_rev.phase == RunPhase.NEEDS_HUMAN
    assert paused_rev.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert findings == []
    assert runner.review_calls == []

    # 3. guard_final_audit_before_land refuses to land PR
    paused_land = guard_final_audit_before_land(
        engine.runtime, spec, run, pr_number=42, handoff_stage=HandoffStage.CONVERGE
    )
    assert paused_land is not None
    assert paused_land.phase == RunPhase.NEEDS_HUMAN
    assert paused_land.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert legacy_status.value in paused_land.status_reason

    # 4. Historical row was NOT mutated by any guard
    after = runtime_store.get_review_audit_state(run.id)
    assert after.final_audit_status == legacy_status
    assert after.claim_revision == 3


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


# ---------------------------------------------------------------------------
# 2. Retired FINAL_BLOCKER_AUDIT Scheduling, Deprecated Knobs, & Readonly Guard
# ---------------------------------------------------------------------------


def test_promotion_uses_unified_discovery_with_zero_final_blocker_audit_calls(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/clean-promo")
    _commit_on_branch(temp_repo, "feat/clean-promo", {"app/p.py": "P = 1\n"}, "feat: p")

    cfg = load_config(temp_repo).model_copy(update={"protected_branches": []})
    runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    # 2a. Clean Round-0 Promotion -> runs unified DISCOVERY only (zero FINAL_BLOCKER_AUDIT CAS)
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
    assert [c.review_mode for c in runner.review_calls] == [ReviewMode.DISCOVERY]
    assert runtime_store.get_review_audit_state(r_on.id).final_audit_status == (
        FinalAuditStatus.NOT_REQUIRED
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

    # 2c. Deprecated ReviewPolicyConfig knobs emit DeprecationWarning and stay backward-compatible
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loaded = ReviewPolicyConfig.model_validate(
            {
                "promotion_final_audit": False,
                "final_audit_on_truncation": False,
                "final_audit_max_subcalls": 4,
                "enforce_monotonic_convergence": False,
                "max_stagnant_rounds": 2,
                "require_evidence_trace": False,
                "skeptic_verifier_mode": "blocking_only",
            }
        )
    assert loaded.skeptic_verifier_mode == "blocking_only"
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)


def test_unified_discovery_readonly_worktree_guard(temp_repo: Path) -> None:
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    wt_path, base_sha = sandbox.prepare_worktree("FIX-090", "fc/FIX-090-ro", "main")
    try:
        (wt_path / "app" / "a.py").write_text("A = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt_path, "feat: add a.py")
        diff_text = sandbox.get_diff(wt_path, base_sha)

        spec = SpecContract(
            id="FIX-090",
            title="Readonly guard",
            kind=SpecKind.FIX,
            target_branch="main",
            allowed_paths=["app/"],
        )
        policy = ReviewPolicyConfig(skeptic_verifier_mode="off")

        class _MutatingReviewer(MockRunner):
            def run_review(self, request: ReviewRequest, **kwargs: Any) -> ReviewResult:
                (request.worktree_path / "app" / "sneaky.py").write_text("X = 1\n")
                return ReviewResult(summary="mutated", findings=[])

        mut_orch = ReviewOrchestrator(sandbox=sandbox, runner=_MutatingReviewer(), policy=policy)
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
            )
    finally:
        sandbox.cleanup_worktree(wt_path)


# ---------------------------------------------------------------------------
# 3. Re-Entry, Crash Matrix, Drift, & Concurrency Isolation
# ---------------------------------------------------------------------------


def test_crash_matrix_historical_running_vs_pending_and_reconciler_fresh_run(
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

    # 3a. Historical PENDING row: upgraded engine executes unified DISCOVERY cleanly (0 CAS writes)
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
    _seed_historical_audit_row(runtime_store, pre_run.id, status=FinalAuditStatus.PENDING.value)
    res_pre = engine.promotion.execute_promotion(promo, claimed_run=pre_run)
    assert res_pre.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [ReviewMode.DISCOVERY]

    # 3b. Historical RUNNING row: fail-closed with 0 runner calls!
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
    _seed_historical_audit_row(
        runtime_store,
        mid_run.id,
        status=FinalAuditStatus.RUNNING.value,
        head_sha="some-head",
        base_sha="some-base",
        policy_digest="some-policy",
    )
    runner.review_calls.clear()
    res_mid = engine.promotion.execute_promotion(promo2, claimed_run=mid_run)
    assert res_mid.phase == RunPhase.NEEDS_HUMAN
    assert res_mid.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "RUNNING" in res_mid.status_reason
    assert runner.review_calls == []

    # 3c. Pre-PR reconciler abort allocates a fresh run_id cleanly without touching historical row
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
    _seed_historical_audit_row(
        runtime_store,
        crashed_pre_pr.id,
        status=FinalAuditStatus.RUNNING.value,
        head_sha="h",
        base_sha="b",
        policy_digest="p",
    )
    recovered = engine.reconcile_interrupted_runs()
    assert any(r.id == "run-012" and r.phase == RunPhase.ABORTED for r in recovered)
    runner.review_calls.clear()
    fresh = engine.tick(spec_id=promo2.id)[0]
    assert fresh.id != "run-012"
    assert fresh.phase == RunPhase.MERGED
    assert [c.review_mode for c in runner.review_calls] == [ReviewMode.DISCOVERY]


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

    # 3d. Historical RUNNING row blocks verified-PR resume fail-closed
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
    _seed_historical_audit_row(
        runtime_store,
        run_running.id,
        status=FinalAuditStatus.RUNNING.value,
        head_sha=head_sha,
        base_sha="b0",
        policy_digest="p0",
    )
    res_running = engine.converge_spec(
        spec, claimed_run=run_running, pr=pr, resume_verified_head_sha=head_sha
    )
    assert res_running.phase == RunPhase.NEEDS_HUMAN
    assert res_running.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert runner.review_calls == []

    # 3e. Historical COMPLETED audit on OLD head_sha invalidates skip -> fresh DISCOVERY review!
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
    _seed_historical_audit_row(
        runtime_store,
        run_stale.id,
        status=FinalAuditStatus.COMPLETED.value,
        head_sha="older-sha",
        base_sha="older-base",
        policy_digest="p0",
    )
    res_stale = engine.converge_spec(
        spec, claimed_run=run_stale, pr=pr, resume_verified_head_sha=head_sha
    )
    assert res_stale.phase == RunPhase.MERGED
    assert [call.review_mode for call in runner.review_calls] == [ReviewMode.DISCOVERY]
    assert runtime_store.get_review_audit_state(run_stale.id).final_audit_head_sha == "older-sha"


def test_base_drift_runs_fresh_scoped_discovery_and_tracks_reviewed_trees(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Base drift in `_drift.py` runs fresh scoped discovery and records reviewed tree OIDs."""
    _create_branch(temp_repo, "feat/drift-base")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "merge_freshness_policy": MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            "review_policy": ReviewPolicyConfig(skeptic_verifier_mode="off"),
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/drift_mod.py": (
                        "from app.service import greet\n\n"
                        "def call_greet() -> str:\n    return greet('x')\n"
                    )
                },
                autofix_files_by_round={
                    1: {
                        "app/drift_mod.py": (
                            "from app.service import greet\n\n"
                            "def call_greet() -> str:\n    return greet('x', '!')\n"
                        )
                    }
                },
            )
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="drift-audit-invalidate",
        target_branch="feat/drift-base",
        allowed_paths=["app/"],
        verify_cmd='python3 -c "from app.drift_mod import call_greet; assert call_greet()"',
    )
    spec_store.mark_ready(spec.id)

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

    # Round 0 full discovery + post-drift Round 1 scoped follow-up discovery (0 FINAL_BLOCKER_AUDIT)
    assert [(c.review_mode, c.scoped_followup) for c in runner.review_calls] == [
        (ReviewMode.DISCOVERY, False),
        (ReviewMode.DISCOVERY, True),
    ]
    state = runtime_store.get_review_audit_state(run.id)
    assert state.final_audit_status == FinalAuditStatus.NOT_REQUIRED
    assert len(state.reviewed_tree_oids) >= 2
    policy_digest = compute_final_audit_policy_digest(engine.runtime, spec=spec, stage="converge")
    assert (
        state.matches_certificate(
            head_sha=run.head_sha, base_sha=run.base_sha, policy_digest=policy_digest
        )
        is False
    )


def test_concurrent_runs_sharing_convergence_loop_have_zero_state_crosstalk(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Two concurrent runs sharing one `ConvergenceLoop` keep durable review state isolated."""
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

        state_a = runtime_store.get_review_audit_state(run_a.id)
        state_b = runtime_store.get_review_audit_state(run_b.id)
        assert state_a.final_audit_status == FinalAuditStatus.NOT_REQUIRED
        assert state_b.final_audit_status == FinalAuditStatus.NOT_REQUIRED
        assert set(state_a.reviewed_tree_oids).isdisjoint(set(state_b.reviewed_tree_oids))

        modes_a = [c.review_mode for c in runner.review_calls if c.run_id == run_a.id]
        modes_b = [c.review_mode for c in runner.review_calls if c.run_id == run_b.id]
        assert modes_a == [ReviewMode.DISCOVERY]
        assert modes_b == [ReviewMode.DISCOVERY]
    finally:
        engine.sandbox.cleanup_worktree(wt_a)
        engine.sandbox.cleanup_worktree(wt_b)
