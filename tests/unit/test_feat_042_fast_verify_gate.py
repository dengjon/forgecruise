"""Unit and end-to-end tests for FEAT-042: optional `fast_verify_cmd` pre-review gate."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
from forgecruise.api.app import create_app
from forgecruise.config import (
    HostKind,
    LocalOverridesConfig,
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    save_config,
)
from forgecruise.engine._helpers import resolve_fast_verify_cmd
from forgecruise.engine.convergence import ConvergenceConfig, SpecImmutabilityGuard
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.harness.diagnostics import build_harness_snapshot
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    FindingSeverity,
    HandoffStage,
    Lesson,
    NeedsHumanGate,
    PullRequestInfo,
    ReviewFinding,
    ReviewMode,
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
    compute_spec_sha,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import (
    build_spec_views,
    open_readonly_runtime_store,
    redact_spec_view,
)
from forgecruise.specs import (
    FilesystemSpecStore,
    parse_spec_markdown,
    render_spec_markdown,
)
from forgecruise.store import LATEST_SCHEMA_VERSION, RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, _VerifyExecutionResult


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: initial commit")


# ---------------------------------------------------------------------------
# 1. Config, Spec Frontmatter, Legacy SHA Preservation & Resolution Precedence
# ---------------------------------------------------------------------------


def test_fast_verify_cmd_config_spec_sha_and_precedence() -> None:
    cfg_default = ProjectConfig()
    assert cfg_default.fast_verify_cmd is None

    cfg_blank = ProjectConfig(fast_verify_cmd="   ")
    assert cfg_blank.fast_verify_cmd is None

    cfg_set = ProjectConfig(fast_verify_cmd="  ruff check .  ")
    assert cfg_set.fast_verify_cmd == "ruff check ."

    ws_cfg = WorkspaceConfig(fast_verify_cmd="ruff check .")
    assert ws_cfg.fast_verify_cmd == "ruff check ."

    local_cfg = LocalOverridesConfig(fast_verify_cmd="pytest -q tests/unit")
    assert local_cfg.fast_verify_cmd == "pytest -q tests/unit"

    spec_none = SpecContract(
        id="FEAT-420",
        slug="fast-gate-none",
        title="Default spec without fast verify",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        spec_review=False,
        allowed_paths=["app/"],
        body_markdown="## Goal\nCheck legacy SHA preservation.\n",
    )
    assert spec_none.fast_verify_cmd is None

    # 1. render_spec_markdown omits fast_verify_cmd whenever None
    rendered_none = render_spec_markdown(spec_none)
    assert "fast_verify_cmd" not in rendered_none
    reparsed_none = parse_spec_markdown(rendered_none, slug="fast-gate-none")
    assert reparsed_none.fast_verify_cmd is None

    # 2. compute_spec_sha matches exact legacy frontmatter payload without fast_verify_cmd
    legacy_frontmatter = spec_none.to_frontmatter().model_dump(mode="json")
    for omitted in (
        "fast_verify_cmd",
        "coding_model",
        "coding_effort",
        "review_model",
        "review_effort",
    ):
        legacy_frontmatter.pop(omitted, None)
    expected_legacy_sha = hashlib.sha256(
        json.dumps(
            {
                "frontmatter": legacy_frontmatter,
                "body": spec_none.body_markdown.strip(),
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert compute_spec_sha(spec_none) == expected_legacy_sha

    # 3. Whitespace-only fast_verify_cmd normalizes to None and keeps legacy SHA
    spec_blank = spec_none.model_copy(update={"fast_verify_cmd": "   "})
    spec_blank_validated = SpecContract.model_validate(spec_blank.model_dump())
    assert spec_blank_validated.fast_verify_cmd is None
    assert compute_spec_sha(spec_blank_validated) == expected_legacy_sha

    # 4. Non-None fast_verify_cmd renders, round-trips, and changes SHA
    spec_override = spec_none.model_copy(update={"fast_verify_cmd": "ruff check app/"})
    rendered_set = render_spec_markdown(spec_override)
    assert "fast_verify_cmd: ruff check app/" in rendered_set
    reparsed_set = parse_spec_markdown(rendered_set, slug="fast-gate-none")
    assert reparsed_set.fast_verify_cmd == "ruff check app/"
    assert compute_spec_sha(spec_override) != expected_legacy_sha

    # 5. Resolution precedence: SpecContract overrides ProjectConfig
    assert resolve_fast_verify_cmd(cfg_default, spec_none) is None
    assert resolve_fast_verify_cmd(cfg_set, spec_none) == "ruff check ."
    assert resolve_fast_verify_cmd(cfg_set, spec_override) == "ruff check app/"


# ---------------------------------------------------------------------------
# 2. SQLite v5 -> v6 Migration & Strict mode=ro Pre-Migration Safety
# ---------------------------------------------------------------------------


def test_sqlite_v5_to_v6_migration_and_readonly_pre_migration_safety(tmp_path: Path) -> None:
    assert LATEST_SCHEMA_VERSION >= 6
    db_path = tmp_path / "v5_runtime.db"

    legacy_spec = SpecContract(
        id="FEAT-421",
        slug="legacy-v5",
        title="Legacy v5 spec",
        kind=SpecKind.FEAT,
        status=SpecStatus.READY,
        spec_review=False,
        verify_cmd="pytest -q",
        file_path="specs/active/FEAT-421-legacy-v5/spec.md",
        body_markdown="## Goal\nLegacy v5 body.\n",
    )

    with RuntimeStore(db_path) as st:
        st.upsert_spec(legacy_spec)
        st.create_run(
            RunRecord(
                id="run-001",
                spec_id="FEAT-421",
                phase=RunPhase.MERGED,
                stage=RunStage.FULL,
                branch_name="fc/FEAT-421-legacy-v5",
                target_branch="main",
                head_sha="a" * 40,
            )
        )
        st.record_verification("run-001", "fp-v5-preserved")

    # Drop fast_verify_cmd while preserving PRIMARY KEY constraints and rewind user_version to 5
    raw = sqlite3.connect(str(db_path))
    try:
        raw.execute("PRAGMA foreign_keys=OFF;")
        raw.execute("ALTER TABLE specs_index DROP COLUMN fast_verify_cmd;")
        raw.execute("PRAGMA user_version = 5;")
        raw.commit()
    finally:
        raw.close()

    # 1. Strict mode=ro open executes ZERO DDL/writes and safely defaults fast_verify_cmd=None
    with RuntimeStore(db_path, read_only=True) as ro:
        assert ro.schema_version() == 5
        executed_sql: list[str] = []
        ro._conn.set_trace_callback(executed_sql.append)  # noqa: SLF001
        indexed_list = ro.list_indexed_specs()
        indexed_one = ro.get_indexed_spec("FEAT-421")
        ro._conn.set_trace_callback(None)  # noqa: SLF001

        assert len(indexed_list) == 1
        assert indexed_list[0].fast_verify_cmd is None
        assert indexed_one is not None and indexed_one.fast_verify_cmd is None
        assert all(
            not any(
                kw in sql.upper() for kw in ("CREATE ", "ALTER ", "INSERT ", "UPDATE ", "BEGIN")
            )
            for sql in executed_sql
        )

    ro_res = open_readonly_runtime_store(db_path)
    assert ro_res.status == "migration_required"
    assert (
        ro_res.error is not None
        and "v5" in ro_res.error
        and f"v{LATEST_SCHEMA_VERSION}" in ro_res.error
    )

    # Verify user_version remained 5 after read-only checks
    verify_conn = sqlite3.connect(str(db_path))
    try:
        assert int(verify_conn.execute("PRAGMA user_version;").fetchone()[0]) == 5
    finally:
        verify_conn.close()

    # 2. Read-write open migrates v5 -> v6 idempotently and persists fast_verify_cmd
    with RuntimeStore(db_path) as migrated:
        assert migrated.schema_version() == LATEST_SCHEMA_VERSION
        assert migrated.verification_matches("run-001", "fp-v5-preserved") is True

        reloaded_legacy = migrated.get_indexed_spec("FEAT-421")
        assert reloaded_legacy is not None and reloaded_legacy.fast_verify_cmd is None

        updated_spec = legacy_spec.model_copy(update={"fast_verify_cmd": "ruff check ."})
        migrated.sync_specs([updated_spec])
        reloaded_synced = migrated.get_indexed_spec("FEAT-421")
        assert reloaded_synced is not None
        assert reloaded_synced.fast_verify_cmd == "ruff check ."

        updated_again = legacy_spec.model_copy(update={"fast_verify_cmd": "mypy forgecruise"})
        migrated.upsert_spec(updated_again)
        reloaded_upserted = migrated.get_indexed_spec("FEAT-421")
        assert reloaded_upserted is not None
        assert reloaded_upserted.fast_verify_cmd == "mypy forgecruise"


# ---------------------------------------------------------------------------
# 3. Projection & API Redaction of fast_verify_cmd
# ---------------------------------------------------------------------------


def test_fast_verify_cmd_projection_and_api_redaction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg = ProjectConfig(
        project_name="fast-redact-demo",
        host=HostKind.LOCAL,
        runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="ruff check .",
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    synthetic_fast_tok = "ghp_" + "1234567890abcdef1234567890abcd"
    synthetic_verify_tok = "ghp_" + ("a" * 28)
    secret_fast_cmd = f"TOKEN={synthetic_fast_tok} curl https://u:pass@x.test && true"
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="secret-fast",
        title="Secret fast verify",
        verify_cmd=f"TOKEN={synthetic_verify_tok} pytest -q",
        fast_verify_cmd=secret_fast_cmd,
    )

    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    try:
        store.sync_specs([spec])
        raw_views = build_spec_views(store, [spec])
        assert len(raw_views) == 1
        redacted_view = redact_spec_view(raw_views[0])
        assert redacted_view.fast_verify_cmd is not None
        assert synthetic_fast_tok not in redacted_view.fast_verify_cmd
        assert "u:pass@" not in redacted_view.fast_verify_cmd
        assert "[REDACTED]" in redacted_view.fast_verify_cmd
        assert redacted_view.verify_cmd is not None
        assert synthetic_verify_tok not in redacted_view.verify_cmd
    finally:
        store.close()

    app = create_app(repo, web_dist_dir=tmp_path / "no-dist")
    with TestClient(app) as client:
        resp_list = client.get("/api/specs")
        assert resp_list.status_code == 200
        payload = resp_list.json()
        assert len(payload) == 1
        assert payload[0]["fast_verify_cmd"] is not None
        assert synthetic_fast_tok not in payload[0]["fast_verify_cmd"]
        assert "u:pass@" not in payload[0]["fast_verify_cmd"]
        assert "[REDACTED]" in payload[0]["fast_verify_cmd"]

        resp_one = client.get(f"/api/specs/{spec.id}")
        assert resp_one.status_code == 200
        one_payload = resp_one.json()
        assert one_payload["fast_verify_cmd"] == payload[0]["fast_verify_cmd"]


# ---------------------------------------------------------------------------
# 4. ConvergenceLoop Pre-Review Short-Circuit, Auto-Fix & verified_runs Invariant
# ---------------------------------------------------------------------------


class _ScriptedFastVerifyRunner(AgentRunner):
    """Programmable runner tracking coding/review calls and simulating broken -> fixed code."""

    def __init__(
        self,
        *,
        fix_on_autofix: bool = True,
        zero_change_on_autofix: bool = False,
        review_passes: bool = True,
    ) -> None:
        self.fix_on_autofix = fix_on_autofix
        self.zero_change_on_autofix = zero_change_on_autofix
        self.review_passes = review_passes
        self.coding_requests: list[CodingRequest] = []
        self.review_requests: list[ReviewRequest] = []

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
    ) -> CodingResult:
        del lessons
        self.coding_requests.append(request)
        target = request.worktree_path / "app" / "core.py"
        if not request.is_autofix:
            # Round 0 produces broken candidate (caught by fast_verify_cmd)
            target.write_text("VALUE = 'BROKEN'\n", encoding="utf-8")
            return CodingResult(summary="Wrote broken round-0 candidate", duration_ms=5)

        if self.zero_change_on_autofix:
            return CodingResult(summary="Made no edits", duration_ms=5)

        if self.fix_on_autofix:
            target.write_text("VALUE = 'FIXED'\n", encoding="utf-8")
            return CodingResult(summary="Fixed candidate after fast verify failure", duration_ms=5)

        target.write_text(f"VALUE = 'STILL_BROKEN_{request.round_num}'\n", encoding="utf-8")
        return CodingResult(summary="Still broken edit", duration_ms=5)

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        self.review_requests.append(request)
        if self.review_passes:
            return ReviewResult(summary="Review clean", findings=[], duration_ms=5)
        return ReviewResult(summary="Review failed", findings=[], duration_ms=5)


class _SpyHost(LocalGitAdapter):
    """LocalGitAdapter wrapper recording every PR sync call."""

    def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
        super().__init__(repo_root, store)
        self.ensure_pr_calls: list[dict[str, Any]] = []

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
        refresh_number: int | None = None,
    ) -> PullRequestInfo:
        self.ensure_pr_calls.append(
            {
                "spec_id": spec.id,
                "head_sha": head_sha,
                "refresh_number": refresh_number,
            }
        )
        return super().ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            body=body,
            force_push=force_push,
            refresh_number=refresh_number,
        )


class _SpySandbox(GitWorktreeSandbox):
    """Sandbox spying on every `run_verify` call and recording `verified_runs` state."""

    def __init__(self, repo_root: Path, worktrees_dir: Path, config: ProjectConfig) -> None:
        super().__init__(
            repo_root,
            protected_paths=config.protected_paths,
            boundary_policy=config.boundary_policy,
            worktrees_root=worktrees_dir,
        )
        self.verify_calls: list[dict[str, Any]] = []
        self.store_ref: RuntimeStore | None = None
        self.runner_ref: _ScriptedFastVerifyRunner | None = None
        self.host_ref: _SpyHost | None = None

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: Any = None,
    ) -> CommandExecutionResult:
        res = super().run_verify(worktree_path, verify_cmd, stop_event=stop_event)
        verified_count = 0
        if self.store_ref is not None:
            row = self.store_ref._conn.execute("SELECT COUNT(*) FROM verified_runs").fetchone()  # noqa: SLF001
            verified_count = int(row[0]) if row else 0
        self.verify_calls.append(
            {
                "cmd": verify_cmd,
                "exit_code": res.exit_code,
                "review_calls_so_far": len(self.runner_ref.review_requests)
                if self.runner_ref
                else 0,
                "pr_sync_calls_so_far": len(self.host_ref.ensure_pr_calls) if self.host_ref else 0,
                "verified_runs_count": verified_count,
            }
        )
        return res


def _build_engine_harness(
    tmp_path: Path,
    *,
    fast_verify_cmd: str | None,
    default_verify_cmd: str,
    spec_fast_verify_cmd: str | None = None,
    max_autofix_rounds: int = 2,
    runner: _ScriptedFastVerifyRunner | None = None,
) -> tuple[
    WorkflowEngine,
    SpecContract,
    RuntimeStore,
    _ScriptedFastVerifyRunner,
    _SpyHost,
    _SpySandbox,
]:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    cfg = ProjectConfig(
        project_name="fast-verify-e2e",
        host=HostKind.LOCAL,
        runner=RunnerKind.MOCK,
        default_branch="main",
        protected_branches=[],
        default_verify_cmd=default_verify_cmd,
        fast_verify_cmd=fast_verify_cmd,
        max_autofix_rounds=max_autofix_rounds,
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fast-gate-check",
        title="Test fast verify gate",
        target_branch="main",
        spec_review=False,
        allowed_paths=["app/"],
        fast_verify_cmd=spec_fast_verify_cmd,
    )
    spec = spec_store.save_spec(spec.model_copy(update={"status": SpecStatus.READY}))
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    store.sync_specs([spec])

    eff_runner = runner or _ScriptedFastVerifyRunner()
    host = _SpyHost(repo, store)
    sandbox = _SpySandbox(repo, repo / ".forgecruise" / "state" / "worktrees", cfg)
    sandbox.store_ref = store
    sandbox.runner_ref = eff_runner
    sandbox.host_ref = host

    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=eff_runner,
        review_runner=eff_runner,
        host=host,
        lesson_provider=lambda _s: [],
    )
    return engine, spec, store, eff_runner, host, sandbox


def test_fast_verify_short_circuits_before_pr_sync_and_review_then_enters_review_after_fix(
    tmp_path: Path,
) -> None:
    fast_cmd = (
        'python3 -c "import pathlib, sys; '
        "sys.exit(0 if 'FIXED' in pathlib.Path('app/core.py').read_text() else 1)\""
    )
    full_cmd = (
        "python3 -c \"import pathlib; print('FULL_VERIFY_OK'); "
        "assert 'FIXED' in pathlib.Path('app/core.py').read_text()\""
    )

    engine, spec, store, runner, host, sandbox = _build_engine_harness(
        tmp_path,
        fast_verify_cmd=fast_cmd,
        default_verify_cmd=full_cmd,
        max_autofix_rounds=2,
    )
    try:
        run = engine.execute_spec(spec)
        assert run is not None
        assert run.phase == RunPhase.MERGED
        assert run.autofix_round == 1

        # 3 verify invocations total:
        #   0: round 0 fast_verify_cmd -> FAILS (before PR_SYNC & REVIEW; verified_runs == 0)
        #   1: round 1 fast_verify_cmd -> PASSES (before PR_SYNC & REVIEW; verified_runs == 0)
        #   2: round 1 full verify_cmd -> PASSES (after PR_SYNC & REVIEW)
        assert len(sandbox.verify_calls) == 3
        c0, c1, c2 = sandbox.verify_calls
        assert c0["cmd"] == fast_cmd
        assert c0["exit_code"] == 1
        assert c0["review_calls_so_far"] == 0
        assert c0["pr_sync_calls_so_far"] == 0
        assert c0["verified_runs_count"] == 0

        assert c1["cmd"] == fast_cmd
        assert c1["exit_code"] == 0
        assert c1["review_calls_so_far"] == 0
        assert c1["pr_sync_calls_so_far"] == 0
        assert c1["verified_runs_count"] == 0

        assert c2["cmd"] == full_cmd
        assert c2["exit_code"] == 0
        assert c2["review_calls_so_far"] == 1
        assert c2["pr_sync_calls_so_far"] == 1

        # Only 1 review call (never wasted on broken round 0)
        assert len(runner.review_requests) == 1
        assert runner.review_requests[0].round_num == 1

        # Auto-Fix round 1 received fast_verify_cmd diagnostics
        assert len(runner.coding_requests) == 2
        assert runner.coding_requests[1].is_autofix is True
        assert (
            "Pre-review fast_verify_cmd failed" in runner.coding_requests[1].verify_failure_output
        )

        # Timeline reuses StepKind.VERIFY and shows no PR_SYNC/REVIEW in round 0
        steps = store.list_steps(run.id)
        failed, passed, _full = [s for s in steps if s.kind == StepKind.VERIFY]
        assert (failed.outcome_code, failed.local_exit_code) == (StepOutcomeCode.VERIFY_FAILED, 1)
        assert (passed.outcome_code, passed.local_exit_code) == (StepOutcomeCode.PASSED, 0)
        assert failed.duration_measured and passed.duration_measured
        snapshot = build_harness_snapshot(runs=[run], findings=[], lessons=[], steps=steps)
        assert "step:verify:verify_failed" in {c.cluster_key for c in snapshot.clusters}
        assert "verification" in {s.category for s in snapshot.suggestions}
        round0_steps = [(s.kind, s.status) for s in steps if s.round_num == 0]
        assert (StepKind.VERIFY, StepStatus.FAILED) in round0_steps
        assert not any(k in {StepKind.PR_SYNC, StepKind.REVIEW} for k, _ in round0_steps)

        round1_kinds = [s.kind for s in steps if s.round_num == 1]
        assert round1_kinds[:6] == [
            StepKind.AUTOFIX,
            StepKind.PATH_CHECK,
            StepKind.VERIFY,
            StepKind.PR_SYNC,
            StepKind.REVIEW,
            StepKind.VERIFY,
        ]

        # verified_runs written ONLY after full verify_cmd succeeded
        row = store._conn.execute(  # noqa: SLF001
            "SELECT COUNT(*) FROM verified_runs WHERE run_id = ?", (run.id,)
        ).fetchone()
        assert row is not None and int(row[0]) == 1
    finally:
        store.close()


def test_fast_verify_transient_failure_records_measured_infra_incident(tmp_path: Path) -> None:
    engine, spec, store, runner, host, sandbox = _build_engine_harness(
        tmp_path, fast_verify_cmd="fast", default_verify_cmd="full"
    )
    result = _VerifyExecutionResult.create(
        command="fast",
        exit_code=7,
        duration_ms=0,
        transient_reason_code="ECONNRESET",
        transient_exhausted=True,
    )
    try:
        with (
            patch.object(sandbox, "run_verify", return_value=result),
            patch("forgecruise.engine._convergence_ops.elapsed_ms_since", return_value=37),
        ):
            run = engine.execute_spec(spec)
        assert run is not None and run.phase == RunPhase.NEEDS_HUMAN
        assert run.autofix_round == 0 and not runner.review_requests and not host.ensure_pr_calls
        steps = store.list_steps(run.id)
        (step,) = [s for s in steps if s.kind == StepKind.VERIFY]
        assert step.status == StepStatus.FAILED
        assert step.outcome_code == StepOutcomeCode.VERIFY_TRANSIENT_INFRA
        assert step.local_exit_code == 7
        assert step.duration_measured and step.duration_ms == 37
        assert run.verify_ms == step.duration_ms
        snapshot = build_harness_snapshot(runs=[run], findings=[], lessons=[], steps=steps)
        assert "step:verify:verify_transient_infra" in {c.cluster_key for c in snapshot.clusters}
        assert "verification" in {s.category for s in snapshot.suggestions}
    finally:
        store.close()


def test_fast_verify_pass_never_writes_verified_runs_or_substitutes_for_full_verify(
    tmp_path: Path,
) -> None:
    fast_cmd = "python3 -c \"print('FAST_OK')\""
    failing_full_cmd = (
        "python3 -c \"import sys; print('FULL_FAILED', file=sys.stderr); sys.exit(1)\""
    )

    engine, spec, store, runner, host, sandbox = _build_engine_harness(
        tmp_path,
        fast_verify_cmd=fast_cmd,
        default_verify_cmd=failing_full_cmd,
        max_autofix_rounds=0,
    )
    try:
        run = engine.execute_spec(spec)
        assert run is not None
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED

        # Fast verify passed, PR synced, review ran, then authoritative full verify failed
        assert len(runner.review_requests) == 1
        assert len(host.ensure_pr_calls) == 1
        assert [c["cmd"] for c in sandbox.verify_calls] == [fast_cmd, failing_full_cmd]
        assert [c["exit_code"] for c in sandbox.verify_calls] == [0, 1]

        # Hard verified_runs invariant: ZERO rows written because full verify_cmd failed
        row = store._conn.execute(  # noqa: SLF001
            "SELECT COUNT(*) FROM verified_runs WHERE run_id = ?", (run.id,)
        ).fetchone()
        assert row is not None and int(row[0]) == 0
    finally:
        store.close()


def test_fast_verify_respects_max_autofix_rounds_zero_change_guard_and_secret_redaction(
    tmp_path: Path,
) -> None:
    # 1. max_autofix_rounds=0 with secret in fast_verify_cmd trips Gate #3 with review_calls == 0
    synthetic_tok = "ghp_" + "1234567890abcdef1234567890abcd"
    secret_fast_cmd = f"TOKEN={synthetic_tok} python3 -c 'import sys; sys.exit(1)'"
    engine_0, spec_0, store_0, runner_0, host_0, _sb_0 = _build_engine_harness(
        tmp_path / "case_budget_0",
        fast_verify_cmd=secret_fast_cmd,
        default_verify_cmd="python3 -c 'print(1)'",
        max_autofix_rounds=0,
    )
    try:
        run_0 = engine_0.execute_spec(spec_0)
        assert run_0 is not None
        assert run_0.phase == RunPhase.NEEDS_HUMAN
        assert run_0.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert len(runner_0.review_requests) == 0
        assert len(host_0.ensure_pr_calls) == 0
        assert synthetic_tok not in run_0.status_reason
        assert "[REDACTED]" in run_0.status_reason
        row_0 = store_0._conn.execute("SELECT COUNT(*) FROM verified_runs").fetchone()  # noqa: SLF001
        assert row_0 is not None and int(row_0[0]) == 0
    finally:
        store_0.close()

    # 2. Zero-change Auto-Fix after fast_verify_cmd failure trips guard with review_calls == 0
    zero_runner = _ScriptedFastVerifyRunner(zero_change_on_autofix=True)
    engine_z, spec_z, store_z, runner_z, host_z, _sb_z = _build_engine_harness(
        tmp_path / "case_zero_change",
        fast_verify_cmd="python3 -c 'import sys; sys.exit(1)'",
        default_verify_cmd="python3 -c 'print(1)'",
        max_autofix_rounds=2,
        runner=zero_runner,
    )
    try:
        run_z = engine_z.execute_spec(spec_z)
        assert run_z is not None
        assert run_z.phase == RunPhase.NEEDS_HUMAN
        assert run_z.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "zero worktree changes" in run_z.status_reason
        assert len(runner_z.review_requests) == 0
        assert len(host_z.ensure_pr_calls) == 0
        row_z = store_z._conn.execute("SELECT COUNT(*) FROM verified_runs").fetchone()  # noqa: SLF001
        assert row_z is not None and int(row_z[0]) == 0
    finally:
        store_z.close()


def test_spec_fast_verify_cmd_overrides_project_config_and_none_preserves_legacy_flow(
    tmp_path: Path,
) -> None:
    # 1. ProjectConfig has failing fast_verify_cmd, SpecContract overrides with passing command
    engine_ov, spec_ov, store_ov, runner_ov, host_ov, sandbox_ov = _build_engine_harness(
        tmp_path / "case_override",
        fast_verify_cmd="python3 -c 'import sys; sys.exit(1)'",
        spec_fast_verify_cmd="python3 -c \"print('SPEC_FAST_OK')\"",
        default_verify_cmd="python3 -c \"print('FULL_OK')\"",
        max_autofix_rounds=1,
    )
    try:
        run_ov = engine_ov.execute_spec(spec_ov)
        assert run_ov is not None
        assert run_ov.phase == RunPhase.MERGED
        assert len(runner_ov.review_requests) == 1
        assert len(host_ov.ensure_pr_calls) >= 1
        assert [c["cmd"] for c in sandbox_ov.verify_calls] == [
            "python3 -c \"print('SPEC_FAST_OK')\"",
            "python3 -c \"print('FULL_OK')\"",
        ]
    finally:
        store_ov.close()

    # 2. fast_verify_cmd=None runs only post-review verify_cmd (zero pre-review verify calls)
    engine_none, spec_none, store_none, runner_none, _host_none, sandbox_none = (
        _build_engine_harness(
            tmp_path / "case_none",
            fast_verify_cmd=None,
            default_verify_cmd="python3 -c \"print('FULL_ONLY')\"",
            max_autofix_rounds=1,
        )
    )
    try:
        run_none = engine_none.execute_spec(spec_none)
        assert run_none is not None
        assert run_none.phase == RunPhase.MERGED
        assert len(runner_none.review_requests) == 1
        assert len(sandbox_none.verify_calls) == 1
        assert sandbox_none.verify_calls[0]["cmd"] == "python3 -c \"print('FULL_ONLY')\""
        assert sandbox_none.verify_calls[0]["review_calls_so_far"] == 1
    finally:
        store_none.close()


def test_fast_verify_autofix_preserves_forced_full_review_round_on_resume(
    tmp_path: Path,
) -> None:
    """Short-circuiting via fast_verify_cmd Auto-Fix must carry `full_review_round` forward."""

    class _ResumeFullReviewRunner(AgentRunner):
        def __init__(self) -> None:
            self.coding_requests: list[CodingRequest] = []
            self.review_requests: list[ReviewRequest] = []

        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            del lessons
            self.coding_requests.append(request)
            target = request.worktree_path / "app" / "core.py"
            if request.round_num == 2:
                # Still broken on first fast-verify autofix (different message to avoid stagnation)
                target.write_text("VALUE = 'BROKEN_ROUND_2'\n", encoding="utf-8")
            elif request.round_num == 3:
                # Passes fast_verify_cmd on round 3 -> triggers forced ReviewMode.FULL
                target.write_text("VALUE = 'PASS_FAST_R3'\n", encoding="utf-8")
            elif request.round_num == 4:
                # After review finding on round 3, breaks fast_verify_cmd once more
                target.write_text("VALUE = 'BROKEN_ROUND_4'\n", encoding="utf-8")
            else:
                # Round 5 passes fast_verify_cmd -> should use delta review, NOT re-force FULL
                target.write_text("VALUE = 'PASS_FAST_R5'\n", encoding="utf-8")
            return CodingResult(summary=f"Autofix round {request.round_num}", duration_ms=5)

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            self.review_requests.append(request)
            if request.round_num == 3:
                return ReviewResult(
                    summary="Round 3 blocking finding",
                    findings=[
                        ReviewFinding(
                            id="f-r3-1",
                            run_id=request.run_id,
                            round_num=request.round_num,
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            title="Require PASS_FAST_R5 value",
                            detail="Update VALUE to PASS_FAST_R5",
                            file_path="app/core.py",
                            line=1,
                        )
                    ],
                    duration_ms=5,
                )
            if request.prior_findings:
                return ReviewResult(
                    summary="Prior findings resolved",
                    findings=[],
                    resolved_finding_ids=[item.id for item in request.prior_findings],
                    duration_ms=5,
                )
            return ReviewResult(summary="Clean", findings=[], duration_ms=5)

    fast_cmd = (
        "python3 -c \"import pathlib, sys; txt = pathlib.Path('app/core.py').read_text(); "
        "sys.exit(0 if 'PASS_FAST' in txt else (print(txt, file=sys.stderr) or 1))\""
    )
    full_cmd = "python3 -c \"print('FULL_OK')\""

    runner = _ResumeFullReviewRunner()
    engine, spec, store, _runner, _host, sandbox = _build_engine_harness(
        tmp_path,
        fast_verify_cmd=fast_cmd,
        default_verify_cmd=full_cmd,
        max_autofix_rounds=5,
        runner=runner,
    )
    try:
        wt, base_sha = sandbox.prepare_worktree(
            spec.id, "fc/fix-fast-gate-check", spec.target_branch
        )

        # Simulate a prior dispatch commit (`prev_head_sha`) followed by a paused round-1 commit
        (wt / "app" / "core.py").write_text("VALUE = 'DISPATCH_R0'\n", encoding="utf-8")
        prev_head_sha = sandbox.commit_all(wt, "fix: prior dispatch commit")
        (wt / "app" / "core.py").write_text("VALUE = 'BROKEN_ROUND_1'\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "fix: paused boundary-approved commit")

        run = store.create_run(
            RunRecord(
                id="run-resume-full-review",
                spec_id=spec.id,
                branch_name="fc/fix-fast-gate-check",
                target_branch=spec.target_branch,
                stage=RunStage.FULL,
                phase=RunPhase.CODING,
                base_sha=base_sha,
                head_sha=head_sha,
                worktree_path=str(wt),
                autofix_round=1,
            )
        )

        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=5,
            verify_cmd=full_cmd,
            fast_verify_cmd=fast_cmd,
            coding_runner=runner,
            review_runner=runner,
            sync_pr=True,
            check_remote_ci=False,
            commit_round0=False,
            skip_review=False,
            post_review_comments=False,
            full_review_round=1,
            commit_scope="full",
        )
        outcome = engine.convergence.run(
            spec=spec,
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            cfg=conv_cfg,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(engine.spec_store, spec),
            initial_round=1,
            initial_prev_head_sha=prev_head_sha,
            initial_frozen_ledger=[],
        )

        assert outcome.passed is True
        assert outcome.round_num == 5

        # Round 1 & 2 failed fast_verify_cmd -> first review ran on round 3 as full DISCOVERY
        # (`scoped_followup=False`) despite non-None initial_prev_head_sha and FROZEN_DELTA.
        round3_reviews = [req for req in runner.review_requests if req.round_num == 3]
        assert len(round3_reviews) == 1
        assert round3_reviews[0].review_mode == ReviewMode.DISCOVERY
        assert round3_reviews[0].scoped_followup is False

        # Round 4 failed fast_verify_cmd after round 3's full review;
        # round 5 runs scoped follow-up (`scoped_followup=True`).
        round5_reviews = [req for req in runner.review_requests if req.round_num == 5]
        assert round5_reviews
        assert all(req.review_mode == ReviewMode.DISCOVERY for req in round5_reviews)
        assert all(req.scoped_followup is True for req in round5_reviews)
    finally:
        store.close()


def test_executor_exceptions_pause_without_autofix(tmp_path: Path) -> None:
    from forgecruise.workspace import WorkspaceError

    for stage in ("fast", "full"):
        engine, spec, store, runner, host, sandbox = _build_engine_harness(
            tmp_path / stage,
            fast_verify_cmd="fast" if stage == "fast" else None,
            default_verify_cmd="full",
        )
        try:
            with patch.object(sandbox, "run_verify", side_effect=WorkspaceError("executor down")):
                run = engine.execute_spec(spec)
            assert run and run.phase == RunPhase.NEEDS_HUMAN and not run.autofix_round
            (step,) = [s for s in store.list_steps(run.id) if s.kind == StepKind.VERIFY]
            assert step.status == StepStatus.FAILED
            assert step.outcome_code == StepOutcomeCode.VERIFY_TRANSIENT_INFRA
            assert "executor down" in step.output_excerpt
        finally:
            store.close()
