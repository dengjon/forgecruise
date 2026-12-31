"""Unit tests for FEAT-056: Harness evaluation brief, guarded evaluator, and LKG lifecycle."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import forgecruise.ops.lifecycle as lifecycle_mod
import pytest
from forgecruise.config import (
    ProjectConfig,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMode,
    load_workspace_project_context,
    save_config,
    save_project_config,
    save_workspace_config,
    state_dir_path,
)
from forgecruise.detect import RunnerCapabilities
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import (
    ControlIntentKind,
    FailureCluster,
    FindingSeverity,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewFinding,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    SuggestionSeverity,
    TimelineStep,
)
from forgecruise.ops.evaluator import (
    EvaluationDecision,
    LessonProposal,
    SpecProposal,
    SubprocessHarnessEvaluator,
    _resolve_proposal_branches,
    build_evaluator_prompt,
    build_strict_json_schema,
    evaluate_and_materialize_proposals,
)
from forgecruise.ops.harness_brief import (
    ActiveSpecSummary,
    BriefInputError,
    ConvergenceFailureSummary,
    DeNoisedFindingGroup,
    EngineDriftStatus,
    HarnessEvaluationBrief,
    RestartScope,
    ServeMode,
    SuggestionSummary,
    TransientInterruptionSummary,
    _enforce_brief_byte_budget,
    build_harness_evaluation_brief,
    classify_restart_scope,
    compute_engine_drift,
    fetch_remote_watch_branch,
)
from forgecruise.ops.lifecycle import (
    CommandOutcome,
    DaemonReleaseState,
    DrainResult,
    HealthProbeResult,
    SelfEvolveState,
    SelfHostUpgradeController,
    ServeReleaseState,
    SmokeCheckResult,
    StartedProcess,
    _open_trusted_log_fd,
    clear_quarantine,
    load_self_evolve_state,
    save_self_evolve_state,
)
from forgecruise.runners._protocol import RunnerExecutionError
from forgecruise.scheduler import ProcessFileLock
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_loop_script_module() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "self_evolve_loop.py"
    spec = importlib.util.spec_from_file_location("self_evolve_loop_script", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo_with_remote(
    tmp_path: Path,
    *,
    name: str = "engine",
    branch: str = "test/basic_func_v0.0.1",
) -> tuple[Path, Path, str]:
    """Create a local repo + bare `origin` remote and initial commit on `branch`."""
    bare = tmp_path / f"{name}-origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "ops-test@example.com")
    _git(repo, "config", "user.name", "Ops Test")
    _git(repo, "checkout", "-b", branch)

    (repo / "forgecruise").mkdir(parents=True, exist_ok=True)
    (repo / "forgecruise" / "api").mkdir(parents=True, exist_ok=True)
    (repo / "web" / "dist").mkdir(parents=True, exist_ok=True)
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "forgecruise" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "forgecruise" / "api" / "app.py").write_text("API_VER = 1\n", encoding="utf-8")
    (repo / "web" / "dist" / "index.html").write_text("<html>v1</html>\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", branch)
    head_sha = _git(repo, "rev-parse", "HEAD")
    return repo, bare, head_sha


def _push_remote_commit(
    tmp_path: Path,
    bare: Path,
    engine_repo: Path,
    *,
    branch: str,
    files: dict[str, str],
    message: str,
) -> str:
    """Create a commit on a scratch clone, push to bare `origin`, and fetch into `engine_repo`."""
    scratch = tmp_path / f"pusher-{abs(hash((message, tuple(sorted(files.keys()))))) % 100000}"
    if not scratch.exists():
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "clone",
                "-b",
                branch,
                str(bare),
                str(scratch),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        _git(scratch, "config", "user.email", "ops-test@example.com")
        _git(scratch, "config", "user.name", "Ops Test")
    else:
        _git(scratch, "pull", "--ff-only", "origin", branch)

    for rel_path, content in files.items():
        full = scratch / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(scratch, "add", ".")
    _git(scratch, "commit", "-m", message)
    _git(scratch, "push", "origin", branch)
    new_sha = _git(scratch, "rev-parse", "HEAD")
    _git(engine_repo, "fetch", "origin", branch)
    return new_sha


def _make_workspace_context(
    tmp_path: Path,
    *,
    target_repo: Path,
    project_name: str = "demo-proj",
    create_db: bool = True,
) -> WorkspaceContext:
    ws_root = tmp_path / "workspace"
    ws_root.mkdir(parents=True, exist_ok=True)
    cfg = ProjectConfig(
        project_name=project_name,
        repo_path=str(target_repo),
        default_branch="main",
    )
    save_config(ws_root, cfg)
    specs_root = ws_root / cfg.spec_dir
    lessons_dir = specs_root / "lessons"
    state_dir = state_dir_path(ws_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "runtime.db"
    if create_db:
        with RuntimeStore(db_path):
            pass
    return WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=ws_root,
        control_root=ws_root,
        project_id=None,
        config=cfg,
        workspace_config=None,
        specs_root=specs_root,
        lessons_dir=lessons_dir,
        state_dir=state_dir,
        runtime_db=db_path,
        worktrees_dir=state_dir / "worktrees",
        managed_repo_dir=None,
        target_repo=target_repo,
        is_managed_checkout=False,
    )


def _insert_run(
    store: RuntimeStore,
    *,
    run_id: str,
    spec_id: str,
    phase: RunPhase,
    gate: NeedsHumanGate | None = None,
    status_reason: str = "",
    autofix_round: int = 0,
    started_at: str = "2026-12-24T10:00:00Z",
) -> RunRecord:
    rec = RunRecord(
        id=run_id,
        spec_id=spec_id,
        phase=phase,
        branch_name=f"fc/{spec_id.lower()}",
        target_branch="main",
        autofix_round=autofix_round,
        needs_human_gate=gate,
        status_reason=status_reason,
        started_at=started_at,
        updated_at=started_at,
    )
    store.create_run(rec)
    return rec


class _StaticEvaluator:
    def __init__(self, decision: EvaluationDecision) -> None:
        self.decision = decision
        self.calls: list[HarnessEvaluationBrief] = []

    def evaluate(self, brief: HarnessEvaluationBrief) -> EvaluationDecision:
        self.calls.append(brief)
        return self.decision


# ======================================================================
# 1. Harness Evaluation Brief & Engine Drift Classifier Tests
# ======================================================================


def test_classify_restart_scope_rules() -> None:
    assert classify_restart_scope([]) == RestartScope.NONE
    assert (
        classify_restart_scope(["README.md", "AGENTS.md", "docs/arch.md", "tests/unit/test_a.py"])
        == RestartScope.NONE
    )
    assert (
        classify_restart_scope(["forgecruise/api/app.py", "web/src/App.tsx", "docs/notes.md"])
        == RestartScope.SERVE_ONLY
    )
    assert classify_restart_scope(["web/package.json"]) == RestartScope.SERVE_ONLY
    assert (
        classify_restart_scope(["forgecruise/api/app.py", "forgecruise/models.py"])
        == RestartScope.FULL_RESTART
    )
    assert classify_restart_scope(["forgecruise/scheduler.py"]) == RestartScope.FULL_RESTART
    assert classify_restart_scope(["pyproject.toml"]) == RestartScope.FULL_RESTART
    assert classify_restart_scope(["scripts/self_evolve_loop.py"]) == RestartScope.FULL_RESTART


def test_brief_denoising_stale_lessons_whitelist_redaction_and_drift(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Synthetic secret constructed dynamically so repo hygiene scanner never flags test source.
    synthetic_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"

    # Seed specs: 1 active, 1 archived
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="existing-feature",
        title=f"Existing spec with {synthetic_secret}",
        target_branch=branch,
        allowed_paths=["forgecruise/core.py"],
    )
    archived = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="old-archived",
        title="Old archived spec",
        target_branch=branch,
        allowed_paths=["forgecruise/core.py"],
    )
    spec_store.archive_spec(archived.id)

    # Seed lessons: 1 active matching tracked file, 1 active STALE matching 0 files, 1 candidate
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    secret_guidance_marker = "DO_NOT_LEAK_THIS_LESSON_GUIDANCE_BODY"
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Active matched lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["forgecruise/**"],
            cue="Editing forgecruise",
            guidance=secret_guidance_marker,
            counterexample="SECRET_COUNTEREXAMPLE_BODY",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Stale active lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["deleted_legacy_dir/**"],
            cue="Editing legacy dir",
            guidance=secret_guidance_marker,
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-003",
            title="Candidate unmatched lesson",
            status=LessonStatus.CANDIDATE,
            path_globs=["nonexistent/**"],
            cue="Candidate cue",
            guidance=secret_guidance_marker,
        )
    )

    # Seed runs:
    # - run-active: active in-flight retry (phase.is_transient)
    # - run-transient: ABORTED with network timeout / cancellation
    # - run-blocker: NEEDS_HUMAN circuit breaker failure with round-0 and round-1 findings
    # - run-merged: MERGED run with a round-0 blocking finding repaired in autofix
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(
            store,
            run_id="run-active",
            spec_id="FEAT-001",
            phase=RunPhase.AUTO_FIXING,
            autofix_round=1,
            started_at="2026-12-24T10:04:00Z",
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="act-r0-f1",
                    run_id="run-active",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="transient_active_cat",
                    file_path="forgecruise/core.py",
                    title="Active retry finding should be excluded",
                    detail="Should not appear in de-noised blocker groups",
                )
            ],
        )

        _insert_run(
            store,
            run_id="run-transient",
            spec_id="FIX-002",
            phase=RunPhase.ABORTED,
            status_reason="codex exec cancelled by stop_event during network timeout",
            started_at="2026-12-24T10:03:00Z",
        )
        store.add_step(
            TimelineStep(
                id="step-tr-1",
                run_id="run-transient",
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.FAILED,
                summary="Runner cancelled: TLS handshake timeout",
                output_excerpt=f"Bearer {synthetic_secret} connection reset",
            )
        )

        _insert_run(
            store,
            run_id="run-blocker",
            spec_id="FIX-003",
            phase=RunPhase.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason=f"Verification failed with token {synthetic_secret}",
            autofix_round=2,
            started_at="2026-12-24T10:02:00Z",
        )
        store.add_step(
            TimelineStep(
                id="step-blk-1",
                run_id="run-blocker",
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary=f"pytest failed with {synthetic_secret}",
            )
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="blk-r0-f1",
                    run_id="run-blocker",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="forgecruise/core.py",
                    title="Missing hook disable flag",
                    detail=f"Detail leaking {synthetic_secret}",
                ),
                # Duplicate origin in round 0 should be deduplicated
                ReviewFinding(
                    id="blk-r0-f2",
                    run_id="run-blocker",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="forgecruise/core.py",
                    origin_finding_id="blk-r0-f1",
                    title="Missing hook disable flag",
                    detail="Duplicate origin",
                ),
                # Round 1 finding must be excluded from round-0 grouping
                ReviewFinding(
                    id="blk-r1-f1",
                    run_id="run-blocker",
                    round_num=1,
                    severity=FindingSeverity.MAJOR,
                    category="round1_only",
                    file_path="forgecruise/core.py",
                    title="Round 1 finding",
                    detail="Should not be grouped",
                ),
                # Non-blocking minor finding must be excluded
                ReviewFinding(
                    id="blk-r0-minor",
                    run_id="run-blocker",
                    round_num=0,
                    severity=FindingSeverity.MINOR,
                    category="style",
                    file_path="forgecruise/core.py",
                    title="Minor style nit",
                    detail="Non-blocking",
                ),
            ],
        )

        _insert_run(
            store,
            run_id="run-merged",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            autofix_round=1,
            started_at="2026-12-24T10:01:00Z",
        )
        store.add_findings(
            [
                ReviewFinding(
                    id="mrg-r0-f1",
                    run_id="run-merged",
                    round_num=0,
                    severity=FindingSeverity.MAJOR,
                    category="security",
                    file_path="forgecruise/core.py",
                    title="Another round-0 security issue",
                    detail="Missing symlink guard",
                )
            ],
        )

    # Push a serve_only commit to origin/<branch>
    new_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/api/app.py": "API_VER = 2\n"},
        message="api update",
    )

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": True,
            "state": "running",
            "engine_commit": base_sha,
            "in_flight_count": 1,
            "error": None,
        },
        max_excerpt_chars=80,
    )

    # Separation of active runs, transient interruptions, and convergence failures
    assert [r.run_id for r in brief.active_runs] == ["run-active"]
    assert [r.run_id for r in brief.transient_interruptions] == ["run-transient"]
    assert brief.transient_interruptions[0].outcome_code == "unknown"
    assert [r.run_id for r in brief.convergence_failures] == ["run-blocker"]
    assert brief.convergence_failures[0].outcome_code == "unknown"

    # Round-0 deduplicated blocking findings grouped by (category, file_path)
    assert len(brief.finding_groups) == 1
    grp = brief.finding_groups[0]
    assert grp.category == "security"
    assert grp.file_path == "forgecruise/core.py"
    assert grp.count == 2
    assert set(grp.affected_runs) == {"run-blocker", "run-merged"}
    assert len(grp.sample_excerpt) <= 80

    # Active specs index includes non-archived only
    assert [s.id for s in brief.active_specs] == ["FEAT-001"]

    # Stale lesson audit flags ONLY active lesson matching 0 tracked files
    assert brief.stale_active_lesson_ids == ["LES-002"]
    audit_by_id = {a.id: a for a in brief.lesson_audits}
    assert audit_by_id["LES-001"].stale is False
    assert audit_by_id["LES-001"].matched_files_count >= 1
    assert audit_by_id["LES-002"].stale is True
    assert audit_by_id["LES-002"].matched_files_count == 0
    assert audit_by_id["LES-003"].stale is False  # candidate, not active

    # Engine drift classified accurately as serve_only
    assert brief.engine_drift.remote_head_sha == new_sha
    assert brief.engine_drift.restart_scope == RestartScope.SERVE_ONLY
    assert brief.engine_drift.daemon_commits_behind == 1

    # Strict whitelist & secret redaction check across serialized JSON
    serialized = json.dumps(brief.model_dump(mode="json"))
    assert secret_guidance_marker not in serialized
    assert "SECRET_COUNTEREXAMPLE_BODY" not in serialized
    assert synthetic_secret not in serialized
    assert "[REDACTED]" in serialized


def test_brief_fails_closed_on_missing_or_corrupt_runtime_db(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, _base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)

    # 1. Missing DB
    ctx_missing = _make_workspace_context(
        tmp_path / "missing", target_repo=engine_repo, create_db=False
    )
    with pytest.raises(BriefInputError, match="Cannot open runtime database"):
        build_harness_evaluation_brief(ctx_missing, engine_repo=engine_repo, watch_branch=branch)

    # 2. Corrupt DB
    ctx_corrupt = _make_workspace_context(
        tmp_path / "corrupt", target_repo=engine_repo, create_db=False
    )
    ctx_corrupt.runtime_db.write_bytes(b"not a valid sqlite file at all")
    with pytest.raises(BriefInputError, match="Cannot open runtime database"):
        build_harness_evaluation_brief(ctx_corrupt, engine_repo=engine_repo, watch_branch=branch)


def test_brief_byte_budget_truncation(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    with RuntimeStore(ctx.runtime_db) as store:
        for idx in range(12):
            rid = f"run-{idx:02d}"
            _insert_run(
                store,
                run_id=rid,
                spec_id=f"FIX-{idx + 1:03d}",
                phase=RunPhase.NEEDS_HUMAN,
                gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                status_reason="Very detailed repeated failure message " * 5,
            )
            store.add_findings(
                [
                    ReviewFinding(
                        id=f"f-{idx}",
                        run_id=rid,
                        round_num=0,
                        severity=FindingSeverity.BLOCKER,
                        category=f"cat_{idx}",
                        file_path=f"forgecruise/mod_{idx}.py",
                        title=f"Finding title {idx}",
                        detail="Detailed description " * 10,
                    )
                ],
            )

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
        max_brief_bytes=2048,
    )
    assert brief.truncated is True
    raw_bytes = json.dumps(brief.model_dump(mode="json"), separators=(",", ":")).encode("utf-8")
    assert len(raw_bytes) <= 2048


def test_brief_recovers_superseded_gate_reasons_and_preserves_transient_and_ungated_behavior(
    tmp_path: Path,
) -> None:
    """FIX-031: brief queries scoped run.needs_human before store.close() & preserves precedence."""
    from forgecruise.models import StepOutcomeCode

    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    with RuntimeStore(ctx.runtime_db) as store:
        # 1. Legacy retried CIRCUIT_BREAKER_TRIPPED run (rev=2) with stale rev=1 & matching rev=2.
        store.create_run(
            RunRecord(
                id="run-cb-legacy",
                spec_id="FIX-101",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-101",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                pause_revision=2,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T10:05:00Z",
                updated_at="2026-12-28T10:05:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-cb-1",
                run_id="run-cb-legacy",
                round_num=2,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest failed",
                outcome_code=StepOutcomeCode.VERIFY_FAILED.value,
            )
        )
        store.append_event(
            "run.needs_human",
            "Stale rev-1 circuit breaker message",
            spec_id="FIX-101",
            run_id="run-cb-legacy",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
        )
        store.append_event(
            "run.needs_human",
            "Verification failed on test_auth.py after 2 autofix rounds",
            spec_id="FIX-101",
            run_id="run-cb-legacy",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 2},
        )

        # 2. Legacy retried AWAITING_PR_APPROVAL run -> recovers PR approval pause reason.
        store.create_run(
            RunRecord(
                id="run-pr-retried",
                spec_id="FIX-102",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-102",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
                pause_revision=1,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T10:04:00Z",
                updated_at="2026-12-28T10:04:00Z",
            )
        )
        store.append_event(
            "run.needs_human",
            "PR #88 awaiting human approval on protected branch 'main'.",
            spec_id="FIX-102",
            run_id="run-pr-retried",
            payload={"gate": "awaiting_pr_approval", "pause_revision": 1},
        )

        # 3. Transient interruption run with matching event -> MUST stay in transient_interruptions!
        store.create_run(
            RunRecord(
                id="run-transient-retry",
                spec_id="FIX-103",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-103",
                target_branch="main",
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                pause_revision=1,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T10:03:00Z",
                updated_at="2026-12-28T10:03:00Z",
            )
        )
        store.add_step(
            TimelineStep(
                id="st-tr-timeout",
                run_id="run-transient-retry",
                round_num=0,
                kind=StepKind.CODING,
                status=StepStatus.FAILED,
                summary="Coding runner timed out",
                outcome_code=StepOutcomeCode.CODING_TIMEOUT.value,
            )
        )
        store.append_event(
            "run.needs_human",
            "Coding timed out after 1800s",
            spec_id="FIX-103",
            run_id="run-transient-retry",
            payload={"gate": "circuit_breaker_tripped", "pause_revision": 1},
        )

        # 4. Ungated HANDED_OFF retry (new suffix format) & legacy ungated retry & manual abort
        #    -> MUST NOT fabricate gates or pull historical pause events when gate is None.
        store.create_run(
            RunRecord(
                id="run-handed-new",
                spec_id="FIX-104",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-104",
                target_branch="main",
                needs_human_gate=None,
                status_reason="Handed off to converge worker. (superseded by human retry)",
                started_at="2026-12-28T10:02:00Z",
                updated_at="2026-12-28T10:02:00Z",
            )
        )
        store.create_run(
            RunRecord(
                id="run-handed-legacy",
                spec_id="FIX-105",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-105",
                target_branch="main",
                needs_human_gate=None,
                status_reason="Superseded by human retry.",
                started_at="2026-12-28T10:01:00Z",
                updated_at="2026-12-28T10:01:00Z",
            )
        )
        # Earlier unrelated pause event on run-handed-legacy must NOT be attached when gate=None.
        store.append_event(
            "run.needs_human",
            "Earlier waived boundary pause should not leak to ungated handoff retry",
            spec_id="FIX-105",
            run_id="run-handed-legacy",
            payload={"gate": "path_boundary_violation", "pause_revision": 1},
        )
        store.create_run(
            RunRecord(
                id="run-manual-abort",
                spec_id="FIX-106",
                phase=RunPhase.ABORTED,
                branch_name="fc/fix-106",
                target_branch="main",
                needs_human_gate=None,
                status_reason="Aborted by engineer.",
                started_at="2026-12-28T10:00:00Z",
                updated_at="2026-12-28T10:00:00Z",
            )
        )

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )

    # Transient interruption precedence preserved
    assert [t.run_id for t in brief.transient_interruptions] == ["run-transient-retry"]

    conv_by_id = {c.run_id: c for c in brief.convergence_failures}
    assert "run-transient-retry" not in conv_by_id
    assert conv_by_id["run-cb-legacy"].reason_excerpt == (
        "Verification failed on test_auth.py after 2 autofix rounds"
    )
    assert conv_by_id["run-cb-legacy"].gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED

    assert conv_by_id["run-pr-retried"].gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert conv_by_id["run-pr-retried"].reason_excerpt == (
        "PR #88 awaiting human approval on protected branch 'main'."
    )

    assert conv_by_id["run-handed-new"].gate is None
    assert conv_by_id["run-handed-new"].reason_excerpt == "Handed off to converge worker."

    assert conv_by_id["run-handed-legacy"].gate is None
    assert conv_by_id["run-handed-legacy"].reason_excerpt == "Run ended in aborted"
    assert "waived boundary pause" not in conv_by_id["run-handed-legacy"].reason_excerpt

    assert conv_by_id["run-manual-abort"].gate is None
    assert conv_by_id["run-manual-abort"].reason_excerpt == "Aborted by engineer."

    # Neither convergence_failures nor clusters/suggestions leak the bare legacy placeholder.
    for conv in brief.convergence_failures:
        assert "Superseded by human retry." not in conv.reason_excerpt
    v_cluster = next(
        c for c in brief.failure_clusters if c.cluster_key == "gate:circuit_breaker:verify"
    )
    assert v_cluster.sample_title == "Verification failed on test_auth.py after 2 autofix rounds"
    assert any(
        "Verification failed on test_auth.py after 2 autofix rounds" in s.evidence
        for s in brief.suggestions
    )


# ======================================================================
# 2. Evaluator Adapter & Guarded Proposal Materializer Tests
# ======================================================================


def test_strict_json_schema_and_subprocess_evaluator_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema = build_strict_json_schema(EvaluationDecision)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert "$defs" not in schema
    assert set(schema["required"]) == set(schema["properties"].keys())

    # Explicitly verify `title` property is preserved on nested LessonProposal & SpecProposal
    lesson_item_schema = schema["properties"]["lesson_proposals"]["items"]
    assert "title" in lesson_item_schema["properties"]
    assert "title" in lesson_item_schema["required"]
    assert set(lesson_item_schema["properties"].keys()) == set(LessonProposal.model_fields.keys())

    spec_item_schema = schema["properties"]["spec_proposals"]["items"]
    assert "title" in spec_item_schema["properties"]
    assert "title" in spec_item_schema["required"]
    assert set(spec_item_schema["properties"].keys()) == set(SpecProposal.model_fields.keys())

    # Recursively assert every object node enforces additionalProperties=False and full required
    def _assert_strict_object_nodes(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _assert_strict_object_nodes(item)
            return
        if not isinstance(node, dict):
            return
        assert "$ref" not in node
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            props = node.get("properties", {})
            assert set(node.get("required", [])) == set(props.keys())
        for val in node.values():
            _assert_strict_object_nodes(val)

    _assert_strict_object_nodes(schema)

    # Verify SubprocessHarnessEvaluator runs in isolated read-only temp cwd with 0 lessons/clean env
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Existing active rule",
            status=LessonStatus.ACTIVE,
            path_globs=["forgecruise/**"],
            cue="cue",
            guidance="STRICTLY_ISOLATED_GUIDANCE_TOKEN",
        )
    )
    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )

    monkeypatch.setenv("GITHUB_TOKEN", "should_not_leak_to_evaluator")
    captured: dict[str, Any] = {}

    def _fake_codex_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        captured["argv"] = argv
        captured["cwd"] = cwd
        captured["cwd_mode"] = stat.S_IMODE(cwd.stat().st_mode)
        captured["env"] = dict(kwargs["env"])
        captured["stdin"] = kwargs["input"]
        assert "--output-schema" in argv
        schema_file = Path(argv[argv.index("--output-schema") + 1])
        captured["schema_exists"] = schema_file.is_file()
        payload = {
            "summary": "Harness healthy",
            "keep_items": ["Fast convergence"],
            "stale_lesson_notes": [],
            "lesson_proposals": [
                {
                    "title": "Keep schema titles intact",
                    "applies_to_kinds": ["fix"],
                    "path_globs": ["forgecruise/**"],
                    "cue": "Normalizing wire schemas",
                    "guidance": "Preserve properties keys verbatim",
                    "counterexample": "",
                    "source_run_id": None,
                    "replaces_stale_lesson_id": None,
                }
            ],
            "spec_proposals": [
                {
                    "kind": "fix",
                    "slug": "verify-wire-schema",
                    "title": "Verify wire schema title preservation",
                    "target_branch": None,
                    "base_branch": None,
                    "depends_on": [],
                    "allowed_paths": ["forgecruise/ops/evaluator.py"],
                    "goal": "Ensure wire schema keeps title field",
                    "in_scope": ["Schema normalizer"],
                    "out_of_scope": [],
                    "acceptance_criteria": ["title present in properties and required"],
                    "rationale": "",
                }
            ],
        }
        events = (
            {"type": "thread.started", "thread_id": "t-eval"},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": json.dumps(payload)},
            },
            {"type": "turn.completed"},
        )
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout="\n".join(json.dumps(ev) for ev in events) + "\n",
            stderr="",
        )

    evaluator = SubprocessHarnessEvaluator(runner_kind="codex", runner_fn=_fake_codex_runner)
    decision = evaluator.evaluate(brief)
    assert decision.summary == "Harness healthy"
    assert decision.lesson_proposals[0].title == "Keep schema titles intact"
    assert decision.spec_proposals[0].title == "Verify wire schema title preservation"
    assert "--skip-git-repo-check" in captured["argv"]
    assert captured["schema_exists"] is True
    assert captured["cwd"] != engine_repo
    assert captured["cwd"] != ctx.workspace_root
    assert not captured["cwd"].is_relative_to(engine_repo)
    assert captured["cwd_mode"] == 0o555
    assert "GITHUB_TOKEN" not in captured["env"]
    assert "STRICTLY_ISOLATED_GUIDANCE_TOKEN" not in captured["stdin"]

    # Also test Antigravity (`agy`) runner mode
    def _fake_agy_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert "--sandbox" in argv
        assert "--json-schema" in argv
        envelope = {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "structured_output": {
                    "summary": "Agy evaluation ok",
                    "keep_items": [],
                    "stale_lesson_notes": [],
                    "lesson_proposals": [],
                    "spec_proposals": [],
                },
            },
        }
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=json.dumps(envelope) + "\n", stderr=""
        )

    agy_eval = SubprocessHarnessEvaluator(runner_kind="antigravity", runner_fn=_fake_agy_runner)
    assert agy_eval.evaluate(brief).summary == "Agy evaluation ok"


def test_evaluator_guardrails_quotas_cooldown_dedupe_graph_and_active_lesson_protection(
    tmp_path: Path,
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Seed 2 merged runs
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="r-1", spec_id="FIX-001", phase=RunPhase.MERGED)
        _insert_run(store, run_id="r-2", spec_id="FIX-002", phase=RunPhase.MERGED)

    # Seed 1 active lesson (must NEVER be overwritten!)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    active_lesson = lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Existing active lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["deleted_dir/**"],
            cue="Old cue",
            guidance="Original immutable active guidance",
        )
    )
    original_active_yaml = (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8")

    # Seed existing specs:
    # - 1 archived spec FIX-001
    # - 2 pending specs (draft + review_required), leaving 1 slot under max_pending_proposals=3
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="archived-base",
        title="Archived base fix",
        target_branch=branch,
        allowed_paths=["forgecruise/core.py"],
    )
    spec_store.archive_spec(s1.id)
    spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="pending-draft",
        title="Existing pending draft",
        target_branch="feat/pending-draft",
        base_branch=branch,
        allowed_paths=["forgecruise/core.py"],
    )
    s_rev = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="pending-review",
        title="Existing pending review",
        target_branch="feat/pending-review",
        base_branch=branch,
        allowed_paths=["forgecruise/core.py"],
    )
    spec_store.mark_ready(s_rev.id)  # becomes REVIEW_REQUIRED

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )

    decision = EvaluationDecision(
        summary="Propose candidate lessons and bounded specs",
        keep_items=["Clean review isolation"],
        stale_lesson_notes=["LES-001 points to deleted_dir/**"],
        lesson_proposals=[
            # Duplicate of LES-001 title -> must be rejected
            LessonProposal(
                title="Existing active lesson",
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/**"],
                cue="Updated cue",
                guidance="Attempted overwrite",
            ),
            # Valid new candidate lesson referencing stale LES-001 -> must become LES-002 candidate
            LessonProposal(
                title="Scope globs to active modules",
                applies_to_kinds=[SpecKind.FIX, SpecKind.FEAT],
                path_globs=["forgecruise/**"],
                cue="Authoring lessons",
                guidance="Verify globs match tracked files",
                replaces_stale_lesson_id=active_lesson.id,
            ),
        ],
        spec_proposals=[
            # 1. Duplicate slug of existing pending-draft -> rejected
            SpecProposal(
                kind=SpecKind.FIX,
                slug="pending-draft",
                title="Duplicate slug spec",
                allowed_paths=["forgecruise/core.py"],
                goal="Duplicate",
                in_scope=["Dup"],
                acceptance_criteria=["Dup"],
            ),
            # 2. Invalid dependency on unknown spec -> rejected pre-save with ZERO disk mutation!
            SpecProposal(
                kind=SpecKind.FIX,
                slug="bad-dep-spec",
                title="Depends on nonexistent spec",
                depends_on=["FIX-999"],
                allowed_paths=["forgecruise/core.py"],
                goal="Invalid dep",
                in_scope=["Bad dep"],
                acceptance_criteria=["Should fail graph check"],
            ),
            # 3. Overly broad allowed_paths -> rejected
            SpecProposal(
                kind=SpecKind.FIX,
                slug="too-broad",
                title="Wildcard allowed paths",
                allowed_paths=["**"],
                goal="Broad",
                in_scope=["Broad"],
                acceptance_criteria=["Rejected"],
            ),
            # 4. Valid spec depending on archived FIX-001 (consumes the 1 remaining slot)
            SpecProposal(
                kind=SpecKind.FIX,
                slug="harden-brief-parser",
                title="Harden brief parser edge cases",
                target_branch="feat/harden-brief-parser",
                depends_on=["FIX-001"],
                allowed_paths=["forgecruise/core.py"],
                goal="Add edge-case guards",
                in_scope=["Handle empty payloads"],
                acceptance_criteria=["Unit tests pass"],
            ),
            # 5. Valid second spec -> clamped by max_pending_proposals=3!
            SpecProposal(
                kind=SpecKind.FIX,
                slug="second-valid-spec",
                title="Second valid spec should be quota clamped",
                allowed_paths=["forgecruise/core.py"],
                goal="Second spec",
                in_scope=["Second"],
                acceptance_criteria=["Clamped"],
            ),
        ],
    )
    evaluator = _StaticEvaluator(decision)

    # Cooldown check: recent evaluation skips without calling evaluator
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    recent_iso = (now - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    skipped_interval = evaluate_and_materialize_proposals(
        ctx,
        brief,
        evaluator,
        watch_branch=branch,
        last_evaluated_at=recent_iso,
        eval_interval_sec=3600.0,
        now_utc=now,
    )
    assert skipped_interval.skipped is True
    assert "eval_interval_cooldown" in (skipped_interval.skip_reason or "")
    assert len(evaluator.calls) == 0

    # Min merges check
    skipped_merges = evaluate_and_materialize_proposals(
        ctx,
        brief,
        evaluator,
        watch_branch=branch,
        last_merged_count=2,
        min_merges_for_eval=1,
        now_utc=now,
    )
    assert skipped_merges.skipped is True
    assert "min_merges_not_reached" in (skipped_merges.skip_reason or "")

    # Dry-run: zero writes (no reports, no locks, no new specs or lessons)
    dry_res = evaluate_and_materialize_proposals(
        ctx,
        brief,
        evaluator,
        watch_branch=branch,
        max_pending_proposals=3,
        dry_run=True,
        now_utc=now,
    )
    assert dry_res.evaluated is True
    assert dry_res.dry_run is True
    assert dry_res.created_lesson_ids == []
    assert dry_res.created_spec_ids == []
    assert len(dry_res.planned_lessons) == 1
    assert len(dry_res.planned_specs) == 1
    assert dry_res.report_path is None
    assert not (ctx.state_dir / "specs.lock").exists()
    assert not (ctx.state_dir / "lessons.lock").exists()
    assert not (state_dir_path(ctx.workspace_root) / "self_evolve" / "reports").exists()

    # Live materialization
    live_res = evaluate_and_materialize_proposals(
        ctx,
        brief,
        evaluator,
        watch_branch=branch,
        max_pending_proposals=3,
        dry_run=False,
        now_utc=now,
    )
    assert live_res.evaluated is True
    assert live_res.created_lesson_ids == ["LES-002"]
    assert len(live_res.created_spec_ids) == 1
    assert live_res.report_path is not None
    assert Path(live_res.report_path).is_file()

    # Verify active LES-001 was NEVER overwritten and LES-002 is CANDIDATE
    assert (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8") == original_active_yaml
    les2 = lesson_store.get_lesson("LES-002")
    assert les2.status == LessonStatus.CANDIDATE
    assert "LES-001" in les2.guidance

    # Verify created Spec enforces Human Gate & explicit base_branch == watch_branch
    created_spec = spec_store.get_spec(live_res.created_spec_ids[0])
    assert created_spec.status == SpecStatus.REVIEW_REQUIRED
    assert created_spec.spec_review is True
    assert created_spec.spec_approved is False
    assert created_spec.base_branch == branch
    assert created_spec.allowed_paths == ["forgecruise/core.py"]

    # Verify rejected proposals left ZERO files on disk
    active_dir_names = {p.name for p in (ctx.specs_root / "active").iterdir()}
    assert not any("bad-dep-spec" in name for name in active_dir_names)
    assert not any("too-broad" in name for name in active_dir_names)
    assert not any("second-valid-spec" in name for name in active_dir_names)
    reasons_text = " | ".join(r.reason for r in live_res.rejected)
    assert "Pre-save dependency graph validation failed" in reasons_text
    assert "Quota clamped under lock" in reasons_text


def test_evaluator_exact_owned_file_cleanup_without_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When post-save check fails, unlink ONLY created spec.md and never call shutil.rmtree."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="r-1", spec_id="FIX-001", phase=RunPhase.MERGED)

    # Pre-create the destination directory with an unrelated sibling file to prove rmtree isn't used
    preexisting_dir = ctx.specs_root / "active" / "FIX-001-cleanup-check"
    preexisting_dir.mkdir(parents=True, exist_ok=True)
    sibling = preexisting_dir / "notes.txt"
    sibling.write_text("keep me\n", encoding="utf-8")

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )
    decision = EvaluationDecision(
        summary="Test cleanup",
        spec_proposals=[
            SpecProposal(
                kind=SpecKind.FIX,
                slug="cleanup-check",
                title="Cleanup check spec",
                allowed_paths=["forgecruise/core.py"],
                goal="Test exact cleanup",
                in_scope=["One item"],
                acceptance_criteria=["Passes"],
            )
        ],
    )

    def _failing_check_spec(self: FilesystemSpecStore, spec_id: str) -> list[str]:
        return [f"Simulated post-save check failure for {spec_id}"]

    monkeypatch.setattr(FilesystemSpecStore, "check_spec", _failing_check_spec)

    res = evaluate_and_materialize_proposals(
        ctx,
        brief,
        _StaticEvaluator(decision),
        watch_branch=branch,
        force_eval=True,
    )
    assert res.created_spec_ids == []
    assert any("Spec persistence failed" in r.reason for r in res.rejected)
    assert not (preexisting_dir / "spec.md").exists()
    # Sibling file MUST still exist (no shutil.rmtree!)
    assert sibling.is_file()


# ======================================================================
# 3. Lifecycle Upgrade, Rollback, Quarantine & No-Rewind Guard Tests
# ======================================================================


def test_lifecycle_full_restart_success_and_preconditions(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="run-001", spec_id="FEAT-001", phase=RunPhase.MERGED)

    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 2\n"},
        message="core runtime update",
    )

    events: list[str] = []
    daemon_running = {"alive": False, "commit": base_sha, "lock_held": False}

    def _drain(timeout_sec: float) -> DrainResult:
        events.append(f"drain:{timeout_sec}")
        daemon_running["alive"] = False
        daemon_running["lock_held"] = False
        return DrainResult(drained=True, detail="drained")

    def _smoke(repo: Path) -> SmokeCheckResult:
        events.append(f"smoke:{_git(repo, 'rev-parse', 'HEAD')}")
        return SmokeCheckResult(passed=True, detail="ok")

    def _start_daemon() -> StartedProcess:
        events.append("start_daemon")
        daemon_running["alive"] = True
        daemon_running["commit"] = _git(engine_repo, "rev-parse", "HEAD")
        daemon_running["lock_held"] = True
        return StartedProcess(pid=2222)

    def _start_serve() -> StartedProcess:
        events.append("start_serve")
        return StartedProcess(pid=3333)

    def _stop_serve(pid: int | None) -> None:
        events.append(f"stop_serve:{pid}")

    def _inspect_daemon() -> dict[str, Any]:
        return {
            "alive": daemon_running["alive"],
            "lock_held": daemon_running["lock_held"],
            "engine_commit": daemon_running["commit"],
            "pid": 2222 if daemon_running["alive"] else None,
            "daemon_nonce": "nonce-2222",
            "error": None,
        }

    def _probe_health(_url: str) -> HealthProbeResult:
        return HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-new-2", projects_ok=True, detail="ok"
        )

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=_drain,
        start_daemon=_start_daemon,
        stop_daemon=lambda _pid: events.append("stop_daemon"),
        start_serve=_start_serve,
        stop_serve=_stop_serve,
        probe_health=_probe_health,
        inspect_daemon=_inspect_daemon,
        run_smoke_check=_smoke,
        verify_pid_owned=lambda pid, _role: pid == 1112,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    # Seed initial state with old serve epoch
    init_state = SelfEvolveState(
        daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=1111),
        serve_release=ServeReleaseState(
            commit=base_sha, lkg_commit=base_sha, pid=1112, event_epoch="epoch-old-1"
        ),
    )
    save_self_evolve_state(controller.state_path, init_state, state_dir=controller.state_dir)

    drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        self_evolve_state_path=controller.state_path,
    )
    assert drift.restart_scope == RestartScope.FULL_RESTART

    # Precondition refusal: dirty worktree
    dirty_file = engine_repo / "dirty.txt"
    dirty_file.write_text("uncommitted\n", encoding="utf-8")
    dirty_res = controller.apply_upgrade(drift)
    assert dirty_res.outcome == "aborted"
    assert "uncommitted changes" in dirty_res.reason
    dirty_file.unlink()

    # Precondition refusal: restart_scope == none
    none_drift = drift.model_copy(update={"restart_scope": RestartScope.NONE})
    assert controller.apply_upgrade(none_drift).outcome == "skipped"

    # Precondition refusal: non-fast-forward / untrusted SHA
    untrusted_drift = drift.model_copy(update={"remote_head_sha": "deadbeef" * 5})
    untrusted_res = controller.apply_upgrade(untrusted_drift)
    assert untrusted_res.outcome == "aborted"

    # Clean full_restart succeeds
    res = controller.apply_upgrade(drift)
    assert res.outcome == "succeeded"
    assert _git(engine_repo, "rev-parse", "HEAD") == target_sha
    assert len(res.backups) == 1
    assert Path(res.backups[0].backup_path).is_file()
    assert res.backups[0].run_count == 1
    assert res.backups[0].latest_run_id == "run-001"
    assert events[:4] == [
        "drain:600.0",
        "stop_serve:1112",
        f"smoke:{target_sha}",
        "start_daemon",
    ]

    final_state = load_self_evolve_state(controller.state_path)
    assert final_state.daemon_release.commit == target_sha
    assert final_state.daemon_release.lkg_commit == base_sha
    assert final_state.serve_release.commit == target_sha
    assert final_state.serve_release.event_epoch == "epoch-new-2"


def test_lifecycle_serve_only_leaves_daemon_untouched_and_tracks_epoch(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={
            "forgecruise/api/app.py": "API_VER = 2\n",
            "web/dist/index.html": "<html>v2</html>\n",
        },
        message="serve and web update",
    )

    daemon_touched = False

    def _forbidden_daemon_op(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal daemon_touched
        daemon_touched = True
        raise AssertionError("serve_only must never touch daemon")

    web_built: list[str] = []

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=_forbidden_daemon_op,
        start_daemon=_forbidden_daemon_op,
        stop_daemon=_forbidden_daemon_op,
        start_serve=lambda: StartedProcess(pid=4444),
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-serve-2", projects_ok=True
        ),
        build_web_assets=lambda repo, _bak: web_built.append(str(repo)),
        verify_pid_owned=lambda pid, _role: pid == 9002,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    save_self_evolve_state(
        controller.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=9001),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=9002, event_epoch="epoch-serve-1"
            ),
        ),
        state_dir=controller.state_dir,
    )

    drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        self_evolve_state_path=controller.state_path,
    )
    assert drift.restart_scope == RestartScope.SERVE_ONLY

    res = controller.apply_upgrade(drift)
    assert res.outcome == "succeeded"
    assert daemon_touched is False
    assert len(web_built) == 1

    updated = load_self_evolve_state(controller.state_path)
    # daemon_release stays pinned to base_sha while serve_release advances independently!
    assert updated.daemon_release.commit == base_sha
    assert updated.serve_release.commit == target_sha
    assert updated.serve_release.lkg_commit == base_sha
    assert updated.serve_release.event_epoch == "epoch-serve-2"

    # Next cycle after serve_only upgrade must converge to RestartScope.NONE (no restart loop!)
    next_drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        self_evolve_state_path=controller.state_path,
    )
    assert next_drift.restart_scope == RestartScope.NONE


def test_lifecycle_serve_only_rollback_on_stale_epoch_restores_web_and_quarantines(
    tmp_path: Path,
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    bad_web_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"web/dist/index.html": "<html>broken-v2</html>\n"},
        message="bad web update",
    )

    restored_web = False

    def _build_web(repo: Path, lkg_dir: Path) -> None:
        lkg_dir.mkdir(parents=True, exist_ok=True)
        (lkg_dir / "marker.txt").write_text("v1-dist", encoding="utf-8")

    def _restore_web(repo: Path, lkg_dir: Path) -> None:
        nonlocal restored_web
        restored_web = (lkg_dir / "marker.txt").is_file()

    serve_starts = 0

    def _start_serve_epoch() -> StartedProcess:
        nonlocal serve_starts
        serve_starts += 1
        return StartedProcess(pid=5550 + serve_starts)

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=1,
        verify_interval_sec=0.0,
        start_serve=_start_serve_epoch,
        stop_serve=lambda _pid: None,
        # First start (candidate) returns unchanged epoch -> fails verification & rolls back;
        # Second start (restored LKG serve) returns a fresh epoch -> rollback verified!
        probe_health=lambda _url: HealthProbeResult(
            healthy=True,
            status="ok",
            event_epoch="epoch-unchanged" if serve_starts <= 1 else "epoch-lkg-restored",
            projects_ok=True,
        ),
        build_web_assets=_build_web,
        restore_web_assets=_restore_web,
        verify_pid_owned=lambda pid, _role: pid == 5000,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    save_self_evolve_state(
        controller.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=5000, event_epoch="epoch-unchanged"
            ),
        ),
        state_dir=controller.state_dir,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=bad_web_sha,
        daemon_commit=base_sha,
        serve_commit=base_sha,
        changed_files=["web/dist/index.html"],
        restart_scope=RestartScope.SERVE_ONLY,
    )
    res = controller.apply_upgrade(drift)
    assert res.outcome == "rolled_back"
    assert res.quarantined is True
    assert restored_web is True
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert bad_web_sha in load_self_evolve_state(controller.state_path).quarantined_commits


def test_lifecycle_drain_timeout_aborts_untouched(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 2\n"},
        message="core update",
    )

    stop_serve_called = False
    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        drain_daemon=lambda _t: DrainResult(drained=False, timed_out=True, detail="drain timeout"),
        stop_serve=lambda _pid: globals().update() or None,
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="stopped"),
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    def _mark_stop(_pid: int | None) -> None:
        nonlocal stop_serve_called
        stop_serve_called = True

    controller._stop_serve = _mark_stop
    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=target_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )
    res = controller.apply_upgrade(drift)
    assert res.outcome == "aborted"
    assert "drain timeout" in res.reason
    assert stop_serve_called is False
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_backup_refuses_destination_sidecars(tmp_path: Path, suffix: str) -> None:
    from forgecruise.store import backup_runtime_db

    src, dst = tmp_path / "src.db", tmp_path / "dst.db"
    with RuntimeStore(src):
        dst.write_bytes(b"previous")
        Path(f"{dst}{suffix}").write_bytes(b"pending")
        with pytest.raises(ValueError, match="sidecar"):
            backup_runtime_db(src, dst, overwrite=True)
        assert dst.read_bytes() == b"previous"


def test_lifecycle_rollback_preserves_concurrent_edits(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    repo, bare, base = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=repo)
    target = _push_remote_commit(
        tmp_path,
        bare,
        repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 3\n"},
        message="candidate",
    )
    ctrl = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=repo,
        watch_branch=branch,
    )
    _git(repo, "merge", "--ff-only", target)
    path = repo / "forgecruise/core.py"
    path.write_text("edited during smoke")
    with pytest.raises(RuntimeError, match="checkout changed"):
        ctrl._restore_git_commit(base, target, branch)
    assert _git(repo, "rev-parse", "HEAD") == target
    assert path.read_text() == "edited during smoke"


@pytest.mark.parametrize("interrupted", [False, True])
def test_lifecycle_rollback_restores_db_cleans_wal_shm_and_quarantines(
    tmp_path: Path, interrupted: bool
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="run-lkg", spec_id="FEAT-001", phase=RunPhase.MERGED)

    bad_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 'broken'\n"},
        message="broken runtime commit",
    )
    synthetic_secret = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0"
    start_calls: list[str] = []

    def _corrupt_db_on_smoke(_repo: Path) -> SmokeCheckResult:
        # Simulate candidate migration corrupting runtime.db and leaving stale -wal/-shm sidecars
        ctx.runtime_db.write_bytes(b"corrupted candidate schema")
        Path(f"{ctx.runtime_db}-wal").write_bytes(b"stale wal bytes")
        Path(f"{ctx.runtime_db}-shm").write_bytes(b"stale shm bytes")
        if interrupted:
            raise KeyboardInterrupt
        return SmokeCheckResult(
            passed=False, detail=f"migration crashed with token {synthetic_secret}"
        )

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=1,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": "daemon" in start_calls,
            "lock_held": "daemon" in start_calls,
            "pid": 7001 if "daemon" in start_calls else None,
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=lambda: (start_calls.append("daemon"), StartedProcess(pid=7001))[1],
        stop_daemon=lambda _pid: None,
        start_serve=lambda: (start_calls.append("serve"), StartedProcess(pid=7002))[1],
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy="serve" in start_calls,
            status="ok" if "serve" in start_calls else "down",
            event_epoch="epoch-lkg" if "serve" in start_calls else None,
            projects_ok="serve" in start_calls,
        ),
        run_smoke_check=_corrupt_db_on_smoke,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=bad_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            controller.apply_upgrade(drift)
        assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
        assert start_calls == ["daemon", "serve"]
        assert bad_sha in load_self_evolve_state(controller.state_path).quarantined_commits
        return
    res = controller.apply_upgrade(drift)
    assert res.outcome == "rolled_back"
    assert res.quarantined is True
    assert res.db_rewound is True
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert start_calls == ["daemon", "serve"]

    # Stale -wal/-shm sidecars must be cleaned and DB must contain intact run-lkg!
    assert not Path(f"{ctx.runtime_db}-wal").exists()
    assert not Path(f"{ctx.runtime_db}-shm").exists()
    conn = sqlite3.connect(str(ctx.runtime_db))
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        run_ids = [row[0] for row in conn.execute("SELECT id FROM runs;").fetchall()]
        assert run_ids == ["run-lkg"]
    finally:
        conn.close()

    # Quarantined SHA reason must be scrubbed and skipped on next cycle
    st = load_self_evolve_state(controller.state_path)
    assert bad_sha in st.quarantined_commits
    assert synthetic_secret not in st.quarantined_commits[bad_sha].reason
    assert "[REDACTED]" in st.quarantined_commits[bad_sha].reason

    next_res = controller.apply_upgrade(drift)
    assert next_res.outcome == "skipped"
    assert next_res.quarantined is True

    # Clearing quarantine removes the block
    assert clear_quarantine(controller.state_path, bad_sha, state_dir=controller.state_dir) is True
    assert bad_sha not in load_self_evolve_state(controller.state_path).quarantined_commits


def test_lifecycle_refuses_db_rewind_when_new_work_recorded_post_upgrade(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="run-before", spec_id="FEAT-001", phase=RunPhase.MERGED)

    candidate_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 3\n"},
        message="candidate that does work then fails health",
    )

    daemon_starts: list[str] = []
    serve_starts: list[str] = []
    daemon_stops: list[int | None] = []
    serve_stops: list[int | None] = []

    def _start_daemon_and_record_work() -> StartedProcess:
        daemon_starts.append(_git(engine_repo, "rev-parse", "HEAD"))
        # Simulate candidate daemon recording a brand-new run before failing health probe!
        with RuntimeStore(ctx.runtime_db) as store:
            _insert_run(
                store,
                run_id="run-after-upgrade",
                spec_id="FEAT-002",
                phase=RunPhase.MERGED,
                started_at="2026-12-24T11:00:00Z",
            )
        return StartedProcess(pid=8001)

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=1,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": False,
            "lock_held": False,
            "engine_commit": None,
            "error": None,
        },
        start_daemon=_start_daemon_and_record_work,
        stop_daemon=lambda pid: daemon_stops.append(pid),
        start_serve=lambda: (
            serve_starts.append(_git(engine_repo, "rev-parse", "HEAD")),
            StartedProcess(pid=8002),
        )[1],
        stop_serve=lambda pid: serve_stops.append(pid),
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="health failed"),
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=candidate_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )
    res = controller.apply_upgrade(drift)
    assert res.outcome == "escalated"
    assert res.db_rewound is False
    assert res.escalated is True
    assert res.quarantined is True
    # Halt decision happens BEFORE artifact rollback: candidate evidence stays intact.
    assert _git(engine_repo, "rev-parse", "HEAD") == candidate_sha
    assert len(res.backups) == 1
    assert Path(res.backups[0].backup_path).is_file()
    # Zero old-writer restart; only started candidate processes are stopped.
    assert daemon_starts == [candidate_sha]
    assert serve_starts == [candidate_sha]
    assert daemon_stops == [8001]
    assert serve_stops == [None, 8002]

    # New work MUST be preserved (NOT silently rewound)!
    with RuntimeStore(ctx.runtime_db, read_only=True) as store:
        run_ids = {r.id for r in store.list_runs()}
        assert "run-before" in run_ids
        assert "run-after-upgrade" in run_ids

    st = load_self_evolve_state(controller.state_path)
    assert st.auto_upgrade_halted is True
    assert candidate_sha in st.quarantined_commits
    # Subsequent upgrade attempts stay halted until human clears quarantine/halt
    retry_res = controller.apply_upgrade(drift)
    assert retry_res.outcome == "skipped"
    assert retry_res.escalated is True
    assert retry_res.quarantined is True


# ======================================================================
# 4. Standalone Orchestrator Loop CLI & Lock Contention Tests
# ======================================================================


def test_self_evolve_loop_dry_run_zero_writes_and_lock_contention(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loop_mod = _load_loop_script_module()
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, _base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="r-1", spec_id="FEAT-001", phase=RunPhase.MERGED)

    decision = EvaluationDecision(
        summary="Dry-run eval",
        lesson_proposals=[
            LessonProposal(
                title="Dry run lesson",
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/**"],
                cue="cue",
                guidance="guidance",
            )
        ],
    )
    evaluator = _StaticEvaluator(decision)

    se_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    assert not se_dir.exists()

    # 1. --dry-run must NOT create orchestrator.lock, state.json, reports, specs, or lessons!
    rc = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--dry-run",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert not se_dir.exists()
    assert not (ctx.lessons_dir / "LES-001.yaml").exists()

    # 2. Single-instance lock contention: holding orchestrator.lock causes EXIT_LOCK_CONTENDED
    lock_path = se_dir / "orchestrator.lock"
    with ProcessFileLock(lock_path, mode="self_evolve_orchestrator"):
        rc_contended = loop_mod.main(
            [
                "--workspace-path",
                str(ctx.workspace_root),
                "--engine-repo",
                str(engine_repo),
                "--watch-branch",
                branch,
                "--mode",
                "once",
                "--no-auto-restart",
                "--json",
            ],
            evaluator=evaluator,
        )
        assert rc_contended == loop_mod.EXIT_LOCK_CONTENDED
        contended_out = json.loads(capsys.readouterr().out)
        assert contended_out["ok"] is False

        # Dry-run also detects live lock contention without overwriting metadata
        rc_dry_contended = loop_mod.main(
            [
                "--workspace-path",
                str(ctx.workspace_root),
                "--engine-repo",
                str(engine_repo),
                "--watch-branch",
                branch,
                "--dry-run",
                "--json",
            ],
            evaluator=evaluator,
        )
        assert rc_dry_contended == loop_mod.EXIT_LOCK_CONTENDED
        capsys.readouterr()

    # 3. After lock release, live --mode once persists state.json and candidate lesson cleanly
    rc_live = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
    )
    assert rc_live == 0
    live_out = json.loads(capsys.readouterr().out)
    assert live_out["ok"] is True
    assert (se_dir / "state.json").is_file()
    assert (ctx.lessons_dir / "LES-001.yaml").is_file()


def test_defensive_outcome_code_forward_compatibility() -> None:
    """Verify helper handles both legacy steps (no outcome_code) and future structured steps."""
    from forgecruise.ops.harness_brief import _is_transient_interruption, _step_outcome_code

    legacy_step = TimelineStep(
        id="s-1",
        run_id="r-1",
        round_num=0,
        kind=StepKind.CODING,
        status=StepStatus.FAILED,
        summary="Deterministic syntax failure",
    )
    assert _step_outcome_code(legacy_step) == "unknown"

    future_step: Any = SimpleNamespace(
        outcome_code="runner_timeout",
        summary="step ended",
        output_excerpt="",
    )
    assert _step_outcome_code(future_step) == "runner_timeout"

    aborted_run = RunRecord(
        id="r-1",
        spec_id="FIX-001",
        phase=RunPhase.ABORTED,
        branch_name="fc/fix-001",
        target_branch="main",
    )
    assert _is_transient_interruption(aborted_run, [future_step]) is True
    assert _is_transient_interruption(aborted_run, [legacy_step]) is False


def test_subprocess_cli_help_executes_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "self_evolve_loop.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    for flag in (
        "--workspace-path",
        "--project",
        "--all-projects",
        "--engine-repo",
        "--watch-branch",
        "--mode",
        "--poll-interval",
        "--eval-interval",
        "--min-merges-for-eval",
        "--max-pending-proposals",
        "--drain-timeout-sec",
        "--serve-url",
        "--serve-mode",
        "--serve-host",
        "--daemon-interval",
        "--no-fetch",
        "--dry-run",
        "--no-auto-propose",
        "--no-auto-restart",
        "--clear-quarantine",
        "--json",
    ):
        assert flag in proc.stdout


# ======================================================================
# 5. Auto-Fix Round 1 Regression Tests
# ======================================================================


def _make_multi_project_workspace(
    tmp_path: Path,
    *,
    target_repo: Path,
    project_ids: tuple[str, ...] = ("proj-a", "proj-b"),
) -> tuple[Path, list[WorkspaceContext]]:
    ws_root = tmp_path / "multi-ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    ws_cfg = WorkspaceConfig()
    save_workspace_config(ws_root, ws_cfg)
    contexts: list[WorkspaceContext] = []
    for pid in project_ids:
        proj_dir = ws_root / ws_cfg.projects_dir / pid
        save_project_config(
            proj_dir,
            ProjectConfig(
                project_name=pid,
                repo_path=str(target_repo),
                default_branch="main",
            ),
        )
        ctx = load_workspace_project_context(ws_root, pid)
        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        with RuntimeStore(ctx.runtime_db):
            pass
        contexts.append(ctx)
    return ws_root, contexts


def test_compute_engine_drift_unknown_daemon_commit_never_downgrades_full_restart(
    tmp_path: Path,
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    state_path = tmp_path / "self_evolve" / "state.json"

    # 1. Simulate a serve_only upgrade that persisted serve_release.commit (daemon_commit=None)
    serve_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/api/app.py": "API_VER = 2\n"},
        message="serve update",
    )
    _git(engine_repo, "merge", "--ff-only", serve_sha)
    save_self_evolve_state(
        state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=None),
            serve_release=ServeReleaseState(commit=serve_sha, lkg_commit=base_sha),
        ),
        state_dir=state_path.parent,
    )

    # 2. Push a core runtime change (must classify as FULL_RESTART, never SERVE_ONLY!)
    core_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 99\n"},
        message="core runtime change",
    )
    drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": False, "state": "stopped", "engine_commit": None},
        self_evolve_state_path=state_path,
    )
    assert drift.remote_head_sha == core_sha
    assert drift.daemon_commit == serve_sha
    assert drift.restart_scope == RestartScope.FULL_RESTART
    assert "forgecruise/core.py" in drift.changed_files

    # 3. Even if HEAD was already fast-forwarded to core_sha while daemon_commit is unknown
    #    and serve_commit is still at serve_sha, serve_scope==FULL_RESTART must not downgrade.
    _git(engine_repo, "merge", "--ff-only", core_sha)
    drift_head_advanced = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": False, "state": "stopped", "engine_commit": None},
        self_evolve_state_path=state_path,
    )
    assert drift_head_advanced.serve_restart_scope == RestartScope.FULL_RESTART
    assert drift_head_advanced.restart_scope == RestartScope.FULL_RESTART


def test_lifecycle_multi_project_daemon_paths_smoke_and_serve_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, _base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ws_root, contexts = _make_multi_project_workspace(tmp_path, target_repo=engine_repo)
    ctx_a, ctx_b = contexts

    # 1. Single-project mode in a multi-project workspace uses project orchestrator.lock
    single_ctrl = SelfHostUpgradeController(
        workspace_root=ws_root,
        project_contexts=[ctx_a],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_url="http://127.0.0.1:9000",
        all_projects=False,
    )
    lock_p, state_p, receipt_p = single_ctrl._daemon_lock_and_state_paths()
    assert lock_p == ctx_a.state_dir / "orchestrator.lock"
    assert state_p == ctx_a.state_dir / "daemon_state.json"
    assert receipt_p == ctx_a.state_dir / "daemon_receipt.json"

    # 2. --all-projects mode uses workspace scheduler.lock
    recorded_cmds: list[list[str]] = []

    def _recording_cmd(
        argv: list[str], _cwd: Path | None, _timeout: float | None
    ) -> CommandOutcome:
        recorded_cmds.append(list(argv))
        return CommandOutcome(returncode=0, stdout="{}", stderr="")

    all_ctrl = SelfHostUpgradeController(
        workspace_root=ws_root,
        project_contexts=[ctx_a, ctx_b],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_url="http://127.0.0.1:9000",
        all_projects=True,
        run_cmd=_recording_cmd,
    )
    ws_lock, ws_state_f, ws_receipt = all_ctrl._daemon_lock_and_state_paths()
    ws_state_dir = state_dir_path(ws_root)
    assert ws_lock == ws_state_dir / "scheduler.lock"
    assert ws_state_f == ws_state_dir / "daemon_state.json"
    assert ws_receipt == ws_state_dir / "daemon_receipt.json"

    # 3. _default_smoke_check runs doctor with --project for every managed project
    smoke = all_ctrl._default_smoke_check(engine_repo)
    assert smoke.passed is True
    assert len(recorded_cmds) == 2
    assert "--project" in recorded_cmds[0]
    assert recorded_cmds[0][recorded_cmds[0].index("--project") + 1] == "proj-a"
    assert "--project" in recorded_cmds[1]
    assert recorded_cmds[1][recorded_cmds[1].index("--project") + 1] == "proj-b"

    # 4. _default_start_serve forwards --host and --port parsed from serve_url
    spawned_argvs: list[list[str]] = []

    class _FakePopen:
        def __init__(self, argv: list[str], **_kwargs: Any) -> None:
            spawned_argvs.append(list(argv))
            self.pid = 42424

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    started = all_ctrl._default_start_serve()
    assert started.pid == 42424
    assert len(spawned_argvs) == 1
    serve_argv = spawned_argvs[0]
    assert serve_argv[serve_argv.index("--host") + 1] == "127.0.0.1"
    assert serve_argv[serve_argv.index("--port") + 1] == "9000"


def test_lifecycle_invalid_sha_handled_cleanly_in_upgrade_and_clear_quarantine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
    )
    bad_drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha="not-a-valid-sha!!!",
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )
    res = controller.apply_upgrade(bad_drift)
    assert res.outcome == "aborted"
    assert "Invalid commit SHA" in res.reason

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        clear_quarantine(
            controller.state_path, "not-a-valid-sha!!!", state_dir=controller.state_dir
        )

    loop_mod = _load_loop_script_module()
    rc = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--clear-quarantine",
            "not-a-valid-sha!!!",
            "--json",
        ]
    )
    assert rc == loop_mod.EXIT_ERROR
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert "Invalid commit SHA" in err_payload["error"]


@pytest.mark.parametrize("owned", [True, False])
def test_lifecycle_serve_only_build_failure_preserves_live_serve_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owned: bool,
) -> None:
    monkeypatch.setattr("forgecruise.ops.lifecycle._process_identity", lambda pid: "recycled")
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    bad_web_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"web/dist/index.html": "<html>broken-build</html>\n"},
        message="broken web build",
    )

    stop_calls: list[int | None] = []
    start_calls: list[str] = []
    restored_web = False

    def _failing_web_build(_repo: Path, _lkg_dir: Path) -> None:
        raise RuntimeError("npm run build exited 1")

    def _restore_web(_repo: Path, _lkg_dir: Path) -> None:
        nonlocal restored_web
        restored_web = True

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        start_serve=lambda: (start_calls.append("start"), StartedProcess(pid=9999))[1],
        stop_serve=lambda pid: stop_calls.append(pid),
        build_web_assets=_failing_web_build,
        restore_web_assets=_restore_web,
        verify_pid_owned=lambda pid, _role: owned and pid == 5000,
        probe_health=lambda _url: HealthProbeResult(healthy=False),
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    save_self_evolve_state(
        controller.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=4000),
            serve_release=ServeReleaseState(
                commit=base_sha,
                lkg_commit=base_sha,
                pid=5000,
                event_epoch="epoch-live-1",
                process_identity="original",
            ),
        ),
        state_dir=controller.state_dir,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=bad_web_sha,
        daemon_commit=base_sha,
        serve_commit=base_sha,
        changed_files=["web/dist/index.html"],
        restart_scope=RestartScope.SERVE_ONLY,
    )
    res = controller.apply_upgrade(drift)
    assert res.outcome == "rolled_back"
    assert res.quarantined is True
    assert stop_calls == []
    assert start_calls == []
    assert restored_web is True
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha

    st = load_self_evolve_state(controller.state_path)
    assert st.serve_release.pid == 5000
    assert st.serve_release.process_identity == "original"
    assert st.serve_release.event_epoch == "epoch-live-1"
    assert bad_web_sha in st.quarantined_commits


@pytest.mark.parametrize("fault", ["contention", "stop", "fence", "inventory"])
def test_lifecycle_full_restart_contended_fence_aborts_without_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 2\n"},
        message="valid core update",
    )

    events: list[str] = []
    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        drain_daemon=lambda _t: (events.append("drain"), DrainResult(drained=True))[1],
        inspect_daemon=lambda: {
            "alive": "start_daemon" in events,
            "lock_held": "start_daemon" in events,
            "engine_commit": base_sha,
            "pid": 7001 if "start_daemon" in events else None,
            "daemon_nonce": "nonce-lkg",
            "error": None,
        },
        start_daemon=lambda: (events.append("start_daemon"), StartedProcess(pid=7001))[1],
        stop_daemon=lambda _pid: events.append("stop_daemon"),
        start_serve=lambda: (events.append("start_serve"), StartedProcess(pid=7002))[1],
        stop_serve=lambda _pid: events.append("stop_serve"),
        probe_health=lambda _url: HealthProbeResult(
            healthy="start_serve" in events,
            status="ok" if "start_serve" in events else "down",
            event_epoch="epoch-lkg" if "start_serve" in events else None,
            projects_ok="start_serve" in events,
        ),
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=target_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )

    if fault == "inventory":
        ws, contexts = _make_multi_project_workspace(
            tmp_path, target_repo=engine_repo, project_ids=("proj-a",)
        )

        def register_during_drain(_timeout: float) -> DrainResult:
            events.append("drain")
            _make_multi_project_workspace(
                tmp_path, target_repo=engine_repo, project_ids=("proj-b",)
            )
            return DrainResult(drained=True)

        controller._drain_daemon = register_during_drain
        controller.workspace_root = ws
        controller.project_contexts = contexts
        controller.all_projects = True
        # Candidate must use the fenced inventory. Rollback must discover both projects.
        spawned = []

        def spawn(*args: Any, **kwargs: Any) -> SimpleNamespace:
            spawned.append(kwargs["env"].get("FORGECRUISE_EXPECTED_PROJECTS"))
            return SimpleNamespace(pid=7001)

        def restart() -> StartedProcess:
            events.append("start_daemon")
            with monkeypatch.context() as m:
                m.setattr(subprocess, "Popen", spawn)
                return controller._default_start_daemon()

        controller._start_daemon = restart
        res = controller.apply_upgrade(drift)
        assert res.outcome == "aborted" and not res.quarantined
        assert "inventory changed" in res.reason
        assert spawned == [None]
    elif fault in ("stop", "fence"):

        def interrupt(_arg: Any) -> None:
            if fault == "stop":
                events.append("stop_serve")
            else:
                _arg.acquire()
            raise KeyboardInterrupt

        monkeypatch.setattr(
            controller, "_stop_serve" if fault == "stop" else "_acquire_fence_with_retry", interrupt
        )
        with pytest.raises(KeyboardInterrupt):
            controller.apply_upgrade(drift)
        with ProcessFileLock(ctx.state_dir / "specs.lock", mode="cli_spec_edit"):
            assert (
                load_self_evolve_state(controller.state_path).restart_history[-1].outcome
                == "aborted"
            )
    else:
        # Simulate a concurrent CLI command holding specs.lock across the retry window
        with ProcessFileLock(ctx.state_dir / "specs.lock", mode="cli_spec_edit"):
            res = controller.apply_upgrade(drift)

        assert res.outcome == "aborted"
        assert res.quarantined is False
        assert "Writer fence contended" in res.reason
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert events == ["drain", "stop_serve", "start_daemon", "start_serve"]

    st = load_self_evolve_state(controller.state_path)
    assert target_sha not in st.quarantined_commits


def test_all_projects_loop_refreshes_upgrade_fence_between_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = _load_loop_script_module()
    repo, _, _ = _init_git_repo_with_remote(tmp_path, branch="main")
    ws, _ = _make_multi_project_workspace(tmp_path, target_repo=repo, project_ids=("proj-a",))
    seen = []

    def cycle(**kwargs: Any) -> dict[str, Any]:
        controller = kwargs["controller"]
        assert controller.project_contexts == kwargs["contexts"]
        seen.append([ctx.project_id for ctx in controller.project_contexts])
        return {"ok": True}

    monkeypatch.setattr(loop, "run_single_cycle", cycle)
    assert (
        loop.main(
            [
                "--workspace-path",
                str(ws),
                "--all-projects",
                "--engine-repo",
                str(repo),
                "--mode",
                "loop",
                "--max-cycles",
                "2",
                "--poll-interval",
                "1",
                "--json",
            ],
            sleep_fn=lambda _: _make_multi_project_workspace(
                tmp_path, target_repo=repo, project_ids=("proj-b",)
            ),
        )
        == 0
    )
    assert seen == [["proj-a"], ["proj-a", "proj-b"]]


def test_self_evolve_loop_all_projects_per_project_cooldown_and_merges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loop_mod = _load_loop_script_module()
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, _base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ws_root, contexts = _make_multi_project_workspace(tmp_path, target_repo=engine_repo)
    ctx_a, ctx_b = contexts

    # Each project starts with 1 merged run
    with RuntimeStore(ctx_a.runtime_db) as store_a:
        _insert_run(store_a, run_id="a-1", spec_id="FEAT-001", phase=RunPhase.MERGED)
    with RuntimeStore(ctx_b.runtime_db) as store_b:
        _insert_run(store_b, run_id="b-1", spec_id="FEAT-001", phase=RunPhase.MERGED)

    evaluator = _StaticEvaluator(EvaluationDecision(summary="Multi-project ok"))

    # Cycle 1: BOTH proj-a and proj-b must be evaluated in the same --all-projects cycle!
    rc1 = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--eval-interval",
            "3600",
            "--min-merges-for-eval",
            "1",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    evals1 = out1["cycles"][0]["evaluations"]
    assert [e["evaluated"] for e in evals1] == [True, True]
    assert [b.project_id for b in evaluator.calls] == ["proj-a", "proj-b"]

    se_dir = state_dir_path(ws_root) / "self_evolve"
    state_path = se_dir / "state.json"
    st = load_self_evolve_state(state_path)
    assert st.project_evaluations["proj-a"].last_merged_count == 1
    assert st.project_evaluations["proj-b"].last_merged_count == 1

    # Simulate eval_interval elapsed and ONLY proj-a merging 1 more run
    # (total 2 == cross-project sum 2 from cycle 1, which previously starved proj-a).
    old_ts = (datetime.now(UTC) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.project_evaluations["proj-a"].last_evaluated_at = old_ts
    st.project_evaluations["proj-b"].last_evaluated_at = old_ts
    st.last_evaluated_at = old_ts
    save_self_evolve_state(state_path, st, state_dir=se_dir)

    with RuntimeStore(ctx_a.runtime_db) as store_a:
        _insert_run(
            store_a,
            run_id="a-2",
            spec_id="FEAT-002",
            phase=RunPhase.MERGED,
            started_at="2026-12-24T11:00:00Z",
        )

    # Cycle 2: proj-a must evaluate (2 - 1 == 1 >= 1), while proj-b skips (1 - 1 == 0 < 1)
    rc2 = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--eval-interval",
            "3600",
            "--min-merges-for-eval",
            "1",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    evals2 = out2["cycles"][0]["evaluations"]
    assert evals2[0]["evaluated"] is True
    assert evals2[1]["evaluated"] is False
    assert evals2[1]["skipped"] is True
    assert "min_merges_not_reached" in (evals2[1]["skip_reason"] or "")
    assert [b.project_id for b in evaluator.calls] == ["proj-a", "proj-b", "proj-a"]


# ======================================================================
# 6. FIX-012 Hardening & Regression Tests
# ======================================================================


def _push_remote_commit_no_fetch(
    tmp_path: Path,
    bare: Path,
    *,
    branch: str,
    files: dict[str, str],
    message: str,
) -> str:
    """Push a commit to bare `origin` WITHOUT fetching it into `engine_repo`."""
    scratch = tmp_path / f"nofetch-pusher-{abs(hash((message, tuple(sorted(files))))) % 100000}"
    if not scratch.exists():
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "clone",
                "-b",
                branch,
                str(bare),
                str(scratch),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        _git(scratch, "config", "user.email", "ops-test@example.com")
        _git(scratch, "config", "user.name", "Ops Test")
    else:
        _git(scratch, "pull", "--ff-only", "origin", branch)

    for rel_path, content in files.items():
        full = scratch / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(scratch, "add", ".")
    _git(scratch, "commit", "-m", message)
    _git(scratch, "push", "origin", branch)
    return _git(scratch, "rev-parse", "HEAD")


def test_fetch_remote_watch_branch_stale_clone_env_and_exact_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    # Push commit to origin WITHOUT fetching into engine_repo (genuinely stale local clone)
    remote_sha = _push_remote_commit_no_fetch(
        tmp_path,
        bare,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 42\n"},
        message="unfetched remote commit",
    )

    # Offline drift check does not mutate refs and resolves exact refs/remotes/origin/<branch>
    offline_drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        fetch_remote=False,
    )
    assert offline_drift.remote_ref == f"refs/remotes/origin/{branch}"
    assert offline_drift.remote_head_sha == base_sha
    assert offline_drift.restart_scope == RestartScope.NONE

    # Verify fetch_remote_watch_branch passes hook/fsmonitor-disabled exact refspec & clean env
    monkeypatch.setenv("GIT_DIR", "/tmp/bogus-git-dir")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/bogus-work-tree")
    monkeypatch.setenv("GIT_INDEX_FILE", "/tmp/bogus-index")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath=/tmp/evil'")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/fake-ssh-agent.sock")

    captured_call: dict[str, Any] = {}
    real_run = subprocess.run

    def _spy_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_call["argv"] = list(argv)
        captured_call["env"] = dict(kwargs.get("env") or {})
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy_run)
    fetched_ref = fetch_remote_watch_branch(engine_repo, branch)
    assert fetched_ref == f"refs/remotes/origin/{branch}"

    argv = captured_call["argv"]
    assert "-c" in argv
    assert "core.hooksPath=/dev/null" in argv
    assert "core.fsmonitor=false" in argv
    assert argv[-5:] == [
        "fetch",
        "--no-tags",
        "--",
        "origin",
        f"refs/heads/{branch}:refs/remotes/origin/{branch}",
    ]
    env = captured_call["env"]
    assert env.get("GIT_TERMINAL_PROMPT") == "0"
    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_INDEX_FILE" not in env
    assert "GIT_CONFIG_PARAMETERS" not in env
    assert env.get("SSH_AUTH_SOCK") == "/tmp/fake-ssh-agent.sock"

    # Now drift sees the newly fetched remote commit via exact ref
    live_drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        fetch_remote=False,
    )
    assert live_drift.remote_head_sha == remote_sha
    assert live_drift.restart_scope == RestartScope.FULL_RESTART

    # Opt-in fetch_remote=True on compute_engine_drift fetches another new commit directly
    monkeypatch.setattr(subprocess, "run", real_run)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(k, raising=False)
    remote_sha_2 = _push_remote_commit_no_fetch(
        tmp_path,
        bare,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 43\n"},
        message="second unfetched remote commit",
    )
    fetched_drift = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        fetch_remote=True,
    )
    assert fetched_drift.remote_head_sha == remote_sha_2
    assert fetched_drift.daemon_commits_behind == 2


def test_self_evolve_loop_fetch_once_per_cycle_dry_run_purity_and_loop_resilience(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loop_mod = _load_loop_script_module()
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ws_root, contexts = _make_multi_project_workspace(tmp_path, target_repo=engine_repo)
    for ctx in contexts:
        with RuntimeStore(ctx.runtime_db) as store:
            _insert_run(
                store, run_id=f"{ctx.project_id}-1", spec_id="FEAT-001", phase=RunPhase.MERGED
            )

    # Push one fetched commit so apply_upgrade(dry_run=True) runs git status --porcelain,
    # plus one unfetched commit to prove --dry-run NEVER fetches!
    fetched_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 10\n"},
        message="fetched candidate",
    )
    unfetched_sha = _push_remote_commit_no_fetch(
        tmp_path,
        bare,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 11\n"},
        message="unfetched candidate",
    )

    def _snapshot_git_internals(repo: Path) -> dict[str, bytes | None]:
        git_dir = repo / ".git"
        snap: dict[str, bytes | None] = {}
        for rel in ("index", "FETCH_HEAD"):
            p = git_dir / rel
            snap[rel] = p.read_bytes() if p.is_file() else None
        refs_root = git_dir / "refs"
        for f in sorted(refs_root.rglob("*")):
            if f.is_file():
                snap[str(f.relative_to(git_dir))] = f.read_bytes()
        return snap

    before_git = _snapshot_git_internals(engine_repo)
    evaluator = _StaticEvaluator(EvaluationDecision(summary="Dry run check"))

    # 1. --dry-run strictly implies --no-fetch and --no-optional-locks: zero .git mutations!
    rc_dry = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--dry-run",
            "--json",
        ],
        evaluator=evaluator,
    )
    assert rc_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["ok"] is True
    assert dry_payload["cycles"][0]["briefs"][0]["engine_drift"]["remote_head_sha"] == fetched_sha
    assert dry_payload["cycles"][0]["upgrade"]["outcome"] == "dry_run"
    assert _snapshot_git_internals(engine_repo) == before_git

    # 2. Live multi-project cycle fetches ONCE per cycle (not once per project)
    fetch_calls: list[list[str]] = []

    def _counting_git_runner(
        args: list[str], repo_dir: Path, timeout_sec: float
    ) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            fetch_calls.append(list(args))
        return subprocess.run(
            [
                "git",
                "--no-optional-locks" if not args or args[0] != "fetch" else "-c",
                *([] if not args or args[0] != "fetch" else ["core.fsmonitor=false"]),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(repo_dir),
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )

    rc_live = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
        git_runner=_counting_git_runner,
    )
    assert rc_live == 0
    live_out = json.loads(capsys.readouterr().out)
    assert len(fetch_calls) == 1
    assert live_out["cycles"][0]["briefs"][0]["engine_drift"]["remote_head_sha"] == unfetched_sha
    assert live_out["cycles"][0]["briefs"][1]["engine_drift"]["remote_head_sha"] == unfetched_sha

    # 3. --mode once fails closed on fetch error with redacted stderr/stdout
    synthetic_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"

    def _failing_fetch_runner(
        args: list[str], repo_dir: Path, timeout_sec: float
    ) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            return subprocess.CompletedProcess(
                args=args,
                returncode=128,
                stdout="",
                stderr=f"fatal: unable to access https://{synthetic_secret}@example.com/repo.git",
            )
        return _counting_git_runner(args, repo_dir, timeout_sec)

    rc_once_err = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
        git_runner=_failing_fetch_runner,
    )
    assert rc_once_err == loop_mod.EXIT_ERROR
    once_err_out = json.loads(capsys.readouterr().out)
    assert once_err_out["ok"] is False
    assert synthetic_secret not in once_err_out["error"]
    assert "[REDACTED]" in once_err_out["error"]

    # 4. --mode loop survives transient fetch failures, emits redacted stderr, and bounds history
    fetch_attempt = {"n": 0}

    def _flaky_fetch_runner(
        args: list[str], repo_dir: Path, timeout_sec: float
    ) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "fetch":
            fetch_attempt["n"] += 1
            if fetch_attempt["n"] in {1, 2}:
                return subprocess.CompletedProcess(
                    args=args,
                    returncode=128,
                    stdout="",
                    stderr=f"fatal: transient network timeout with {synthetic_secret}",
                )
        return _counting_git_runner(args, repo_dir, timeout_sec)

    sleeps: list[float] = []
    rc_loop = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "loop",
            "--max-cycles",
            "5",
            "--poll-interval",
            "0.1",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=evaluator,
        git_runner=_flaky_fetch_runner,
        sleep_fn=lambda s: sleeps.append(s),
        max_cycle_history=3,
    )
    assert rc_loop == 0
    captured = capsys.readouterr()
    assert synthetic_secret not in captured.err
    assert "[cycle 1] transient error:" in captured.err
    assert "[cycle 2] transient error:" in captured.err
    loop_out = json.loads(captured.out)
    assert loop_out["ok"] is True
    # Ring buffer cap bounds in-memory history to last 3 cycles out of 5 executed
    assert len(loop_out["cycles"]) == 3
    assert all(c["ok"] is True for c in loop_out["cycles"])
    assert len(sleeps) == 4


def test_brief_budget_preserves_finding_groups_build_flags_and_partially_stale_lessons(
    tmp_path: Path,
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Seed lessons: LES-002 fully stale (0 matched), LES-003 partially stale (>0 + unmatched)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Fully stale active lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["deleted_legacy/**"],
            cue="legacy",
            guidance="legacy guidance",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-003",
            title="Partially stale active lesson",
            status=LessonStatus.ACTIVE,
            path_globs=["forgecruise/core.py", "forgecruise/engine.py"],
            cue="engine edits",
            guidance="Check decomposed engine package",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-004",
            title="Candidate partially unmatched lesson",
            status=LessonStatus.CANDIDATE,
            path_globs=["forgecruise/core.py", "nonexistent_candidate.py"],
            cue="candidate",
            guidance="candidate guidance",
        )
    )

    # Push a huge commit touching >100 files INCLUDING web/ and pyproject.toml
    bulk_files = {f"docs/generated_{idx:03d}.txt": f"doc {idx}\n" for idx in range(120)}
    bulk_files["web/src/App.tsx"] = "export const App = () => null;\n"
    bulk_files["pyproject.toml"] = "[project]\nname = 'forgecruise'\n"
    _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files=bulk_files,
        message="huge commit with web and pyproject",
    )

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha, "error": None},
        max_brief_bytes=3000,
    )
    assert brief.stale_active_lesson_ids == ["LES-002"]
    assert brief.partially_stale_active_lesson_ids == ["LES-003"]
    # Even after drift changed_files is trimmed to fit byte budget, immutable flags survive!
    assert brief.truncated is True
    assert brief.engine_drift.web_changed is True
    assert brief.engine_drift.pyproject_changed is True
    assert len(brief.engine_drift.changed_files) < len(bulk_files)

    # Evaluator prompt explicitly highlights partially_stale_active_lesson_ids
    prompt_text = build_evaluator_prompt(brief)
    assert "partially_stale_active_lesson_ids" in prompt_text

    # Verify exact byte-budget trimming priority: low-signal bloat trimmed BEFORE finding_groups!
    rich_brief = brief.model_copy(
        update={
            "truncated": False,
            "transient_interruptions": [
                TransientInterruptionSummary(
                    run_id=f"tr-{i}",
                    spec_id=f"FIX-{i:03d}",
                    reason_excerpt="network timeout " * 10,
                    updated_at=f"2026-12-24T10:{59 - i:02d}:00Z",
                )
                for i in range(6)
            ],
            "failure_clusters": [
                FailureCluster(
                    cluster_key="cl-high",
                    category="verify",
                    count=9,
                    sample_title="High count cluster",
                    sample_reason="reason " * 10,
                ),
                FailureCluster(
                    cluster_key="cl-low",
                    category="style",
                    count=1,
                    sample_title="Low count cluster",
                    sample_reason="reason " * 10,
                ),
            ],
            "convergence_failures": [
                ConvergenceFailureSummary(
                    run_id=f"cf-{i}",
                    spec_id=f"FIX-{i:03d}",
                    phase=RunPhase.NEEDS_HUMAN,
                    reason_excerpt="convergence detail " * 10,
                    updated_at=f"2026-12-24T10:{59 - i:02d}:00Z",
                )
                for i in range(5)
            ],
            "suggestions": [
                SuggestionSummary(
                    id="sug-open",
                    category="review",
                    severity=SuggestionSeverity.HIGH,
                    title="Unresolved suggestion",
                    evidence="evidence " * 10,
                    action_hint="hint " * 5,
                    resolved=False,
                ),
                SuggestionSummary(
                    id="sug-resolved",
                    category="review",
                    severity=SuggestionSeverity.LOW,
                    title="Resolved suggestion",
                    evidence="resolved evidence " * 10,
                    action_hint="hint " * 5,
                    resolved=True,
                ),
            ],
            "active_specs": [
                ActiveSpecSummary(
                    id="FEAT-100",
                    slug="verbose-paths",
                    status=SpecStatus.READY,
                    kind=SpecKind.FEAT,
                    title="Spec with verbose paths",
                    target_branch=branch,
                    allowed_paths=[
                        f"forgecruise/very_long_module_path_{i:02d}.py" for i in range(25)
                    ],
                )
            ],
            "finding_groups": [
                DeNoisedFindingGroup(
                    category="security",
                    file_path="forgecruise/ops/lifecycle.py",
                    count=5,
                    severities=["blocker"],
                    affected_specs=["FIX-012"],
                    affected_runs=["run-1"],
                    sample_title="Top round-0 blocker finding",
                    sample_excerpt="Must survive ahead of historical bloat",
                )
            ],
            "engine_drift": brief.engine_drift.model_copy(
                update={"daemon_changed_files": [], "serve_changed_files": [], "changed_files": []}
            ),
        }
    )

    # Budget A: tight enough that transients, resolved suggestions, and non-top failure
    # clusters / convergence failures are trimmed while top failure_cluster, newest
    # convergence_failure, unresolved suggestion, active_specs, and finding_groups survive.
    from forgecruise.ops.harness_brief import _serialized_size_bytes

    base_without_resolved = rich_brief.model_copy(
        update={
            "truncated": True,
            "transient_interruptions": [],
            "failure_clusters": [rich_brief.failure_clusters[0]],
            "convergence_failures": [rich_brief.convergence_failures[0]],
            "suggestions": [s for s in rich_brief.suggestions if not s.resolved],
        }
    )
    budget_drop_resolved = _serialized_size_bytes(base_without_resolved) + 20
    trimmed_a = _enforce_brief_byte_budget(rich_brief, max_brief_bytes=budget_drop_resolved)
    assert trimmed_a.truncated is True
    assert trimmed_a.transient_interruptions == []
    assert [c.cluster_key for c in trimmed_a.failure_clusters] == ["cl-high"]
    assert [f.run_id for f in trimmed_a.convergence_failures] == ["cf-0"]
    assert [s.id for s in trimmed_a.suggestions] == ["sug-open"]
    assert len(trimmed_a.finding_groups) == 1
    assert trimmed_a.finding_groups[0].category == "security"

    # Budget B: tighter still so active_specs[0].allowed_paths is compacted before dropping
    # active_specs[0], while top failure_cluster, newest convergence_failure, top
    # finding_groups, AND partially_stale_active_lesson_ids still survive!
    base_compacted_paths = base_without_resolved.model_copy(
        update={
            "suggestions": [],
            "active_specs": [
                rich_brief.active_specs[0].model_copy(
                    update={"allowed_paths": rich_brief.active_specs[0].allowed_paths[:5]}
                )
            ],
        }
    )
    budget_compact_paths = _serialized_size_bytes(base_compacted_paths) + 20
    trimmed_b = _enforce_brief_byte_budget(rich_brief, max_brief_bytes=budget_compact_paths)
    assert trimmed_b.truncated is True
    assert [c.cluster_key for c in trimmed_b.failure_clusters] == ["cl-high"]
    assert [f.run_id for f in trimmed_b.convergence_failures] == ["cf-0"]
    assert len(trimmed_b.active_specs) == 1
    assert len(trimmed_b.active_specs[0].allowed_paths) < 25
    assert len(trimmed_b.finding_groups) == 1
    assert trimmed_b.finding_groups[0].category == "security"
    assert trimmed_b.partially_stale_active_lesson_ids == ["LES-003"]


def test_lifecycle_managed_unmanaged_port_occupancy_pid_ownership_and_dead_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 2\n"},
        message="core update",
    )

    drain_called = False

    def _forbidden_drain(_t: float) -> DrainResult:
        nonlocal drain_called
        drain_called = True
        return DrainResult(drained=True)

    drift_full = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"refs/remotes/origin/{branch}",
        remote_head_sha=target_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )

    # 1. Occupied AND unhealthy port with no owned PID -> abort BEFORE drain/Git/quarantine!
    ctrl_unhealthy_port = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.MANAGED,
        drain_daemon=_forbidden_drain,
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="HTTP 503"),
        is_port_occupied=lambda _h, _p: True,
        sleep_fn=lambda _s: None,
    )
    res_occ = ctrl_unhealthy_port.apply_upgrade(drift_full)
    assert res_occ.outcome == "aborted"
    assert res_occ.quarantined is False
    assert "--serve-mode external" in res_occ.reason
    assert drain_called is False
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert (
        target_sha not in load_self_evolve_state(ctrl_unhealthy_port.state_path).quarantined_commits
    )

    # 2. Persisted PID ownership fails verification AND serve URL responds healthy -> abort cleanly
    save_self_evolve_state(
        ctrl_unhealthy_port.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha),
            serve_release=ServeReleaseState(commit=base_sha, lkg_commit=base_sha, pid=99999),
        ),
        state_dir=ctrl_unhealthy_port.state_dir,
    )
    ctrl_unverified_pid = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.MANAGED,
        drain_daemon=_forbidden_drain,
        probe_health=lambda _url: HealthProbeResult(healthy=True, status="ok", event_epoch="ep-1"),
        verify_pid_owned=lambda _pid, _role: False,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    res_unver = ctrl_unverified_pid.apply_upgrade(drift_full)
    assert res_unver.outcome == "aborted"
    assert res_unver.quarantined is False
    assert "not a verified owned serve process" in res_unver.reason
    assert drain_called is False

    # 3. _default_stop_serve / _default_stop_daemon NEVER signal unverified/recycled PIDs
    killed_pids: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed_pids.append(pid))
    ctrl_unverified_pid._default_stop_serve(99999)
    ctrl_unverified_pid._default_stop_daemon(99999)
    assert killed_pids == []

    # 4. Dead-on-start child fails verification immediately and reaps the child!
    reaped = {"waited": False}

    class _DeadChild:
        pid = 54321

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            reaped["waited"] = True
            return 1

    dead_child: Any = _DeadChild()
    ctrl_dead = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.MANAGED,
        verify_probes=3,
        verify_interval_sec=0.0,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-other", projects_ok=True
        ),
        sleep_fn=lambda _s: None,
    )
    ctrl_dead._managed_children[dead_child.pid] = ("serve", dead_child)
    ok, probe = ctrl_dead._verify_serve_health_window("epoch-old", candidate_pid=dead_child.pid)
    assert ok is False
    assert "exited immediately (code=1)" in probe.detail
    assert reaped["waited"] is True
    assert dead_child.pid not in ctrl_dead._managed_children


def test_lifecycle_external_and_none_serve_modes(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Push a serve_only commit first
    serve_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/api/app.py": "API_VER = 2\n"},
        message="serve only change",
    )

    se_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    state_path = se_dir / "state.json"
    initial_serve_release = ServeReleaseState(
        commit=base_sha,
        lkg_commit=base_sha,
        pid=8888,
        event_epoch="epoch-stale-external",
        updated_at="2026-12-24T09:00:00Z",
    )
    save_self_evolve_state(
        state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=7777),
            serve_release=initial_serve_release,
        ),
        state_dir=se_dir,
    )

    # 1. In external/none mode, compute_engine_drift ignores stale serve_release baseline
    #    and avoids serve_only skip churn.
    for mode in (ServeMode.EXTERNAL, ServeMode.NONE):
        drift_serve = compute_engine_drift(
            engine_repo=engine_repo,
            watch_branch=branch,
            daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
            self_evolve_state_path=state_path,
            serve_mode=mode,
        )
        assert drift_serve.serve_commit is None
        assert drift_serve.restart_scope == RestartScope.NONE

    # 2. Direct apply_upgrade on SERVE_ONLY skips with exact mode-specific reason
    serve_calls: list[str] = []
    probe_calls: list[str] = []

    def _forbid_serve(*_args: Any, **_kwargs: Any) -> Any:
        serve_calls.append("called")
        raise AssertionError("serve must never be touched in external/none mode")

    def _forbid_probe(url: str) -> HealthProbeResult:
        probe_calls.append(url)
        raise AssertionError("probe_health must not be called in external/none mode")

    for mode, expected_reason in (
        (ServeMode.EXTERNAL, "external_serve_not_managed"),
        (ServeMode.NONE, "serve_mode_none"),
    ):
        ctrl = SelfHostUpgradeController(
            workspace_root=ctx.workspace_root,
            project_contexts=[ctx],
            engine_repo=engine_repo,
            watch_branch=branch,
            serve_mode=mode,
            start_serve=_forbid_serve,
            stop_serve=_forbid_serve,
            probe_health=_forbid_probe,
            sleep_fn=lambda _s: None,
        )
        skip_res = ctrl.apply_upgrade(
            EngineDriftStatus(
                watch_branch=branch,
                remote_ref=f"refs/remotes/origin/{branch}",
                remote_head_sha=serve_sha,
                daemon_commit=base_sha,
                changed_files=["forgecruise/api/app.py"],
                restart_scope=RestartScope.SERVE_ONLY,
            )
        )
        assert skip_res.outcome == "skipped"
        assert skip_res.reason == expected_reason
        assert serve_calls == []
        assert probe_calls == []

    # 3. Push a core runtime change ->
    #    - ServeMode.EXTERNAL refuses FULL_RESTART BEFORE drain, staging, backup, or mutation
    #    - ServeMode.NONE upgrades daemon only without touching serve_release across fence failure,
    #      rollback, and success!
    core_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 99\n"},
        message="core daemon update",
    )
    drift_core_external = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        self_evolve_state_path=state_path,
        serve_mode=ServeMode.EXTERNAL,
    )
    assert drift_core_external.restart_scope == RestartScope.FULL_RESTART

    ext_forbidden_calls: list[str] = []

    def _forbid_ext(label: str) -> Callable[..., Any]:
        def _inner(*_args: Any, **_kwargs: Any) -> Any:
            ext_forbidden_calls.append(label)
            raise AssertionError(f"{label} must never run under ServeMode.EXTERNAL FULL_RESTART")

        return _inner

    state_before_external = state_path.read_bytes()
    ctrl_external = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.EXTERNAL,
        run_cmd=_forbid_ext("run_cmd"),
        drain_daemon=_forbid_ext("drain_daemon"),
        start_daemon=_forbid_ext("start_daemon"),
        stop_daemon=_forbid_ext("stop_daemon"),
        start_serve=_forbid_ext("start_serve"),
        stop_serve=_forbid_ext("stop_serve"),
        probe_health=_forbid_ext("probe_health"),
        inspect_daemon=_forbid_ext("inspect_daemon"),
        run_smoke_check=_forbid_ext("run_smoke_check"),
        build_web_assets=_forbid_ext("build_web_assets"),
        sync_python_env=_forbid_ext("sync_python_env"),
        sleep_fn=lambda _s: None,
    )
    for is_dry_run in (False, True):
        ext_res = ctrl_external.apply_upgrade(drift_core_external, dry_run=is_dry_run)
        assert ext_res.outcome == "aborted"
        assert ext_res.scope == RestartScope.FULL_RESTART
        assert ext_res.target_commit == core_sha
        assert ext_res.quarantined is False
        assert ext_res.escalated is False
        assert ext_res.db_rewound is False
        assert ext_res.backups == []
        assert "serve_mode=external" in ext_res.reason
    assert ext_forbidden_calls == []
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert not (ctrl_external.backups_dir / base_sha).exists()
    assert state_path.read_bytes() == state_before_external

    drift_core = compute_engine_drift(
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha},
        self_evolve_state_path=state_path,
        serve_mode=ServeMode.NONE,
    )
    assert drift_core.restart_scope == RestartScope.FULL_RESTART

    daemon_state = {"alive": False, "commit": base_sha, "lock_held": False}
    smoke_should_fail = {"fail": False}

    ctrl_none = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": daemon_state["alive"],
            "lock_held": daemon_state["lock_held"],
            "engine_commit": daemon_state["commit"],
            "pid": 6100 if daemon_state["alive"] else None,
            "daemon_nonce": "nonce-6100",
            "error": None,
        },
        start_daemon=lambda: (
            daemon_state.update({"alive": True, "commit": _git(engine_repo, "rev-parse", "HEAD")}),
            StartedProcess(pid=6100),
        )[1],
        stop_daemon=lambda _pid: daemon_state.update({"alive": False}),
        start_serve=_forbid_serve,
        stop_serve=_forbid_serve,
        probe_health=_forbid_probe,
        run_smoke_check=lambda _r: SmokeCheckResult(
            passed=not smoke_should_fail["fail"],
            detail="boom" if smoke_should_fail["fail"] else "ok",
        ),
        build_web_assets=lambda _r, _b: None,
        restore_web_assets=lambda _r, _b: None,
        sleep_fn=lambda _s: None,
    )

    # 3a. Fence-failure path leaves serve_release untouched
    with ProcessFileLock(ctx.state_dir / "specs.lock", mode="cli_edit"):
        fence_res = ctrl_none.apply_upgrade(drift_core)
    assert fence_res.outcome == "aborted"
    assert load_self_evolve_state(state_path).serve_release == initial_serve_release

    # 3b. Rollback path leaves serve_release untouched
    smoke_should_fail["fail"] = True
    rb_res = ctrl_none.apply_upgrade(drift_core)
    assert rb_res.outcome == "rolled_back"
    assert load_self_evolve_state(state_path).serve_release == initial_serve_release
    clear_quarantine(state_path, core_sha, state_dir=se_dir)

    # 3c. Success path upgrades daemon only, skips probe_health, leaves serve_release untouched
    smoke_should_fail["fail"] = False
    ok_res = ctrl_none.apply_upgrade(drift_core)
    assert ok_res.outcome == "succeeded"
    final_st = load_self_evolve_state(state_path)
    assert final_st.daemon_release.commit == core_sha
    assert final_st.serve_release == initial_serve_release
    assert serve_calls == []
    assert probe_calls == []


def test_lifecycle_serve_host_daemon_interval_and_symlink_safe_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, _base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # 1. Invalid daemon_interval rejected in both controller and CLI
    for bad_interval in (0.1, 0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="daemon_interval"):
            SelfHostUpgradeController(
                workspace_root=ctx.workspace_root,
                project_contexts=[ctx],
                engine_repo=engine_repo,
                watch_branch=branch,
                daemon_interval=bad_interval,
            )

    loop_mod = _load_loop_script_module()
    rc_bad = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--daemon-interval",
            "0.1",
            "--json",
        ]
    )
    assert rc_bad == loop_mod.EXIT_USAGE
    assert "0.2" in json.loads(capsys.readouterr().out)["error"]

    # 2. --serve-host is separate from --serve-url and --daemon-interval forwards --interval
    ctrl = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_url="http://127.0.0.1:9123",
        serve_host="0.0.0.0",
        daemon_interval=1.5,
    )
    spawned: list[dict[str, Any]] = []

    class _FakePopen:
        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            spawned.append({"argv": list(argv), "stdout": kwargs.get("stdout")})
            self.pid = 77700 + len(spawned)

        def poll(self) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    ctrl._default_start_daemon()
    ctrl._default_start_serve()

    daemon_argv = spawned[0]["argv"]
    assert daemon_argv[daemon_argv.index("--interval") + 1] == "1.5"
    serve_argv = spawned[1]["argv"]
    assert serve_argv[serve_argv.index("--host") + 1] == "0.0.0.0"
    assert serve_argv[serve_argv.index("--port") + 1] == "9123"
    # Verify parent log FDs were closed in finally (os.fstat on closed FD raises EBADF)
    for rec in spawned:
        fd = rec["stdout"]
        assert isinstance(fd, int)
        with pytest.raises(OSError):
            os.fstat(fd)
    assert (ctrl.state_dir / "logs" / "daemon.log").is_file()
    assert (ctrl.state_dir / "logs" / "serve.log").is_file()

    # 3. Parent log FD is ALSO closed when subprocess.Popen raises!
    leaked_fd: dict[str, int] = {}

    def _raising_popen(argv: list[str], **kwargs: Any) -> Any:
        leaked_fd["fd"] = kwargs["stdout"]
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "Popen", _raising_popen)
    with pytest.raises(OSError, match="spawn failed"):
        ctrl._default_start_serve()
    with pytest.raises(OSError):
        os.fstat(leaked_fd["fd"])

    # 4. O_NOFOLLOW symlink rejection on logs/daemon.log, logs/serve.log, and logs/ dir
    outside = tmp_path / "outside.log"
    outside.write_text("victim\n", encoding="utf-8")
    (ctrl.state_dir / "logs" / "daemon.log").unlink()
    (ctrl.state_dir / "logs" / "daemon.log").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink log file"):
        _open_trusted_log_fd(ctrl.state_dir, "daemon.log")

    (ctrl.state_dir / "logs" / "serve.log").unlink()
    (ctrl.state_dir / "logs" / "serve.log").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink log file"):
        _open_trusted_log_fd(ctrl.state_dir, "serve.log")

    sym_state = tmp_path / "sym_state"
    sym_state.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (sym_state / "logs").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink log directory"):
        _open_trusted_log_fd(sym_state, "daemon.log")


def test_lifecycle_full_diff_build_flags_and_reversible_candidate_venv(tmp_path: Path) -> None:
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Commit touches pyproject.toml AND forgecruise/core.py
    target_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={
            "pyproject.toml": "[project]\nname = 'forgecruise'\nversion = '0.2.0'\n",
            "forgecruise/core.py": "VALUE = 200\n",
        },
        message="bump pyproject dependency",
    )

    # Simulate brief truncation that emptied drift.changed_files while flags were False:
    # lifecycle.py must STILL detect pyproject_changed from full git diff <lkg>..<target>!
    trimmed_drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"refs/remotes/origin/{branch}",
        remote_head_sha=target_sha,
        daemon_commit=base_sha,
        changed_files=[],
        web_changed=False,
        pyproject_changed=False,
        restart_scope=RestartScope.FULL_RESTART,
    )

    # 1. Partial failure / offline rollback: pip install fails -> restores LKG interpreter,
    #    cleans up failed candidate venv, and does NOT call restore_web_assets!
    recorded_cmds: list[list[str]] = []
    restore_web_called = False
    started_pythons: list[str] = []

    def _run_cmd_offline(
        argv: list[str], cwd: Path | None, timeout: float | None
    ) -> CommandOutcome:
        recorded_cmds.append(list(argv))
        if "-m" in argv and "venv" in argv:
            venv_dir = Path(argv[-1])
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            py = venv_dir / "bin" / "python"
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            py.chmod(0o755)
            return CommandOutcome(returncode=0, stdout="venv created")
        if "-m" in argv and "pip" in argv:
            return CommandOutcome(returncode=1, stderr="Could not find a version (offline)")
        # Delegate git commands to real git
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandOutcome(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    ctrl_offline = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        run_cmd=_run_cmd_offline,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": bool(started_pythons),
            "lock_held": bool(started_pythons),
            "pid": 3100 if started_pythons else None,
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=lambda: (
            started_pythons.append(ctrl_offline._active_python_executable),
            StartedProcess(pid=3100),
        )[1],
        stop_daemon=lambda _pid: None,
        restore_web_assets=lambda _r, _b: (
            globals().update()
            or (_ for _ in ()).throw(
                AssertionError("restore_web_assets must not run when web_build_attempted=False")
            )
        ),
        sleep_fn=lambda _s: None,
    )
    rb_res = ctrl_offline.apply_upgrade(trimmed_drift)
    assert rb_res.outcome == "rolled_back"
    assert rb_res.quarantined is True
    assert "Candidate venv pip install failed" in rb_res.reason
    assert restore_web_called is False
    # Failed candidate venv cleaned up and LKG interpreter restored
    assert not (ctrl_offline.venvs_dir / target_sha).exists()
    assert started_pythons == [sys.executable]
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert (
        load_self_evolve_state(ctrl_offline.state_path).daemon_release.python_executable
        == sys.executable
    )

    clear_quarantine(ctrl_offline.state_path, target_sha, state_dir=ctrl_offline.state_dir)

    # 2. Checkout failure before sync: restore_python_env must NOT be called!
    restore_py_called = False

    def _fail_checkout(argv: list[str], cwd: Path | None, timeout: float | None) -> CommandOutcome:
        if "merge" in argv or "checkout" in argv:
            return CommandOutcome(returncode=1, stderr="simulated checkout error")
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandOutcome(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    pre_sync_daemon_started = False

    def _start_pre_sync_daemon() -> StartedProcess:
        nonlocal pre_sync_daemon_started
        pre_sync_daemon_started = True
        return StartedProcess(pid=3101)

    ctrl_pre_sync = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        run_cmd=_fail_checkout,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": pre_sync_daemon_started,
            "lock_held": pre_sync_daemon_started,
            "pid": 3101 if pre_sync_daemon_started else None,
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=_start_pre_sync_daemon,
        stop_daemon=lambda _pid: None,
        restore_python_env=lambda _r, _b: (_ for _ in ()).throw(
            AssertionError("restore_python_env must not run when python_env_sync_attempted=False")
        ),
        sleep_fn=lambda _s: None,
    )
    pre_sync_res = ctrl_pre_sync.apply_upgrade(trimmed_drift)
    assert pre_sync_res.outcome == "rolled_back"
    assert restore_py_called is False
    clear_quarantine(ctrl_pre_sync.state_path, target_sha, state_dir=ctrl_pre_sync.state_dir)

    # 3. Successful candidate-venv staging swaps interpreter ONLY after import & doctor pass!
    candidate_stages: list[str] = []
    launched_exe: list[str] = []
    daemon_live = {"alive": False, "commit": base_sha}

    def _run_cmd_success(
        argv: list[str], cwd: Path | None, timeout: float | None
    ) -> CommandOutcome:
        if "-m" in argv and "venv" in argv:
            candidate_stages.append("venv")
            venv_dir = Path(argv[-1])
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            py = venv_dir / "bin" / "python"
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            py.chmod(0o755)
            return CommandOutcome(returncode=0)
        if "-m" in argv and "pip" in argv:
            candidate_stages.append("pip_install")
            return CommandOutcome(returncode=0)
        if "-c" in argv and any("import forgecruise" in tok for tok in argv):
            candidate_stages.append("import_check")
            return CommandOutcome(returncode=0, stdout="forgecruise/__init__.py\n")
        if "doctor" in argv:
            candidate_stages.append("doctor")
            return CommandOutcome(returncode=0, stdout='{"ok": true}\n')
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandOutcome(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    ctrl_ok = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        verify_probes=1,
        verify_interval_sec=0.0,
        run_cmd=_run_cmd_success,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": daemon_live["alive"],
            "lock_held": False,
            "engine_commit": daemon_live["commit"],
            "pid": 3200 if daemon_live["alive"] else None,
            "daemon_nonce": "nonce-3200",
            "error": None,
        },
        start_daemon=lambda: (
            launched_exe.append(ctrl_ok._active_python_executable),
            daemon_live.update({"alive": True, "commit": _git(engine_repo, "rev-parse", "HEAD")}),
            StartedProcess(pid=3200),
        )[2],
        stop_daemon=lambda _pid: None,
        sleep_fn=lambda _s: None,
    )
    ok_res = ctrl_ok.apply_upgrade(trimmed_drift)
    assert ok_res.outcome == "succeeded"
    expected_cand_py = str(ctrl_ok.venvs_dir / target_sha / "bin" / "python")
    assert candidate_stages[:4] == ["venv", "pip_install", "import_check", "doctor"]
    assert launched_exe == [expected_cand_py]
    st_ok = load_self_evolve_state(ctrl_ok.state_path)
    assert st_ok.daemon_release.python_executable == expected_cand_py


def test_evaluator_branch_normalization_shared_schema_codex_flags_and_final_only(
    tmp_path: Path,
) -> None:
    watch = "test/basic_func_v0.0.1"

    # 1. _resolve_proposal_branches normalizes base_branch == target_branch to None
    same_watch = SpecProposal(
        kind=SpecKind.FIX,
        slug="same-watch",
        title="Same watch branch",
        target_branch=watch,
        base_branch=watch,
        allowed_paths=["forgecruise/core.py"],
        goal="Goal",
        in_scope=["Item"],
        acceptance_criteria=["AC"],
    )
    assert _resolve_proposal_branches(
        same_watch, clean_slug="same-watch", watch_branch=watch, default_target_branch=None
    ) == (watch, None)

    same_custom = same_watch.model_copy(
        update={"target_branch": "release/v1", "base_branch": "release/v1"}
    )
    assert _resolve_proposal_branches(
        same_custom, clean_slug="same-custom", watch_branch=watch, default_target_branch=None
    ) == ("release/v1", None)

    distinct_explicit = same_watch.model_copy(
        update={"target_branch": "feat/custom", "base_branch": "release/v1"}
    )
    assert _resolve_proposal_branches(
        distinct_explicit, clean_slug="distinct", watch_branch=watch, default_target_branch=None
    ) == ("feat/custom", "release/v1")

    # 2. Shared strict wire schema strips OpenAI-unsupported keywords while Antigravity keeps
    #    openai_strict=False nullable unions
    strict_schema = build_strict_json_schema(EvaluationDecision)
    forbidden_keywords = {"minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"}

    def _assert_no_unsupported_keywords(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _assert_no_unsupported_keywords(item)
            return
        if not isinstance(node, dict):
            return
        assert forbidden_keywords.isdisjoint(node.keys())
        for key, val in node.items():
            if key == "properties" and isinstance(val, dict):
                for prop_val in val.values():
                    _assert_no_unsupported_keywords(prop_val)
            else:
                _assert_no_unsupported_keywords(val)

    _assert_no_unsupported_keywords(strict_schema)

    branch = watch
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )

    agy_captured: dict[str, Any] = {}

    def _capture_agy(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        agy_captured["schema"] = json.loads(argv[argv.index("--json-schema") + 1])
        envelope = {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "structured_output": {
                    "summary": "Agy schema ok",
                    "keep_items": [],
                    "stale_lesson_notes": [],
                    "lesson_proposals": [],
                    "spec_proposals": [],
                },
            },
        }
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=json.dumps(envelope) + "\n", stderr=""
        )

    SubprocessHarnessEvaluator(runner_kind="antigravity", runner_fn=_capture_agy).evaluate(brief)
    lesson_props = agy_captured["schema"]["properties"]["lesson_proposals"]["items"]["properties"]
    assert lesson_props["source_run_id"]["type"] == ["string", "null"]

    # 3. Capability-gated Codex argv (legacy vs 0.178+ vs unsupported)
    valid_decision_json = json.dumps(
        {
            "summary": "Codex ok",
            "keep_items": [],
            "stale_lesson_notes": [],
            "lesson_proposals": [],
            "spec_proposals": [],
        }
    )
    captured_argvs: list[list[str]] = []

    def _ok_codex(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_argvs.append(list(argv))
        events = (
            {"type": "thread.started", "thread_id": "t-eval-ok"},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": valid_decision_json},
            },
            {"type": "turn.completed"},
        )
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout="\n".join(json.dumps(ev) for ev in events) + "\n",
            stderr="",
        )

    legacy_caps = RunnerCapabilities(
        runner="codex",
        available=True,
        supports_readonly_review=True,
        review_flags=["--sandbox", "read-only"],
    )
    modern_caps = RunnerCapabilities(
        runner="codex",
        available=True,
        supports_readonly_review=True,
        review_flags=["--sandbox", "read-only", "--ephemeral", "--ignore-rules"],
    )
    unsupported_caps = RunnerCapabilities(
        runner="codex",
        available=False,
        supports_readonly_review=False,
        review_flags=[],
        error="missing --sandbox read-only",
    )

    SubprocessHarnessEvaluator(
        runner_kind="codex", runner_fn=_ok_codex, capabilities=legacy_caps
    ).evaluate(brief)
    assert "--sandbox" in captured_argvs[-1]
    assert "--ephemeral" not in captured_argvs[-1]
    assert "--ignore-rules" not in captured_argvs[-1]

    SubprocessHarnessEvaluator(
        runner_kind="codex", runner_fn=_ok_codex, capabilities=modern_caps
    ).evaluate(brief)
    assert "--ephemeral" in captured_argvs[-1]
    assert "--ignore-rules" in captured_argvs[-1]

    with pytest.raises(RunnerExecutionError, match="read-only evaluation unavailable"):
        SubprocessHarnessEvaluator(
            runner_kind="codex", runner_fn=_ok_codex, capabilities=unsupported_caps
        ).evaluate(brief)

    # 4. final_only=True fails closed on malformed JSONL tail AND turn.failed events
    def _truncated_tail_codex(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = json.dumps({"text": valid_decision_json}) + "\n" + '{"type":"turn.completed",'
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=stdout, stderr="")

    with pytest.raises(RunnerExecutionError, match="truncated or malformed JSONL"):
        SubprocessHarnessEvaluator(runner_kind="codex", runner_fn=_truncated_tail_codex).evaluate(
            brief
        )

    def _turn_failed_codex(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout = (
            json.dumps({"text": valid_decision_json})
            + "\n"
            + json.dumps({"type": "turn.failed", "error": {"message": "rate limit exceeded"}})
            + "\n"
        )
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=stdout, stderr="")

    with pytest.raises(RunnerExecutionError, match="turn.failed"):
        SubprocessHarnessEvaluator(runner_kind="codex", runner_fn=_turn_failed_codex).evaluate(
            brief
        )


# ======================================================================
# 7. FEAT-061 Strict Post-Fence Recovery Regression Tests
# ======================================================================


@pytest.mark.parametrize(
    "scenario",
    [
        "unreadable_db",
        "same_run_in_place_update",
        "intent_only_write",
        "unchanged_watermarks",
    ],
)
def test_lifecycle_post_fence_failure_halts_before_rollback_for_all_db_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Once writer fence release is attempted, any subsequent failure halts before rollback."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(
            store,
            run_id="run-before",
            spec_id="FEAT-001",
            phase=RunPhase.CODING,
            status_reason="initial-status",
        )

    candidate_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={
            "forgecruise/core.py": "VALUE = 999\n",
            "web/dist/index.html": "<html>candidate-v2</html>\n",
            "pyproject.toml": "[project]\nname = 'forgecruise'\nversion = '0.9.9'\n",
        },
        message=f"candidate {scenario}",
    )

    db_restore_calls: list[tuple[Path, Path]] = []

    def _forbid_db_restore(backup_path: Path, target_db: Path) -> None:
        db_restore_calls.append((backup_path, target_db))
        raise AssertionError("restore_runtime_db_from_backup must never run after fence release")

    monkeypatch.setattr(lifecycle_mod, "restore_runtime_db_from_backup", _forbid_db_restore)

    drain_calls = 0
    daemon_starts: list[str] = []
    serve_starts: list[str] = []
    daemon_stops: list[int | None] = []
    serve_stops: list[int | None] = []
    restore_web_calls = 0
    restore_py_calls = 0

    def _run_cmd(argv: list[str], cwd: Path | None, timeout: float | None) -> CommandOutcome:
        if "-m" in argv and "venv" in argv:
            venv_dir = Path(argv[-1])
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            py = venv_dir / "bin" / "python"
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            py.chmod(0o755)
            return CommandOutcome(returncode=0)
        if "-m" in argv and "pip" in argv:
            return CommandOutcome(returncode=0)
        if "-c" in argv and any("import forgecruise" in tok for tok in argv):
            return CommandOutcome(returncode=0, stdout="forgecruise/__init__.py\n")
        if "doctor" in argv:
            return CommandOutcome(returncode=0, stdout='{"ok": true}\n')
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandOutcome(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    def _build_web(repo: Path, lkg_dir: Path) -> None:
        snap_dir = lkg_dir / "web_dist"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "index.html").write_text("<html>lkg-v1</html>\n", encoding="utf-8")

    def _forbid_restore_web(_repo: Path, _lkg_dir: Path) -> None:
        nonlocal restore_web_calls
        restore_web_calls += 1
        raise AssertionError("restore_web_assets must not run on post-fence halt")

    def _forbid_restore_py(_repo: Path, _lkg_dir: Path) -> None:
        nonlocal restore_py_calls
        restore_py_calls += 1
        raise AssertionError("restore_python_env must not run on post-fence halt")

    def _drain(_t: float) -> DrainResult:
        nonlocal drain_calls
        drain_calls += 1
        return DrainResult(drained=True)

    def _start_candidate_daemon() -> StartedProcess:
        daemon_starts.append(_git(engine_repo, "rev-parse", "HEAD"))
        if scenario == "unreadable_db":
            ctx.runtime_db.write_bytes(b"corrupted post-fence bytes")
        elif scenario == "same_run_in_place_update":
            with RuntimeStore(ctx.runtime_db) as store:
                existing = store.get_run("run-before")
                assert existing is not None
                store.update_run(
                    existing.model_copy(
                        update={
                            "phase": RunPhase.VERIFYING,
                            "status_reason": "mutated-in-place-post-fence",
                        }
                    )
                )
        elif scenario == "intent_only_write":
            with RuntimeStore(ctx.runtime_db) as store:
                store.enqueue_intent(
                    kind=ControlIntentKind.RETRY,
                    spec_id="FEAT-001",
                    payload={"source": "post-fence-intent"},
                )
        elif scenario == "unchanged_watermarks":
            pass
        else:
            raise AssertionError(f"Unknown scenario: {scenario}")
        return StartedProcess(pid=8101)

    ctrl = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=1,
        verify_interval_sec=0.0,
        run_cmd=_run_cmd,
        drain_daemon=_drain,
        inspect_daemon=lambda: {
            "alive": False,
            "lock_held": False,
            "engine_commit": None,
            "error": None,
        },
        start_daemon=_start_candidate_daemon,
        stop_daemon=lambda pid: daemon_stops.append(pid),
        start_serve=lambda: (
            serve_starts.append(_git(engine_repo, "rev-parse", "HEAD")),
            StartedProcess(pid=8102),
        )[1],
        stop_serve=lambda pid: serve_stops.append(pid),
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="post-fence failure"),
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
        build_web_assets=_build_web,
        restore_web_assets=_forbid_restore_web,
        restore_python_env=_forbid_restore_py,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"refs/remotes/origin/{branch}",
        remote_head_sha=candidate_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py", "web/dist/index.html", "pyproject.toml"],
        web_changed=True,
        pyproject_changed=True,
        restart_scope=RestartScope.FULL_RESTART,
    )
    res = ctrl.apply_upgrade(drift)

    # 1. Halts and quarantines without DB rewind or old-writer restart.
    assert res.outcome == "escalated"
    assert res.db_rewound is False
    assert res.escalated is True
    assert res.quarantined is True
    assert db_restore_calls == []
    assert daemon_starts == [candidate_sha]
    assert serve_starts == [candidate_sha]
    assert daemon_stops == [8101]
    assert serve_stops == [None, 8102]

    # 2. Halt happens BEFORE artifact rollback: candidate evidence & backups preserved.
    assert _git(engine_repo, "rev-parse", "HEAD") == candidate_sha
    assert restore_web_calls == 0
    assert restore_py_calls == 0
    assert (ctrl.venvs_dir / candidate_sha).is_dir()
    assert (ctrl.artifacts_dir / base_sha / "web_dist" / "index.html").is_file()
    assert len(res.backups) == 1
    assert Path(res.backups[0].backup_path).is_file()

    # 3. Uncertain post-fence DB state is never rewound.
    if scenario == "unreadable_db":
        assert ctx.runtime_db.read_bytes() == b"corrupted post-fence bytes"
    elif scenario == "same_run_in_place_update":
        with RuntimeStore(ctx.runtime_db, read_only=True) as store:
            run = store.get_run("run-before")
            assert run is not None
            assert run.phase == RunPhase.VERIFYING
            assert run.status_reason == "mutated-in-place-post-fence"
            assert len(store.list_runs()) == 1
    elif scenario == "intent_only_write":
        with RuntimeStore(ctx.runtime_db, read_only=True) as store:
            intents = store.list_pending_intents()
            assert len(intents) == 1
            assert intents[0].kind == ControlIntentKind.RETRY
            assert intents[0].spec_id == "FEAT-001"
            assert [r.id for r in store.list_runs()] == ["run-before"]
    elif scenario == "unchanged_watermarks":
        with RuntimeStore(ctx.runtime_db, read_only=True) as store:
            run = store.get_run("run-before")
            assert run is not None
            assert run.status_reason == "initial-status"

    # 4. Quarantined SHA & halt prevent repeated upgrade attempts.
    st = load_self_evolve_state(ctrl.state_path)
    assert st.auto_upgrade_halted is True
    assert candidate_sha in st.quarantined_commits

    retry_halted = ctrl.apply_upgrade(drift)
    assert retry_halted.outcome == "skipped"
    assert retry_halted.escalated is True
    assert retry_halted.quarantined is True
    assert drain_calls == 1

    # Even if auto_upgrade_halted is manually cleared, the quarantined SHA is still skipped.
    st.auto_upgrade_halted = False
    st.auto_upgrade_halt_reason = None
    save_self_evolve_state(ctrl.state_path, st, state_dir=ctrl.state_dir)
    retry_quarantined = ctrl.apply_upgrade(drift)
    assert retry_quarantined.outcome == "skipped"
    assert retry_quarantined.quarantined is True
    assert drain_calls == 1


def test_lifecycle_post_fence_owned_only_cleanup_and_fence_release_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify owned-only candidate cleanup and fail-closed halt if fence.release() fails."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="run-lkg", spec_id="FEAT-001", phase=RunPhase.MERGED)

    candidate_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 777\n"},
        message="candidate owned cleanup",
    )

    terminated_pids: list[int] = []
    monkeypatch.setattr(
        lifecycle_mod,
        "_terminate_pid",
        lambda pid, grace_sec=5.0: terminated_pids.append(pid) if pid is not None else None,
    )
    monkeypatch.setattr(
        lifecycle_mod,
        "restore_runtime_db_from_backup",
        lambda _b, _t: (_ for _ in ()).throw(
            AssertionError("DB restore must never run after fence release")
        ),
    )

    # Case A: Default _default_stop_daemon/_default_stop_serve terminate ONLY owned candidate PIDs,
    # never unowned/recycled candidate PIDs, unrelated inspect_daemon PIDs, or previous LKG PIDs.
    owned_pids = {(91001, "daemon"), (70002, "serve")}
    daemon_starts = 0
    serve_starts = 0

    def _start_daemon_a() -> StartedProcess:
        nonlocal daemon_starts
        daemon_starts += 1
        return StartedProcess(pid=91001)

    def _start_serve_a() -> StartedProcess:
        nonlocal serve_starts
        serve_starts += 1
        return StartedProcess(pid=91002)  # unowned / recycled PID

    ctrl_owned = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.MANAGED,
        verify_probes=1,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": False,
            "lock_held": False,
            "pid": 99999,  # unrelated external PID must never be signaled
            "engine_commit": None,
            "error": None,
        },
        start_daemon=_start_daemon_a,
        start_serve=_start_serve_a,
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="unhealthy"),
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
        verify_pid_owned=lambda pid, role: (pid, role) in owned_pids,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )

    save_self_evolve_state(
        ctrl_owned.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=70001),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=70002, event_epoch="ep-old"
            ),
        ),
        state_dir=ctrl_owned.state_dir,
    )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"refs/remotes/origin/{branch}",
        remote_head_sha=candidate_sha,
        daemon_commit=base_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )
    res_a = ctrl_owned.apply_upgrade(drift)
    assert res_a.outcome == "escalated"
    assert res_a.db_rewound is False
    assert res_a.quarantined is True
    assert _git(engine_repo, "rev-parse", "HEAD") == candidate_sha
    assert daemon_starts == 1
    assert serve_starts == 1
    # 70002 stopped pre-fence as owned old serve; post-fence ONLY owned 91001 stopped
    # (never unowned/recycled 91002, unrelated 99999, or previous LKG 70001).
    assert terminated_pids == [70002, 91001]

    # Case B: Failure during fence.release() itself halts before rollback with zero restarts.
    _git(engine_repo, "reset", "--hard", base_sha)
    clear_quarantine(ctrl_owned.state_path, candidate_sha, state_dir=ctrl_owned.state_dir)

    orig_fence_release = lifecycle_mod.WriterFence.release
    release_attempts = 0

    def _failing_first_release(self: lifecycle_mod.WriterFence) -> None:
        nonlocal release_attempts
        release_attempts += 1
        orig_fence_release(self)
        if release_attempts == 1:
            raise OSError("simulated partial fence release error")

    monkeypatch.setattr(lifecycle_mod.WriterFence, "release", _failing_first_release)

    b_starts: list[str] = []
    ctrl_fence_err = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {"alive": False, "lock_held": False, "error": None},
        start_daemon=lambda: (b_starts.append("daemon"), StartedProcess(pid=92001))[1],
        stop_daemon=lambda _pid: None,
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
        sleep_fn=lambda _s: None,
    )
    res_b = ctrl_fence_err.apply_upgrade(drift)
    assert res_b.outcome == "escalated"
    assert res_b.db_rewound is False
    assert res_b.quarantined is True
    assert _git(engine_repo, "rev-parse", "HEAD") == candidate_sha
    assert b_starts == []
    assert len(res_b.backups) == 1
    assert Path(res_b.backups[0].backup_path).is_file()
    assert load_self_evolve_state(ctrl_fence_err.state_path).auto_upgrade_halted is True

    # Case C: Pre-dispatch precheck failure right after fence release also halts before rollback.
    monkeypatch.setattr(lifecycle_mod.WriterFence, "release", orig_fence_release)
    _git(engine_repo, "reset", "--hard", base_sha)
    clear_quarantine(ctrl_fence_err.state_path, candidate_sha, state_dir=ctrl_fence_err.state_dir)

    c_starts: list[str] = []
    ctrl_precheck = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        serve_mode=ServeMode.NONE,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {"alive": False, "lock_held": False, "error": None},
        start_daemon=lambda: (c_starts.append("daemon"), StartedProcess(pid=93001))[1],
        stop_daemon=lambda _pid: None,
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
        run_precheck=lambda: SmokeCheckResult(passed=False, detail="precheck failed post-fence"),
        sleep_fn=lambda _s: None,
    )
    res_c = ctrl_precheck.apply_upgrade(drift)
    assert res_c.outcome == "escalated"
    assert res_c.db_rewound is False
    assert res_c.quarantined is True
    assert _git(engine_repo, "rev-parse", "HEAD") == candidate_sha
    assert c_starts == []
    assert len(res_c.backups) == 1
    assert Path(res_c.backups[0].backup_path).is_file()
    assert load_self_evolve_state(ctrl_precheck.state_path).auto_upgrade_halted is True


def test_evaluator_delegates_to_shared_proposal_writer_and_keeps_zero_lessons_contract() -> None:
    """Verify FEAT-071 extraction leaves evaluator schema, re-exports, and state contract intact."""
    from forgecruise.ops import evaluator as eval_mod
    from forgecruise.ops import proposal_writer as pw_mod

    assert eval_mod.LessonProposal is pw_mod.LessonProposal
    assert eval_mod.SpecProposal is pw_mod.SpecProposal
    assert eval_mod.RejectedProposal is pw_mod.RejectedProposal
    assert eval_mod._resolve_proposal_branches is pw_mod._resolve_proposal_branches

    schema = build_strict_json_schema(EvaluationDecision)
    assert set(schema["properties"].keys()) == {
        "summary",
        "keep_items",
        "stale_lesson_notes",
        "lesson_proposals",
        "spec_proposals",
    }
    # SelfEvolveState keeps extra="forbid" with zero gardening keys added
    with pytest.raises(Exception, match="Extra inputs are not permitted"):
        SelfEvolveState.model_validate({"garden_state": {}})


def test_backup_all_project_dbs_rejects_traversal_and_symlinks(tmp_path: Path) -> None:
    """`_backup_all_project_dbs()` rejects traversal project names and symlink targets."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="r-1", spec_id="FIX-001", phase=RunPhase.MERGED)

    for bad_name in ("../../escape", "a/b", "a\\b", "bad\x00name", ".."):
        bad_ctx = ctx.model_copy(
            update={
                "project_id": None,
                "config": ctx.config.model_copy(update={"project_name": bad_name}),
            }
        )
        ctrl = SelfHostUpgradeController(
            workspace_root=ctx.workspace_root,
            project_contexts=[bad_ctx],
            engine_repo=engine_repo,
            watch_branch=branch,
        )
        with pytest.raises(ValueError, match="Unsafe backup project identifier"):
            ctrl._backup_all_project_dbs(base_sha)
        assert not list(tmp_path.glob("*escape*"))

    # Symlinked commit backup directory is also rejected fail-closed
    ctrl_sym = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
    )
    outside = tmp_path / "outside_backups"
    outside.mkdir()
    ctrl_sym.backups_dir.mkdir(parents=True, exist_ok=True)
    (ctrl_sym.backups_dir / base_sha).symlink_to(outside)
    with pytest.raises(ValueError, match="symlinked commit backup directory"):
        ctrl_sym._backup_all_project_dbs(base_sha)
    assert list(outside.iterdir()) == []


