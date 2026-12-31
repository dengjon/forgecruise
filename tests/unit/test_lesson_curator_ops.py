"""Unit tests for FEAT-071: shared proposal_writer, LessonCurator gardening, and isolation."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from forgecruise.config import (
    ProjectConfig,
    SpecIdStrategy,
    WorkspaceContext,
    WorkspaceMode,
    save_config,
    state_dir_path,
)
from forgecruise.detect import RunnerCapabilities
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import (
    FindingDisposition,
    FindingSeverity,
    Lesson,
    LessonPriority,
    LessonStatus,
    ReviewFinding,
    ReviewRequest,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
    TimelineStep,
)
from forgecruise.ops.evaluator import (
    EvaluationDecision,
    LessonProposal,
    build_evaluator_prompt,
    build_strict_json_schema,
)
from forgecruise.ops.harness_brief import (
    build_harness_evaluation_brief,
)
from forgecruise.ops.lesson_curator import (
    MAX_GARDEN_STATE_BYTES,
    GardenState,
    LessonConflictNote,
    LessonDeprecateRecommendation,
    LessonEditProposal,
    LessonGardenBrief,
    LessonMaintenanceDecision,
    LessonMergeProposal,
    ProjectGardenState,
    SubprocessLessonCurator,
    build_curator_prompt,
    build_lesson_garden_brief,
    garden_lessons_and_materialize,
    load_garden_state,
    save_garden_state,
)
from forgecruise.ops.lifecycle import (
    SelfEvolveState,
    load_self_evolve_state,
    save_self_evolve_state,
)
from forgecruise.ops.proposal_writer import (
    CandidateLessonDraft,
    SpecProposal,
    _atomic_write_markdown_report,
    materialize_candidate_lessons,
    materialize_review_required_specs,
)
from forgecruise.projections import open_readonly_runtime_store, query_project_harness_snapshot
from forgecruise.runners._protocol import (
    RunnerExecutionError,
    RunnerTimeoutError,
    build_review_prompt,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_loop_script_module() -> ModuleType:
    script_path = REPO_ROOT / "scripts" / "self_evolve_loop.py"
    spec = importlib.util.spec_from_file_location("self_evolve_loop_garden_test", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo_with_remote(tmp_path: Path, branch: str = "main") -> tuple[Path, Path, str]:
    bare = tmp_path / "origin.git"
    bare.mkdir(parents=True, exist_ok=True)
    _git(bare, "init", "--bare", "-b", branch)

    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.name", "Test Bot")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "forgecruise").mkdir(parents=True, exist_ok=True)
    (repo / "forgecruise" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "forgecruise" / "api.py").write_text("API = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", branch)
    sha = _git(repo, "rev-parse", "HEAD")
    return repo, bare, sha


def _make_context(tmp_path: Path, *, target_repo: Path) -> WorkspaceContext:
    ws_root = target_repo
    cfg = ProjectConfig(project_name="demo-proj", default_branch="main")
    save_config(ws_root, cfg)
    specs_root = ws_root / "specs"
    (specs_root / "active").mkdir(parents=True, exist_ok=True)
    (specs_root / "archive").mkdir(parents=True, exist_ok=True)
    (specs_root / "lessons").mkdir(parents=True, exist_ok=True)
    state_dir = ws_root / ".forgecruise" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return WorkspaceContext(
        mode=WorkspaceMode.SINGLE_REPO,
        workspace_root=ws_root,
        control_root=ws_root,
        target_repo=target_repo,
        specs_root=specs_root,
        lessons_dir=specs_root / "lessons",
        state_dir=state_dir,
        runtime_db=state_dir / "runtime.db",
        worktrees_dir=state_dir / "worktrees",
        config=cfg,
        project_id=None,
    )


def _insert_run(
    store: RuntimeStore,
    *,
    run_id: str,
    spec_id: str,
    phase: RunPhase = RunPhase.MERGED,
    lessons_used: list[str] | None = None,
    steps: list[TimelineStep] | None = None,
    findings: list[ReviewFinding] | None = None,
) -> None:
    store.create_run(
        RunRecord(
            id=run_id,
            spec_id=spec_id,
            phase=phase,
            branch_name=f"fc/{spec_id.lower()}",
            target_branch="main",
            lessons_used=list(lessons_used or []),
            changed_files=["forgecruise/core.py"],
            started_at="2026-12-20T10:00:00Z",
            updated_at="2026-12-20T10:05:00Z",
        )
    )
    for step in steps or []:
        store.add_step(step)
    if findings:
        store.add_findings(list(findings))


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int | None, bytes | None]]:
    """Snapshot every path under `root` (type, size, file bytes) to prove zero mutation.

    Excludes SQLite's transient `-shm`/`-wal` sidecars created by read-only WAL readers
    while still verifying `runtime.db` bytes, all lock/state/report/spec/lesson files.
    """
    snap: dict[str, tuple[str, int | None, bytes | None]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = base.relative_to(root).as_posix()
        snap[rel_dir] = ("dir", None, None)
        for fname in filenames:
            if fname.endswith(("-shm", "-wal")):
                continue
            fpath = base / fname
            rel_f = fpath.relative_to(root).as_posix()
            if fpath.is_symlink():
                snap[rel_f] = ("symlink", None, os.readlink(fpath).encode("utf-8"))
            else:
                raw = fpath.read_bytes()
                snap[rel_f] = ("file", len(raw), raw)
    return snap


class _StaticCurator:
    def __init__(self, decision: LessonMaintenanceDecision) -> None:
        self.decision = decision
        self.calls: list[LessonGardenBrief] = []

    def curate(self, brief: LessonGardenBrief) -> LessonMaintenanceDecision:
        self.calls.append(brief)
        return self.decision


class _StaticEvaluator:
    def __init__(self, decision: EvaluationDecision) -> None:
        self.decision = decision
        self.calls: int = 0

    def evaluate(self, _brief: Any) -> EvaluationDecision:
        self.calls += 1
        return self.decision


# ======================================================================
# 1. Sentinel Isolation Across Gardening, Evaluator, Diagnostics, Review
# ======================================================================


def test_zero_guidance_body_sentinel_isolation(tmp_path: Path) -> None:
    repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)

    sentinel_cue = "SENTINEL_CUE_UNIQUE_918273"
    sentinel_guidance = "SENTINEL_GUIDANCE_UNIQUE_456123"
    sentinel_counter = "SENTINEL_COUNTEREXAMPLE_UNIQUE_778899"
    cand_guidance = "SENTINEL_CANDIDATE_GUIDANCE_334455"
    short_cue = "测试后提交"

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Keep core module pure",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX, SpecKind.FEAT],
            path_globs=["forgecruise/**"],
            cue=sentinel_cue,
            guidance=sentinel_guidance,
            counterexample=sentinel_counter,
            target_categories=["correctness"],
            target_cluster_keys=["review:correctness"],
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Candidate rule",
            status=LessonStatus.CANDIDATE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/**"],
            cue=short_cue,
            guidance=cand_guidance,
            counterexample="Candidate counterexample text",
        )
    )

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec = spec_store.save_spec(
        SpecContract(
            id="FIX-001",
            slug="core-fix",
            title="Fix core invariant",
            kind=SpecKind.FIX,
            status=SpecStatus.READY,
            target_branch="main",
            allowed_paths=["forgecruise/core.py"],
            body_markdown="## Goal\nFix core.\n",
        )
    )

    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(
            store,
            run_id="run-001",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            lessons_used=["LES-001"],
            steps=[
                TimelineStep(
                    id="st-1",
                    run_id="run-001",
                    seq=1,
                    round_num=0,
                    kind=StepKind.CODING,
                    status=StepStatus.PASSED,
                    summary="coding",
                    lessons_injected=["LES-001"],
                ),
                TimelineStep(
                    id="st-2",
                    run_id="run-001",
                    seq=2,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.PASSED,
                    summary="review clean",
                    lessons_injected=[],
                ),
            ],
            findings=[
                ReviewFinding(
                    id="f-1",
                    run_id="run-001",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="correctness",
                    file_path="forgecruise/core.py",
                    title="Missing null guard",
                    detail="Guard None input cleanly.",
                )
            ],
        )

    # 1. Run LessonCurator gardening where the model tries to echo ALL sentinels into a
    #    graduation Spec proposal. Guardrails MUST strip every sentinel from the Spec!
    garden_brief = build_lesson_garden_brief(ctx)
    unsafe_metadata = [
        {"slug": "fix-sentinel-guidance-unique-456123"},
        {"slug": "修复-sentinel-guidance-unique-456123"},
        {"target_branch": f"feat/{sentinel_cue}"},
        {"base_branch": f"release/{sentinel_counter.lower()}"},
        {"target_branch": "feat/sentinel-candidate-guidance-334455"},
        {"path": f"tests/{sentinel_guidance}.py"},
    ]
    unsafe_proposals = [
        SpecProposal(
            slug=metadata.get("slug", f"guard-{index}"),
            target_branch=metadata.get("target_branch"),
            base_branch=metadata.get("base_branch"),
            title=f"Unsafe guard {index}",
            allowed_paths=[metadata.get("path", "forgecruise/core.py")],
            goal="Add a guardrail",
            in_scope=["Lint check"],
            acceptance_criteria=["Lint fails on violation"],
        )
        for index, metadata in enumerate(unsafe_metadata)
    ]
    rogue_curator = _StaticCurator(
        LessonMaintenanceDecision(
            summary="Propose graduation guardrail",
            graduation_spec_proposals=[
                *unsafe_proposals,
                SpecProposal(
                    kind=SpecKind.FIX,
                    slug="add-ruff-guardrail",
                    title=f"Enforce core check ({sentinel_cue} {sentinel_guidance.lower()})",
                    allowed_paths=["forgecruise/core.py"],
                    goal=f"Add a lint rule without leaking {sentinel_guidance} {short_cue}",
                    in_scope=[f"Add lint check avoiding {sentinel_counter}"],
                    out_of_scope=[f"Do not touch {cand_guidance}"],
                    acceptance_criteria=["Lint fails on violation"],
                    rationale=f"Graduating invariant {sentinel_guidance} / {sentinel_cue}",
                ),
            ],
        )
    )
    garden_res = garden_lessons_and_materialize(
        ctx,
        garden_brief,
        rogue_curator,
        watch_branch="main",
        force_garden=True,
        dry_run=False,
    )
    assert [item.title for item in garden_res.rejected] == [p.title for p in unsafe_proposals]
    assert all("lesson text" in item.reason for item in garden_res.rejected)
    assert len(garden_res.created_spec_ids) == 1
    grad_spec = spec_store.get_spec(garden_res.created_spec_ids[0])
    assert grad_spec.slug == "add-ruff-guardrail"
    assert sentinel_guidance.lower() not in grad_spec.title
    grad_raw = spec_store._canonical_spec_file_for(grad_spec).read_text(encoding="utf-8")
    all_sentinels = (sentinel_cue, sentinel_guidance, sentinel_counter, cand_guidance, short_cue)
    for sentinel in all_sentinels:
        assert sentinel not in grad_spec.title
        assert sentinel not in grad_spec.body_markdown
        assert sentinel not in grad_raw

    replacements = LessonMaintenanceDecision(
        summary="Refine overlapping checks",
        edit_proposals=[
            LessonEditProposal(
                target_lesson_id="LES-001",
                title=sentinel_guidance,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/**"],
                cue="Changing core",
                guidance="Check the core module.",
            )
        ],
        merge_proposals=[
            LessonMergeProposal(
                source_lesson_ids=["LES-001", "LES-002"],
                title="Consolidate checks",
                applies_to_kinds=[SpecKind.FIX],
                path_globs=[f"tests/{cand_guidance}/*"],
                cue="Changing tests",
                guidance="Check the tests.",
            )
        ],
    )
    rejected = garden_lessons_and_materialize(
        ctx, garden_brief, _StaticCurator(replacements), watch_branch="main", force_garden=True
    )
    assert not rejected.created_lesson_ids
    assert len(rejected.rejected) == 2
    assert all("lesson text" in item.reason for item in rejected.rejected)

    # 2. Build 0-Lessons HarnessEvaluationBrief & evaluator prompt AFTER gardening
    eval_brief = build_harness_evaluation_brief(
        ctx,
        engine_repo=repo,
        watch_branch="main",
        daemon_status={"alive": False, "state": "stopped"},
    )
    eval_brief_json = json.dumps(eval_brief.model_dump(mode="json"))
    eval_prompt = build_evaluator_prompt(eval_brief)
    assert any(item.slug == grad_spec.slug for item in eval_brief.active_specs)
    for sentinel in all_sentinels:
        assert sentinel not in eval_brief_json
        assert sentinel not in eval_prompt

    # 3. Verify ReviewRequest + rendered review prompt + review timeline step stay 0-Lessons
    review_req = ReviewRequest(
        run_id="run-grad-1",
        spec=grad_spec,
        worktree_path=str(repo),
        base_sha=base_sha,
        head_sha=base_sha,
        diff_text="diff --git a/forgecruise/core.py b/forgecruise/core.py\n+VALUE = 2\n",
        round_num=0,
    )
    review_prompt = build_review_prompt(review_req)
    review_req_json = json.dumps(review_req.model_dump(mode="json"))
    for metadata in unsafe_metadata:
        for value in metadata.values():
            assert all(
                value not in text
                for text in (grad_raw, eval_brief_json, eval_prompt, review_req_json, review_prompt)
            )
    for sentinel in all_sentinels:
        assert sentinel not in review_req_json
        assert sentinel not in review_prompt

    # 4. Verify review timeline step recorded `lessons_injected == []` and diagnostics work cleanly
    ro = open_readonly_runtime_store(ctx.runtime_db)
    assert ro.store is not None
    try:
        steps = ro.store.list_all_steps()
        review_steps = [s for s in steps if s.kind == StepKind.REVIEW]
        assert review_steps and all(s.lessons_injected == [] for s in review_steps)
        snap = query_project_harness_snapshot(ctx, specs=[spec, grad_spec], store=ro.store)
        assert len(snap.lesson_health) == 2
    finally:
        ro.store.close()


@pytest.mark.parametrize(
    ("cue", "guidance", "counterexample", "slug", "target_branch", "base_branch"),
    [
        (
            "修改 feat 分支配置时必须检查",
            "在 main 分支合并前运行完整测试",
            "a = []",
            "add-ruff-guardrail",
            "feat/add-ruff-guardrail",
            "main",
        ),
        (
            "在 release 分支合入前必须检查",
            "在 master 分支合并前运行完整测试",
            "编写 pytest 用例时必须隔离临时目录",
            "add-pytest-guardrail",
            "release/v1.0",
            "master",
        ),
        (
            "修改 boundary_policy 配置时必须先评审",
            "在 release 分支合入前必须检查",
            "在 master 分支合并前运行完整测试",
            "harden-boundary-policy",
            "feat/checks",
            "release/v1.0",
        ),
    ],
)
def test_graduation_ignores_short_slug_fragments_but_rejects_literal_lesson_text(
    tmp_path: Path,
    cue: str,
    guidance: str,
    counterexample: str,
    slug: str,
    target_branch: str,
    base_branch: str,
) -> None:
    repo, _, _ = _init_git_repo_with_remote(tmp_path)
    ctx = _make_context(tmp_path, target_repo=repo)
    lesson = Lesson(
        id="LES-001",
        title="Branch checks",
        status=LessonStatus.ACTIVE,
        cue=cue,
        guidance=guidance,
        counterexample=counterexample,
    )
    FilesystemLessonStore(ctx.lessons_dir).save_lesson(lesson)
    clean = SpecProposal(
        slug=slug,
        target_branch=target_branch,
        base_branch=base_branch,
        title="Enforce lint checks",
        allowed_paths=["forgecruise/core.py"],
        goal="Add a deterministic guardrail",
        in_scope=["Lint check"],
        acceptance_criteria=["Lint fails on violation"],
    )
    unsafe = clean.model_copy(update={"slug": lesson.counterexample, "title": "Literal echo"})
    decision = LessonMaintenanceDecision(
        summary="Propose lint checks", graduation_spec_proposals=[unsafe, clean]
    )
    result = garden_lessons_and_materialize(
        ctx,
        build_lesson_garden_brief(ctx),
        _StaticCurator(decision),
        watch_branch="main",
        force_garden=True,
    )
    assert [item.title for item in result.rejected] == [unsafe.title]
    assert "lesson text" in result.rejected[0].reason
    (spec_id,) = result.created_spec_ids
    spec = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root).get_spec(spec_id)
    assert spec.slug == clean.slug
    assert spec.target_branch == clean.target_branch
    assert spec.base_branch == clean.base_branch
    assert spec.status == SpecStatus.REVIEW_REQUIRED


# ======================================================================
# 2. Strict Zero-Mutation `--dry-run` Filesystem Snapshot Test
# ======================================================================


def test_garden_dry_run_zero_mutation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Existing active rule",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/**"],
            cue="Cue",
            guidance="Guidance",
        )
    )
    with RuntimeStore(ctx.runtime_db) as store:
        for i in range(6):
            _insert_run(store, run_id=f"run-{i}", spec_id=f"FIX-00{i + 1}", phase=RunPhase.MERGED)

    before_ws = _snapshot_tree(ctx.workspace_root)
    before_repo = _snapshot_tree(repo)

    # A) Direct invocation via module with fake evaluator + curator in --dry-run
    loop_mod = _load_loop_script_module()
    fake_eval = _StaticEvaluator(EvaluationDecision(summary="Eval dry run"))
    fake_curator = _StaticCurator(
        LessonMaintenanceDecision(
            summary="Garden dry run",
            edit_proposals=[
                LessonEditProposal(
                    target_lesson_id="LES-001",
                    title="Refined rule",
                    applies_to_kinds=[SpecKind.FIX],
                    path_globs=["forgecruise/core.py"],
                    cue="Narrower cue",
                    guidance="Actionable refined guidance",
                )
            ],
            deprecate_recommendations=[
                LessonDeprecateRecommendation(lesson_id="LES-001", rationale="Test advisory")
            ],
            graduation_spec_proposals=[
                SpecProposal(
                    kind=SpecKind.FIX,
                    slug="dry-run-grad",
                    title="Dry run graduation",
                    allowed_paths=["forgecruise/core.py"],
                    goal="Goal",
                    in_scope=["In scope"],
                    acceptance_criteria=["Pass"],
                )
            ],
        )
    )
    rc = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--garden-lessons",
            "--force-garden",
            "--dry-run",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=fake_eval,
        curator=fake_curator,
    )
    assert rc == 0
    out_a = json.loads(capsys.readouterr().out)
    assert out_a["ok"] is True
    assert out_a["dry_run"] is True
    gardens = out_a["cycles"][0]["gardens"]
    assert len(gardens) == 1
    assert gardens[0]["gardened"] is True
    assert gardens[0]["dry_run"] is True
    assert gardens[0]["created_lesson_ids"] == []
    assert gardens[0]["created_spec_ids"] == []
    assert len(gardens[0]["planned_lessons"]) == 1
    assert len(gardens[0]["planned_specs"]) == 1
    assert gardens[0]["report_path"] is None

    assert _snapshot_tree(ctx.workspace_root) == before_ws
    assert _snapshot_tree(repo) == before_repo

    # B) Real subprocess CLI invocation with --garden-lessons --dry-run (zero runner invocation)
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "self_evolve_loop.py"),
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--min-merges-for-eval",
            "999999",
            "--garden-lessons",
            "--force-garden",
            "--dry-run",
            "--no-auto-restart",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out_b = json.loads(proc.stdout)
    assert out_b["ok"] is True
    assert out_b["cycles"][0]["gardens"][0]["gardened"] is False
    assert out_b["cycles"][0]["gardens"][0]["skipped"] is True
    assert out_b["cycles"][0]["gardens"][0]["skip_reason"] == "dry_run_curator_disabled"
    assert out_b["cycles"][0]["gardens"][0]["decision"] is None
    assert _snapshot_tree(ctx.workspace_root) == before_ws
    assert _snapshot_tree(repo) == before_repo


# ======================================================================
# 3. Shared proposal_writer: Quota, Candidate-Only, DAG, Symlinks
# ======================================================================


def test_proposal_writer_locked_quota_candidate_only_dag_and_symlinks(tmp_path: Path) -> None:
    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    active_1 = lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Original active lesson",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py"],
            cue="Editing core.py",
            guidance="Keep core.py pure.",
        )
    )
    active_yaml_before = (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8")

    # Symlink trap at LES-002.yaml -> must refuse to overwrite symlink and reject safely
    outside_target = tmp_path / "outside.yaml"
    outside_target.write_text("do-not-touch\n", encoding="utf-8")
    os.symlink(outside_target, ctx.lessons_dir / "LES-002.yaml")

    # next_lesson_id scans *.yaml filenames including LES-002.yaml, so next ID is LES-003.
    # CandidateLessonDraft with proposed_replaces=[LES-001] is a refined edit (not rejected as dup).
    res_lessons = materialize_candidate_lessons(
        ctx,
        [
            CandidateLessonDraft(
                title="Original active lesson",  # Same title as target being replaced!
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/core.py"],
                cue="Editing core.py",
                guidance="Keep core.py pure AND validate inputs before returning.",
                proposed_replaces=["LES-001"],
                priority=LessonPriority.CORE,
                target_categories=["correctness"],
                target_cluster_keys=["review:correctness"],
            ),
            # No-op replacement identical to LES-001 -> rejected
            CandidateLessonDraft(
                title=active_1.title,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/core.py"],
                cue=active_1.cue,
                guidance=active_1.guidance,
                proposed_replaces=["LES-001"],
            ),
            # Quota clamping (max_new_lessons=2)
            LessonProposal(
                title="Second new lesson",
                applies_to_kinds=[SpecKind.FEAT],
                path_globs=["forgecruise/api.py"],
                cue="Editing api.py",
                guidance="Keep endpoints GET-only.",
            ),
            LessonProposal(
                title="Third lesson clamped by quota",
                applies_to_kinds=[SpecKind.FEAT],
                path_globs=["forgecruise/**"],
                cue="Other cue",
                guidance="Other guidance",
            ),
        ],
        max_new_lessons=2,
        dry_run=False,
    )
    assert res_lessons.created_lesson_ids == ["LES-003", "LES-004"]
    assert len(res_lessons.rejected) == 2
    assert "No-op" in res_lessons.rejected[0].reason
    assert "Exceeded" in res_lessons.rejected[1].reason

    # Existing active LES-001 YAML MUST remain byte-for-byte unchanged!
    assert (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8") == active_yaml_before
    assert outside_target.read_text(encoding="utf-8") == "do-not-touch\n"

    les_3 = lesson_store.get_lesson("LES-003")
    assert les_3.status == LessonStatus.CANDIDATE
    assert les_3.proposed_replaces == ["LES-001"]
    assert les_3.priority == LessonPriority.CORE
    assert les_3.target_categories == ["correctness"]

    # Specs: staged DAG validation including earlier batch entry + quota clamping
    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    spec_store.save_spec(
        SpecContract(
            id="FIX-001",
            slug="existing-pending",
            title="Existing pending spec",
            kind=SpecKind.FIX,
            status=SpecStatus.REVIEW_REQUIRED,
            target_branch="main",
            spec_review=True,
            spec_approved=False,
            allowed_paths=["forgecruise/api.py"],
            body_markdown="## Goal\nPending.\n",
        )
    )

    res_specs = materialize_review_required_specs(
        ctx,
        [
            # 1. Valid -> becomes FIX-002
            SpecProposal(
                kind=SpecKind.FIX,
                slug="batch-parent",
                title="First batch spec",
                allowed_paths=["forgecruise/core.py"],
                goal="First step",
                in_scope=["Core change"],
                acceptance_criteria=["Tests pass"],
            ),
            # 2. Depends on FIX-002 (earlier entry in SAME batch!) -> valid, becomes FIX-003
            SpecProposal(
                kind=SpecKind.FIX,
                slug="batch-child",
                title="Second batch spec depending on first",
                depends_on=["FIX-002"],
                allowed_paths=["forgecruise/core.py"],
                goal="Second step",
                in_scope=["Follow-up"],
                acceptance_criteria=["Tests pass"],
            ),
            # 3. Invalid dependency -> rejected pre-save with zero leftover files
            SpecProposal(
                kind=SpecKind.FIX,
                slug="missing-dep",
                title="Missing dep spec",
                depends_on=["FIX-999"],
                allowed_paths=["forgecruise/core.py"],
                goal="Invalid",
                in_scope=["Bad"],
                acceptance_criteria=["Rejected"],
            ),
            # 4. Clamped by max_pending_proposals=3 (1 existing + 2 new = 3)
            SpecProposal(
                kind=SpecKind.FIX,
                slug="quota-clamped",
                title="Clamped by shared pending quota",
                allowed_paths=["forgecruise/core.py"],
                goal="Overflow",
                in_scope=["Overflow"],
                acceptance_criteria=["Clamped"],
            ),
        ],
        watch_branch="main",
        max_pending_proposals=3,
        max_new_specs=3,
        dry_run=False,
    )
    assert res_specs.created_spec_ids == ["FIX-002", "FIX-003"]
    assert len(res_specs.rejected) == 2
    assert not (ctx.specs_root / "active" / "FIX-004-missing-dep").exists()
    created_s2 = spec_store.get_spec("FIX-002")
    assert created_s2.status == SpecStatus.REVIEW_REQUIRED
    assert created_s2.spec_review is True
    assert created_s2.spec_approved is False

    # Report writer rejects symlinked report directory
    symlink_reports = tmp_path / "sym_reports"
    real_outside = tmp_path / "outside_dir"
    real_outside.mkdir()
    os.symlink(real_outside, symlink_reports)
    with pytest.raises(ValueError, match="symlink"):
        _atomic_write_markdown_report(symlink_reports, filename="r.md", content="hello")


# ======================================================================
# 4. Brief Byte Budget, Omission Counts & Multiline Secret Redaction
# ======================================================================


def test_garden_brief_byte_budget_omission_counts_and_multiline_redaction(tmp_path: Path) -> None:
    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)

    pem_header = "-----BEGIN " + "PRIVATE KEY-----"
    pem_footer = "-----END " + "PRIVATE KEY-----"
    secret_pem = (
        f"{pem_header}\nMIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8=\nSECRET_BODY_LINE\n{pem_footer}"
    )
    secret_token = "ghp_" + "A" * 36

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    for idx in range(1, 6):
        lesson_store.save_lesson(
            Lesson(
                id=f"LES-{idx:03d}",
                title=f"Rule {idx}",
                status=LessonStatus.ACTIVE,
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/**"],
                cue=f"Cue {idx}",
                guidance=f"Guidance {idx} with leaked key:\n{secret_pem}\nand {secret_token}",
                target_categories=["security"],
                target_cluster_keys=["review:security"],
            )
        )

    with RuntimeStore(ctx.runtime_db) as store:
        for i in range(4):
            _insert_run(
                store,
                run_id=f"run-{i}",
                spec_id="FIX-001",
                phase=RunPhase.MERGED,
                lessons_used=["LES-001"],
                steps=[
                    TimelineStep(
                        id=f"c-{i}",
                        run_id=f"run-{i}",
                        seq=1,
                        round_num=0,
                        kind=StepKind.CODING,
                        status=StepStatus.PASSED,
                        summary="coding",
                        lessons_injected=["LES-001"],
                    ),
                    TimelineStep(
                        id=f"r-{i}",
                        run_id=f"run-{i}",
                        seq=2,
                        round_num=0,
                        kind=StepKind.REVIEW,
                        status=StepStatus.FAILED,
                        outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                        summary="blocked",
                    ),
                ],
                findings=[
                    ReviewFinding(
                        id=f"f-{i}",
                        run_id=f"run-{i}",
                        round_num=0,
                        severity=FindingSeverity.BLOCKER,
                        category="security",
                        file_path="forgecruise/core.py",
                        title=f"Leaked key in run {i}",
                        # Place multiline PEM right across the 240-char excerpt boundary!
                        detail=("X" * 200) + "\n" + secret_pem + "\ntrailing detail",
                        disposition=FindingDisposition.ACTIVE,
                    )
                ],
            )

    # Full brief: verify multiline PEM and token redacted BEFORE clipping!
    full_brief = build_lesson_garden_brief(ctx, max_brief_bytes=65536)
    full_json = json.dumps(full_brief.model_dump(mode="json"))
    assert "SECRET_BODY_LINE" not in full_json
    assert secret_token not in full_json
    assert pem_header not in full_json
    assert full_brief.ineffective_finding_excerpts

    # Tight byte budget: verify final UTF-8 JSON size <= cap and whole items omitted with counts!
    tight_cap = 1800
    tight_brief = build_lesson_garden_brief(ctx, max_brief_bytes=tight_cap)
    tight_bytes = len(
        json.dumps(
            tight_brief.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    assert tight_brief.truncated is True
    assert tight_brief.omitted_items_count > 0
    assert tight_bytes <= tight_cap


# ======================================================================
# 5. SubprocessLessonCurator Read-Only Sandbox, Schema & Error Redaction
# ======================================================================


def test_subprocess_lesson_curator_readonly_sandbox_and_error_redaction(tmp_path: Path) -> None:
    # Verify strict OpenAI/Codex JSON schema compiles cleanly for LessonMaintenanceDecision
    schema = build_strict_json_schema(LessonMaintenanceDecision)
    assert schema["additionalProperties"] is False
    assert "edit_proposals" in schema["properties"]
    assert "merge_proposals" in schema["properties"]
    assert "graduation_spec_proposals" in schema["properties"]

    brief = LessonGardenBrief(project_id="demo")
    prompt = build_curator_prompt(brief)
    assert "LessonCurator" in prompt

    captured: dict[str, Any] = {}

    def _fake_codex_runner(
        argv: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        cwd = Path(kwargs["cwd"])
        captured["argv"] = list(argv)
        captured["cwd_mode"] = stat.S_IMODE(cwd.stat().st_mode)
        captured["stdin"] = kwargs.get("input", "")
        decision_json = json.dumps(
            {
                "summary": "All lessons healthy",
                "edit_proposals": [],
                "merge_proposals": [],
                "deprecate_recommendations": [],
                "conflict_notes": [],
                "graduation_spec_proposals": [],
            }
        )
        ndjson = "\n".join(
            [
                json.dumps({"type": "item.completed", "item": {"text": decision_json}}),
                json.dumps({"type": "turn.completed"}),
            ]
        )
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout=ndjson, stderr="")

    caps = RunnerCapabilities(
        runner="codex",
        available=True,
        supports_readonly_review=True,
        review_flags=["--sandbox", "read-only"],
    )
    curator = SubprocessLessonCurator(
        runner_kind="codex",
        binary="codex",
        runner_fn=_fake_codex_runner,
        capabilities=caps,
    )
    decision = curator.curate(brief)
    assert decision.summary == "All lessons healthy"
    assert captured["cwd_mode"] == 0o555
    assert "--sandbox" in captured["argv"]
    assert "read-only" in captured["argv"]
    assert "--output-schema" in captured["argv"]

    # Secret redaction on runner failure & timeout partial output paths (LES-012)
    secret_tok = "ghp_" + "Z" * 36

    def _failing_runner(
        argv: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd=argv,
            timeout=30,
            output=f"partial stdout with {secret_tok}",
            stderr=f"stderr leaking {secret_tok}",
        )

    failing_curator = SubprocessLessonCurator(
        runner_kind="codex",
        binary="codex",
        runner_fn=_failing_runner,
        capabilities=caps,
    )
    with pytest.raises(RunnerTimeoutError) as exc_info:
        failing_curator.curate(brief)
    assert secret_tok not in str(exc_info.value)
    assert secret_tok not in exc_info.value.partial_output

    # Fail closed if Codex binary lacks read-only sandbox capability
    no_ro_caps = RunnerCapabilities(
        runner="codex",
        available=True,
        supports_readonly_review=False,
        review_flags=[],
        error="missing sandbox",
    )
    no_ro_curator = SubprocessLessonCurator(
        runner_kind="codex",
        binary="codex",
        runner_fn=_fake_codex_runner,
        capabilities=no_ro_caps,
    )
    with pytest.raises(RunnerExecutionError, match="read-only"):
        no_ro_curator.curate(brief)

    # Antigravity branch: MUST fail closed when capabilities lack read-only sandbox flags
    agy_invoked = False

    def _agy_runner_fn(
        argv: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal agy_invoked
        agy_invoked = True
        captured["agy_argv"] = list(argv)
        captured["agy_cwd_mode"] = stat.S_IMODE(Path(kwargs["cwd"]).stat().st_mode)
        envelope = {
            "structured_output": {
                "summary": "Antigravity curation ok",
                "edit_proposals": [],
                "merge_proposals": [],
                "deprecate_recommendations": [],
                "conflict_notes": [],
                "graduation_spec_proposals": [],
            }
        }
        return subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=json.dumps(envelope), stderr=""
        )

    agy_no_ro_caps = RunnerCapabilities(
        runner="antigravity",
        available=True,
        supports_readonly_review=False,
        review_flags=[],
        error="missing sandbox",
    )
    agy_blocked = SubprocessLessonCurator(
        runner_kind="antigravity",
        binary="agy",
        runner_fn=_agy_runner_fn,
        capabilities=agy_no_ro_caps,
    )
    with pytest.raises(RunnerExecutionError, match="read-only"):
        agy_blocked.curate(brief)
    assert agy_invoked is False

    # Antigravity branch: MUST use probed review_flags via probe_capabilities_fn
    agy_probed = SubprocessLessonCurator(
        runner_kind="antigravity",
        binary="agy",
        runner_fn=_agy_runner_fn,
        probe_capabilities_fn=lambda: RunnerCapabilities(
            runner="antigravity",
            available=True,
            supports_readonly_review=True,
            review_flags=["--sandbox", "--readonly-probe-flag"],
        ),
    )
    agy_decision = agy_probed.curate(brief)
    assert agy_invoked is True
    assert agy_decision.summary == "Antigravity curation ok"
    assert captured["agy_cwd_mode"] == 0o555
    assert "--sandbox" in captured["agy_argv"]
    assert "--readonly-probe-flag" in captured["agy_argv"]


# ======================================================================
# 6. Independent Bounded garden_state.json & SelfEvolveState Rollback Compat
# ======================================================================


def test_garden_state_size_bound_and_self_evolve_state_rollback_compat(tmp_path: Path) -> None:
    se_dir = tmp_path / "self_evolve"
    se_dir.mkdir(parents=True, exist_ok=True)
    garden_path = se_dir / "garden_state.json"
    se_state_path = se_dir / "state.json"

    # Populate many projects to exceed 32 KiB before compaction
    projects: dict[str, ProjectGardenState] = {}
    for idx in range(250):
        ts = (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=idx)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        projects[f"project-{idx:04d}"] = ProjectGardenState(
            last_gardened_at=ts,
            last_gardened_merged_count=idx,
            last_report_path=f"/reports/garden-project-{idx:04d}-{'a' * 120}.md",
        )

    save_garden_state(garden_path, GardenState(projects=projects), state_dir=se_dir)
    assert garden_path.stat().st_size <= MAX_GARDEN_STATE_BYTES
    loaded = load_garden_state(garden_path)
    # Newest projects retained; oldest evicted
    assert "project-0249" in loaded.projects
    assert "project-0000" not in loaded.projects

    # Symlink rejection on garden_state.json
    sym_path = se_dir / "sym_garden.json"
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    os.symlink(outside, sym_path)
    with pytest.raises(ValueError, match="symlink"):
        load_garden_state(sym_path)

    # Confirm SelfEvolveState (`state.json`, extra="forbid") stays untouched & rejects garden keys
    save_self_evolve_state(se_state_path, SelfEvolveState(), state_dir=se_dir)
    reloaded_se = load_self_evolve_state(se_state_path)
    assert reloaded_se.schema_version == 1
    assert "garden_state" not in reloaded_se.model_dump(mode="json")


# ======================================================================
# 7. Live Self-Evolve Loop Gardening: Cooldown, Merge, --no-auto-propose
# ======================================================================


def test_curator_failure_preserves_evaluator_cooldown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, _ = _init_git_repo_with_remote(tmp_path)
    ctx = _make_context(tmp_path, target_repo=repo)
    with RuntimeStore(ctx.runtime_db) as store:
        _insert_run(store, run_id="run-1", spec_id="FIX-001", phase=RunPhase.MERGED)

    class FailingCurator:
        def curate(self, brief: LessonGardenBrief) -> LessonMaintenanceDecision:
            raise RunnerExecutionError("invalid response ghp_0123456789ABCDEF")

    loop = _load_loop_script_module()
    evaluator = _StaticEvaluator(EvaluationDecision(summary="Eval ok"))
    args = [
        "--workspace-path",
        str(ctx.workspace_root),
        "--engine-repo",
        str(repo),
        "--watch-branch",
        "main",
        "--mode",
        "once",
        "--garden-lessons",
        "--force-garden",
        "--min-merges-for-eval",
        "1",
        "--eval-interval",
        "3600",
        "--no-auto-restart",
        "--no-fetch",
        "--json",
    ]
    assert loop.main(args, evaluator=evaluator, curator=FailingCurator()) == 0
    output = capsys.readouterr()
    assert "ghp_0123456789ABCDEF" not in output.out + output.err
    assert json.loads(output.out)["cycles"][0]["garden_errors"]
    state_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    assert not (state_dir / "garden_state.json").exists()
    assert load_self_evolve_state(state_dir / "state.json").last_merged_count == 1
    assert evaluator.calls == 1

    curator = _StaticCurator(LessonMaintenanceDecision(summary="Garden ok"))
    assert loop.main(args, evaluator=evaluator, curator=curator) == 0
    cycle = json.loads(capsys.readouterr().out)["cycles"][0]
    assert "eval_interval_cooldown" in cycle["evaluations"][0]["skip_reason"]
    assert evaluator.calls == 1
    assert cycle["gardens"][0]["gardened"]


def test_garden_self_evolve_loop_live_cooldown_and_no_auto_propose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Overlap rule A",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py"],
            cue="Cue A",
            guidance="Guidance A",
        )
    )
    lesson_store.save_lesson(
        Lesson(
            id="LES-002",
            title="Overlap rule B",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py"],
            cue="Cue B",
            guidance="Guidance B",
        )
    )
    with RuntimeStore(ctx.runtime_db) as store:
        for i in range(6):
            _insert_run(store, run_id=f"run-{i}", spec_id=f"FIX-00{i + 1}", phase=RunPhase.MERGED)

    loop_mod = _load_loop_script_module()
    fake_eval = _StaticEvaluator(EvaluationDecision(summary="Eval ok"))
    fake_curator = _StaticCurator(
        LessonMaintenanceDecision(
            summary="Merge LES-001 and LES-002; advise deprecating LES-002",
            merge_proposals=[
                LessonMergeProposal(
                    source_lesson_ids=["LES-001", "LES-002"],
                    title="Unified core rule",
                    applies_to_kinds=[SpecKind.FIX],
                    path_globs=["forgecruise/core.py"],
                    cue="Editing core.py",
                    guidance="Consolidated guidance for core.py.",
                )
            ],
            deprecate_recommendations=[
                LessonDeprecateRecommendation(
                    lesson_id="LES-002",
                    rationale="Redundant after merge",
                )
            ],
            conflict_notes=[
                LessonConflictNote(
                    lesson_ids=["LES-001", "LES-002"],
                    analysis="Overlapping directives on core.py",
                )
            ],
        )
    )

    # 1. --no-auto-propose writes advisory report + garden_state.json, but zero candidate lessons
    rc_adv = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--garden-lessons",
            "--no-auto-propose",
            "--no-auto-restart",
            "--no-fetch",
            "--json",
        ],
        evaluator=fake_eval,
        curator=fake_curator,
    )
    assert rc_adv == 0
    out_adv = json.loads(capsys.readouterr().out)
    g_adv = out_adv["cycles"][0]["gardens"][0]
    assert g_adv["gardened"] is True
    assert g_adv["created_lesson_ids"] == []
    assert g_adv["report_path"] is not None
    report_text = Path(g_adv["report_path"]).read_text(encoding="utf-8")
    assert "forgecruise lesson deprecate LES-002" in report_text
    assert "Overlapping directives" in report_text
    # NEVER auto-deprecates!
    assert lesson_store.get_lesson("LES-002").status == LessonStatus.ACTIVE

    se_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    assert (se_dir / "garden_state.json").is_file()
    # SelfEvolveState (`state.json`) stays cleanly loadable
    assert load_self_evolve_state(se_dir / "state.json").schema_version == 1

    # 2. Second run hits independent garden cooldown (skipped without calling curator!)
    calls_before = len(fake_curator.calls)
    rc_skip = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--garden-lessons",
            "--no-auto-restart",
            "--no-fetch",
            "--json",
        ],
        evaluator=fake_eval,
        curator=fake_curator,
    )
    assert rc_skip == 0
    out_skip = json.loads(capsys.readouterr().out)
    g_skip = out_skip["cycles"][0]["gardens"][0]
    assert g_skip["skipped"] is True
    assert "garden_interval_cooldown" in (g_skip["skip_reason"] or "")
    assert len(fake_curator.calls) == calls_before

    # 3. --force-garden with auto-propose creates new candidate LES-003 with proposed_replaces
    rc_live = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--garden-lessons",
            "--force-garden",
            "--no-auto-restart",
            "--no-fetch",
            "--json",
        ],
        evaluator=fake_eval,
        curator=fake_curator,
    )
    assert rc_live == 0
    out_live = json.loads(capsys.readouterr().out)
    g_live = out_live["cycles"][0]["gardens"][0]
    assert g_live["gardened"] is True
    assert g_live["created_lesson_ids"] == ["LES-003"]
    merged_cand = lesson_store.get_lesson("LES-003")
    assert merged_cand.status == LessonStatus.CANDIDATE
    assert merged_cand.proposed_replaces == ["LES-001", "LES-002"]
    assert lesson_store.get_lesson("LES-001").status == LessonStatus.ACTIVE
    assert lesson_store.get_lesson("LES-002").status == LessonStatus.ACTIVE


def test_scrub_lesson_case_and_whitespace() -> None:
    from forgecruise.ops.lesson_curator import scrub_lesson_guidance_text

    assert (
        scrub_lesson_guidance_text("SECRET\n body", ["Secret Body"]) == "[omitted lesson guidance]"
    )


def test_garden_brief_and_loop_audit_against_pinned_watch_ref_over_stale_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """FIX-038: LessonCurator & self_evolve_loop audit lessons against target pinned watch SHA."""
    from forgecruise.models import LessonHealthFlag

    watch_branch = "test/basic_func_v0.0.2"
    repo, bare, base_sha = _init_git_repo_with_remote(tmp_path, branch=watch_branch)
    ctx = _make_context(tmp_path, target_repo=repo)

    # Push a new file to origin/<watch_branch> via an isolated clone and fetch into `repo`
    # WITHOUT advancing `repo`'s working-tree HEAD.
    pusher = tmp_path / "pusher-watch"
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "clone",
            "-b",
            watch_branch,
            str(bare),
            str(pusher),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    _git(pusher, "config", "user.name", "Test Bot")
    _git(pusher, "config", "user.email", "test@example.com")
    (pusher / "forgecruise" / "watch_only.py").write_text("WATCH = 1\n", encoding="utf-8")
    _git(pusher, "add", ".")
    _git(pusher, "commit", "-m", "add watch_only module")
    _git(pusher, "push", "origin", watch_branch)
    _git(repo, "fetch", "origin", watch_branch)

    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert not (repo / "forgecruise" / "watch_only.py").exists()

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Watch module rule",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py", "forgecruise/watch_only.py"],
            cue="Editing watch module",
            guidance="Keep watch module pure.",
        )
    )
    with RuntimeStore(ctx.runtime_db) as store:
        for i in range(6):
            _insert_run(store, run_id=f"run-{i}", spec_id=f"FIX-00{i + 1}", phase=RunPhase.MERGED)

    # 1. Direct build_lesson_garden_brief with watch_branch sees watch_only.py via ls-tree.
    garden_brief = build_lesson_garden_brief(ctx, watch_branch=watch_branch)
    health_by_id = {h.lesson_id: h for h in garden_brief.lesson_health}
    assert health_by_id["LES-001"].matched_files_count == 2
    assert health_by_id["LES-001"].unmatched_globs == []
    assert LessonHealthFlag.GLOB_PARTIAL_MISS not in health_by_id["LES-001"].flags
    assert (health_by_id["LES-001"].churn_commits or 0) >= 2

    # 2. self_evolve_loop.py wires `--watch-branch` through to build_lesson_garden_brief.
    loop_mod = _load_loop_script_module()
    fake_eval = _StaticEvaluator(EvaluationDecision(summary="Eval ok"))
    fake_curator = _StaticCurator(LessonMaintenanceDecision(summary="Garden ok"))
    rc = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            watch_branch,
            "--mode",
            "once",
            "--garden-lessons",
            "--force-garden",
            "--dry-run",
            "--no-auto-restart",
            "--json",
        ],
        evaluator=fake_eval,
        curator=fake_curator,
    )
    assert rc == 0
    _ = json.loads(capsys.readouterr().out)
    assert len(fake_curator.calls) == 1
    loop_health = {h.lesson_id: h for h in fake_curator.calls[0].lesson_health}
    assert loop_health["LES-001"].matched_files_count == 2
    assert loop_health["LES-001"].unmatched_globs == []
    assert LessonHealthFlag.GLOB_PARTIAL_MISS not in loop_health["LES-001"].flags


def test_materialize_review_required_specs_scoped_uses_auto_namespace(tmp_path: Path) -> None:
    """Proposals keep `<KIND>-<NNN>` in sequential and allocate `<KIND>-AUTO-<NNN>` in scoped."""
    repo_seq, _bare_seq, _sha_seq = _init_git_repo_with_remote(tmp_path / "seq", branch="main")
    ctx_seq = _make_context(tmp_path / "seq", target_repo=repo_seq)
    res_seq = materialize_review_required_specs(
        ctx_seq,
        [
            SpecProposal(
                kind=SpecKind.FIX,
                slug="seq-one",
                title="Sequential auto proposal 1",
                allowed_paths=["forgecruise/core.py"],
                goal="First sequential fix",
                in_scope=["Core fix"],
                acceptance_criteria=["Tests pass"],
            ),
            SpecProposal(
                kind=SpecKind.FIX,
                slug="seq-two",
                title="Sequential auto proposal 2",
                allowed_paths=["forgecruise/api.py"],
                goal="Second sequential fix",
                in_scope=["API fix"],
                acceptance_criteria=["Tests pass"],
            ),
        ],
        watch_branch="main",
    )
    assert res_seq.created_spec_ids == ["FIX-001", "FIX-002"]
    assert res_seq.rejected == []

    repo_scoped, _bare_scoped, _sha_scoped = _init_git_repo_with_remote(
        tmp_path / "scoped", branch="main"
    )
    ctx_base = _make_context(tmp_path / "scoped", target_repo=repo_scoped)
    scoped_cfg = ctx_base.config.model_copy(update={"spec_id_strategy": SpecIdStrategy.SCOPED})
    save_config(repo_scoped, scoped_cfg)
    ctx_scoped = WorkspaceContext(
        mode=ctx_base.mode,
        workspace_root=ctx_base.workspace_root,
        control_root=ctx_base.control_root,
        target_repo=ctx_base.target_repo,
        specs_root=ctx_base.specs_root,
        lessons_dir=ctx_base.lessons_dir,
        state_dir=ctx_base.state_dir,
        runtime_db=ctx_base.runtime_db,
        worktrees_dir=ctx_base.worktrees_dir,
        config=scoped_cfg,
        project_id=ctx_base.project_id,
    )

    # Empty repo under scoped strategy allocates <KIND>-AUTO-001 without needing a member scope
    res_scoped_1 = materialize_review_required_specs(
        ctx_scoped,
        [
            SpecProposal(
                kind=SpecKind.FEAT,
                slug="scoped-auto-one",
                title="Scoped auto proposal 1",
                allowed_paths=["forgecruise/core.py"],
                goal="First scoped auto proposal",
                in_scope=["Core change"],
                acceptance_criteria=["Tests pass"],
            ),
        ],
        watch_branch="main",
    )
    assert res_scoped_1.created_spec_ids == ["FEAT-AUTO-001"]
    assert res_scoped_1.rejected == []

    # Subsequent batch increments past existing AUTO IDs while ignoring sequential/member scopes
    spec_store = FilesystemSpecStore(ctx_scoped.specs_root, repo_root=ctx_scoped.control_root)
    spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="member-spec",
        title="Member scoped spec",
        spec_id="FEAT-DS-005",
    )
    res_scoped_2 = materialize_review_required_specs(
        ctx_scoped,
        [
            SpecProposal(
                kind=SpecKind.FEAT,
                slug="scoped-auto-two",
                title="Add API request telemetry counters",
                allowed_paths=["forgecruise/api.py"],
                goal="Emit telemetry counters for API handlers",
                in_scope=["API change"],
                acceptance_criteria=["Tests pass"],
            ),
            SpecProposal(
                kind=SpecKind.FEAT,
                slug="scoped-auto-three",
                title="Wire telemetry exporter retry backoff",
                depends_on=["FEAT-AUTO-002"],
                allowed_paths=["forgecruise/core.py"],
                goal="Add bounded retry backoff for exporter flushes",
                in_scope=["Follow-up change"],
                acceptance_criteria=["Tests pass"],
            ),
        ],
        watch_branch="main",
        default_target_branch="main",
        max_pending_proposals=10,
        max_new_specs=5,
    )
    assert res_scoped_2.created_spec_ids == ["FEAT-AUTO-002", "FEAT-AUTO-003"]
    assert res_scoped_2.rejected == []


def test_fix_042_curator_excerpts_reuse_attributed_health_evidence(tmp_path: Path) -> None:
    """FIX-042: Curator finding excerpts include ONLY eligible attributed recurrence/rebound IDs."""
    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)
    cfg = ctx.config.model_copy(
        update={
            "lesson_policy": ctx.config.lesson_policy.model_copy(
                update={"ineffective_min_injections": 1, "ineffective_recurrence_rate": 0.5}
            )
        }
    )
    save_config(repo, cfg)
    ctx = WorkspaceContext(
        mode=ctx.mode,
        workspace_root=ctx.workspace_root,
        control_root=ctx.control_root,
        target_repo=ctx.target_repo,
        specs_root=ctx.specs_root,
        lessons_dir=ctx.lessons_dir,
        state_dir=ctx.state_dir,
        runtime_db=ctx.runtime_db,
        worktrees_dir=ctx.worktrees_dir,
        config=cfg,
        project_id=ctx.project_id,
    )

    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Core security rule",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py"],
            cue="Editing core.py",
            guidance="Validate inputs.",
            target_categories=["security"],
            created_at="2026-12-01T00:00:00Z",
        )
    )

    with RuntimeStore(ctx.runtime_db) as store:
        # 1. Eligible attributed recurrence on run-real round 0
        _insert_run(
            store,
            run_id="run-real",
            spec_id="FIX-001",
            phase=RunPhase.MERGED,
            lessons_used=["LES-001"],
            steps=[
                TimelineStep(
                    id="st-r-1",
                    run_id="run-real",
                    seq=1,
                    round_num=0,
                    kind=StepKind.CODING,
                    status=StepStatus.PASSED,
                    summary="code",
                    lessons_injected=["LES-001"],
                ),
                TimelineStep(
                    id="st-r-2",
                    run_id="run-real",
                    seq=2,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.FAILED,
                    outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                    summary="blocked",
                ),
            ],
            findings=[
                ReviewFinding(
                    id="f-real",
                    run_id="run-real",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="forgecruise/core.py",
                    title="Real attributed recurrence",
                ),
                # Same-category finding on a DIFFERENT file path must NOT be included!
                ReviewFinding(
                    id="f-wrong-path",
                    run_id="run-real",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="web/src/App.tsx",
                    title="Out-of-scope path finding",
                ),
            ],
        )
        # 2. Unexposed historical run with same category & path must NOT be pulled into excerpts!
        _insert_run(
            store,
            run_id="run-unexposed",
            spec_id="FIX-002",
            phase=RunPhase.MERGED,
            lessons_used=[],
            steps=[
                TimelineStep(
                    id="st-u-1",
                    run_id="run-unexposed",
                    seq=1,
                    round_num=0,
                    kind=StepKind.CODING,
                    status=StepStatus.PASSED,
                    summary="code",
                    lessons_injected=[],
                ),
                TimelineStep(
                    id="st-u-2",
                    run_id="run-unexposed",
                    seq=2,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.FAILED,
                    outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                    summary="blocked",
                ),
            ],
            findings=[
                ReviewFinding(
                    id="f-unexposed",
                    run_id="run-unexposed",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="forgecruise/core.py",
                    title="Historical unexposed finding",
                )
            ],
        )
        # 3. Ambiguous same-round retry (REVIEW r=0 before RECOVERY r=0 injection) must be excluded!
        _insert_run(
            store,
            run_id="run-ambig",
            spec_id="FIX-003",
            phase=RunPhase.MERGED,
            lessons_used=["LES-001"],
            steps=[
                TimelineStep(
                    id="st-a-1",
                    run_id="run-ambig",
                    seq=1,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.FAILED,
                    outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                    summary="pre-review",
                ),
                TimelineStep(
                    id="st-a-2",
                    run_id="run-ambig",
                    seq=2,
                    round_num=0,
                    kind=StepKind.RECOVERY,
                    status=StepStatus.PASSED,
                    summary="cr",
                    lessons_injected=["LES-001"],
                ),
                TimelineStep(
                    id="st-a-3",
                    run_id="run-ambig",
                    seq=3,
                    round_num=0,
                    kind=StepKind.REVIEW,
                    status=StepStatus.FAILED,
                    outcome_code=StepOutcomeCode.REVIEW_BLOCKED.value,
                    summary="post-review",
                ),
            ],
            findings=[
                ReviewFinding(
                    id="f-ambig",
                    run_id="run-ambig",
                    round_num=0,
                    severity=FindingSeverity.BLOCKER,
                    category="security",
                    file_path="forgecruise/core.py",
                    title="Ambiguous round finding",
                )
            ],
        )

    brief = build_lesson_garden_brief(ctx)
    assert [ex.title for ex in brief.ineffective_finding_excerpts] == ["Real attributed recurrence"]
    assert brief.ineffective_finding_excerpts[0].run_id == "run-real"
    assert brief.ineffective_finding_excerpts[0].lesson_ids == ["LES-001"]


def test_fix_042_garden_brief_32k_eviction_drops_churn_only_before_excerpts_and_active_specs() -> (
    None
):
    """FIX-042: Brief eviction drops churn-only health BEFORE paired excerpts and active specs."""
    from forgecruise.models import LessonHealthFlag, LessonHealthSummary
    from forgecruise.ops.harness_brief import ActiveSpecSummary, _json_byte_len
    from forgecruise.ops.lesson_curator import (
        IneffectiveFindingExcerpt,
        _enforce_garden_brief_byte_budget,
    )

    actionable_health = LessonHealthSummary(
        lesson_id="LES-001",
        status=LessonStatus.ACTIVE,
        attribution_mode="anchored",
        evidence_scope="project",
        inject_runs_count=4,
        reviewed_inject_runs_count=4,
        recurrence_runs_count=3,
        recurrence_rate=0.75,
        prompt_bytes=120,
        flags=[LessonHealthFlag.INEFFECTIVE, LessonHealthFlag.HIGH_CODE_CHURN],
    )
    churn_only_health = [
        LessonHealthSummary(
            lesson_id=f"LES-{idx:03d}",
            status=LessonStatus.ACTIVE,
            attribution_mode="anchored",
            evidence_scope="project",
            prompt_bytes=100,
            churn_commits=25,
            flags=[LessonHealthFlag.HIGH_CODE_CHURN],
        )
        for idx in range(2, 18)
    ]
    unflagged_health = [
        LessonHealthSummary(
            lesson_id=f"LES-{idx:03d}",
            status=LessonStatus.ACTIVE,
            attribution_mode="unanchored",
            evidence_scope="project",
            prompt_bytes=90,
            flags=[],
        )
        for idx in range(20, 26)
    ]
    paired_excerpt = IneffectiveFindingExcerpt(
        lesson_ids=["LES-001"],
        run_id="run-1",
        spec_id="FIX-001",
        category="security",
        severity="blocker",
        file_path="forgecruise/core.py",
        title="Paired security finding",
        excerpt="Concrete evidence excerpt for LES-001.",
    )
    active_spec = ActiveSpecSummary(
        id="FIX-099",
        slug="existing-guardrail",
        status=SpecStatus.READY,
        kind=SpecKind.FIX,
        title="Existing guardrail spec",
        target_branch="main",
        allowed_paths=["forgecruise/core.py"],
    )

    full_brief = LessonGardenBrief(
        project_id="demo",
        lesson_health=[actionable_health, *churn_only_health, *unflagged_health],
        ineffective_finding_excerpts=[paired_excerpt],
        active_specs=[active_spec],
    )
    full_size = _json_byte_len(full_brief.model_dump(mode="json"))
    # Set budget so all unflagged + some churn-only health must be evicted,
    # while leaving plenty of room for actionable health, paired excerpt, and active spec.
    target_cap = full_size - 2800
    trimmed = _enforce_garden_brief_byte_budget(full_brief, max_brief_bytes=target_cap)
    trimmed_bytes = _json_byte_len(trimmed.model_dump(mode="json"))

    assert trimmed.truncated is True
    assert trimmed.omitted_items_count > 0
    assert trimmed_bytes <= target_cap
    # Paired excerpt, active spec, and actionable health MUST survive ahead of churn-only health!
    assert len(trimmed.ineffective_finding_excerpts) == 1
    assert trimmed.ineffective_finding_excerpts[0].title == "Paired security finding"
    assert len(trimmed.active_specs) == 1
    assert trimmed.active_specs[0].id == "FIX-099"
    remaining_ids = [h.lesson_id for h in trimmed.lesson_health]
    assert "LES-001" in remaining_ids
    assert len(remaining_ids) < len(full_brief.lesson_health)
    # All unflagged entries must be gone before any churn-only entry, and churn-only reduced.
    assert not any(not h.flags for h in trimmed.lesson_health)


def test_fix_042_standalone_lesson_garden_cli_dry_run_live_force_and_strict_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FIX-042: Standalone `forgecruise lesson garden` CLI (--dry-run, live, --force, --ref)."""
    from forgecruise.cli import harness as cli_harness_mod
    from forgecruise.cli.main import app as cli_app
    from typer.testing import CliRunner

    repo, _bare, base_sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)
    lesson_store = FilesystemLessonStore(ctx.lessons_dir)
    lesson_store.save_lesson(
        Lesson(
            id="LES-001",
            title="Keep core deterministic",
            status=LessonStatus.ACTIVE,
            applies_to_kinds=[SpecKind.FIX],
            path_globs=["forgecruise/core.py"],
            cue="Editing core.py",
            guidance="Keep pure.",
            created_at="2026-12-01T00:00:00Z",
        )
    )
    active_yaml_before = (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8")
    with RuntimeStore(ctx.runtime_db) as store:
        for idx in range(6):
            _insert_run(
                store, run_id=f"run-{idx}", spec_id=f"FIX-00{idx + 1}", phase=RunPhase.MERGED
            )

    curated_calls: list[dict[str, Any]] = []
    decision = LessonMaintenanceDecision(
        summary="Standalone report-only summary",
        edit_proposals=[
            LessonEditProposal(
                target_lesson_id="LES-001",
                title="Refined core rule",
                applies_to_kinds=[SpecKind.FIX],
                path_globs=["forgecruise/core.py"],
                cue="Editing core.py",
                guidance="Validate inputs first.",
            )
        ],
        deprecate_recommendations=[
            LessonDeprecateRecommendation(lesson_id="LES-001", rationale="Superseded advisory")
        ],
        graduation_spec_proposals=[
            SpecProposal(
                kind=SpecKind.FIX,
                slug="grad-core-lint",
                title="Enforce core lint",
                allowed_paths=["forgecruise/core.py"],
                goal="Add deterministic lint check",
                in_scope=["Add lint rule"],
                acceptance_criteria=["Lint catches issue"],
            )
        ],
    )

    class _RecordingCurator:
        def __init__(self, runner_kind: str) -> None:
            self.runner_kind = runner_kind

        def curate(self, brief: LessonGardenBrief) -> LessonMaintenanceDecision:
            curated_calls.append({"runner": self.runner_kind, "project_id": brief.project_id})
            return decision

    monkeypatch.setattr(
        cli_harness_mod,
        "_build_lesson_curator",
        lambda *, runner_kind, model=None, effort=None, timeout_sec=300: _RecordingCurator(
            runner_kind
        ),
    )

    # Prove zero remote `git fetch` commands are ever invoked.
    orig_run = subprocess.run
    orig_popen = subprocess.Popen

    def _forbid_fetch_run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, (list, tuple)) and "fetch" in argv:
            raise AssertionError(f"lesson garden must never run git fetch: {argv}")
        return orig_run(argv, *args, **kwargs)

    def _forbid_fetch_popen(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, (list, tuple)) and "fetch" in argv:
            raise AssertionError(f"lesson garden must never run git fetch: {argv}")
        return orig_popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_fetch_run)
    monkeypatch.setattr(subprocess, "Popen", _forbid_fetch_popen)

    cli_runner = CliRunner()
    before_ws = _snapshot_tree(ctx.workspace_root)

    # 1. --dry-run invokes read-only curator with auto_propose=False and writes ZERO files!
    res_dry = cli_runner.invoke(
        cli_app,
        [
            "lesson",
            "garden",
            "--path",
            str(repo),
            "--dry-run",
            "--ref",
            "HEAD",
            "--runner",
            "codex",
            "--json",
        ],
    )
    assert res_dry.exit_code == 0, res_dry.stdout
    dry_data = json.loads(res_dry.stdout)
    assert dry_data["gardened"] is True
    assert dry_data["skipped"] is False
    assert dry_data["dry_run"] is True
    assert dry_data["auto_propose"] is False
    assert dry_data["pinned_ref"] == base_sha
    assert dry_data["decision"]["summary"] == "Standalone report-only summary"
    assert dry_data["created_lesson_ids"] == []
    assert dry_data["created_spec_ids"] == []
    assert dry_data["planned_lessons"] == []
    assert dry_data["planned_specs"] == []
    assert dry_data["report_path"] is None
    assert len(curated_calls) == 1
    assert _snapshot_tree(ctx.workspace_root) == before_ws

    # 2. Live report-only mode writes ONLY report + garden_state.json (never Lesson/Spec)
    res_live = cli_runner.invoke(
        cli_app,
        [
            "lesson",
            "garden",
            "--path",
            str(repo),
            "--ref",
            base_sha,
            "--runner",
            "antigravity",
            "--json",
        ],
    )
    assert res_live.exit_code == 0, res_live.stdout
    live_data = json.loads(res_live.stdout)
    assert live_data["gardened"] is True
    assert live_data["dry_run"] is False
    assert live_data["auto_propose"] is False
    assert live_data["runner"] == "antigravity"
    assert live_data["created_lesson_ids"] == []
    assert live_data["created_spec_ids"] == []
    assert live_data["report_path"] is not None
    assert Path(live_data["report_path"]).is_file()
    assert (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8") == active_yaml_before
    assert sorted(p.name for p in ctx.lessons_dir.glob("*.yaml")) == ["LES-001.yaml"]
    state_path = state_dir_path(ctx.workspace_root) / "self_evolve" / "garden_state.json"
    saved_state = load_garden_state(state_path)
    proj_key = ctx.project_id or ctx.config.project_name
    assert saved_state.projects[proj_key].last_gardened_merged_count == 6
    assert saved_state.projects[proj_key].last_report_path == live_data["report_path"]

    # 3. Second live call hits coordinated cooldown (skipped, curator NOT called again).
    calls_before_cd = len(curated_calls)
    res_cd = cli_runner.invoke(cli_app, ["lesson", "garden", "--path", str(repo), "--json"])
    assert res_cd.exit_code == 0, res_cd.stdout
    cd_data = json.loads(res_cd.stdout)
    assert cd_data["gardened"] is False
    assert cd_data["skipped"] is True
    assert "garden_interval_cooldown" in (cd_data["skip_reason"] or "")
    assert len(curated_calls) == calls_before_cd

    # 4. --force bypasses cooldown ONLY (still report-only, auto_propose=False, zero YAML mutation).
    res_force = cli_runner.invoke(
        cli_app, ["lesson", "garden", "--path", str(repo), "--force", "--json"]
    )
    assert res_force.exit_code == 0, res_force.stdout
    force_data = json.loads(res_force.stdout)
    assert force_data["gardened"] is True
    assert force_data["auto_propose"] is False
    assert force_data["created_lesson_ids"] == []
    assert force_data["created_spec_ids"] == []
    assert len(curated_calls) == calls_before_cd + 1
    assert (ctx.lessons_dir / "LES-001.yaml").read_text(encoding="utf-8") == active_yaml_before

    # 5. Strict --ref resolution & invalid --runner fail with exit code 2.
    res_bad_ref = cli_runner.invoke(
        cli_app, ["lesson", "garden", "--path", str(repo), "--ref", "nonexistent-ref", "--json"]
    )
    assert res_bad_ref.exit_code == 2
    res_empty_ref = cli_runner.invoke(
        cli_app, ["lesson", "garden", "--path", str(repo), "--ref", "   ", "--json"]
    )
    assert res_empty_ref.exit_code == 2
    for bad_runner in ("orca", "mock"):
        res_bad_runner = cli_runner.invoke(
            cli_app, ["lesson", "garden", "--path", str(repo), "--runner", bad_runner, "--json"]
        )
        assert res_bad_runner.exit_code == 2


def test_fix_042_garden_lock_coordination_between_cli_and_self_evolve_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression for run-256-dispatch-r0-f1: CLI and loop coordinate via garden.lock."""
    from forgecruise.cli import harness as cli_harness_mod
    from forgecruise.cli.main import app as cli_app
    from forgecruise.scheduler import ProcessFileLock
    from typer.testing import CliRunner

    repo, _bare, _sha = _init_git_repo_with_remote(tmp_path, branch="main")
    ctx = _make_context(tmp_path, target_repo=repo)
    proj_key = ctx.project_id or ctx.config.project_name
    with RuntimeStore(ctx.runtime_db) as store:
        for idx in range(6):
            _insert_run(
                store, run_id=f"run-{idx}", spec_id=f"FIX-00{idx + 1}", phase=RunPhase.MERGED
            )

    cli_curator = _StaticCurator(LessonMaintenanceDecision(summary="CLI garden report"))
    monkeypatch.setattr(
        cli_harness_mod,
        "_build_lesson_curator",
        lambda *, runner_kind, model=None, effort=None, timeout_sec=300: cli_curator,
    )

    loop_mod = _load_loop_script_module()
    cli_runner = CliRunner()
    se_dir = state_dir_path(ctx.workspace_root) / "self_evolve"
    garden_lock_path = se_dir / "garden.lock"
    garden_state_path = se_dir / "garden_state.json"

    # 1. When `garden.lock` is held (e.g. by concurrent CLI), self_evolve_loop skips gardening
    #    without invoking its curator or clobbering garden_state.json.
    loop_curator = _StaticCurator(LessonMaintenanceDecision(summary="Loop garden report"))
    with ProcessFileLock(garden_lock_path, mode="lesson_garden", scope="test-lock"):
        rc_contended = loop_mod.main(
            [
                "--workspace-path",
                str(ctx.workspace_root),
                "--engine-repo",
                str(repo),
                "--watch-branch",
                "main",
                "--mode",
                "once",
                "--garden-lessons",
                "--force-garden",
                "--no-auto-restart",
                "--no-fetch",
                "--json",
            ],
            evaluator=_StaticEvaluator(EvaluationDecision(summary="Eval ok")),
            curator=loop_curator,
        )
    assert rc_contended == 0
    out_contended = json.loads(capsys.readouterr().out)
    g_contended = out_contended["cycles"][0]["gardens"][0]
    assert g_contended["gardened"] is False
    assert g_contended["skipped"] is True
    assert "garden_lock_contended" in (g_contended["skip_reason"] or "")
    assert len(loop_curator.calls) == 0
    assert not garden_state_path.exists()

    # 2. Mid-evaluation CLI run: `forgecruise lesson garden` runs DURING self_evolve_loop's
    #    evaluation phase (proving garden.lock is NOT held during evaluation), then
    #    self_evolve_loop reloads fresh garden_state.json under garden.lock, respects cooldown,
    #    does NOT duplicate curation, and preserves the CLI's recorded report path.
    cli_report_holder: dict[str, str] = {}

    class _ConcurrentCliEvaluator:
        def evaluate(self, _brief: Any) -> EvaluationDecision:
            cli_res = cli_runner.invoke(
                cli_app, ["lesson", "garden", "--path", str(repo), "--json"]
            )
            assert cli_res.exit_code == 0, cli_res.stdout
            cli_data = json.loads(cli_res.stdout)
            assert cli_data["gardened"] is True
            assert cli_data["report_path"] is not None
            cli_report_holder["path"] = cli_data["report_path"]
            return EvaluationDecision(summary="Eval with concurrent CLI garden")

    rc_reload = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--force-eval",
            "--garden-lessons",
            "--no-auto-restart",
            "--no-fetch",
            "--json",
        ],
        evaluator=_ConcurrentCliEvaluator(),
        curator=loop_curator,
    )
    assert rc_reload == 0
    out_reload = json.loads(capsys.readouterr().out)
    g_reload = out_reload["cycles"][0]["gardens"][0]
    assert g_reload["gardened"] is False
    assert g_reload["skipped"] is True
    assert "garden_interval_cooldown" in (g_reload["skip_reason"] or "")
    assert len(loop_curator.calls) == 0
    assert len(cli_curator.calls) == 1
    persisted = load_garden_state(garden_state_path)
    assert persisted.projects[proj_key].last_report_path == cli_report_holder["path"]

    # 3. Conversely, while self_evolve_loop is inside its live gardening pass holding garden.lock,
    #    concurrent `forgecruise lesson garden` fails cleanly on lock contention with 0 CLI calls.
    cli_calls_before = len(cli_curator.calls)
    nested_cli_exit: list[int] = []

    class _NestedCliCurator:
        def curate(self, _brief: LessonGardenBrief) -> LessonMaintenanceDecision:
            nested = cli_runner.invoke(
                cli_app, ["lesson", "garden", "--path", str(repo), "--force", "--json"]
            )
            nested_cli_exit.append(nested.exit_code)
            return LessonMaintenanceDecision(summary="Loop owns garden.lock")

    rc_loop_owns = loop_mod.main(
        [
            "--workspace-path",
            str(ctx.workspace_root),
            "--engine-repo",
            str(repo),
            "--watch-branch",
            "main",
            "--mode",
            "once",
            "--garden-lessons",
            "--force-garden",
            "--no-auto-restart",
            "--no-fetch",
            "--json",
        ],
        evaluator=_StaticEvaluator(EvaluationDecision(summary="Eval ok")),
        curator=_NestedCliCurator(),
    )
    assert rc_loop_owns == 0
    _ = json.loads(capsys.readouterr().out)
    assert nested_cli_exit == [1]
    assert len(cli_curator.calls) == cli_calls_before


@pytest.mark.parametrize("runner_kind", ["codex", "antigravity"])
def test_les_012_curator_malformed_response_validation_diagnostics_zero_secret_leak(
    runner_kind: str,
) -> None:
    """LES-012: SubprocessLessonCurator emits input-free validation diagnostics with zero leaks."""
    from typing import Literal, cast

    pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
    pem_end = "-----END " + "PRIVATE KEY-----"
    pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"
    pem_secret = f"{pem_begin}\n{pem_body}\n{pem_end}"
    secret_tok = "ghp_" + "CuratorSecretSentinel987654321"
    extra_secret_key = f"extra_{secret_tok}_{pem_secret}"
    nested_extra_key = f"nested_{pem_secret}"

    malformed_payload = {
        # Non-string summary with long prefix + multiline PEM to trigger Pydantic abbreviation.
        "summary": [f"{'s' * 80}{pem_secret}", secret_tok],
        # Untrusted top-level extra key embedding secrets.
        extra_secret_key: secret_tok,
        "edit_proposals": [
            {
                # Custom validator ValueError embeds raw invalid lesson ID in Pydantic msg.
                "target_lesson_id": f"BAD-{secret_tok}",
                "title": "Refine lesson",
                "applies_to_kinds": ["fix"],
                # Custom validator ValueError embeds raw invalid path in Pydantic msg.
                "path_globs": [f"../{pem_secret}"],
                "cue": "cue",
                "guidance": "guidance",
                # Untrusted nested extra key embedding multiline PEM.
                nested_extra_key: "forbidden",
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
    curator = SubprocessLessonCurator(
        runner_kind=cast(Literal["codex", "antigravity"], runner_kind),
        binary="codex" if runner_kind == "codex" else "agy",
        runner_fn=_fake_runner,
        capabilities=caps,
    )
    with pytest.raises(RunnerExecutionError) as exc_info:
        curator.curate(LessonGardenBrief(project_id="demo"))

    err = exc_info.value
    msg = str(err)
    # Suppress raw ValidationError exception chain (both __cause__ and __context__).
    assert err.__cause__ is None
    assert err.__context__ is None
    # Safe schema locations and error types are preserved.
    assert "LessonMaintenanceDecision schema validation" in msg
    assert "summary (string_type)" in msg
    assert "edit_proposals.0.target_lesson_id (value_error)" in msg
    assert "edit_proposals.0.path_globs (value_error)" in msg
    assert "edit_proposals.0.<extra> (extra_forbidden)" in msg
    assert "<extra> (extra_forbidden)" in msg
    # Zero secret fragments or input_value slices leaked anywhere.
    assert "input_value=" not in msg
    for frag in (
        "BEGIN PRIVATE KEY",
        "END PRIVATE KEY",
        pem_body[:16],
        secret_tok,
        "CuratorSecretSentinel",
        "BAD-",
        "../",
    ):
        assert frag not in msg
