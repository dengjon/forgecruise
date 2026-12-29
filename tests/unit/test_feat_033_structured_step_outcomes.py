"""Unit tests for FEAT-033 structured step outcomes, honest durations, recovery, and bulk SQL."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ProjectConfig,
    resolve_workspace,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.engine._coding import SpecImmutabilityGuard
from forgecruise.engine._controls import reconcile_worker_exception, run_abort_spec, run_retry_spec
from forgecruise.engine._convergence_ops import (
    ConvergenceConfig,
    check_immutability_and_paths,
    execute_verify_and_ci,
    sync_pr_for_round,
)
from forgecruise.engine._review_ops import execute_review_step
from forgecruise.factory import build_sandbox
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    ClusterEvidence,
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    FailureCluster,
    FindingDisposition,
    FindingSeverity,
    HandoffStage,
    Lesson,
    PullRequestInfo,
    PullRequestState,
    ReviewFinding,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
    utc_now_iso,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import open_readonly_runtime_store
from forgecruise.runners._protocol import RunnerExecutionError, RunnerTimeoutError
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.scheduler import ConcurrentScheduler, ScheduledProject, _InFlightEntry
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import LATEST_SCHEMA_VERSION, RuntimeStore


def _make_spec(spec_id: str = "FEAT-330", *, slug: str = "sample") -> SpecContract:
    return SpecContract(
        id=spec_id,
        slug=slug,
        title=f"Spec {spec_id}",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=False,
        allowed_paths=["app/", "tests/"],
        verify_cmd="pytest -q",
    )


def _seed_run(
    store: RuntimeStore,
    run_id: str,
    spec_id: str,
    *,
    phase: RunPhase = RunPhase.CODING,
    lease_expires_at: str | None = None,
) -> RunRecord:
    return store.create_run(
        RunRecord(
            id=run_id,
            spec_id=spec_id,
            phase=phase,
            stage=RunStage.FULL,
            branch_name=f"fc/{spec_id}-sample",
            target_branch="main",
            head_sha="a" * 40,
            lease_expires_at=lease_expires_at,
        )
    )


def _setup_engine(
    repo: Path,
    *,
    runner: AgentRunner | None = None,
    review_runner: AgentRunner | None = None,
    host: LocalGitAdapter | None = None,
    max_coding_continuations: int = 1,
) -> WorkflowEngine:
    cfg = ProjectConfig(
        project_name="demo-app",
        default_branch="main",
        default_verify_cmd="pytest -q",
        max_coding_continuations=max_coding_continuations,
    )
    save_config(repo, cfg)
    ctx = resolve_workspace(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    spec_store.ensure_dirs()
    store = RuntimeStore(runtime_db_path(repo))
    eff_runner = runner or MockRunner()
    sandbox = build_sandbox(ctx)
    return WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        host=host or LocalGitAdapter(repo, store),
        runner=eff_runner,
        review_runner=review_runner or eff_runner,
    )


# ---------------------------------------------------------------------------
# 1. Migration Matrix (v5 -> v6) & mode=ro Zero-DDL / Zero-Write Safety
# ---------------------------------------------------------------------------


def test_v5_to_v6_migration_mode_ro_safety_zero_backfill_and_idempotency(
    tmp_path: Path,
) -> None:
    assert LATEST_SCHEMA_VERSION >= 6
    db_path = tmp_path / "v5_runtime.db"

    with RuntimeStore(db_path) as st:
        _seed_run(st, "run-001", "FEAT-331", phase=RunPhase.NEEDS_HUMAN)
        st.add_step(
            TimelineStep(
                id="step-legacy-1",
                run_id="run-001",
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.FAILED,
                summary="Coding runner timed out after 60s (legacy prose)",
                duration_ms=0,
                output_excerpt="secret ghp_legacy1234567890abcdef012345",
            )
        )

    # Downgrade `timeline_steps` to authentic v5 schema (without v6 columns) & user_version=5.
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("PRAGMA foreign_keys=OFF;")
        raw.execute(
            """
            CREATE TABLE timeline_steps_v5 AS SELECT
                id, run_id, seq, round_num, kind, status, summary,
                duration_ms, output_excerpt, diff_excerpt,
                lessons_injected_json, started_at, finished_at
            FROM timeline_steps
            """
        )
        raw.execute("DROP TABLE timeline_steps")
        raw.execute("ALTER TABLE timeline_steps_v5 RENAME TO timeline_steps")
        raw.execute("CREATE INDEX idx_steps_run_seq ON timeline_steps(run_id, seq)")
        raw.execute("PRAGMA user_version = 5;")
        raw.commit()
    finally:
        raw.close()

    # 1a. Pre-migration mode=ro open runs zero writes/DDL, reads seq & honest None/False defaults.
    with RuntimeStore(db_path, read_only=True) as ro:
        assert ro.schema_version() == 5
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        steps_direct = ro.list_steps("run-001")
        steps_bulk = ro.list_steps_for_runs(["run-001"])
        excerpts = ro.get_step_excerpts(["step-legacy-1"])
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        assert len(steps_direct) == 1
        assert len(steps_bulk) == 1
        for step in (steps_direct[0], steps_bulk[0]):
            assert step.seq == 1
            assert step.outcome_code is None  # Zero regex backfill from prose!
            assert step.continuation_index is None
            assert step.local_exit_code is None
            assert step.remote_checks_status is None
            assert step.duration_ms == 0
            assert step.duration_measured is False
        assert steps_bulk[0].output_excerpt == ""
        assert "ghp_legacy" not in excerpts["step-legacy-1"]
        assert all(
            not any(
                kw in sql.upper() for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN")
            )
            for sql in executed_sql
        )

    # 1b. open_readonly_runtime_store reports migration_required without mutating user_version.
    ro_res = open_readonly_runtime_store(db_path)
    assert ro_res.status == "migration_required"
    assert (
        ro_res.error is not None
        and "v5" in ro_res.error
        and f"v{LATEST_SCHEMA_VERSION}" in ro_res.error
    )
    verify_conn = sqlite3.connect(str(db_path))
    try:
        assert int(verify_conn.execute("PRAGMA user_version;").fetchone()[0]) == 5
    finally:
        verify_conn.close()

    # 1c. Writable open upgrades v5 -> v6 idempotently with zero backfill & preserves distinction
    # between legacy NULL (`duration_measured=False`) and newly measured `0ms` (`True`).
    with RuntimeStore(db_path) as migrated:
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION
        migrated._migrate_schema()  # noqa: SLF001
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION

        added = migrated.add_step(
            TimelineStep(
                id="step-v6-fast",
                run_id="run-001",
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.PASSED,
                summary="Instant stub verify",
                duration_ms=0,
                outcome_code=StepOutcomeCode.PASSED.value,
                local_exit_code=0,
                remote_checks_status=CheckStatus.PASSED,
                duration_measured=True,
            )
        )
        assert added.seq == 2

        steps = migrated.list_steps("run-001")
        assert [s.seq for s in steps] == [1, 2]
        assert steps[0].outcome_code is None
        assert steps[0].duration_ms == 0
        assert steps[0].duration_measured is False
        assert steps[1].outcome_code == "passed"
        assert steps[1].local_exit_code == 0
        assert steps[1].remote_checks_status == CheckStatus.PASSED
        assert steps[1].duration_ms == 0
        assert steps[1].duration_measured is True


# ---------------------------------------------------------------------------
# 2. Engine Producer Tests: Coding Timeout (With/Without Continuation) & Interruption
# ---------------------------------------------------------------------------


class _CallbackCodingRunner(AgentRunner):
    def __init__(self, on_coding: Any, on_review: Any = None) -> None:
        self._on_coding = on_coding
        self._on_review = on_review

    def run_coding(
        self,
        request: CodingRequest,
        active_lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        return self._on_coding(request, active_lessons, stop_event)

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        if self._on_review is None:
            return ReviewResult(summary="Clean", findings=[], duration_ms=5)
        return self._on_review(request, stop_event)


def test_coding_timeout_without_continuation_records_typed_outcome_and_duration(
    temp_repo: Path,
) -> None:
    def _timeout(_req: CodingRequest, _lessons: list[Lesson], _stop: Any) -> CodingResult:
        raise RunnerTimeoutError("timed out", timeout_sec=60, elapsed_ms=1450, partial_output="log")

    engine = _setup_engine(temp_repo, runner=_CallbackCodingRunner(_timeout))
    try:
        spec = _make_spec("FEAT-332")
        engine.spec_store.save_spec(spec)
        run = _seed_run(engine.store, "run-001", spec.id)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, run.branch_name, spec.target_branch)
        try:
            updated, ok = engine.coding_executor.run_coding(
                spec=spec,
                run=run,
                worktree_path=wt,
                base_sha=base_sha,
                round_num=0,
                is_autofix=False,
                active_lessons=[],
                prior_findings=[],
                verify_failure_output="",
            )
            assert ok is False
            assert updated.phase == RunPhase.NEEDS_HUMAN
            steps = engine.store.list_steps(run.id)
            coding_steps = [s for s in steps if s.kind == StepKind.CODING]
            assert len(coding_steps) == 1
            step = coding_steps[0]
            assert step.status == StepStatus.FAILED
            assert step.outcome_code == StepOutcomeCode.CODING_TIMEOUT.value
            assert step.continuation_index == 0
            assert step.duration_ms >= 1450
            assert step.duration_measured is True
            assert step.finished_at is not None
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


def test_coding_timeout_with_continuation_records_indexed_attempts(temp_repo: Path) -> None:
    calls: list[int] = []

    def _timeout_then_pass(req: CodingRequest, _lessons: list[Lesson], _stop: Any) -> CodingResult:
        calls.append(req.continuation_attempt)
        if req.continuation_attempt == 0:
            (req.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hi {name}"\n',
                encoding="utf-8",
            )
            raise RunnerTimeoutError(
                "timed out on attempt 0",
                timeout_sec=60,
                elapsed_ms=2100,
                partial_output="partial work",
                timeout_reason="idle",
                cancellation_confirmed=True,
            )
        return CodingResult(summary="Completed in continuation", duration_ms=750)

    engine = _setup_engine(
        temp_repo,
        runner=_CallbackCodingRunner(_timeout_then_pass),
        max_coding_continuations=2,
    )
    try:
        spec = _make_spec("FEAT-333")
        engine.spec_store.save_spec(spec)
        run = _seed_run(engine.store, "run-001", spec.id)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, run.branch_name, spec.target_branch)
        try:
            _updated, ok = engine.coding_executor.run_coding(
                spec=spec,
                run=run,
                worktree_path=wt,
                base_sha=base_sha,
                round_num=0,
                is_autofix=False,
                active_lessons=[],
                prior_findings=[],
                verify_failure_output="",
            )
            assert ok is True
            assert calls == [0, 1]
            coding_steps = [s for s in engine.store.list_steps(run.id) if s.kind == StepKind.CODING]
            assert len(coding_steps) == 2
            assert coding_steps[0].seq == 1
            assert coding_steps[0].status == StepStatus.FAILED
            assert coding_steps[0].outcome_code == StepOutcomeCode.CODING_TIMEOUT.value
            assert coding_steps[0].continuation_index == 0
            assert coding_steps[0].duration_ms >= 2100
            assert coding_steps[0].duration_measured is True

            assert coding_steps[1].seq == 2
            assert coding_steps[1].status == StepStatus.PASSED
            assert coding_steps[1].outcome_code == StepOutcomeCode.PASSED.value
            assert coding_steps[1].continuation_index == 1
            assert coding_steps[1].duration_ms == 750
            assert coding_steps[1].duration_measured is True
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


def test_coding_interrupted_and_runner_error_capture_honest_elapsed_duration(
    temp_repo: Path,
) -> None:
    def _interrupted(
        _req: CodingRequest, _lessons: list[Lesson], stop: threading.Event | None
    ) -> CodingResult:
        time.sleep(0.025)
        if stop is not None:
            stop.set()
        raise RunnerExecutionError("codex exec cancelled by stop_event")

    def _runner_err(_req: CodingRequest, _lessons: list[Lesson], _stop: Any) -> CodingResult:
        time.sleep(0.025)
        raise RunnerExecutionError("runner crashed with invalid payload")

    engine = _setup_engine(temp_repo, runner=_CallbackCodingRunner(_interrupted))
    try:
        spec = _make_spec("FEAT-334")
        engine.spec_store.save_spec(spec)
        run1 = _seed_run(engine.store, "run-001", spec.id)
        wt, base_sha = engine.sandbox.prepare_worktree(
            spec.id, run1.branch_name, spec.target_branch
        )
        try:
            stop_ev = threading.Event()
            _, ok1 = engine.coding_executor.run_coding(
                spec=spec,
                run=run1,
                worktree_path=wt,
                base_sha=base_sha,
                round_num=0,
                is_autofix=False,
                active_lessons=[],
                prior_findings=[],
                verify_failure_output="",
                stop_event=stop_ev,
            )
            assert ok1 is False
            step1 = engine.store.list_steps(run1.id)[-1]
            assert step1.outcome_code == StepOutcomeCode.CODING_INTERRUPTED.value
            assert step1.continuation_index == 0
            assert step1.duration_ms >= 15
            assert step1.duration_measured is True

            run2 = _seed_run(engine.store, "run-002", spec.id)
            _, ok2 = engine.coding_executor.run_coding(
                spec=spec,
                run=run2,
                worktree_path=wt,
                base_sha=base_sha,
                round_num=1,
                is_autofix=True,
                active_lessons=[],
                prior_findings=[],
                verify_failure_output="",
                runner=_CallbackCodingRunner(_runner_err),
            )
            assert ok2 is False
            step2 = engine.store.list_steps(run2.id)[-1]
            assert step2.kind == StepKind.AUTOFIX
            assert step2.outcome_code == StepOutcomeCode.RUNNER_ERROR.value
            assert step2.continuation_index == 0
            assert step2.duration_ms >= 15
            assert step2.duration_measured is True
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


# ---------------------------------------------------------------------------
# 3. Reviewer Execution Failure / Timeout vs `review_blocked`
# ---------------------------------------------------------------------------


def test_review_distinguishes_review_blocked_from_runner_error_and_timeout(
    temp_repo: Path,
) -> None:
    engine = _setup_engine(temp_repo)
    try:
        spec = _make_spec("FEAT-335")
        engine.spec_store.save_spec(spec)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-s", "main")
        try:
            (wt / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hey {name}"\n',
                encoding="utf-8",
            )
            head_sha = engine.sandbox.commit_all(wt, "feat: update greet")
            diff_text = engine.sandbox.get_diff(wt, base_sha)

            # A. review_blocked (reviewer completes with a MAJOR finding)
            blocking_runner = MockRunner(
                scenarios={
                    spec.id: MockScenario(
                        findings_by_round={
                            0: [
                                MockFindingSpec(
                                    severity=FindingSeverity.MAJOR,
                                    category="correctness",
                                    file_path="app/service.py",
                                    line=2,
                                    title="Regression in greeting",
                                    detail="Expected hello prefix.",
                                )
                            ]
                        }
                    )
                }
            )
            run_blocked = _seed_run(engine.store, "run-001", spec.id)
            status_a, _, _, _ = execute_review_step(
                engine.runtime,
                spec=spec,
                eval_spec=spec,
                run=run_blocked,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                stage="dispatch",
                handoff_stage=HandoffStage.DISPATCH,
                review_runner=blocking_runner,
                prev_head_sha=None,
                frozen_ledger=[],
                current_pr=None,
                post_review_comments=False,
                review_label="Independent Review",
            )
            assert status_a == "failed"
            step_a = engine.store.list_steps(run_blocked.id)[-1]
            assert step_a.kind == StepKind.REVIEW
            assert step_a.status == StepStatus.FAILED
            assert step_a.outcome_code == StepOutcomeCode.REVIEW_BLOCKED.value
            assert step_a.duration_measured is True

            # B. review_runner_error (reviewer raises execution failure)
            def _rev_error(_req: ReviewRequest, _stop: Any) -> ReviewResult:
                time.sleep(0.025)
                raise RunnerExecutionError("schema validation failed")

            run_err = _seed_run(engine.store, "run-002", spec.id)
            status_b, _, _, _ = execute_review_step(
                engine.runtime,
                spec=spec,
                eval_spec=spec,
                run=run_err,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                stage="dispatch",
                handoff_stage=HandoffStage.DISPATCH,
                review_runner=_CallbackCodingRunner(lambda *_: None, on_review=_rev_error),
                prev_head_sha=None,
                frozen_ledger=[],
                current_pr=None,
                post_review_comments=False,
                review_label="Independent Review",
            )
            assert status_b == "paused"
            step_b = engine.store.list_steps(run_err.id)[-1]
            assert step_b.kind == StepKind.REVIEW
            assert step_b.status == StepStatus.FAILED
            assert step_b.outcome_code == StepOutcomeCode.REVIEW_RUNNER_ERROR.value
            assert step_b.duration_ms >= 15
            assert step_b.duration_measured is True

            # C. review_timeout (reviewer raises RunnerTimeoutError)
            def _rev_timeout(_req: ReviewRequest, _stop: Any) -> ReviewResult:
                raise RunnerTimeoutError("review timed out", timeout_sec=120, elapsed_ms=120000)

            run_to = _seed_run(engine.store, "run-003", spec.id)
            status_c, _, _, _ = execute_review_step(
                engine.runtime,
                spec=spec,
                eval_spec=spec,
                run=run_to,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                stage="dispatch",
                handoff_stage=HandoffStage.DISPATCH,
                review_runner=_CallbackCodingRunner(lambda *_: None, on_review=_rev_timeout),
                prev_head_sha=None,
                frozen_ledger=[],
                current_pr=None,
                post_review_comments=False,
                review_label="Independent Review",
            )
            assert status_c == "paused"
            step_c = engine.store.list_steps(run_to.id)[-1]
            assert step_c.kind == StepKind.REVIEW
            assert step_c.status == StepStatus.FAILED
            assert step_c.outcome_code == StepOutcomeCode.REVIEW_TIMEOUT.value
            assert step_c.duration_ms >= 120000
            assert step_c.duration_measured is True
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


# ---------------------------------------------------------------------------
# 4. Dual Local + Remote Verification Failure (1 Step, 2 Independent Facets)
# ---------------------------------------------------------------------------


def test_dual_local_and_remote_verify_failure_records_single_step_with_two_facets(
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _setup_engine(temp_repo)
    try:
        spec = _make_spec("FEAT-336")
        engine.spec_store.save_spec(spec)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-v", "main")
        try:
            (wt / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"yo {name}"\n',
                encoding="utf-8",
            )
            head_sha = engine.sandbox.commit_all(wt, "feat: change greeting")
            diff_text = engine.sandbox.get_diff(wt, base_sha)
            run = _seed_run(engine.store, "run-001", spec.id)

            pr = PullRequestInfo(
                number=42,
                url="https://example.test/pr/42",
                branch_name=run.branch_name,
                target_branch="main",
                head_sha=head_sha,
                state=PullRequestState.OPEN,
                approved=False,
                checks_status=CheckStatus.FAILED,
                checks_summary="CI job unit-tests failed",
                mergeable=True,
            )
            monkeypatch.setattr(
                engine.runtime,
                "safe_get_pull_request",
                lambda **_kwargs: pr,
            )
            monkeypatch.setattr(
                engine.runtime.sandbox,
                "run_verify",
                lambda *_args, **_kwargs: CommandExecutionResult(
                    command="pytest -q",
                    exit_code=2,
                    stdout="",
                    stderr="AssertionError: local failure",
                    duration_ms=87,
                ),
            )
            cfg = ConvergenceConfig(
                stage="converge",
                handoff_stage=HandoffStage.CONVERGE,
                max_autofix_rounds=1,
                verify_cmd="pytest -q",
                coding_runner=engine.runner,
                review_runner=engine.review_runner,
                sync_pr=False,
                check_remote_ci=True,
                ci_poll_attempts=1,
                ci_poll_sleep_sec=0.0,
            )
            v_status, _run, _pr, failure_log = execute_verify_and_ci(
                engine.runtime,
                spec=spec,
                eval_spec=spec,
                run=run,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                last_diff=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                current_pr=pr,
                skip_local=False,
                cfg=cfg,
            )
            assert v_status == "failed"
            assert "Local verify_cmd failed (exit=2)" in failure_log
            assert "Remote CI checks failed" in failure_log

            verify_steps = [s for s in engine.store.list_steps(run.id) if s.kind == StepKind.VERIFY]
            assert len(verify_steps) == 1
            step = verify_steps[0]
            assert step.status == StepStatus.FAILED
            assert step.outcome_code == StepOutcomeCode.VERIFY_FAILED.value
            assert step.local_exit_code == 2
            assert step.remote_checks_status == CheckStatus.FAILED
            assert step.duration_ms == 87
            assert step.duration_measured is True
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


# ---------------------------------------------------------------------------
# 5. PR Sync Error & Merge Conflict Outcomes
# ---------------------------------------------------------------------------


def test_pr_sync_error_and_merge_conflict_record_structured_outcomes(
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _setup_engine(temp_repo)
    try:
        spec = _make_spec("FEAT-337")
        engine.spec_store.save_spec(spec)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-p", "main")
        try:
            (wt / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"hi {name}"\n',
                encoding="utf-8",
            )
            head_sha = engine.sandbox.commit_all(wt, "feat: pr sync test")
            diff_text = engine.sandbox.get_diff(wt, base_sha)
            cfg = ConvergenceConfig(
                stage="converge",
                handoff_stage=HandoffStage.CONVERGE,
                max_autofix_rounds=1,
                verify_cmd="pytest -q",
                coding_runner=engine.runner,
                review_runner=engine.review_runner,
                sync_pr=True,
                check_remote_ci=False,
            )

            # A. PR sync error (publish/ensure raises)
            def _fail_publish(*_args: Any, **_kwargs: Any) -> Any:
                time.sleep(0.02)
                raise RuntimeError("GitHub 502 bad gateway")

            monkeypatch.setattr(engine.runtime.git_ops, "publish_candidate", _fail_publish)
            run1 = _seed_run(engine.store, "run-001", spec.id)
            ok1, _pr1, _r1 = sync_pr_for_round(
                engine.runtime,
                spec=spec,
                run=run1,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                diff_text=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                cfg=cfg,
            )
            assert ok1 is False
            step1 = [s for s in engine.store.list_steps(run1.id) if s.kind == StepKind.PR_SYNC][-1]
            assert step1.status == StepStatus.FAILED
            assert step1.outcome_code == StepOutcomeCode.PR_SYNC_ERROR.value
            assert step1.duration_ms >= 10
            assert step1.duration_measured is True

            # B. PR merge conflict (host returns mergeable=False on synced head_sha)
            class _ConflictHost:
                def ensure_pull_request(self, **_kwargs: Any) -> PullRequestInfo:
                    return PullRequestInfo(
                        number=99,
                        url="https://example.test/pr/99",
                        branch_name=f"fc/{spec.id}-sample",
                        target_branch="main",
                        head_sha=head_sha,
                        state=PullRequestState.OPEN,
                        approved=False,
                        checks_status=CheckStatus.PASSED,
                        mergeable=False,
                    )

            monkeypatch.setattr(
                engine.runtime.git_ops,
                "publish_candidate",
                lambda *_a, **_kw: _ConflictHost(),
            )
            run2 = _seed_run(engine.store, "run-002", spec.id)
            ok2, _pr2, _r2 = sync_pr_for_round(
                engine.runtime,
                spec=spec,
                run=run2,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=head_sha,
                diff_text=diff_text,
                changed_files=["app/service.py"],
                round_num=0,
                cfg=cfg,
            )
            assert ok2 is False
            step2 = [s for s in engine.store.list_steps(run2.id) if s.kind == StepKind.PR_SYNC][-1]
            assert step2.status == StepStatus.FAILED
            assert step2.outcome_code == StepOutcomeCode.PR_MERGE_CONFLICT.value
            assert step2.duration_measured is True
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


# ---------------------------------------------------------------------------
# 6. Recovery Reconciliation Across All 5 Paths (duration_measured=False vs 0ms True)
# ---------------------------------------------------------------------------


def test_recovery_reconciles_lingering_running_steps_distinguishing_unmeasured_vs_zero_ms(
    temp_repo: Path,
) -> None:
    engine = _setup_engine(temp_repo)
    try:
        expired_iso = (
            (datetime.now(UTC) - timedelta(seconds=120))
            .replace(microsecond=0)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )

        def _seed_with_measured_zero_and_lingering_running(
            spec_id: str,
            run_id: str,
            *,
            phase: RunPhase = RunPhase.CODING,
            lease_expires_at: str | None = None,
        ) -> tuple[SpecContract, RunRecord]:
            spec = _make_spec(spec_id, slug=spec_id.lower())
            engine.spec_store.save_spec(spec)
            run = _seed_run(
                engine.store,
                run_id,
                spec.id,
                phase=phase,
                lease_expires_at=lease_expires_at,
            )
            # Measured 0ms completed step (must stay PASSED + duration_measured=True)
            engine.runtime.record_step(
                run.id,
                0,
                StepKind.PATH_CHECK,
                StepStatus.PASSED,
                "Fast path check",
                duration_ms=0,
                outcome_code=StepOutcomeCode.PASSED.value,
                duration_measured=True,
            )
            # Lingering RUNNING step (must become FAILED + interrupted_recovery + measured=False)
            engine.runtime.record_step(
                run.id,
                0,
                StepKind.CODING,
                StepStatus.RUNNING,
                "Running Coding Agent",
                finished=False,
                duration_measured=False,
            )
            return spec, run

        def _assert_reconciled(run_id: str) -> None:
            steps = engine.store.list_steps(run_id)
            path_step = next(s for s in steps if s.kind == StepKind.PATH_CHECK)
            coding_step = next(s for s in steps if s.kind == StepKind.CODING)
            assert path_step.status == StepStatus.PASSED
            assert path_step.duration_ms == 0
            assert path_step.duration_measured is True

            assert coding_step.status == StepStatus.FAILED
            assert coding_step.outcome_code == StepOutcomeCode.INTERRUPTED_RECOVERY.value
            assert coding_step.duration_ms == 0
            assert coding_step.duration_measured is False
            assert coding_step.finished_at is not None

        # Path 1: Startup recovery (RunReconciler)
        _s1, r1 = _seed_with_measured_zero_and_lingering_running(
            "FEAT-341", "run-001", phase=RunPhase.CODING, lease_expires_at=expired_iso
        )
        engine.reconciler.reconcile_interrupted_runs()
        _assert_reconciled(r1.id)

        # Path 2: Abort (`run_abort_spec`)
        s2, r2 = _seed_with_measured_zero_and_lingering_running(
            "FEAT-342", "run-002", phase=RunPhase.CODING
        )
        run_abort_spec(engine.runtime, s2.id)
        _assert_reconciled(r2.id)

        # Path 3: Retry (`run_retry_spec`)
        s3, r3 = _seed_with_measured_zero_and_lingering_running(
            "FEAT-343", "run-003", phase=RunPhase.NEEDS_HUMAN
        )
        run_retry_spec(engine.runtime, s3.id)
        _assert_reconciled(r3.id)

        # Path 4: Worker crash (`reconcile_worker_exception` + `_handle_worker_crash`)
        s4, r4 = _seed_with_measured_zero_and_lingering_running(
            "FEAT-344", "run-004", phase=RunPhase.IN_REVIEW
        )
        reconcile_worker_exception(engine.runtime, s4, r4, RuntimeError("boom"))
        _assert_reconciled(r4.id)

        s4b, r4b = _seed_with_measured_zero_and_lingering_running(
            "FEAT-346", "run-006", phase=RunPhase.CODING
        )
        project = ScheduledProject(project_id="demo-app", engine=engine)
        scheduler = ConcurrentScheduler(projects=[project])
        entry = _InFlightEntry(
            project=project,
            spec=s4b,
            run=r4b,
            future=Future(),
            abort_event=threading.Event(),
        )
        scheduler._handle_worker_crash(entry, RuntimeError("worker segfault"))  # noqa: SLF001
        _assert_reconciled(r4b.id)

        # Path 5: Expired-lease reclamation (`RuntimeStore.claim_and_create_run`)
        s5, r5 = _seed_with_measured_zero_and_lingering_running(
            "FEAT-345", "run-005", phase=RunPhase.CODING, lease_expires_at=expired_iso
        )
        reclaimed = engine.store.claim_and_create_run(
            spec_id=s5.id,
            phase=RunPhase.CODING,
            branch_name=f"fc/{s5.id}-retry",
            target_branch="main",
            max_autofix_rounds=2,
        )
        assert reclaimed is not None
        assert reclaimed.id != r5.id
        old_run = engine.store.get_run(r5.id)
        assert old_run is not None and old_run.phase == RunPhase.ABORTED
        _assert_reconciled(r5.id)
    finally:
        engine.store.close()


# ---------------------------------------------------------------------------
# 7. Bounded Chunked Projected SQL Query Count & Targeted Redacted Excerpt Tests
# ---------------------------------------------------------------------------


def test_bounded_chunked_bulk_queries_avoid_full_scans_and_n_plus_1(tmp_path: Path) -> None:
    db_path = tmp_path / "bulk_runtime.db"
    scoped_run_ids: list[str] = []
    target_step_ids: list[str] = []

    with RuntimeStore(db_path) as st:
        for idx in range(1, 86):
            rid = f"run-{idx:03d}"
            sid = f"FEAT-{idx:03d}"
            _seed_run(st, rid, sid, phase=RunPhase.MERGED)
            if idx <= 65:
                scoped_run_ids.append(rid)
            step = st.add_step(
                TimelineStep(
                    id=f"step-{idx:03d}-1",
                    run_id=rid,
                    round_num=0,
                    kind=StepKind.VERIFY,
                    status=StepStatus.FAILED if idx % 2 == 0 else StepStatus.PASSED,
                    summary=f"Verify {rid}",
                    duration_ms=10 * idx,
                    output_excerpt=(
                        f"stderr token=ghp_supersecret{idx:04d}abcdefghij " + ("X" * 500)
                    ),
                    diff_excerpt="diff --git a/x b/x\n" + ("+line\n" * 100),
                    outcome_code=(
                        StepOutcomeCode.VERIFY_FAILED.value
                        if idx % 2 == 0
                        else StepOutcomeCode.PASSED.value
                    ),
                    local_exit_code=1 if idx % 2 == 0 else 0,
                    remote_checks_status=CheckStatus.FAILED if idx % 2 == 0 else CheckStatus.PASSED,
                    duration_measured=True,
                )
            )
            if idx in {2, 4}:
                target_step_ids.append(step.id)
            st.add_findings(
                [
                    ReviewFinding(
                        id=f"f-{idx:03d}-1",
                        run_id=rid,
                        round_num=0,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        title=f"Finding {idx}",
                        detail="Very long finding detail " + ("D" * 400),
                        evidence_trace="Trace " + ("T" * 400),
                        disposition=FindingDisposition.ACTIVE,
                    )
                ]
            )

    with RuntimeStore(db_path, read_only=True) as ro:
        # Warm schema column cache once before counting pure SELECT queries.
        _ = ro.list_steps_for_runs(["run-001"])
        _ = ro.list_findings_for_runs(["run-001"])

        step_sql: list[str] = []
        ro._conn.set_trace_callback(step_sql.append)  # noqa: SLF001
        steps = ro.list_steps_for_runs(scoped_run_ids, chunk_size=25)
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        select_step_sql = [s for s in step_sql if s.lstrip().upper().startswith("SELECT ")]
        assert len(select_step_sql) == 3  # ceil(65 / 25) = 3 chunks (not 65 N+1, not 1 full scan)
        assert all("WHERE RUN_ID IN (" in s.upper() for s in select_step_sql)
        assert all(
            "output_excerpt" not in s.lower() and "diff_excerpt" not in s.lower()
            for s in select_step_sql
        )
        assert len(steps) == 65
        assert {s.run_id for s in steps} == set(scoped_run_ids)
        assert all(s.output_excerpt == "" and s.diff_excerpt == "" for s in steps)
        assert steps == sorted(steps, key=lambda item: (item.run_id, item.seq))

        # Status + kind pushdown filter works cleanly
        failed_verify = ro.list_steps_for_runs(
            scoped_run_ids,
            statuses=[StepStatus.FAILED],
            kinds=[StepKind.VERIFY],
            chunk_size=25,
        )
        assert len(failed_verify) == 32
        assert all(s.status == StepStatus.FAILED and s.local_exit_code == 1 for s in failed_verify)

        # Findings chunked projected query (omits detail & evidence_trace by default)
        finding_sql: list[str] = []
        ro._conn.set_trace_callback(finding_sql.append)  # noqa: SLF001
        findings = ro.list_findings_for_runs(scoped_run_ids, chunk_size=25)
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        select_finding_sql = [s for s in finding_sql if s.lstrip().upper().startswith("SELECT ")]
        assert len(select_finding_sql) == 3
        assert all("WHERE RUN_ID IN (" in s.upper() for s in select_finding_sql)
        assert all(
            "evidence_trace" not in s.lower() and "detail" not in s.lower()
            for s in select_finding_sql
        )
        assert len(findings) == 65
        assert {f.run_id for f in findings} == set(scoped_run_ids)
        assert all(f.detail == "" and f.evidence_trace == "" for f in findings)

        # Targeted redacted excerpt lookup fetches ONLY selected step IDs in 1 query
        excerpt_sql: list[str] = []
        ro._conn.set_trace_callback(excerpt_sql.append)  # noqa: SLF001
        excerpts = ro.get_step_excerpts(target_step_ids, max_chars=80)
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        select_excerpt_sql = [s for s in excerpt_sql if s.lstrip().upper().startswith("SELECT ")]
        assert len(select_excerpt_sql) == 1
        assert "WHERE ID IN (" in select_excerpt_sql[0].upper()
        assert set(excerpts.keys()) == set(target_step_ids)
        for text in excerpts.values():
            assert len(text) <= 80
            assert "ghp_supersecret" not in text

        # Empty input performs zero SQL queries
        empty_sql: list[str] = []
        ro._conn.set_trace_callback(empty_sql.append)  # noqa: SLF001
        assert ro.list_steps_for_runs([]) == []
        assert ro.list_findings_for_runs([]) == []
        assert ro.get_step_excerpts([]) == {}
        ro._conn.set_trace_callback(None)  # noqa: SLF001
        assert empty_sql == []


# ---------------------------------------------------------------------------
# 8. Additive OpenAPI / Domain Model Contract (`ClusterEvidence`, `FailureCluster`)
# ---------------------------------------------------------------------------


def test_cluster_evidence_and_failure_cluster_additive_defaults() -> None:
    legacy_cluster = FailureCluster(
        cluster_key="gate:circuit_breaker:verify",
        category="verification",
        count=3,
        affected_specs=["FEAT-001", "FEAT-002"],
        sample_title="Local verification failed",
        sample_reason="exit=1",
    )
    assert legacy_cluster.occurrence_count == 0
    assert legacy_cluster.affected_attempts == 0
    assert legacy_cluster.affected_deliveries == 0
    assert legacy_cluster.merged_deliveries == 0
    assert legacy_cluster.measured_ms == 0
    assert legacy_cluster.measured_count == 0
    assert legacy_cluster.latest_evidence == []

    evidence = ClusterEvidence(
        project_id="forgecruise",
        spec_id="FEAT-001",
        run_id="run-001",
        step_id="step-abc",
        step_kind=StepKind.VERIFY,
        outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
        round_num=1,
        summary="Verification failed (exit=1)",
        excerpt="AssertionError: boom",
        duration_ms=450,
        duration_measured=True,
        occurred_at=utc_now_iso(),
    )
    enriched = legacy_cluster.model_copy(
        update={
            "occurrence_count": 4,
            "affected_attempts": 3,
            "affected_deliveries": 2,
            "merged_deliveries": 1,
            "measured_ms": 1800,
            "measured_count": 4,
            "latest_evidence": [evidence],
        }
    )
    round_tripped = FailureCluster.model_validate_json(enriched.model_dump_json())
    assert round_tripped == enriched


def test_boundary_violation_and_merge_cancelled_or_error_outcomes(
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _setup_engine(temp_repo)
    try:
        # A. Boundary violation records `outcome_code="boundary_violation"` with measured duration
        spec = _make_spec("FEAT-347", slug="boundary-merge")
        engine.spec_store.save_spec(spec)
        wt, base_sha = engine.sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-bm", "main")
        try:
            (wt / "outside.txt").write_text("unauthorized\n", encoding="utf-8")
            run_b = _seed_run(engine.store, "run-001", spec.id)
            cfg = ConvergenceConfig(
                stage="dispatch",
                handoff_stage=HandoffStage.DISPATCH,
                max_autofix_rounds=1,
                verify_cmd="pytest -q",
                coding_runner=engine.runner,
                review_runner=engine.review_runner,
                sync_pr=False,
                check_remote_ci=False,
            )
            b_ok, _paused, _boundary, _head = check_immutability_and_paths(
                engine.runtime,
                engine.coding_executor,
                spec=spec,
                eval_spec=spec,
                effective_spec_sha="0" * 64,
                run=run_b,
                worktree_path=wt,
                base_sha=base_sha,
                head_sha=base_sha,
                round_num=0,
                initial_round=0,
                first_iter=True,
                skip_next_commit=False,
                prev_head_sha=None,
                immutability_guard=SpecImmutabilityGuard(engine.spec_store, spec),
                cfg=cfg,
            )
            assert b_ok is False
            b_step = [
                s for s in engine.store.list_steps(run_b.id) if s.kind == StepKind.PATH_CHECK
            ][-1]
            assert b_step.status == StepStatus.FAILED
            assert b_step.outcome_code == StepOutcomeCode.BOUNDARY_VIOLATION.value
            assert b_step.duration_measured is True

            # B. Merge error & merge cancelled on MergeQueue.land()
            spec_m = _make_spec("FEAT-348", slug="merge-only")
            engine.spec_store.save_spec(spec_m)
            wt_m, base_m = engine.sandbox.prepare_worktree(
                spec_m.id, f"fc/{spec_m.id}-merge", "main"
            )
            try:
                (wt_m / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"hi {name}"\n',
                    encoding="utf-8",
                )
                head_sha = engine.sandbox.commit_all(wt_m, "feat: valid edit")
                pr = engine.host.ensure_pull_request(
                    spec=spec_m,
                    branch_name=f"fc/{spec_m.id}-merge",
                    target_branch="main",
                    head_sha=head_sha,
                    body="test pr",
                )
                pr = engine.host.approve_pull_request(pr_number=pr.number, approver="reviewer")
                fp = engine.runtime.verification_fingerprint(spec_m, head_sha, "converge")

                run_err = engine.store.create_run(
                    RunRecord(
                        id="run-002",
                        spec_id=spec_m.id,
                        phase=RunPhase.VERIFYING,
                        stage=RunStage.FULL,
                        branch_name=f"fc/{spec_m.id}-merge",
                        target_branch="main",
                        base_sha=base_m,
                        head_sha=head_sha,
                        pr_number=pr.number,
                        pr_url=pr.url,
                        pr_approved=True,
                    )
                )
                engine.store.record_verification(run_err.id, fp)
                monkeypatch.setattr(
                    engine.runtime.host,
                    "merge_pull_request",
                    lambda **_kw: (_ for _ in ()).throw(RuntimeError("merge api 500")),
                )
                outcome_err = engine.merge_queue.land(spec_m, run_err, pr)
                assert outcome_err.merged is False
                m_step_err = [
                    s for s in engine.store.list_steps(run_err.id) if s.kind == StepKind.MERGE
                ][-1]
                assert m_step_err.status == StepStatus.FAILED
                assert m_step_err.outcome_code == StepOutcomeCode.MERGE_ERROR.value
                assert m_step_err.duration_measured is True

                run_cancel = engine.store.create_run(
                    RunRecord(
                        id="run-003",
                        spec_id=spec_m.id,
                        phase=RunPhase.VERIFYING,
                        stage=RunStage.FULL,
                        branch_name=f"fc/{spec_m.id}-merge",
                        target_branch="main",
                        base_sha=base_m,
                        head_sha=head_sha,
                        pr_number=pr.number,
                        pr_url=pr.url,
                        pr_approved=True,
                    )
                )
                engine.store.record_verification(run_cancel.id, fp)
                stop_ev = threading.Event()

                def _cancel_merge(**_kw: Any) -> str:
                    stop_ev.set()
                    raise RuntimeError("merge cancelled by stop_event")

                monkeypatch.setattr(engine.runtime.host, "merge_pull_request", _cancel_merge)
                outcome_cancel = engine.merge_queue.land(spec_m, run_cancel, pr, stop_event=stop_ev)
                assert outcome_cancel.merged is False
                m_step_cancel = [
                    s for s in engine.store.list_steps(run_cancel.id) if s.kind == StepKind.MERGE
                ][-1]
                assert m_step_cancel.status == StepStatus.FAILED
                assert m_step_cancel.outcome_code == StepOutcomeCode.MERGE_CANCELLED.value
                assert m_step_cancel.duration_measured is True
            finally:
                engine.sandbox.cleanup_worktree(wt_m)
        finally:
            engine.sandbox.cleanup_worktree(wt)
    finally:
        engine.store.close()


def test_retry_preserves_reason_with_step_reconciliation_and_no_fabricated_gates(
    temp_repo: Path,
) -> None:
    """FIX-031: retry preserves non-placeholder status_reason without inventing gates."""
    from forgecruise.models import NeedsHumanGate

    engine = _setup_engine(temp_repo)
    try:
        # 1. NEEDS_HUMAN with lingering RUNNING step: reconciles step & preserves original reason.
        s1 = _make_spec("FEAT-351", slug="retry-needs-human")
        engine.spec_store.save_spec(s1)
        r1 = engine.store.create_run(
            RunRecord(
                id="run-351",
                spec_id=s1.id,
                phase=RunPhase.NEEDS_HUMAN,
                stage=RunStage.FULL,
                branch_name=f"fc/{s1.id}-sample",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason="pytest exited with code 1 after 2 autofix rounds",
            )
        )
        engine.store.add_step(
            TimelineStep(
                id="step-351-running",
                run_id=r1.id,
                round_num=1,
                kind=StepKind.VERIFY,
                status=StepStatus.RUNNING,
                summary="Running pytest",
            )
        )
        run_retry_spec(engine.runtime, s1.id)
        r1_after = engine.store.get_run(r1.id)
        assert r1_after is not None
        assert r1_after.phase == RunPhase.ABORTED
        assert r1_after.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert (
            r1_after.status_reason
            == "pytest exited with code 1 after 2 autofix rounds (superseded by human retry)"
        )
        step_after = engine.store.list_steps(r1.id)[0]
        assert step_after.status == StepStatus.FAILED
        assert step_after.summary.endswith(" (superseded by retry)")

        # 2. Ungated HANDED_OFF retry: preserves reason and does NOT invent a gate.
        s2 = _make_spec("FEAT-352", slug="retry-handed-off")
        engine.spec_store.save_spec(s2)
        r2 = engine.store.create_run(
            RunRecord(
                id="run-352",
                spec_id=s2.id,
                phase=RunPhase.HANDED_OFF,
                stage=RunStage.DISPATCH,
                branch_name=f"fc/{s2.id}-sample",
                target_branch="main",
                needs_human_gate=None,
                status_reason="Dispatched PR to converge worker.",
            )
        )
        run_retry_spec(engine.runtime, s2.id)
        r2_after = engine.store.get_run(r2.id)
        assert r2_after is not None
        assert r2_after.phase == RunPhase.ABORTED
        assert r2_after.needs_human_gate is None
        assert (
            r2_after.status_reason
            == "Dispatched PR to converge worker. (superseded by human retry)"
        )

        # 3. Manual abort on ungated CODING run: keeps needs_human_gate=None.
        s3 = _make_spec("FEAT-353", slug="manual-abort")
        engine.spec_store.save_spec(s3)
        r3 = engine.store.create_run(
            RunRecord(
                id="run-353",
                spec_id=s3.id,
                phase=RunPhase.CODING,
                stage=RunStage.FULL,
                branch_name=f"fc/{s3.id}-sample",
                target_branch="main",
                needs_human_gate=None,
                status_reason="",
            )
        )
        run_abort_spec(engine.runtime, s3.id)
        r3_after = engine.store.get_run(r3.id)
        assert r3_after is not None
        assert r3_after.phase == RunPhase.ABORTED
        assert r3_after.needs_human_gate is None
        assert r3_after.status_reason == "Aborted by engineer."
    finally:
        engine.store.close()