def test_lifecycle_lkg_rollback_and_fence_contention_escalate_on_unverified_services(
    tmp_path: Path,
) -> None:
    """Serve-only rollback, full-restart rollback, and fence contention escalate on bad LKG."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    web_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"web/dist/index.html": "<html>v2</html>\n"},
        message="web v2",
    )

    # 1. _apply_serve_only(): restored LKG serve returns stale unchanged epoch -> escalates!
    ctrl_serve = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        start_serve=lambda: StartedProcess(pid=6601),
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-stale", projects_ok=True
        ),
        build_web_assets=lambda _r, _b: None,
        restore_web_assets=lambda _r, _b: None,
        verify_pid_owned=lambda pid, _role: pid == 6600,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    save_self_evolve_state(
        ctrl_serve.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=6600, event_epoch="epoch-stale"
            ),
        ),
        state_dir=ctrl_serve.state_dir,
    )
    res_serve = ctrl_serve.apply_upgrade(
        EngineDriftStatus(
            watch_branch=branch,
            remote_ref=f"origin/{branch}",
            remote_head_sha=web_sha,
            daemon_commit=base_sha,
            serve_commit=base_sha,
            changed_files=["web/dist/index.html"],
            restart_scope=RestartScope.SERVE_ONLY,
        )
    )
    assert res_serve.outcome == "escalated"
    assert res_serve.escalated is True
    assert load_self_evolve_state(ctrl_serve.state_path).auto_upgrade_halted is True

    # 2. _apply_full_restart() pre-fence rollback: wrong LKG daemon PID -> escalates
    core_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 42\n"},
        message="core v2",
    )
    clear_quarantine(ctrl_serve.state_path, web_sha, state_dir=ctrl_serve.state_dir)
    save_self_evolve_state(
        ctrl_serve.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=7000),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=7001, event_epoch="epoch-prev"
            ),
        ),
        state_dir=ctrl_serve.state_dir,
    )

    daemon_restarted = False

    def _start_lkg_daemon_wrong_pid() -> StartedProcess:
        nonlocal daemon_restarted
        daemon_restarted = True
        return StartedProcess(pid=7100)

    ctrl_wrong_pid = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": daemon_restarted,
            "lock_held": daemon_restarted,
            "pid": 9999 if daemon_restarted else None,  # Mismatched PID!
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=_start_lkg_daemon_wrong_pid,
        stop_daemon=lambda _pid: None,
        start_serve=lambda: StartedProcess(pid=7101),
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-fresh", projects_ok=True
        ),
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=False, detail="smoke boom"),
        build_web_assets=lambda _r, _b: None,
        restore_web_assets=lambda _r, _b: None,
        verify_pid_owned=lambda pid, _role: pid == 7001,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    res_wrong_pid = ctrl_wrong_pid.apply_upgrade(
        EngineDriftStatus(
            watch_branch=branch,
            remote_ref=f"origin/{branch}",
            remote_head_sha=core_sha,
            daemon_commit=base_sha,
            changed_files=["forgecruise/core.py"],
            restart_scope=RestartScope.FULL_RESTART,
        )
    )
    assert res_wrong_pid.outcome == "escalated"
    assert res_wrong_pid.escalated is True
    assert "LKG service restart verification failed" in res_wrong_pid.reason
    assert load_self_evolve_state(ctrl_wrong_pid.state_path).auto_upgrade_halted is True

    # 3. _apply_full_restart() fence-contention abort: LKG restart fails -> escalates BEFORE abort!
    clear_quarantine(ctrl_wrong_pid.state_path, core_sha, state_dir=ctrl_wrong_pid.state_dir)
    save_self_evolve_state(
        ctrl_wrong_pid.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=7000),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=7001, event_epoch="epoch-prev"
            ),
        ),
        state_dir=ctrl_wrong_pid.state_dir,
    )

    class _CrashingChild:
        pid = 7200

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    ctrl_fence_fail = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: DrainResult(drained=True),
        inspect_daemon=lambda: {
            "alive": False,
            "lock_held": False,
            "pid": None,
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=lambda: (
            ctrl_fence_fail._managed_children.__setitem__(7200, ("daemon", _CrashingChild())),  # type: ignore[arg-type]
            StartedProcess(pid=7200),
        )[1],
        stop_daemon=lambda _pid: None,
        start_serve=lambda: StartedProcess(pid=7201),
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-fresh", projects_ok=True
        ),
        build_web_assets=lambda _r, _b: None,
        restore_web_assets=lambda _r, _b: None,
        verify_pid_owned=lambda pid, _role: pid == 7001,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    with ProcessFileLock(ctx.state_dir / "specs.lock", mode="cli_spec_edit"):
        res_fence = ctrl_fence_fail.apply_upgrade(
            EngineDriftStatus(
                watch_branch=branch,
                remote_ref=f"origin/{branch}",
                remote_head_sha=core_sha,
                daemon_commit=base_sha,
                changed_files=["forgecruise/core.py"],
                restart_scope=RestartScope.FULL_RESTART,
            )
        )
    assert res_fence.outcome == "escalated"
    assert res_fence.escalated is True
    assert "LKG restart failed after fence contention" in res_fence.reason
    st_fence = load_self_evolve_state(ctrl_fence_fail.state_path)
    assert st_fence.auto_upgrade_halted is True
    assert core_sha in st_fence.quarantined_commits
    # Also verify _check_spawned_child_alive fails closed on untracked/dead PID (default spawner)
    ctrl_default = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
    )
    alive_dead, dead_detail = ctrl_default._check_spawned_child_alive(99999999, "daemon")
    assert alive_dead is False
    assert "not alive" in dead_detail


def test_lifecycle_post_serve_only_fence_contention_and_pre_checkout_verify_checked_out_head(
    tmp_path: Path,
) -> None:
    """After SERVE_ONLY advances HEAD to web_sha, fence/pre-checkout restarts verify web_sha."""
    branch = "test/basic_func_v0.0.1"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    web_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"web/dist/index.html": "<html>web-v2</html>\n"},
        message="serve-only web update",
    )
    core_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/core.py": "VALUE = 77\n"},
        message="core update after web_sha",
    )
    # Simulate completed SERVE_ONLY: engine_repo HEAD & serve_release are at web_sha while
    # daemon_release.commit stays at base_sha.
    _git(engine_repo, "merge", "--ff-only", web_sha)
    assert _git(engine_repo, "rev-parse", "HEAD") == web_sha

    epoch_counter = 0
    daemon_state: dict[str, Any] = {"alive": False, "pid": None, "commit": None}
    owned_serve_pids: set[int] = {8001}

    def _start_daemon() -> StartedProcess:
        head = _git(engine_repo, "rev-parse", "HEAD")
        daemon_state.update({"alive": True, "pid": 8100, "commit": head})
        return StartedProcess(pid=8100)

    def _start_serve() -> StartedProcess:
        nonlocal epoch_counter
        epoch_counter += 1
        pid = 8200 + epoch_counter
        owned_serve_pids.add(pid)
        return StartedProcess(pid=pid)

    def _probe(_url: str) -> HealthProbeResult:
        return HealthProbeResult(
            healthy=epoch_counter > 0,
            status="ok",
            event_epoch=f"epoch-restored-{epoch_counter}",
            projects_ok=True,
        )

    def _init_post_serve_only_state(ctrl: SelfHostUpgradeController) -> None:
        save_self_evolve_state(
            ctrl.state_path,
            SelfEvolveState(
                daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=8000),
                serve_release=ServeReleaseState(
                    commit=web_sha, lkg_commit=base_sha, pid=8001, event_epoch="epoch-web"
                ),
            ),
            state_dir=ctrl.state_dir,
        )

    drift = EngineDriftStatus(
        watch_branch=branch,
        remote_ref=f"origin/{branch}",
        remote_head_sha=core_sha,
        daemon_commit=base_sha,
        serve_commit=web_sha,
        changed_files=["forgecruise/core.py"],
        restart_scope=RestartScope.FULL_RESTART,
    )

    # 1. Fence contention: engine_repo stays at web_sha -> restarted daemon reports web_sha and
    #    passes verification without false escalation or quarantining core_sha.
    ctrl_fence = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: (
            daemon_state.update({"alive": False, "pid": None}),
            DrainResult(drained=True),
        )[1],
        inspect_daemon=lambda: {
            "alive": daemon_state["alive"],
            "lock_held": daemon_state["alive"],
            "pid": daemon_state["pid"],
            "engine_commit": daemon_state["commit"],
            "daemon_nonce": "nonce-8100",
            "error": None,
        },
        start_daemon=_start_daemon,
        stop_daemon=lambda _pid: daemon_state.update({"alive": False, "pid": None}),
        start_serve=_start_serve,
        stop_serve=lambda _pid: None,
        probe_health=_probe,
        verify_pid_owned=lambda pid, _role: pid in owned_serve_pids,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    _init_post_serve_only_state(ctrl_fence)
    with ProcessFileLock(ctx.state_dir / "specs.lock", mode="cli_spec_edit"):
        res_fence = ctrl_fence.apply_upgrade(drift)

    assert res_fence.outcome == "aborted"
    assert res_fence.escalated is False
    assert res_fence.quarantined is False
    assert _git(engine_repo, "rev-parse", "HEAD") == web_sha
    st_fence = load_self_evolve_state(ctrl_fence.state_path)
    assert st_fence.auto_upgrade_halted is False
    assert core_sha not in st_fence.quarantined_commits
    assert st_fence.daemon_release.commit == web_sha
    assert st_fence.serve_release.commit == web_sha

    # 2. Pre-checkout failure (checked_out=False): engine_repo stays at web_sha -> restarted
    #    daemon reports web_sha and rolls back cleanly without false escalation.
    def _fail_checkout(argv: list[str], cwd: Path | None, _timeout: float | None) -> CommandOutcome:
        if "merge" in argv or "checkout" in argv:
            return CommandOutcome(returncode=1, stderr="simulated checkout failure")
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return CommandOutcome(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    ctrl_pre_checkout = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        run_cmd=_fail_checkout,
        drain_daemon=lambda _t: (
            daemon_state.update({"alive": False, "pid": None}),
            DrainResult(drained=True),
        )[1],
        inspect_daemon=lambda: {
            "alive": daemon_state["alive"],
            "lock_held": daemon_state["alive"],
            "pid": daemon_state["pid"],
            "engine_commit": daemon_state["commit"],
            "daemon_nonce": "nonce-8100",
            "error": None,
        },
        start_daemon=_start_daemon,
        stop_daemon=lambda _pid: daemon_state.update({"alive": False, "pid": None}),
        start_serve=_start_serve,
        stop_serve=lambda _pid: None,
        probe_health=_probe,
        verify_pid_owned=lambda pid, _role: pid in owned_serve_pids,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    _init_post_serve_only_state(ctrl_pre_checkout)
    res_pre = ctrl_pre_checkout.apply_upgrade(drift)

    assert res_pre.outcome == "rolled_back"
    assert res_pre.escalated is False
    assert res_pre.quarantined is True
    assert _git(engine_repo, "rev-parse", "HEAD") == web_sha
    st_pre = load_self_evolve_state(ctrl_pre_checkout.state_path)
    assert st_pre.auto_upgrade_halted is False
    assert st_pre.daemon_release.commit == web_sha
    assert st_pre.serve_release.commit == web_sha

    # 3. Post-checkout pre-fence failure (checked_out=True): _restore_git_commit resets HEAD to
    #    base_sha -> restarted daemon reports base_sha and verifies base_sha cleanly.
    ctrl_post_checkout = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=2,
        verify_interval_sec=0.0,
        drain_daemon=lambda _t: (
            daemon_state.update({"alive": False, "pid": None}),
            DrainResult(drained=True),
        )[1],
        inspect_daemon=lambda: {
            "alive": daemon_state["alive"],
            "lock_held": daemon_state["alive"],
            "pid": daemon_state["pid"],
            "engine_commit": daemon_state["commit"],
            "daemon_nonce": "nonce-8100",
            "error": None,
        },
        start_daemon=_start_daemon,
        stop_daemon=lambda _pid: daemon_state.update({"alive": False, "pid": None}),
        start_serve=_start_serve,
        stop_serve=lambda _pid: None,
        probe_health=_probe,
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=False, detail="smoke failed"),
        build_web_assets=lambda _r, _b: None,
        restore_web_assets=lambda _r, _b: None,
        verify_pid_owned=lambda pid, _role: pid in owned_serve_pids,
        is_port_occupied=lambda _h, _p: False,
        sleep_fn=lambda _s: None,
    )
    _init_post_serve_only_state(ctrl_post_checkout)
    res_post = ctrl_post_checkout.apply_upgrade(drift)

    assert res_post.outcome == "rolled_back"
    assert res_post.escalated is False
    assert res_post.quarantined is True
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    st_post = load_self_evolve_state(ctrl_post_checkout.state_path)
    assert st_post.auto_upgrade_halted is False
    assert st_post.daemon_release.commit == base_sha
    assert st_post.serve_release.commit == base_sha


def test_managed_restart_scope_secret_and_missing_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.config import ConfigError, WebhookTriggerConfig

    repo, _, _ = _init_git_repo_with_remote(tmp_path)
    ctx = _make_workspace_context(tmp_path, target_repo=repo)
    ctx.config.webhook_trigger = WebhookTriggerConfig(
        enabled=True, provider="github", secret_env="TEST_HOOK_KEY"
    )
    status = {"lock_held": True, "alive": True, "heartbeat": {}}
    ctrl = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=repo,
        watch_branch="test/basic_func_v0.0.1",
        inspect_daemon=lambda: status,
        run_cmd=lambda *args: CommandOutcome(returncode=0),
    )
    with pytest.raises(ConfigError):
        ctrl._resolve_daemon_scope_args()
    status["heartbeat"] = {
        "scheduling_scope": {ctx.config.project_name: {"role": "dispatch", "owner": "alice"}}
    }
    ctrl._daemon_scope_args = ctrl._resolve_daemon_scope_args()
    monkeypatch.delenv("TEST_HOOK_KEY", raising=False)
    with pytest.raises(ConfigError):
        ctrl._daemon_secret_env()
    monkeypatch.setenv("TEST_HOOK_KEY", "dummy")
    calls = []

    class Child:
        pid = 2345

        def __init__(self, argv: list[str], **kwargs: Any):
            calls.append((argv, kwargs["env"]))

    monkeypatch.setattr(subprocess, "Popen", Child)
    ctrl._default_start_daemon()
    ctrl._default_start_serve()
    argv, env = calls[0]
    assert argv[argv.index("--role") + 1] == "dispatch"
    assert argv[argv.index("--owner") + 1] == "alice"
    assert env["TEST_HOOK_KEY"] == "dummy" and "TEST_HOOK_KEY" not in calls[1][1]
    assert not lifecycle_mod._is_forgecruise_process_argv(
        ["forgecruise", "serve"], role="serve", workspace_root=ctx.workspace_root
    )
    assert lifecycle_mod._is_forgecruise_process_argv(
        calls[1][0], role="serve", workspace_root=ctx.workspace_root
    )
    backup = tmp_path / "lkg"
    dist = repo / "web/dist"
    backup.mkdir()
    dist.rename(backup / "web_dist")
    ctrl._default_build_web(repo, backup)
    dist.mkdir()
    (dist / "index.html").write_text("candidate")
    ctrl._default_restore_web(repo, backup)
    assert not dist.exists()


def test_runtime_rename_and_upgrade_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from forgecruise.ops.harness_brief import (
        _git_diff_against_remote,
        _run_git_cmd,
        classify_restart_scope,
    )

    repo, _, base = _init_git_repo_with_remote(tmp_path)
    _git(repo, "mv", "forgecruise/core.py", "docs/renamed.py")
    _git(repo, "commit", "-m", "move module")
    _, files = _git_diff_against_remote(
        repo, base, _git(repo, "rev-parse", "HEAD"), git_runner=_run_git_cmd, timeout_sec=10
    )
    assert files == ["docs/renamed.py", "forgecruise/core.py"]
    assert classify_restart_scope(files) == RestartScope.FULL_RESTART
    ctx = _make_workspace_context(tmp_path, target_repo=repo)
    loop = _load_loop_script_module()
    monkeypatch.setattr(
        SelfHostUpgradeController,
        "apply_upgrade",
        lambda *a, **kw: lifecycle_mod.UpgradeResult(
            outcome="escalated",
            escalated=True,
            scope=RestartScope.FULL_RESTART,
            reason="health failed",
        ),
    )
    rc = loop.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--dry-run",
            "--json",
            "--mode",
            "once",
        ],
        evaluator=_StaticEvaluator(EvaluationDecision(summary="ok")),
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert rc == loop.EXIT_ERROR and not result["ok"] and not result["cycles"][0]["ok"]
    assert "upgrade escalated" in captured.err


def test_brief_oversized_replay_retains_top_failure_cluster_and_newest_convergence_failure(
    tmp_path: Path,
) -> None:
    """FIX-038: ~100 KiB raw brief truncated to 32 KiB keeps top cluster & newest failure."""
    from forgecruise.models import ClusterEvidence, TelemetryReport
    from forgecruise.ops.harness_brief import (
        DEFAULT_MAX_BRIEF_BYTES,
        LessonGlobAudit,
        _serialized_size_bytes,
    )

    # 1. Replay ~100 KiB synthetic production brief with 29 clusters (with latest_evidence),
    #    71 convergence failures, many resolved suggestions, transient interruptions, specs, groups.
    clusters = [
        FailureCluster(
            cluster_key=f"step:verify:cluster_{i:02d}",
            category="verify",
            count=42 if i == 14 else (1 + (i % 7)),
            occurrence_count=42 if i == 14 else (1 + (i % 7)),
            affected_specs=[f"FIX-{i:03d}"],
            sample_title=f"Recurring failure cluster {i:02d}",
            sample_reason=f"Detailed verification failure reason {i:02d} " * 4,
            latest_evidence=[
                ClusterEvidence(
                    run_id=f"run-ev-{i:02d}-{j}",
                    spec_id=f"FIX-{i:03d}",
                    step_id=f"step-{i:02d}-{j}",
                    step_kind=StepKind.VERIFY,
                    summary=f"Failing verification step {i:02d}-{j}",
                    excerpt=("Traceback line failure detail " * 12).strip(),
                    occurred_at="2026-12-28T10:00:00Z",
                )
                for j in range(2)
            ],
        )
        for i in range(29)
    ]
    convergence_failures = [
        ConvergenceFailureSummary(
            run_id="run-newest-cf" if i == 33 else f"run-cf-{i:03d}",
            spec_id=f"FIX-{i:03d}",
            phase=RunPhase.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            autofix_round=2,
            failed_step_kind=StepKind.VERIFY,
            outcome_code="verify_failed",
            reason_excerpt=f"Convergence failure excerpt {i:03d} " * 6,
            updated_at=(
                "2026-12-29T12:00:00Z"
                if i == 33
                else f"2026-12-28T{(i // 60) % 24:02d}:{i % 60:02d}:00Z"
            ),
        )
        for i in range(71)
    ]
    transient_interruptions = [
        TransientInterruptionSummary(
            run_id=f"run-tr-{i:03d}",
            spec_id=f"FIX-{i:03d}",
            outcome_code="coding_timeout",
            failed_step_kind=StepKind.CODING,
            reason_excerpt=f"Transient timeout excerpt {i:03d} " * 6,
            updated_at=f"2026-12-28T09:{i % 60:02d}:00Z",
        )
        for i in range(30)
    ]
    suggestions = [
        SuggestionSummary(
            id=f"sug-res-{i:03d}",
            category="review",
            severity=SuggestionSeverity.LOW,
            title=f"Resolved suggestion {i:03d}",
            evidence=f"Resolved suggestion evidence {i:03d} " * 6,
            action_hint=f"Already resolved action hint {i:03d} " * 3,
            resolved=True,
        )
        for i in range(25)
    ] + [
        SuggestionSummary(
            id=f"sug-open-{i:02d}",
            category="verify",
            severity=SuggestionSeverity.HIGH,
            title=f"Open suggestion {i:02d}",
            evidence=f"Open suggestion evidence {i:02d} " * 4,
            action_hint=f"Open action hint {i:02d} " * 3,
            resolved=False,
        )
        for i in range(5)
    ]
    active_specs = [
        ActiveSpecSummary(
            id=f"FEAT-{i:03d}",
            slug=f"active-feature-spec-{i:03d}",
            status=SpecStatus.READY,
            kind=SpecKind.FEAT,
            title=f"Active feature spec title {i:03d} with extra context",
            target_branch="test/basic_func_v0.0.2",
            allowed_paths=[f"forgecruise/module_{i:02d}/file_{j:02d}.py" for j in range(15)],
        )
        for i in range(20)
    ]
    finding_groups = [
        DeNoisedFindingGroup(
            category=f"category_{i:02d}",
            file_path=f"forgecruise/engine/mod_{i:02d}.py",
            count=20 - i,
            severities=["blocker"],
            affected_specs=[f"FIX-{i:03d}"],
            affected_runs=[f"run-{i:03d}"],
            sample_title=f"Round-0 blocker title {i:02d}",
            sample_excerpt=f"Round-0 blocker excerpt {i:02d} " * 6,
        )
        for i in range(20)
    ]
    lesson_audits = [
        LessonGlobAudit(
            id=f"LES-{i:03d}",
            status=LessonStatus.ACTIVE,
            title=f"Lesson audit title {i:03d}",
            path_globs=[f"forgecruise/pkg_{i:02d}/**"],
            matched_files_count=3,
        )
        for i in range(15)
    ]

    raw_brief = HarnessEvaluationBrief(
        project_id="forgecruise",
        telemetry=TelemetryReport(),
        transient_interruptions=transient_interruptions,
        convergence_failures=convergence_failures,
        finding_groups=finding_groups,
        failure_clusters=clusters,
        suggestions=suggestions,
        active_specs=active_specs,
        lesson_audits=lesson_audits,
        engine_drift=EngineDriftStatus(
            watch_branch="test/basic_func_v0.0.2",
            remote_ref="refs/remotes/origin/test/basic_func_v0.0.2",
        ),
    )
    assert _serialized_size_bytes(raw_brief) >= 95_000

    bounded = _enforce_brief_byte_budget(raw_brief, max_brief_bytes=DEFAULT_MAX_BRIEF_BYTES)
    assert bounded.truncated is True
    assert _serialized_size_bytes(bounded) <= DEFAULT_MAX_BRIEF_BYTES
    assert bounded.transient_interruptions == []
    assert all(not s.resolved for s in bounded.suggestions)
    assert len(bounded.failure_clusters) >= 1
    assert any(c.cluster_key == "step:verify:cluster_14" for c in bounded.failure_clusters)
    assert all(c.latest_evidence == [] for c in bounded.failure_clusters)
    assert len(bounded.convergence_failures) >= 1
    assert any(cf.run_id == "run-newest-cf" for cf in bounded.convergence_failures)

    # 2. Live `build_harness_evaluation_brief()` unconditionally strips `latest_evidence` even
    #    when well under the 32 KiB cap.
    branch = "test/basic_func_v0.0.2"
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(
            store,
            run_id="run-ev-live",
            spec_id="FIX-099",
            phase=RunPhase.NEEDS_HUMAN,
            gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            status_reason="pytest failed",
        )
        store.add_step(
            TimelineStep(
                id="st-ev-live",
                run_id="run-ev-live",
                round_num=0,
                kind=StepKind.VERIFY,
                status=StepStatus.FAILED,
                summary="pytest failed",
                output_excerpt="AssertionError: expected 1 == 2",
            )
        )
    live_brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )
    assert live_brief.failure_clusters
    assert all(c.latest_evidence == [] for c in live_brief.failure_clusters)


def test_brief_lesson_audit_uses_pinned_watch_ref_over_stale_local_checkout_and_falls_back(
    tmp_path: Path,
) -> None:
    """FIX-038: brief audits lesson globs against pinned remote watch SHA, with local fallback."""
    from forgecruise.ops.harness_brief import _list_tracked_repo_files

    branch = "test/basic_func_v0.0.2"
    engine_repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)

    # Push a new file to origin/<watch_branch> and fetch into engine_repo WITHOUT advancing
    # engine_repo's working-tree HEAD (simulating a stale local checkout).
    watch_sha = _push_remote_commit(
        tmp_path,
        bare,
        engine_repo,
        branch=branch,
        files={"forgecruise/new_watch_module.py": "WATCH_ONLY = True\n"},
        message="add new_watch_module on watch branch",
    )
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha
    assert not (engine_repo / "forgecruise" / "new_watch_module.py").exists()

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-010",
            title="Watch-branch module rule",
            status=LessonStatus.ACTIVE,
            path_globs=["forgecruise/core.py", "forgecruise/new_watch_module.py"],
            cue="Editing core or new watch module",
            guidance="Keep watch module deterministic.",
        )
    )

    brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={"alive": True, "state": "running", "engine_commit": base_sha, "error": None},
    )
    assert brief.engine_drift.remote_head_sha == watch_sha
    assert brief.stale_active_lesson_ids == []
    assert brief.partially_stale_active_lesson_ids == []
    audit_by_id = {a.id: a for a in brief.lesson_audits}
    assert audit_by_id["LES-010"].matched_files_count == 2
    assert audit_by_id["LES-010"].unmatched_globs == []

    # Fallback: local-only target repo without watch_branch or origin falls back to ls-files.
    local_only = tmp_path / "local-only-target"
    local_only.mkdir()
    _git(local_only, "init", "-b", "main")
    _git(local_only, "config", "user.email", "ops-test@example.com")
    _git(local_only, "config", "user.name", "Ops Test")
    (local_only / "app").mkdir()
    (local_only / "app" / "local.py").write_text("LOCAL = 1\n", encoding="utf-8")
    _git(local_only, "add", ".")
    _git(local_only, "commit", "-m", "initial local")

    assert _list_tracked_repo_files(
        local_only, pinned_ref="refs/remotes/origin/nonexistent-watch"
    ) == ["app/local.py"]
    ctx_local = _make_workspace_context(tmp_path / "ws-local", target_repo=local_only)
    FilesystemLessonStore(ctx_local.lessons_dir).save_lesson(
        Lesson(
            id="LES-011",
            title="Local-only rule",
            status=LessonStatus.ACTIVE,
            path_globs=["app/local.py"],
            cue="Editing local app",
            guidance="Keep local app clean.",
        )
    )
    local_brief = build_harness_evaluation_brief(
        ctx_local,
        engine_repo=engine_repo,
        watch_branch=branch,
        daemon_status={
            "alive": False,
            "state": "stopped",
            "engine_commit": base_sha,
            "error": None,
        },
    )
    assert local_brief.stale_active_lesson_ids == []
    assert local_brief.partially_stale_active_lesson_ids == []
    assert local_brief.lesson_audits[0].matched_files_count == 1


def test_feat_085_proposal_writer_reserved_id_create_only_and_digest_adoption(
    tmp_path: Path,
) -> None:
    """proposal_writer reserved-ID materializer is create-only and halts on digest conflict."""
    from forgecruise.ops.proposal_writer import (
        SpecProposal,
        SpecProposalConflictError,
        apply_reserved_spec_proposal,
        prepare_reserved_spec_proposal,
        write_create_only_markdown_artifact,
    )
    from forgecruise.specs import FilesystemSpecStore

    # Untrusted LLM JSON schema must NOT expose provenance_from (prevents dedupe bypass/forgery)
    assert "provenance_from" not in SpecProposal.model_json_schema().get("properties", {})

    ctx = _make_workspace_context(tmp_path / "ws-prop", target_repo=tmp_path / "repo-prop")
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    source_spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="source-research",
        title="Source research spike",
        target_branch="main",
        allowed_paths=["app/algo.py"],
    )

    proposal = SpecProposal(
        kind=SpecKind.FEAT,
        slug="clean-rewrite",
        title="Clean rewrite from research",
        target_branch="main",
        allowed_paths=["app/algo.py"],
        goal="Implement clean follow-up without patch import.",
        in_scope=["Rewrite cleanly inside app/algo.py."],
        acceptance_criteria=["Review and verify pass."],
    )
    prepared = prepare_reserved_spec_proposal(
        spec_store,
        proposal,
        watch_branch="main",
        reserved_spec_id="FEAT-050",
        provenance_from=source_spike.id,
    )
    assert prepared.spec.id == "FEAT-050"
    assert prepared.spec.status == SpecStatus.REVIEW_REQUIRED
    assert prepared.spec.spec_approved is False
    assert prepared.spec.provenance_from == source_spike.id
    assert not prepared.dest_file.exists()

    dest, created = apply_reserved_spec_proposal(
        spec_store,
        state_dir=ctx.state_dir,
        reserved_spec_id=prepared.spec.id,
        dest_file=prepared.dest_file,
        rendered_bytes=prepared.rendered_bytes,
        expected_digest=prepared.digest,
        expected_provenance_from=source_spike.id,
    )
    assert created is True
    assert dest.is_file()

    # Exact digest replay adopts existing file without rewriting
    dest2, created2 = apply_reserved_spec_proposal(
        spec_store,
        state_dir=ctx.state_dir,
        reserved_spec_id=prepared.spec.id,
        dest_file=prepared.dest_file,
        rendered_bytes=prepared.rendered_bytes,
        expected_digest=prepared.digest,
        expected_provenance_from=source_spike.id,
    )
    assert created2 is False
    assert dest2 == dest

    # Content mismatch halts fail-closed
    dest.write_text("# tampered\n", encoding="utf-8")
    with pytest.raises(SpecProposalConflictError, match="conflicting digest"):
        apply_reserved_spec_proposal(
            spec_store,
            state_dir=ctx.state_dir,
            reserved_spec_id=prepared.spec.id,
            dest_file=prepared.dest_file,
            rendered_bytes=prepared.rendered_bytes,
            expected_digest=prepared.digest,
            expected_provenance_from=source_spike.id,
        )

    # Ancestor symlink escape is rejected BEFORE mkdir in create-only markdown writer
    import hashlib

    outside = tmp_path / "outside-target"
    outside.mkdir()
    symlinked_docs = tmp_path / "docs-symlink"
    symlinked_docs.symlink_to(outside)
    content = b"# Report\n"
    with pytest.raises(SpecProposalConflictError, match="symlink"):
        write_create_only_markdown_artifact(
            symlinked_docs / "experiments",
            filename="2026-12-SPIKE-001.md",
            content_bytes=content,
            expected_digest=hashlib.sha256(content).hexdigest(),
        )
    assert not (outside / "experiments").exists()


def test_brief_excludes_research_attempts_in_every_phase(tmp_path: Path) -> None:
    from forgecruise.research.models import ResearchBudget

    branch = "main"
    engine_repo, _, _ = _init_git_repo_with_remote(tmp_path, branch=branch)
    ctx = _make_workspace_context(tmp_path, target_repo=engine_repo)
    project = ctx.config.project_name
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="delivery", spec_id="FIX-001", phase=RunPhase.MERGED)
        for sid in ("SPIKE-001", "SPIKE-002", "SPIKE-003"):
            claimed = store.claim_research_attempt(
                project_id=project,
                spec_id=sid,
                spec_sha="a" * 64,
                base_oid="b" * 40,
                policy_sha="c" * 64,
                backend="sandbox",
                budget=ResearchBudget(wall_seconds=60),
                branch_name=f"fc/{sid}",
                target_branch=branch,
            )
            assert claimed is not None
            run, attempt = claimed
            if sid == "SPIKE-001":
                store.cancel_research_attempt_in_store(
                    attempt_id=attempt.attempt_id,
                    epoch=attempt.epoch,
                    project_id=project,
                    spec_id=sid,
                    owner=None,
                    actor="alice",
                    reason="Cancelled",
                )
            elif sid == "SPIKE-002":
                store.record_research_infra_pause(
                    attempt_id=attempt.attempt_id,
                    epoch=attempt.epoch,
                    run_id=run.id,
                    spec_id=sid,
                    reason="Backend unavailable",
                    suggested_cli="",
                )
                store.add_findings(
                    [
                        ReviewFinding(
                            id="research-only",
                            run_id=run.id,
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            category="research",
                            title="Research only",
                            file_path="report.md",
                            detail="Not a delivery failure",
                        )
                    ]
                )

    brief = build_harness_evaluation_brief(ctx, engine_repo=engine_repo, watch_branch=branch)
    assert brief.latest_run_id == "delivery"
    assert brief.merged_runs_count == 1
    assert not brief.active_runs
    assert not brief.transient_interruptions
    assert not brief.convergence_failures
    assert not brief.finding_groups


def test_fix_042_evaluator_failure_isolation_per_project_preserves_gardening_and_blocks_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FIX-042: Evaluator construction/eval failures isolate per project & never block garden."""
    import yaml
    from forgecruise.config import (
        HostKind,
        RunnerKind,
        WorkspaceConfig,
        load_workspace_project_context,
        save_workspace_config,
        state_dir_path,
    )
    from forgecruise.ops.lesson_curator import (
        LessonGardenBrief,
        LessonMaintenanceDecision,
        load_garden_state,
    )

    branch = "main"
    engine_dir = tmp_path / "engine"
    engine_dir.mkdir()
    engine_repo, _bare, _sha = _init_git_repo_with_remote(engine_dir, branch=branch)
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    save_workspace_config(ws_root, WorkspaceConfig(runner=RunnerKind.MOCK, host=HostKind.LOCAL))

    for pid in ("alpha", "beta"):
        proj_parent = tmp_path / f"repo-{pid}"
        proj_parent.mkdir()
        proj_repo, _, _ = _init_git_repo_with_remote(proj_parent, branch=branch)
        pdir = ws_root / "projects" / pid
        pdir.mkdir(parents=True)
        (pdir / "config.yaml").write_text(
            yaml.safe_dump({"project_name": pid, "repo_path": str(proj_repo)}),
            encoding="utf-8",
        )
        pctx = load_workspace_project_context(ws_root, pid)
        with RuntimeStore(pctx.runtime_db) as store:
            _insert_run(store, run_id=f"{pid}-run-1", spec_id="FIX-001", phase=RunPhase.MERGED)

    loop_mod = _load_loop_script_module()
    secret_token = "ghp_" + "EvalLeakSecret9876543210"
    garden_calls: list[str] = []
    upgrade_calls: list[Any] = []

    class _RecordingCurator:
        def curate(self, brief: LessonGardenBrief) -> LessonMaintenanceDecision:
            garden_calls.append(brief.project_id)
            return LessonMaintenanceDecision(summary=f"Gardened {brief.project_id}")

    class _RecordingController:
        def apply_upgrade(self, drift: Any, *, dry_run: bool = False) -> Any:
            upgrade_calls.append((drift, dry_run))
            raise AssertionError("apply_upgrade must NEVER run when evaluation fails")

    # Case 1: Evaluator construction failure does NOT block gardening or trigger auto-restart.
    monkeypatch.setattr(
        loop_mod,
        "SubprocessHarnessEvaluator",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError(f"evaluator init boom {secret_token}")),
    )
    rc_init = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--garden-lessons",
            "--force-garden",
            "--no-fetch",
            "--json",
        ],
        curator=_RecordingCurator(),
        controller_factory=lambda *_a: _RecordingController(),
    )
    assert rc_init == loop_mod.EXIT_ERROR
    cap_init = capsys.readouterr()
    assert secret_token not in cap_init.out + cap_init.err
    out_init = json.loads(cap_init.out)
    assert out_init["ok"] is False
    cycle_init = out_init["cycles"][0]
    assert cycle_init["ok"] is False
    assert set(cycle_init["evaluation_errors"]) == {"alpha", "beta"}
    assert "[REDACTED]" in cycle_init["evaluation_errors"]["alpha"]
    assert cycle_init["upgrade"] is None
    assert upgrade_calls == []
    # Independent gardening STILL succeeded for both projects!
    assert sorted(garden_calls) == ["alpha", "beta"]
    assert len(cycle_init["gardens"]) == 2
    assert all(g["gardened"] is True for g in cycle_init["gardens"])
    se_dir = state_dir_path(ws_root) / "self_evolve"
    assert not (se_dir / "state.json").exists()
    g_state = load_garden_state(se_dir / "garden_state.json")
    assert set(g_state.projects) == {"alpha", "beta"}

    # Case 2: Per-project evaluation failure (alpha fails, beta succeeds) saves ONLY beta
    # checkpoint, runs gardening for BOTH, redacts secrets, and blocks auto-restart.
    garden_calls.clear()

    class _PartialFailingEvaluator:
        def evaluate(self, brief: HarnessEvaluationBrief) -> EvaluationDecision:
            if brief.project_id == "alpha":
                raise RuntimeError(f"alpha eval failed with {secret_token}")
            return EvaluationDecision(summary=f"beta ok {brief.project_id}")

    rc_partial = loop_mod.main(
        [
            "--workspace-path",
            str(ws_root),
            "--all-projects",
            "--engine-repo",
            str(engine_repo),
            "--watch-branch",
            branch,
            "--mode",
            "once",
            "--force-eval",
            "--garden-lessons",
            "--force-garden",
            "--no-fetch",
            "--json",
        ],
        evaluator=_PartialFailingEvaluator(),
        curator=_RecordingCurator(),
        controller_factory=lambda *_a: _RecordingController(),
    )
    assert rc_partial == loop_mod.EXIT_ERROR
    cap_partial = capsys.readouterr()
    assert secret_token not in cap_partial.out + cap_partial.err
    out_partial = json.loads(cap_partial.out)
    assert out_partial["ok"] is False
    cycle_partial = out_partial["cycles"][0]
    assert set(cycle_partial["evaluation_errors"]) == {"alpha"}
    assert "beta" not in cycle_partial["evaluation_errors"]
    assert cycle_partial["upgrade"] is None
    assert upgrade_calls == []
    assert sorted(garden_calls) == ["alpha", "beta"]

    saved_eval_state = load_self_evolve_state(se_dir / "state.json")
    assert "alpha" not in saved_eval_state.project_evaluations
    assert "beta" in saved_eval_state.project_evaluations
    assert saved_eval_state.project_evaluations["beta"].last_merged_count == 1


