"""Unit tests for FEAT-056: Harness evaluation brief, guarded evaluator, and LKG lifecycle."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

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
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import (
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
    TimelineStep,
)
from forgecruise.ops.evaluator import (
    EvaluationDecision,
    LessonProposal,
    SpecProposal,
    SubprocessHarnessEvaluator,
    build_strict_json_schema,
    evaluate_and_materialize_proposals,
)
from forgecruise.ops.harness_brief import (
    BriefInputError,
    EngineDriftStatus,
    HarnessEvaluationBrief,
    RestartScope,
    build_harness_evaluation_brief,
    classify_restart_scope,
    compute_engine_drift,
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
    clear_quarantine,
    load_self_evolve_state,
    save_self_evolve_state,
)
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
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps({"text": json.dumps(payload)}) + "\n",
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

    controller = SelfHostUpgradeController(
        workspace_root=ctx.workspace_root,
        project_contexts=[ctx],
        engine_repo=engine_repo,
        watch_branch=branch,
        verify_probes=1,
        verify_interval_sec=0.0,
        start_serve=lambda: StartedProcess(pid=5555),
        stop_serve=lambda _pid: None,
        # Returns unchanged event_epoch -> must fail verification and roll back!
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-unchanged", projects_ok=True
        ),
        build_web_assets=_build_web,
        restore_web_assets=_restore_web,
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


def test_lifecycle_rollback_restores_db_cleans_wal_shm_and_quarantines(tmp_path: Path) -> None:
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
            "alive": False,
            "lock_held": False,
            "engine_commit": base_sha,
            "error": None,
        },
        start_daemon=lambda: (start_calls.append("daemon"), StartedProcess(pid=7001))[1],
        stop_daemon=lambda _pid: None,
        start_serve=lambda: (start_calls.append("serve"), StartedProcess(pid=7002))[1],
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-lkg", projects_ok=True
        ),
        run_smoke_check=_corrupt_db_on_smoke,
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

    def _start_daemon_and_record_work() -> StartedProcess:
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
        stop_daemon=lambda _pid: None,
        start_serve=lambda: StartedProcess(pid=8002),
        stop_serve=lambda _pid: None,
        probe_health=lambda _url: HealthProbeResult(healthy=False, detail="health failed"),
        run_smoke_check=lambda _repo: SmokeCheckResult(passed=True),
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
    assert _git(engine_repo, "rev-parse", "HEAD") == base_sha

    # New work MUST be preserved (NOT silently rewound)!
    with RuntimeStore(ctx.runtime_db, read_only=True) as store:
        run_ids = {r.id for r in store.list_runs()}
        assert "run-before" in run_ids
        assert "run-after-upgrade" in run_ids

    st = load_self_evolve_state(controller.state_path)
    assert st.auto_upgrade_halted is True
    assert candidate_sha in st.quarantined_commits
    # Subsequent upgrade attempts stay halted until human clears quarantine/halt
    assert controller.apply_upgrade(drift).outcome == "skipped"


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


def test_lifecycle_serve_only_build_failure_preserves_live_serve_without_duplicate(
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
        sleep_fn=lambda _s: None,
    )
    save_self_evolve_state(
        controller.state_path,
        SelfEvolveState(
            daemon_release=DaemonReleaseState(commit=base_sha, lkg_commit=base_sha, pid=4000),
            serve_release=ServeReleaseState(
                commit=base_sha, lkg_commit=base_sha, pid=5000, event_epoch="epoch-live-1"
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
    assert st.serve_release.event_epoch == "epoch-live-1"
    assert bad_web_sha in st.quarantined_commits


def test_lifecycle_full_restart_contended_fence_aborts_without_quarantine(
    tmp_path: Path,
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
            "alive": False,
            "lock_held": False,
            "engine_commit": base_sha,
            "pid": 7001,
            "daemon_nonce": "nonce-lkg",
            "error": None,
        },
        start_daemon=lambda: (events.append("start_daemon"), StartedProcess(pid=7001))[1],
        stop_daemon=lambda _pid: events.append("stop_daemon"),
        start_serve=lambda: (events.append("start_serve"), StartedProcess(pid=7002))[1],
        stop_serve=lambda _pid: events.append("stop_serve"),
        probe_health=lambda _url: HealthProbeResult(
            healthy=True, status="ok", event_epoch="epoch-lkg", projects_ok=True
        ),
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