def test_les_006_three_scope_coexistence_startup_and_lifecycle_inspection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LES-006: simultaneous 3-scope coexistence with decoy roots for startup & inspection."""
    from forgecruise.cli.main import app as cli_app
    from forgecruise.cli.run import _resolve_daemon_scope_target
    from forgecruise.scheduler import ProcessFileLock
    from typer.testing import CliRunner

    branch = "test/basic_func_v0.0.1"
    engine_parent = tmp_path / "engine"
    engine_parent.mkdir()
    engine_repo, _bare, base_sha = _init_git_repo_with_remote(engine_parent, branch=branch)

    # 1. Simultaneously create all 3 scope roots on disk:
    #    - standalone single-project repo (`single_ctx`)
    #    - multi-project workspace (`ws_root`) with selected `proj-a` (`ctx_a`) + sibling `proj-b`
    single_parent = tmp_path / "single"
    single_parent.mkdir()
    multi_parent = tmp_path / "multi"
    multi_parent.mkdir()
    single_ctx = _make_workspace_context(single_parent, target_repo=engine_repo)
    ws_root, contexts = _make_multi_project_workspace(multi_parent, target_repo=engine_repo)
    ctx_a, ctx_b = contexts
    ws_state_dir = state_dir_path(ws_root)

    # 2. Seed distinct decoy state/receipt/lock roots across all 3 scopes + sibling/wrong locks.
    scope_specs = {
        "single": (
            single_ctx.state_dir / "orchestrator.lock",
            single_ctx.state_dir / "daemon_state.json",
            single_ctx.state_dir / "daemon_receipt.json",
            "nonce-single-scope",
            "1111111111111111111111111111111111111111",
        ),
        "selected": (
            ctx_a.state_dir / "orchestrator.lock",
            ctx_a.state_dir / "daemon_state.json",
            ctx_a.state_dir / "daemon_receipt.json",
            "nonce-selected-proj-a",
            "2222222222222222222222222222222222222222",
        ),
        "sibling": (
            ctx_b.state_dir / "orchestrator.lock",
            ctx_b.state_dir / "daemon_state.json",
            ctx_b.state_dir / "daemon_receipt.json",
            "nonce-sibling-proj-b",
            "3333333333333333333333333333333333333333",
        ),
        "all": (
            ws_state_dir / "scheduler.lock",
            ws_state_dir / "daemon_state.json",
            ws_state_dir / "daemon_receipt.json",
            "nonce-all-projects-ws",
            "4444444444444444444444444444444444444444",
        ),
    }

    for name, (lock_p, state_p, receipt_p, nonce, commit_sha) in scope_specs.items():
        lock_p.parent.mkdir(parents=True, exist_ok=True)
        expected_mode = "workspace_daemon" if name == "all" else "daemon"
        state_p.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "mode": expected_mode,
                    "daemon_nonce": nonce,
                    "engine_commit": commit_sha,
                    "state": "running",
                }
            ),
            encoding="utf-8",
        )
        receipt_p.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "mode": expected_mode,
                    "daemon_nonce": nonce,
                    "engine_commit": commit_sha,
                    "outcome": "stopped",
                }
            ),
            encoding="utf-8",
        )

    # Extra wrong-scope lock decoys coexisting right next to real locks.
    (single_ctx.state_dir / "scheduler.lock").write_text("decoy-wrong-lock", encoding="utf-8")
    (ws_state_dir / "orchestrator.lock").write_text("decoy-wrong-lock", encoding="utf-8")

    # 3. Construct all 3 controllers simultaneously.
    single_ctrl = SelfHostUpgradeController(
        workspace_root=single_ctx.workspace_root,
        project_contexts=[single_ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        all_projects=False,
    )
    selected_ctrl = SelfHostUpgradeController(
        workspace_root=ws_root,
        project_contexts=[ctx_a],
        engine_repo=engine_repo,
        watch_branch=branch,
        all_projects=False,
    )
    all_ctrl = SelfHostUpgradeController(
        workspace_root=ws_root,
        project_contexts=[ctx_a, ctx_b],
        engine_repo=engine_repo,
        watch_branch=branch,
        all_projects=True,
    )

    # 4. Lifecycle path selection (`_daemon_lock_and_state_paths`) matches exact launch scope.
    assert single_ctrl._daemon_lock_and_state_paths() == scope_specs["single"][:3]
    assert selected_ctrl._daemon_lock_and_state_paths() == scope_specs["selected"][:3]
    assert all_ctrl._daemon_lock_and_state_paths() == scope_specs["all"][:3]

    # 5. Live lock on one scope NEVER bleeds into lifecycle inspection of the other two scopes.
    with ProcessFileLock(
        scope_specs["all"][0],
        mode="workspace_daemon",
        daemon_nonce="nonce-all-projects-ws",
    ):
        all_status = all_ctrl._default_inspect_daemon()
        sel_status = selected_ctrl._default_inspect_daemon()
        single_status = single_ctrl._default_inspect_daemon()
        assert all_status["alive"] is True
        assert all_status["daemon_nonce"] == "nonce-all-projects-ws"
        assert all_status["engine_commit"] == scope_specs["all"][4]
        assert all_status["lock_path"] == str(scope_specs["all"][0])
        assert sel_status["alive"] is False
        assert sel_status["lock_path"] == str(scope_specs["selected"][0])
        assert sel_status["last_receipt"]["daemon_nonce"] == "nonce-selected-proj-a"
        assert sel_status["last_receipt"]["engine_commit"] == scope_specs["selected"][4]
        assert single_status["alive"] is False
        assert single_status["lock_path"] == str(scope_specs["single"][0])
        assert single_status["last_receipt"]["daemon_nonce"] == "nonce-single-scope"
        assert single_status["last_receipt"]["engine_commit"] == scope_specs["single"][4]

    with ProcessFileLock(
        scope_specs["selected"][0],
        mode="daemon",
        daemon_nonce="nonce-selected-proj-a",
    ):
        all_status2 = all_ctrl._default_inspect_daemon()
        sel_status2 = selected_ctrl._default_inspect_daemon()
        single_status2 = single_ctrl._default_inspect_daemon()
        assert sel_status2["alive"] is True
        assert sel_status2["daemon_nonce"] == "nonce-selected-proj-a"
        assert sel_status2["engine_commit"] == scope_specs["selected"][4]
        assert all_status2["alive"] is False
        assert all_status2["last_receipt"]["daemon_nonce"] == "nonce-all-projects-ws"
        assert single_status2["alive"] is False
        assert single_status2["last_receipt"]["daemon_nonce"] == "nonce-single-scope"

    # 6. Startup CLI target resolution (`_resolve_daemon_scope_target`) selects exact scope paths.
    t_single = _resolve_daemon_scope_target(
        all_projects=False,
        path=single_ctx.workspace_root,
        project=None,
        repo=None,
        json_mode=True,
    )
    t_selected = _resolve_daemon_scope_target(
        all_projects=False,
        path=ws_root,
        project="proj-a",
        repo=None,
        json_mode=True,
    )
    t_all = _resolve_daemon_scope_target(
        all_projects=True,
        path=ws_root,
        project=None,
        repo=None,
        json_mode=True,
    )
    assert (t_single.lock_path, t_single.state_path, t_single.receipt_path) == scope_specs[
        "single"
    ][:3]
    assert t_single.expected_mode == "daemon"
    assert (t_selected.lock_path, t_selected.state_path, t_selected.receipt_path) == scope_specs[
        "selected"
    ][:3]
    assert t_selected.expected_mode == "daemon"
    assert (t_all.lock_path, t_all.state_path, t_all.receipt_path) == scope_specs["all"][:3]
    assert t_all.expected_mode == "workspace_daemon"

    # 7. Controller daemon startup argv matches exact launch-scope flags.
    spawned: list[list[str]] = []

    class _FakePopen:
        def __init__(self, argv: list[str], **_kwargs: Any) -> None:
            spawned.append(list(argv))
            self.pid = 51000 + len(spawned)

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", _FakePopen)
        single_ctrl._default_start_daemon()
        selected_ctrl._default_start_daemon()
        all_ctrl._default_start_daemon()
    assert len(spawned) == 3
    assert spawned[0][spawned[0].index("--path") + 1] == str(single_ctx.workspace_root)
    assert "--project" not in spawned[0] and "--all-projects" not in spawned[0]
    assert spawned[1][spawned[1].index("--path") + 1] == str(ws_root)
    assert spawned[1][spawned[1].index("--project") + 1] == "proj-a"
    assert "--all-projects" not in spawned[1]
    assert spawned[2][spawned[2].index("--path") + 1] == str(ws_root)
    assert "--all-projects" in spawned[2] and "--project" not in spawned[2]

    # 8. Real 1-cycle CLI daemon startup for each scope writes live state & drain receipt ONLY to
    #    its exact launch-scope paths, leaving all decoy states & receipts untouched.
    from forgecruise.scheduler import ConcurrentScheduler

    cli_runner = CliRunner()
    sibling_receipt_before = scope_specs["sibling"][2].read_text(encoding="utf-8")
    sibling_state_before = scope_specs["sibling"][1].read_text(encoding="utf-8")

    observed_live: list[tuple[Path | None, Path | None, dict[str, Any]]] = []
    orig_write_heartbeat = ConcurrentScheduler._write_heartbeat

    def _spy_write_heartbeat(
        self: ConcurrentScheduler,
        state: Any = None,
        *,
        strict: bool = False,
    ) -> None:
        orig_write_heartbeat(self, state=state, strict=strict)
        if state == "starting" and self._state_path is not None:
            observed_live.append(
                (
                    self._state_path,
                    self._receipt_path,
                    json.loads(self._state_path.read_text(encoding="utf-8")),
                )
            )
            self.request_drain()

    with monkeypatch.context() as mp:
        mp.setattr(ConcurrentScheduler, "_write_heartbeat", _spy_write_heartbeat)

        # 8a. Single-project standalone startup while workspace scheduler.lock is held as decoy.
        ws_receipt_before = scope_specs["all"][2].read_text(encoding="utf-8")
        selected_receipt_before = scope_specs["selected"][2].read_text(encoding="utf-8")
        with ProcessFileLock(scope_specs["all"][0], mode="workspace_daemon"):
            res_single = cli_runner.invoke(
                cli_app,
                [
                    "run",
                    "daemon",
                    "--path",
                    str(single_ctx.workspace_root),
                    "--max-cycles",
                    "1",
                    "--interval",
                    "0.2",
                    "--json",
                ],
            )
        assert res_single.exit_code == 0, res_single.output
        out_single = json.loads(res_single.output)
        assert out_single["ok"] is True
        assert observed_live[-1][0] == scope_specs["single"][1]
        assert observed_live[-1][1] == scope_specs["single"][2]
        assert observed_live[-1][2]["daemon_nonce"] == out_single["daemon_nonce"]
        assert (
            json.loads(scope_specs["single"][2].read_text(encoding="utf-8"))["daemon_nonce"]
            == out_single["daemon_nonce"]
        )
        assert scope_specs["all"][2].read_text(encoding="utf-8") == ws_receipt_before
        assert scope_specs["selected"][2].read_text(encoding="utf-8") == selected_receipt_before
        assert scope_specs["sibling"][2].read_text(encoding="utf-8") == sibling_receipt_before
        assert scope_specs["sibling"][1].read_text(encoding="utf-8") == sibling_state_before

        # 8b. Multi-project selected (`--project proj-a`) startup while single-repo lock is held.
        single_receipt_after = scope_specs["single"][2].read_text(encoding="utf-8")
        with ProcessFileLock(scope_specs["single"][0], mode="daemon"):
            res_sel = cli_runner.invoke(
                cli_app,
                [
                    "run",
                    "daemon",
                    "--path",
                    str(ws_root),
                    "--project",
                    "proj-a",
                    "--max-cycles",
                    "1",
                    "--interval",
                    "0.2",
                    "--json",
                ],
            )
        assert res_sel.exit_code == 0, res_sel.output
        out_sel = json.loads(res_sel.output)
        assert out_sel["ok"] is True
        assert observed_live[-1][0] == scope_specs["selected"][1]
        assert observed_live[-1][1] == scope_specs["selected"][2]
        assert observed_live[-1][2]["daemon_nonce"] == out_sel["daemon_nonce"]
        assert (
            json.loads(scope_specs["selected"][2].read_text(encoding="utf-8"))["daemon_nonce"]
            == out_sel["daemon_nonce"]
        )
        assert scope_specs["all"][2].read_text(encoding="utf-8") == ws_receipt_before
        assert scope_specs["single"][2].read_text(encoding="utf-8") == single_receipt_after
        assert scope_specs["sibling"][2].read_text(encoding="utf-8") == sibling_receipt_before
        assert scope_specs["sibling"][1].read_text(encoding="utf-8") == sibling_state_before

        # 8c. All-project (`--all-projects`) startup while standalone single-repo lock is held.
        selected_receipt_after = scope_specs["selected"][2].read_text(encoding="utf-8")
        with ProcessFileLock(scope_specs["single"][0], mode="daemon"):
            res_all = cli_runner.invoke(
                cli_app,
                [
                    "run",
                    "daemon",
                    "--path",
                    str(ws_root),
                    "--all-projects",
                    "--max-cycles",
                    "1",
                    "--interval",
                    "0.2",
                    "--json",
                ],
            )
        assert res_all.exit_code == 0, res_all.output
        out_all = json.loads(res_all.output)
        assert out_all["ok"] is True
        assert observed_live[-1][0] == scope_specs["all"][1]
        assert observed_live[-1][1] == scope_specs["all"][2]
        assert observed_live[-1][2]["daemon_nonce"] == out_all["daemon_nonce"]
        assert (
            json.loads(scope_specs["all"][2].read_text(encoding="utf-8"))["daemon_nonce"]
            == out_all["daemon_nonce"]
        )
        assert scope_specs["single"][2].read_text(encoding="utf-8") == single_receipt_after
        assert scope_specs["selected"][2].read_text(encoding="utf-8") == selected_receipt_after
        assert scope_specs["sibling"][2].read_text(encoding="utf-8") == sibling_receipt_before
        assert scope_specs["sibling"][1].read_text(encoding="utf-8") == sibling_state_before
    assert base_sha  # keep lint clean on unused base_sha


@pytest.mark.parametrize("runner_kind", ["codex", "antigravity"])
def test_les_012_evaluator_malformed_response_validation_diagnostics_zero_secret_leak(
    runner_kind: str,
) -> None:
    """LES-012: SubprocessHarnessEvaluator emits input-free validation diagnostics with 0 leaks."""
    from typing import Literal, cast

    from forgecruise.models import TelemetryReport
    from forgecruise.runners._protocol import RunnerExecutionError

    pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
    pem_end = "-----END " + "PRIVATE KEY-----"
    pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"
    pem_secret = f"{pem_begin}\n{pem_body}\n{pem_end}"
    secret_tok = "ghp_" + "EvaluatorSecretSentinel123456789"
    top_extra_key = f"untrusted_top_{secret_tok}_{pem_secret}"
    nested_extra_key = f"untrusted_nested_{pem_secret}"

    malformed_payload = {
        # Wrong type with long prefix + multiline PEM that Pydantic str(exc) would abbreviate.
        "summary": [f"{'x' * 90}{pem_secret}", secret_tok],
        top_extra_key: secret_tok,
        "lesson_proposals": [
            {
                "title": "Lesson title",
                "applies_to_kinds": ["fix"],
                # Custom validator ValueError embeds raw invalid path in Pydantic msg.
                "path_globs": [f"../{pem_secret}"],
                "cue": "cue",
                "guidance": "guidance",
                nested_extra_key: "secret-val",
            }
        ],
        "spec_proposals": [
            {
                "kind": "fix",
                "slug": f"{'s' * 85}-{secret_tok}",
                "title": "Spec title",
                "allowed_paths": ["forgecruise/ops/evaluator.py"],
                "goal": "Fix issue",
                "in_scope": ["item"],
                "acceptance_criteria": ["check"],
            }
        ],
    }

    def _fake_runner(
        argv: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        if runner_kind == "codex":
            ndjson = "\n".join(
                [
                    json.dumps(
                        {"type": "item.completed", "item": {"text": json.dumps(malformed_payload)}}
                    ),
                    json.dumps({"type": "turn.completed"}),
                ]
            )
            return subprocess.CompletedProcess(args=argv, returncode=0, stdout=ndjson, stderr="")
        envelope = {"structured_output": malformed_payload}
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=json.dumps(envelope), stderr=""
        )

    caps = RunnerCapabilities(
        runner=runner_kind,
        available=True,
        supports_readonly_review=True,
        review_flags=["--sandbox", "read-only"] if runner_kind == "codex" else ["--sandbox"],
    )
    evaluator = SubprocessHarnessEvaluator(
        runner_kind=cast(Literal["codex", "antigravity"], runner_kind),
        binary="codex" if runner_kind == "codex" else "agy",
        runner_fn=_fake_runner,
        capabilities=caps,
    )
    brief = HarnessEvaluationBrief(
        project_id="demo",
        telemetry=TelemetryReport(),
        engine_drift=EngineDriftStatus(
            watch_branch="main",
            remote_ref="origin/main",
            restart_scope=RestartScope.NONE,
        ),
    )

    with pytest.raises(RunnerExecutionError) as exc_info:
        evaluator.evaluate(brief)

    err = exc_info.value
    msg = str(err)
    # Suppress raw ValidationError exception chain (both __cause__ and __context__).
    assert err.__cause__ is None
    assert err.__context__ is None
    # Safe schema locations and error types preserved.
    assert "EvaluationDecision schema validation" in msg
    assert "summary (string_type)" in msg
    assert "lesson_proposals.0.path_globs (value_error)" in msg
    assert "lesson_proposals.0.<extra> (extra_forbidden)" in msg
    assert "spec_proposals.0.slug (string_too_long)" in msg
    assert "<extra> (extra_forbidden)" in msg
    # Zero secret fragments or Pydantic input_value slices leaked.
    assert "input_value=" not in msg
    for frag in (
        "BEGIN PRIVATE KEY",
        "END PRIVATE KEY",
        pem_body[:16],
        secret_tok,
        "EvaluatorSecretSentinel",
        "untrusted_top",
        "untrusted_nested",
        "../",
    ):
        assert frag not in msg
