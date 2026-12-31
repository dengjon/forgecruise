"""Comprehensive regression tests for REFACTOR-004 engine decomposition & unified MergeQueue."""

from __future__ import annotations

import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from forgecruise import models as fc_models
from forgecruise.config import (
    HandoffMode,
    HostKind,
    MergeFreshnessPolicy,
    ProjectConfig,
    RunnerKind,
    WorkerRole,
    load_config,
    resolve_workspace,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.factory import (
    EngineFactory,
    build_engine,
    build_host,
    build_runner,
    build_sandbox,
)
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.hosts.github import GitHostError
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    CodingRequest,
    CodingResult,
    FindingDelta,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    ReasoningEffort,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepStatus,
    TimelineStep,
    compute_spec_sha,
    utc_now_iso,
)
from forgecruise.runners._protocol import RunnerExecutionError
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox, WorkspaceError

REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _commit_on_branch(repo: Path, branch: str, rel_path: str, content: str, msg: str) -> str:
    cur = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    try:
        _git(repo, "checkout", branch)
        p = repo / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        _git(repo, "add", rel_path)
        _git(repo, "commit", "-m", msg)
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", cur)


def _init_fc_repo(repo: Path, **cfg_updates: Any) -> ProjectConfig:
    cfg = ProjectConfig(
        project_name="demo-app", default_branch="main", default_verify_cmd="pytest -q"
    ).model_copy(update=cfg_updates)
    save_config(repo, cfg)
    FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo).ensure_dirs()
    return cfg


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
    sandbox: Any = None,
    handoff_channel: GitStateChannel | None = None,
    control_plane_syncer: ControlPlaneSyncer | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, GitWorktreeSandbox, LocalGitAdapter]:
    eff_cfg = cfg or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, eff_cfg), repo_root=repo)
    eff_sandbox = sandbox or GitWorktreeSandbox(repo, protected_paths=eff_cfg.protected_paths)
    eff_host = host or LocalGitAdapter(repo, store)
    eff_runner = runner or MockRunner()
    engine = WorkflowEngine(
        repo_root=repo,
        config=eff_cfg,
        spec_store=spec_store,
        store=store,
        sandbox=eff_sandbox,
        runner=eff_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        converge_review_runner=converge_review_runner,
        host=eff_host,
        handoff_channel=handoff_channel,
        control_plane_syncer=control_plane_syncer,
    )
    return engine, spec_store, eff_sandbox, eff_host


# ---------------------------------------------------------------------------
# 1. Structural Invariants & Clean Cut of PullRequestMetadata
# ---------------------------------------------------------------------------


def test_engine_decomposition_structural_invariants() -> None:
    """Monolithic engine.py is gone, 6 core modules are <= 450 LOC, PullRequestMetadata removed."""
    assert not (REPO_ROOT / "forgecruise" / "engine.py").exists()
    core_modules = [
        "planner.py",
        "convergence.py",
        "merge_queue.py",
        "promotion.py",
        "reconciler.py",
        "workflow.py",
    ]
    for name in core_modules:
        mod_path = REPO_ROOT / "forgecruise" / "engine" / name
        assert mod_path.is_file(), f"Missing core module {name}"
        loc = len(mod_path.read_text(encoding="utf-8").splitlines())
        assert loc <= 450, f"{name} exceeded 450 LOC ({loc})"

    assert (REPO_ROOT / "forgecruise" / "factory.py").is_file()
    for removed in (
        "PullRequestMetadata",
        "PR_METADATA_COMMENT_RE",
        "render_pr_metadata_comment",
        "parse_pr_metadata_comment",
    ):
        assert not hasattr(fc_models, removed)

    for py_file in (REPO_ROOT / "forgecruise" / "engine").glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "set_status(" not in text or "REVIEW_REQUIRED" not in text


# ---------------------------------------------------------------------------
# (a) SpecImmutabilityGuard: RunnerExecutionError, deletion, verify_cmd, spec_approved
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tamper_mode",
    ["runner_error", "delete_file", "verify_cmd", "spec_approved", "corrupt_yaml"],
)
def test_spec_immutability_guard_blocks_and_restores_all_tamper_vectors(
    temp_repo: Path, runtime_store: RuntimeStore, tamper_mode: str
) -> None:
    _create_branch(temp_repo, "feat/immut")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"immut-{tamper_mode}",
        title="Guard spec immutability",
        target_branch="feat/immut",
        allowed_paths=["app/"],
        verify_cmd="pytest -q",
    )
    spec_store.mark_ready(spec.id)
    spec_path = spec_store.resolve_spec_path(spec)
    original_raw = spec_path.read_bytes()

    class _TamperingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, worktree_path: Path) -> CodingResult:
            if tamper_mode == "runner_error":
                spec_path.write_text(
                    original_raw.decode("utf-8").replace("pytest -q", "true"), encoding="utf-8"
                )
                raise RunnerExecutionError("simulated crash after tampering")
            if tamper_mode == "delete_file":
                spec_path.unlink()
            elif tamper_mode == "verify_cmd":
                spec_path.write_text(
                    original_raw.decode("utf-8").replace("pytest -q", "true"), encoding="utf-8"
                )
            elif tamper_mode == "spec_approved":
                text = original_raw.decode("utf-8")
                tampered = (
                    text.replace("spec_approved: false", "spec_approved: true")
                    if "spec_approved: false" in text
                    else text.replace(
                        "spec_review: false", "spec_review: false\nspec_approved: true"
                    )
                )
                assert tampered != text
                spec_path.write_text(tampered, encoding="utf-8")
            elif tamper_mode == "corrupt_yaml":
                spec_path.write_text("---\n[broken: yaml\n", encoding="utf-8")
            return CodingResult(summary="tampered", duration_ms=10)

    engine, _, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=_TamperingRunner())
    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert run.had_human_intervention is True
    assert spec_path.exists()
    assert spec_path.read_bytes() == original_raw


# ---------------------------------------------------------------------------
# (b) MergeQueue: live_sha, freshness, cleanup-before-merge, MERGED durability, target push error
# ---------------------------------------------------------------------------


def test_merge_queue_cleans_worktree_before_merge_and_persists_merged_before_archive_failure(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/mq-order")
    cfg = load_config(temp_repo)
    events: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def cleanup_worktree(self, worktree_path: Path) -> None:
            events.append("cleanup_worktree")
            super().cleanup_worktree(worktree_path)

    class _TrackingHost(LocalGitAdapter):
        def merge_pull_request(
            self,
            *,
            pr_number: int,
            target_branch: str,
            commit_title: str,
            merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
        ) -> str:
            events.append("merge_pull_request")
            return super().merge_pull_request(
                pr_number=pr_number,
                target_branch=target_branch,
                commit_title=commit_title,
                merge_strategy=merge_strategy,
            )

    sandbox = _TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _TrackingHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, sandbox=sandbox, host=host
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="mq-order",
        title="Verify cleanup-before-merge and durable MERGED",
        target_branch="feat/mq-order",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # Simulate archive_spec raising AFTER the irreversible merge_pull_request()
    orig_archive = spec_store.archive_spec

    def _boom_archive(spec_id: str, final_status: SpecStatus = SpecStatus.MERGED) -> SpecContract:
        events.append("archive_spec_boom")
        # Merge lock must already be released before best-effort archiving!
        lock = engine.repo_locks.merge_branch(spec.target_branch)
        acquired = lock.acquire(blocking=False)
        assert acquired, "merge_branch lock must be released before archive_spec"
        lock.release()
        raise RuntimeError("transient disk error during archive")

    spec_store.archive_spec = _boom_archive  # type: ignore[method-assign]
    try:
        runs = engine.tick(spec_id=spec.id)
    finally:
        spec_store.archive_spec = orig_archive  # type: ignore[method-assign]

    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert runs[0].merge_sha is not None
    assert events.index("cleanup_worktree") < events.index("merge_pull_request")
    assert events.index("merge_pull_request") < events.index("archive_spec_boom")
    persisted = runtime_store.get_run(runs[0].id)
    assert persisted is not None and persisted.phase == RunPhase.MERGED


def test_merge_queue_blocks_live_sha_drift_on_approve_pr_and_poll_approved_prs(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = load_config(temp_repo)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="live-sha-drift",
        title="Reject unreviewed SHA drift on approve_pr and poll",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    runs = engine.tick(spec_id=spec.id)
    assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    run = runs[0]
    assert run.pr_number is not None

    # Advance the PR branch outside review (commit inside the active worktree)
    assert run.worktree_path is not None
    wt_dir = Path(run.worktree_path)
    (wt_dir / "app" / "unreviewed.py").write_text("X = 1\n", encoding="utf-8")
    _git(wt_dir, "add", "app/unreviewed.py")
    _git(wt_dir, "commit", "-m", "chore: unreviewed manual push")
    new_sha = _git(wt_dir, "rev-parse", "HEAD")
    assert new_sha != run.head_sha
    host.approve_pull_request(pr_number=run.pr_number, approver="alice")

    # poll_approved_prs must NOT merge stale reviewed_sha
    polled = engine.poll_approved_prs(spec_id=spec.id)
    assert polled == []

    # approve_pr must also refuse to merge and pause at CIRCUIT_BREAKER_TRIPPED
    with pytest.raises(ValueError, match="head_sha"):
        engine.approve_pr(spec.id, approver="alice")
    res = runtime_store.get_latest_run_for_spec(spec.id)
    assert res is not None
    assert res.phase == RunPhase.NEEDS_HUMAN
    assert res.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "head_sha" in res.status_reason.lower() or "advanced" in res.status_reason.lower()


def test_merge_queue_fails_visibly_when_local_git_state_target_push_fails(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/push-fail")
    _git(repo, "push", "-u", "origin", "feat/push-fail")

    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE)
    channel = GitStateChannel(repo, single_repo=True)
    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, spec_store, _, _ = _make_engine(repo, store, cfg=cfg, handoff_channel=channel)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="push-fail",
            title="Fail visibly when target push fails",
            target_branch="feat/push-fail",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)

        orig_push = engine.runtime.git_ops.push_branch_to_origin

        def _fail_target_push(cwd: Path, branch_name: str, *, force: bool = False) -> None:
            if branch_name == "feat/push-fail":
                raise WorkspaceError("simulated rejected origin push")
            orig_push(cwd, branch_name, force=force)

        engine.runtime.git_ops.push_branch_to_origin = _fail_target_push  # type: ignore[method-assign]
        runs = engine.tick(spec_id=spec.id)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "simulated rejected origin push" in runs[0].status_reason


def test_merge_queue_prefers_local_target_ref_over_stale_origin_for_local_adapter(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/local-tip")
    _git(repo, "push", "-u", "origin", "feat/local-tip")

    # Advance local refs/heads/feat/local-tip WITHOUT pushing to origin (making origin stale)
    local_tip = _commit_on_branch(
        repo, "feat/local-tip", "app/local_only.py", "V = 1\n", "feat: local commit"
    )
    origin_tip = _git(repo, "rev-parse", "refs/remotes/origin/feat/local-tip")
    assert local_tip != origin_tip

    cfg = _init_fc_repo(repo, merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY)
    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, _, _, _ = _make_engine(repo, store, cfg=cfg)
        resolved = engine.runtime.resolve_target_branch_sha("feat/local-tip")
        assert resolved == local_tip


# ---------------------------------------------------------------------------
# (c) Promotion: historical member isolation (merge & squash) + envelope_spec in review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("promo_strategy", [MergeStrategy.MERGE, MergeStrategy.SQUASH])
def test_second_promotion_excludes_historical_members_and_passes_envelope_spec_to_review(
    temp_repo: Path, runtime_store: RuntimeStore, promo_strategy: MergeStrategy
) -> None:
    _create_branch(temp_repo, "weekly/int")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "default_promotion_merge_strategy": promo_strategy,
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/m1.py": "M1 = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/m2.py": "M2 = 2\n"}),
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    # First wave: FIX-001 -> weekly/int -> PROMO-001 -> main
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-one",
        title="Wave 1 member",
        target_branch="weekly/int",
        allowed_paths=["app/m1.py"],
        authorized_protected_paths=["pyproject.toml"],
    )
    spec_store.mark_ready(s1.id)
    assert engine.tick(spec_id=s1.id)[0].phase == RunPhase.MERGED

    p1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-one",
        title="Promote wave 1",
        target_branch="main",
        promote_from="weekly/int",
        spec_review=False,
    )
    spec_store.mark_ready(p1.id)
    r_p1 = engine.tick(spec_id=p1.id)
    assert r_p1[0].phase == RunPhase.MERGED

    # Second promotion BEFORE any new commits: must NOT be drained (no 0-commit circuit breaker!)
    p2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-two",
        title="Promote wave 2",
        target_branch="main",
        promote_from="weekly/int",
        spec_review=False,
    )
    spec_store.mark_ready(p2.id)
    all_specs = spec_store.list_specs(include_archived=True)
    assert engine._is_promotion_drained(p2, all_specs) is False
    assert engine.tick(spec_id=p2.id) == []

    # Add second wave member FIX-002 with disjoint allowed_paths and NO protected paths
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-two",
        title="Wave 2 member",
        target_branch="weekly/int",
        allowed_paths=["app/m2.py"],
    )
    spec_store.mark_ready(s2.id)
    assert engine.tick(spec_id=s2.id)[0].phase == RunPhase.MERGED

    from forgecruise.workspace import WorkspaceError

    with pytest.raises(WorkspaceError, match="FIX-002"):
        engine.promotion.select_unpromoted_members(
            p2,
            spec_store.list_specs(include_archived=True),
            source_sha=engine.runtime.resolve_target_branch_sha("main"),
        )

    runner.review_calls.clear()
    r_p2 = engine.tick(spec_id=p2.id)
    assert len(r_p2) == 1
    assert r_p2[0].phase == RunPhase.MERGED

    # Holistic discovery review must receive envelope_spec with ONLY FIX-002 paths
    # (no leaked FIX-001 paths!).
    assert [call.review_mode for call in runner.review_calls] == [fc_models.ReviewMode.DISCOVERY]
    for call in runner.review_calls:
        rev_spec = call.spec
        assert "app/m2.py" in rev_spec.allowed_paths
        assert "app/m1.py" not in rev_spec.allowed_paths
        assert "pyproject.toml" not in rev_spec.authorized_protected_paths


@pytest.mark.parametrize("promo_strategy", [MergeStrategy.MERGE, MergeStrategy.SQUASH])
def test_promotion_missing_prior_merged_evidence_fails_closed_defers_and_restores(
    temp_repo: Path,
    tmp_path: Path,
    runtime_store: RuntimeStore,
    promo_strategy: MergeStrategy,
) -> None:
    """Missing/bad local merged proof for prior Promotion fails closed and defers visibly."""
    from forgecruise.engine.promotion import find_missing_prior_promotion_evidence

    _create_branch(temp_repo, "weekly/int")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_branches": [],
            "default_promotion_merge_strategy": promo_strategy,
            "max_concurrent_runs": 2,
        }
    )
    save_config(temp_repo, cfg)
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/m1.py": "M1 = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/m2.py": "M2 = 2\n"}),
            "FIX-003": MockScenario(initial_files={"app/unrelated.py": "U = 3\n"}),
        }
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)

    # Wave 1: FIX-001 -> weekly/int -> PROMOTE-001 -> main (archived as MERGED)
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-one",
        title="Wave 1 member",
        target_branch="weekly/int",
        allowed_paths=["app/m1.py"],
        authorized_protected_paths=["pyproject.toml"],
    )
    spec_store.mark_ready(s1.id)
    assert engine.tick(spec_id=s1.id)[0].phase == RunPhase.MERGED

    p1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-one",
        title="Promote wave 1",
        target_branch="main",
        promote_from="weekly/int",
        spec_review=False,
    )
    spec_store.mark_ready(p1.id)
    p1_run = engine.tick(spec_id=p1.id)[0]
    assert p1_run.phase == RunPhase.MERGED
    assert p1_run.head_sha is not None and p1_run.merge_sha is not None

    # Wave 2: FIX-002 -> weekly/int, PROMOTE-002 ready, plus unrelated FIX-003 -> main
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-two",
        title="Wave 2 member",
        target_branch="weekly/int",
        allowed_paths=["app/m2.py"],
    )
    spec_store.mark_ready(s2.id)
    assert engine.tick(spec_id=s2.id)[0].phase == RunPhase.MERGED

    p2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-two",
        title="Promote wave 2",
        target_branch="main",
        promote_from="weekly/int",
        spec_review=False,
    )
    spec_store.mark_ready(p2.id)
    unrelated = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unrelated-main",
        title="Unrelated main fix",
        target_branch="main",
        allowed_paths=["app/unrelated.py"],
    )
    spec_store.mark_ready(unrelated.id)

    # Fresh DB: archived PROMOTE-001 has no local RunPhase.MERGED row.
    class _CountingHost(LocalGitAdapter):
        def __init__(self, repo: Path, st: RuntimeStore) -> None:
            super().__init__(repo, st)
            self.pr_spec_ids: list[str] = []

        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            self.pr_spec_ids.append(kwargs["spec"].id)
            return super().ensure_pull_request(**kwargs)

    with RuntimeStore(tmp_path / f"fresh-{promo_strategy.value}.db") as fresh_store:
        host = _CountingHost(temp_repo, fresh_store)
        fresh_runner = MockRunner(runner.scenarios)
        fresh_engine, _, _, _ = _make_engine(
            temp_repo, fresh_store, cfg=cfg, runner=fresh_runner, host=host
        )
        all_specs = spec_store.list_specs(include_archived=True)
        main_sha = _git(temp_repo, "rev-parse", "main")

        # 1. Single read-only helper + _prior_promoted_source_heads fail closed with remedy.
        missing_reason = find_missing_prior_promotion_evidence(
            fresh_engine.runtime, "weekly/int", "main", all_specs
        )
        assert missing_reason is not None
        assert p1.id in missing_reason
        assert "weekly/int -> main" in missing_reason
        assert "reconcile" in missing_reason.lower()

        with pytest.raises(WorkspaceError) as exc_info:
            fresh_engine.promotion._prior_promoted_source_heads(
                "weekly/int", "main", all_specs, target_sha=main_sha
            )
        assert p1.id in str(exc_info.value)
        assert "weekly/int -> main" in str(exc_info.value)
        assert "reconcile" in str(exc_info.value).lower()

        # is_promotion_drained keeps pure bool contract (returns False, does not raise).
        assert fresh_engine._is_promotion_drained(p2, all_specs) is False

        # 2. Planner defers PROMOTE-002 visibly without DB run writes or blocking FIX-003.
        plans, deferred = fresh_engine.planner.select_dispatchable_plans(max_slots=4)
        assert [p.spec.id for p in plans] == [unrelated.id]
        assert any(
            sid == p2.id
            and p1.id in reason
            and "weekly/int -> main" in reason
            and "reconcile" in reason.lower()
            for sid, reason in deferred
        )
        assert fresh_store.list_runs() == []
        assert fresh_store.list_events() == []

        # Full tick dispatches unrelated FIX-003 cleanly, skips PROMOTE-002, emits event.
        runs = fresh_engine.tick()
        assert [r.spec_id for r in runs] == [unrelated.id]
        assert runs[0].phase == RunPhase.MERGED
        assert p2.id not in host.pr_spec_ids
        assert fresh_store.list_runs(spec_id=p2.id) == []
        deferred_events = [
            ev
            for ev in fresh_store.list_events()
            if ev.event_type == "scheduler.deferred" and ev.spec_id == p2.id
        ]
        assert len(deferred_events) == 1
        assert p1.id in deferred_events[0].message
        assert "weekly/int -> main" in deferred_events[0].message

        # 3. Direct execution bypassing planning pauses via circuit breaker (pause_cb), zero PR.
        direct_run = fresh_engine.execute_promotion(p2)
        assert direct_run.phase == RunPhase.NEEDS_HUMAN
        assert direct_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert p1.id in direct_run.status_reason
        assert "weekly/int -> main" in direct_run.status_reason
        assert "reconcile" in direct_run.status_reason.lower()
        assert direct_run.pr_number is None
        assert p2.id not in host.pr_spec_ids
        fresh_engine.retry_spec(p2.id)

        # 4. Bad local proof (invalid head_sha and non-ancestor SHAs) still fails closed.
        bad_sha_run = fresh_store.create_run(
            RunRecord(
                id="run-bad-sha",
                spec_id=p1.id,
                phase=RunPhase.MERGED,
                branch_name="weekly/int",
                target_branch="main",
                head_sha="not-a-valid-sha",
                merge_sha=p1_run.merge_sha,
            )
        )
        with pytest.raises(WorkspaceError, match=f"Missing prior Promotion head for {p1.id}"):
            fresh_engine.promotion._prior_promoted_source_heads(
                "weekly/int", "main", all_specs, target_sha=main_sha
            )
        assert fresh_engine._is_promotion_drained(p2, all_specs) is False

        # Replace with syntactically valid 40-hex SHAs that fail ancestry against main.
        _create_branch(temp_repo, "feat/unmerged-side")
        unmerged_sha = _commit_on_branch(
            temp_repo, "feat/unmerged-side", "app/side.py", "SIDE = 1\n", "chore: side"
        )
        fresh_store.update_run(
            bad_sha_run.model_copy(update={"head_sha": unmerged_sha, "merge_sha": unmerged_sha})
        )
        with pytest.raises(WorkspaceError, match=f"Cannot confirm prior Promotion {p1.id}"):
            fresh_engine.promotion._prior_promoted_source_heads(
                "weekly/int", "main", all_specs, target_sha=main_sha
            )
        assert fresh_engine._is_promotion_drained(p2, all_specs) is False

        # 5. Restoration once valid local RunPhase.MERGED evidence for PROMOTE-001 is present.
        fresh_store.update_run(
            bad_sha_run.model_copy(
                update={"head_sha": p1_run.head_sha, "merge_sha": p1_run.merge_sha}
            )
        )
        assert (
            find_missing_prior_promotion_evidence(
                fresh_engine.runtime, "weekly/int", "main", all_specs
            )
            is None
        )
        assert fresh_engine._is_promotion_drained(p2, all_specs) is True

        fresh_runner.review_calls.clear()
        restored_runs = fresh_engine.tick(spec_id=p2.id)
        assert len(restored_runs) == 1
        assert restored_runs[0].phase == RunPhase.MERGED
        assert [call.review_mode for call in fresh_runner.review_calls] == [
            fc_models.ReviewMode.DISCOVERY
        ]
        for call in fresh_runner.review_calls:
            assert "app/m2.py" in call.spec.allowed_paths
            assert "app/m1.py" not in call.spec.allowed_paths
            assert "pyproject.toml" not in call.spec.authorized_protected_paths


# ---------------------------------------------------------------------------
# (d) RunPhase.HANDED_OFF, Phase 1b->1c pickup, verified-PR resume, non-mutating review gate
# ---------------------------------------------------------------------------


def test_dispatch_unmergeable_pr_never_publishes_ready_for_converge(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE, worker_role=WorkerRole.DISPATCH)
    channel = GitStateChannel(repo, single_repo=True)

    with RuntimeStore(runtime_db_path(repo)) as store:

        class _UnmergeableHost(LocalGitAdapter):
            def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
                pr = super().ensure_pull_request(**kwargs)
                return pr.model_copy(update={"mergeable": False})

        host = _UnmergeableHost(repo, store)
        engine, spec_store, _, _ = _make_engine(
            repo, store, cfg=cfg, host=host, handoff_channel=channel
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="conflict-dispatch",
            title="Conflict during dispatch PR sync",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)

        runs = engine.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        env = channel.get_envelope(None, spec.id, pull_first=False)
        assert env is not None
        assert env.state != HandoffState.READY_FOR_CONVERGE
        assert env.state == HandoffState.NEEDS_HUMAN


def test_phase_1b_falls_through_to_phase_1c_ready_for_converge(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/p1c")
    _git(repo, "push", "-u", "origin", "feat/p1c")

    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE, worker_role=WorkerRole.CONVERGE)
    channel = GitStateChannel(repo, single_repo=True)

    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, spec_store, _, host = _make_engine(repo, store, cfg=cfg, handoff_channel=channel)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="p1b-fallthrough",
            title="Phase 1b falls through to 1c ready_for_converge",
            target_branch="feat/p1c",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        branch = f"fc/{spec.id}-{spec.slug}"
        _create_branch(repo, branch, "feat/p1c")
        old_sha = _commit_on_branch(repo, branch, "app/a.py", "A = 1\n", "old commit")
        pr = host.ensure_pull_request(
            spec=spec, branch_name=branch, target_branch="feat/p1c", head_sha=old_sha, body="pr"
        )
        # Prior paused run on old_sha with pr_number set (triggers Phase 1b check)
        store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.NEEDS_HUMAN,
                needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                branch_name=branch,
                target_branch="feat/p1c",
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=old_sha,
            )
        )
        # New commit + READY_FOR_CONVERGE envelope on fc/state
        new_sha = _commit_on_branch(repo, branch, "app/a.py", "A = 2\n", "new commit")
        _git(repo, "push", "-u", "origin", branch)
        channel.publish_envelope(
            HandoffEnvelope(
                project_id=cfg.project_name,
                spec_id=spec.id,
                spec_sha=compute_spec_sha(spec),
                executor_host="laptop-a",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                branch_name=branch,
                pr_number=pr.number,
                pr_url=pr.url,
                head_sha=new_sha,
            )
        )
        pending = engine.inspect_pending_work(worker_role=WorkerRole.CONVERGE)
        assert len(pending) == 1
        assert pending[0]["spec_id"] == spec.id
        assert pending[0]["action"] == "converge"


def test_verified_open_pr_resume_routes_directly_to_converge_without_recoding(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/resume-pr")
    cfg = load_config(temp_repo)
    runner = MockRunner()
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="resume-verified",
        title="Resume verified open PR directly to Converge",
        target_branch="feat/resume-pr",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    branch = f"fc/{spec.id}-{spec.slug}"
    _create_branch(temp_repo, branch, "feat/resume-pr")
    head_sha = _commit_on_branch(temp_repo, branch, "app/ok.py", "OK = True\n", "verified work")
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="feat/resume-pr", head_sha=head_sha, body="ok"
    )
    prior = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            branch_name=branch,
            target_branch="feat/resume-pr",
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=head_sha,
            status_reason="Transient GitHostError during PR polling.",
        )
    )
    now = utc_now_iso()
    for kind in (StepKind.REVIEW, StepKind.VERIFY):
        runtime_store.add_step(
            TimelineStep(
                id=f"step-{kind.value}",
                run_id=prior.id,
                round_num=0,
                kind=kind,
                status=StepStatus.PASSED,
                summary="passed",
                started_at=now,
                finished_at=now,
            )
        )

    engine.retry_spec(spec.id)
    pending = engine.inspect_pending_work()
    assert len(pending) == 1
    assert pending[0]["action"] == "converge"
    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    # Never re-ran initial coding from scratch!
    assert len(runner.coding_calls) == 0


def test_spec_review_gate_projects_in_sqlite_without_dirtying_spec_md_on_disk(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = load_config(temp_repo)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="no-dirty-spec",
        title="Never dirty spec.md for review gate",
        target_branch="main",
        allowed_paths=["app/"],
        spec_review=True,
    )
    spec_path = spec_store.resolve_spec_path(spec)
    # Manually set status: ready with spec_approved: false on disk (like git-pushed spec)
    raw = spec_path.read_text(encoding="utf-8").replace("status: draft", "status: ready")
    spec_path.write_text(raw, encoding="utf-8")
    before_bytes = spec_path.read_bytes()

    selected, _ = engine.select_dispatchable_specs(max_slots=2)
    assert selected == []
    assert spec_path.read_bytes() == before_bytes
    from forgecruise.projections import build_spec_views

    views = build_spec_views(runtime_store, spec_store.list_specs(include_archived=True))
    v = next(item for item in views if item.id == spec.id)
    assert v.status == SpecStatus.REVIEW_REQUIRED
    assert v.active_gate == NeedsHumanGate.SPEC_REVIEW_REQUIRED


@pytest.mark.parametrize("idle", [0, 90])
@pytest.mark.parametrize("kind", [RunnerKind.CODEX, RunnerKind.ANTIGRAVITY])
def test_direct_orca_engine_binds_review_idle_limit(
    temp_repo: Path, runtime_store: RuntimeStore, idle: int, kind: RunnerKind
) -> None:
    from forgecruise.ade.orca import OrcaAgentRunner

    cfg = load_config(temp_repo).model_copy(
        update={"runner": RunnerKind.ORCA, "review_runner": kind, "agent_idle_timeout_sec": idle}
    )
    engine, _, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=OrcaAgentRunner())
    assert engine.review_runner.agent_idle_timeout_sec == idle
    assert engine.converge_review_runner is engine.review_runner

    explicit = build_runner(kind, agent_idle_timeout_sec=55)
    _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=OrcaAgentRunner(), review_runner=explicit
    )
    assert explicit.agent_idle_timeout_sec == 55


@pytest.mark.parametrize(
    "kind", [StepKind.CODING, StepKind.AUTOFIX, StepKind.REVIEW, StepKind.VERIFY]
)
def test_running_step_keeps_distributed_claim_past_two_hours(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch, kind: StepKind
) -> None:
    from forgecruise.engine import _runtime
    from forgecruise.handoff import ClaimConflictError, _is_envelope_expired

    cfg = load_config(temp_repo).model_copy(update={"handoff_mode": HandoffMode.GIT_STATE})
    channel = GitStateChannel(temp_repo, single_repo=True)
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, handoff_channel=channel)
    spec = specs.create_spec(
        kind=SpecKind.FIX,
        slug="long-running",
        title="Long execution",
        target_branch="main",
        allowed_paths=["app/"],
    )
    specs.mark_ready(spec.id)
    claimed = engine.claim_spec_run(spec)
    assert claimed is not None
    run, _ = claimed
    start = datetime.now(UTC) - timedelta(seconds=7100)
    active = HandoffEnvelope(
        project_id=cfg.project_name,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host=cfg.resolved_host_id(),
        branch_name=run.branch_name,
        stage=HandoffStage.DISPATCH,
        state=HandoffState.RUNNING,
        updated_at=start.isoformat(),
    )
    channel.claim_spec(active, execution_id=run.id)
    runtime = engine.runtime
    assert not runtime._renew_active_claim(
        run.model_copy(update={"id": "other-run"}), threading.Event()
    )
    renewed = threading.Event()
    original = runtime._renew_active_claim

    def observe(run: RunRecord, stopped: threading.Event) -> bool:
        ok = original(run, stopped)
        if ok:
            renewed.set()
        return ok

    monkeypatch.setattr(runtime, "_renew_active_claim", observe)
    monkeypatch.setattr(_runtime, "_CLAIM_RENEW_INTERVAL_SEC", 0.1)
    step = runtime.record_step(run.id, 0, kind, StepStatus.RUNNING, "working", finished=False)
    try:
        assert renewed.wait(5)
        current = channel.get_envelope(None, spec.id)
        assert current is not None and current.updated_at != active.updated_at
        later = start + timedelta(seconds=7300)
        assert _is_envelope_expired(active, stale_after_sec=7200, now=later)
        assert not _is_envelope_expired(current, stale_after_sec=7200, now=later)
        with pytest.raises(ClaimConflictError):
            channel.claim_spec(active.model_copy(update={"executor_host": "peer"}))
        with pytest.raises(ClaimConflictError):
            channel.invalidate_envelope_for_conversion(None, spec.id)
    finally:
        runtime.finish_step(step, StepStatus.PASSED, "done")
    assert step.id not in runtime._claim_stops

    # Advisory review runs after verification, without a running timeline step.
    renewed.clear()
    assert renewed.wait(5)
    pending = runtime.record_step(run.id, 1, kind, StepStatus.RUNNING, "sync", finished=False)
    read = channel.get_envelope_with_oid

    def pin(*args: Any, **kwargs: Any) -> Any:
        assert run.id not in runtime._claim_stops
        return read(*args, **kwargs)

    monkeypatch.setattr(channel, "get_envelope_with_oid", pin)
    paused = runtime.pause_path(spec, run, "boundary during PR sync")
    assert paused.phase == RunPhase.NEEDS_HUMAN
    published = channel.get_envelope(None, spec.id)
    assert published is not None and published.state == HandoffState.NEEDS_HUMAN
    runtime.finish_step(pending, StepStatus.FAILED, "paused")


def test_remote_fc_state_active_claim_blocks_path_overlap_conflict(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE)
    channel = GitStateChannel(repo, single_repo=True)

    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, spec_store, _, _ = _make_engine(repo, store, cfg=cfg, handoff_channel=channel)
        s1 = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="remote-a",
            title="Active remote claim",
            target_branch="main",
            allowed_paths=["app/shared.py"],
        )
        s2 = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="remote-b",
            title="Overlapping local candidate",
            target_branch="main",
            allowed_paths=["app/shared.py"],
        )
        spec_store.mark_ready(s1.id)
        spec_store.mark_ready(s2.id)
        channel.publish_envelope(
            HandoffEnvelope(
                project_id=cfg.project_name,
                spec_id=s1.id,
                spec_sha=compute_spec_sha(s1),
                executor_host="other-host",
                stage=HandoffStage.CONVERGE,
                state=HandoffState.CONVERGING,
                branch_name=f"fc/{s1.id}-{s1.slug}",
            )
        )
        selected, deferred = engine.select_dispatchable_specs(max_slots=2)
        assert [s.id for s in selected] == []
        assert any(sid == s2.id and "overlap" in reason.lower() for sid, reason in deferred)


# ---------------------------------------------------------------------------
# (e) depends_on enforcement on Converge, poll_approved_prs, and approve_pr
# ---------------------------------------------------------------------------


def test_depends_on_enforced_across_converge_poll_and_approve_pr(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = load_config(temp_repo)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    dep = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dep-first",
        title="Dependency spec",
        target_branch="main",
        allowed_paths=["app/dep.py"],
    )
    child = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dep-child",
        title="Dependent child spec",
        target_branch="main",
        allowed_paths=["app/child.py"],
        depends_on=[dep.id],
    )
    spec_store.mark_ready(dep.id)
    spec_store.mark_ready(child.id)

    # Set up an awaiting_pr_approval run + approved PR for child while dep is NOT merged
    branch = f"fc/{child.id}-{child.slug}"
    _create_branch(temp_repo, branch, "main")
    sha = _commit_on_branch(temp_repo, branch, "app/child.py", "C = 1\n", "child work")
    pr = host.ensure_pull_request(
        spec=child, branch_name=branch, target_branch="main", head_sha=sha, body="child"
    )
    host.approve_pull_request(pr_number=pr.number, approver="alice")
    runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=child.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=branch,
            target_branch="main",
            pr_number=pr.number,
            pr_url=pr.url,
            head_sha=sha,
        )
    )

    pending_child = runtime_store.get_latest_run_for_spec(child.id)
    assert pending_child is not None
    runtime_store.record_verification(
        pending_child.id,
        engine.runtime.verification_fingerprint(spec_store.get_spec(child.id), sha),
    )
    # Converge pickup, poll_approved_prs, and approve_pr must ALL refuse while dep is unmerged
    assert [p["spec_id"] for p in engine.inspect_pending_work(spec_id=child.id)] == []
    assert engine.poll_approved_prs(spec_id=child.id) == []
    blocked = engine.approve_pr(child.id, approver="alice")
    assert blocked.phase == RunPhase.NEEDS_HUMAN
    assert blocked.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert dep.id in blocked.status_reason

    # Now merge dep -> approve_pr(child) succeeds!
    engine.tick(spec_id=dep.id)
    assert engine.approve_pr(dep.id, approver="alice").phase == RunPhase.MERGED
    merged_child = engine.approve_pr(child.id, approver="alice")
    assert merged_child.phase == RunPhase.MERGED


# ---------------------------------------------------------------------------
# (f) RunReconciler, ConvergenceLoop, WorkflowEngine guards, & EngineFactory
# ---------------------------------------------------------------------------


def test_reconciler_respects_active_lease_handles_pre_pr_phases_and_protects_handoff_state(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE)
    channel = GitStateChannel(repo, single_repo=True)

    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, spec_store, _, host = _make_engine(repo, store, cfg=cfg, handoff_channel=channel)
        s_live = spec_store.create_spec(
            kind=SpecKind.FIX, slug="live", title="Live lease", allowed_paths=["app/"]
        )
        s_pre = spec_store.create_spec(
            kind=SpecKind.FIX, slug="pre-pr", title="Pre-PR crash", allowed_paths=["app/"]
        )
        s_prot = spec_store.create_spec(
            kind=SpecKind.FIX, slug="prot", title="Protected envelope", allowed_paths=["app/"]
        )
        spec_store.mark_ready(s_live.id)
        spec_store.mark_ready(s_pre.id)
        spec_store.mark_ready(s_prot.id)

        future_lease = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        live_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_live.id,
                phase=RunPhase.CODING,
                branch_name="fc/live",
                target_branch="main",
                lease_expires_at=future_lease,
            )
        )
        pre_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_pre.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/pre-pr",
                target_branch="main",
            )
        )
        # Protected READY_FOR_CONVERGE envelope must NOT be overwritten with NEEDS_HUMAN
        b_prot = f"fc/{s_prot.id}-{s_prot.slug}"
        _create_branch(repo, b_prot, "main")
        sha_prot = _commit_on_branch(repo, b_prot, "app/p.py", "P = 1\n", "p")
        pr_prot = host.ensure_pull_request(
            spec=s_prot, branch_name=b_prot, target_branch="main", head_sha=sha_prot, body="p"
        )
        channel.publish_envelope(
            HandoffEnvelope(
                project_id=cfg.project_name,
                spec_id=s_prot.id,
                spec_sha=compute_spec_sha(s_prot),
                executor_host="host-a",
                stage=HandoffStage.HANDOFF,
                state=HandoffState.READY_FOR_CONVERGE,
                branch_name=b_prot,
                pr_number=pr_prot.number,
                head_sha=sha_prot,
            )
        )
        prot_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_prot.id,
                phase=RunPhase.VERIFYING,
                stage=RunStage.CONVERGE,
                branch_name=b_prot,
                target_branch="main",
                pr_number=pr_prot.number,
                head_sha=sha_prot,
            )
        )
        # Deleted spec with externally merged PR must not crash reconciler
        _create_branch(repo, "fc/deleted-spec", "main")
        del_sha = _commit_on_branch(repo, "fc/deleted-spec", "app/d.py", "D = 1\n", "d")
        s_del = spec_store.create_spec(
            kind=SpecKind.FIX, slug="del", title="Deleted spec", allowed_paths=["app/"]
        )
        pr_del = host.ensure_pull_request(
            spec=s_del,
            branch_name="fc/deleted-spec",
            target_branch="main",
            head_sha=del_sha,
            body="d",
        )
        host.merge_pull_request(
            pr_number=pr_del.number,
            target_branch="main",
            commit_title="fix: external merge",
        )
        _git(repo, "push", "origin", "main")
        spec_store.resolve_spec_path(s_del).unlink()
        del_run = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=s_del.id,
                phase=RunPhase.VERIFYING,
                branch_name="fc/deleted-spec",
                target_branch="main",
                pr_number=pr_del.number,
                head_sha=del_sha,
            )
        )

        recovered = engine.reconcile_interrupted_runs()
        rec_ids = {r.id for r in recovered}
        assert live_run.id not in rec_ids
        assert pre_run.id in rec_ids
        assert store.get_run(pre_run.id).phase == RunPhase.ABORTED  # type: ignore[union-attr]
        assert prot_run.id in rec_ids
        assert del_run.id in rec_ids
        assert store.get_run(del_run.id).phase == RunPhase.MERGED  # type: ignore[union-attr]
        env_prot = channel.get_envelope(None, s_prot.id, pull_first=False)
        assert env_prot is not None and env_prot.state == HandoffState.READY_FOR_CONVERGE


def test_convergence_finding_deltas_no_post_verify_commit_model_effort_and_runner_precedence(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/conv-reg")
    cfg = load_config(temp_repo).model_copy(
        update={
            "coding_model": "cfg-coding",
            "review_model": "cfg-review",
            "review_effort": ReasoningEffort.MEDIUM,
        }
    )
    coding_runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/conv.py": "VAL = 1\n"},
                autofix_files_by_round={1: {"app/conv.py": "VAL = 2\n"}},
            )
        }
    )
    review_runner = MockRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/conv.py",
                            line=1,
                            title="Must return 2",
                            detail="Fix value.",
                        )
                    ],
                    1: [],
                }
            )
        }
    )
    converge_runner = MockRunner()

    commit_after_verify: list[bool] = []

    class _OrderCheckSandbox(GitWorktreeSandbox):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.saw_verify = False

        def run_verify(self, worktree_path: Path, verify_cmd: str) -> Any:
            self.saw_verify = True
            return super().run_verify(worktree_path, verify_cmd)

        def commit_all(self, worktree_path: Path, message: str) -> str:
            if self.saw_verify:
                commit_after_verify.append(True)
            return super().commit_all(worktree_path, message)

    sandbox = _OrderCheckSandbox(temp_repo, protected_paths=cfg.protected_paths)
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=coding_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        sandbox=sandbox,
    )
    # review_runner must NEVER be overridden by converge_runner
    assert engine.converge_review_runner is review_runner

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="conv-reg",
        title="Verify deltas, model/effort, and no post-verify commit",
        target_branch="feat/conv-reg",
        allowed_paths=["app/"],
        coding_model="spec-coding-m",
        coding_effort=ReasoningEffort.HIGH,
        review_model="spec-review-m",
        review_effort=ReasoningEffort.LOW,
    )
    spec_store.mark_ready(spec.id)

    profile = engine._resolve_review_profile(stage="dispatch", spec=spec)
    assert "spec-review-m" in profile and "low" in profile

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1 and runs[0].phase == RunPhase.MERGED
    assert commit_after_verify == []

    # Spec overrides propagated into CodingRequest & ReviewRequest
    assert coding_runner.coding_calls[0][0].model == "spec-coding-m"
    assert coding_runner.coding_calls[0][0].effort == ReasoningEffort.HIGH
    assert review_runner.review_calls[0].model == "spec-review-m"
    assert review_runner.review_calls[0].effort == ReasoningEffort.LOW

    # FindingDelta annotated before persistence (round 0 finding marked FIXED after round 1!)
    persisted = runtime_store.list_findings(runs[0].id)
    assert len(persisted) == 1
    assert persisted[0].delta == FindingDelta.FIXED


def test_ci_head_sha_poll_guards_against_stale_checks_and_retry_abort_terminal_guards(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/ci-lag")
    cfg = load_config(temp_repo)

    class _LaggingPrHost(LocalGitAdapter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.get_calls = 0

        def get_pull_request(
            self, *, branch_name: str | None = None, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            self.get_calls += 1
            # Return stale head_sha with FAILED checks on first poll to prove stale CI is ignored
            return pr.model_copy(
                update={
                    "head_sha": "0000000000000000000000000000000000000000",
                    "checks_status": CheckStatus.FAILED,
                    "checks_summary": "stale failure from previous commit",
                }
            )

    host = _LaggingPrHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, host=host)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="ci-lag",
        title="Guard against stale head_sha CI checks",
        target_branch="feat/ci-lag",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # With stale head_sha, must NOT prematurely merge or trip false CI failure; waits at gate
    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

    # retry_spec / abort_spec reject DRAFT, CLOSED, MERGED, and archived specs
    draft = spec_store.create_spec(kind=SpecKind.FIX, slug="draft-only", title="Draft")
    with pytest.raises(ValueError, match="terminal/draft"):
        engine.retry_spec(draft.id)
    with pytest.raises(ValueError, match="terminal/draft"):
        engine.abort_spec(draft.id)


def test_tick_contains_unexpected_worker_exception_and_engine_factory_wires_di(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = load_config(temp_repo).model_copy(
        update={
            "runner": RunnerKind.MOCK,
            "review_runner": RunnerKind.MOCK,
            "converge_runner": RunnerKind.MOCK,
            "review_policy": load_config(temp_repo).review_policy.model_copy(
                update={"skeptic_verifier_runner": RunnerKind.MOCK}
            ),
            "host": HostKind.LOCAL,
            "max_concurrent_verify": 2,
            "max_concurrent_agent_calls": 3,
        }
    )
    save_config(temp_repo, cfg)
    ctx = resolve_workspace(temp_repo, explicit_path=True)
    locks = GitRepoLocks()
    v_sem = threading.Semaphore(2)
    a_sem = threading.Semaphore(3)
    sb = build_sandbox(ctx, repo_locks=locks, verify_semaphore=v_sem)
    assert getattr(sb, "repo_locks", None) is locks
    assert getattr(sb, "verify_semaphore", None) is v_sem
    assert isinstance(build_runner(RunnerKind.MOCK), MockRunner)
    assert isinstance(build_host(ctx, runtime_store, repo_locks=locks), LocalGitAdapter)

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)
    built = build_engine(
        ctx,
        spec_store=spec_store,
        store=runtime_store,
        repo_locks=locks,
        verify_semaphore=v_sem,
        agent_call_semaphore=a_sem,
    )
    assert isinstance(built, WorkflowEngine)
    assert built.repo_locks is locks
    assert built._agent_call_semaphore is a_sem
    assert built.skeptic_verifier_runner is not None
    assert isinstance(EngineFactory().build_engine(ctx, store=runtime_store), WorkflowEngine)

    # Unexpected worker exception inside tick() is caught cleanly (no zombie transient run)
    class _ExplodingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, worktree_path: Path) -> CodingResult:
            raise RuntimeError("unexpected boom in worker")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            raise GitHostError("unexpected")

    boom_engine, _, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=_ExplodingRunner()
    )
    s = spec_store.create_spec(
        kind=SpecKind.FIX, slug="worker-boom", title="Worker crash", allowed_paths=["app/"]
    )
    spec_store.mark_ready(s.id)
    res = boom_engine.tick(spec_id=s.id)
    assert len(res) == 1
    assert res[0].phase == RunPhase.NEEDS_HUMAN
    assert res[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "unexpected boom in worker" in res[0].status_reason
    assert boom_engine.runtime.list_active_runs() == []


# ---------------------------------------------------------------------------
# Auto-Fix Round 1 Regressions (Findings 1–11)
# ---------------------------------------------------------------------------


def test_target_git_ops_remote_fetch_push_preserve_credentials_and_bypass_offline_sandbox(
    tmp_path: Path, git_repo_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: remote fetch/push must not delegate to credential-stripped sandbox._run_git."""
    bare = tmp_path / "bare-net.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo-net")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/net-push")

    cfg = _init_fc_repo(repo)
    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, _, sandbox, _ = _make_engine(repo, store, cfg=cfg)

        sandbox_calls: list[list[str]] = []
        orig_sandbox_git = sandbox._run_git

        def _spy_sandbox_git(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            sandbox_calls.append(list(args))
            return orig_sandbox_git(args, **kwargs)

        monkeypatch.setattr(sandbox, "_run_git", _spy_sandbox_git)
        monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/test-ssh-agent.sock")
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)

        remote_envs: list[dict[str, str]] = []
        orig_subproc_run = subprocess.run

        def _spy_subproc_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and any(tok in cmd for tok in ("fetch", "push")):
                remote_envs.append(dict(kwargs.get("env") or {}))
            return orig_subproc_run(cmd, *args, **kwargs)

        monkeypatch.setattr("forgecruise.engine._git_ops.subprocess.run", _spy_subproc_run)

        engine.runtime.fetch_target_origin()
        engine.runtime.push_target_branch_to_origin(repo, "feat/net-push", force=False)

        assert not any(c and c[0] in {"fetch", "push"} for c in sandbox_calls)
        assert len(remote_envs) == 2
        for env in remote_envs:
            assert env.get("SSH_AUTH_SOCK") == "/tmp/test-ssh-agent.sock"
            assert env.get("GIT_CONFIG_GLOBAL") != "/dev/null"
            assert env.get("GIT_CONFIG_NOSYSTEM") != "1"


def test_stale_cached_plan_never_bypasses_needs_human_or_overrides_worker_role(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Findings 2 & 8: stale WorkPlanner cache must not claim over NEEDS_HUMAN or override role."""
    _create_branch(temp_repo, "feat/cache-guard")
    cfg = _init_fc_repo(temp_repo)
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="cache-guard",
        title="Guard cached plan freshness",
        target_branch="feat/cache-guard",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # 1. Select under DISPATCH -> caches stage=DISPATCH; resolve under CONVERGE must return CONVERGE
    sel, _ = engine.select_dispatchable_specs(max_slots=1, worker_role=WorkerRole.DISPATCH)
    assert [s.id for s in sel] == [spec.id]
    assert (
        engine._resolve_claim_stage(spec, effective_role=WorkerRole.CONVERGE) == RunStage.CONVERGE
    )

    # 2. Simulate paused PR + manual push -> planner caches allow_resumable_needs_human=True
    branch = f"fc/{spec.id}-{spec.slug}"
    _create_branch(temp_repo, branch, base="feat/cache-guard")
    sha1 = _commit_on_branch(temp_repo, branch, "app/a.py", "A = 1\n", "fix: commit 1")
    pr = host.ensure_pull_request(
        spec=spec,
        branch_name=branch,
        target_branch="feat/cache-guard",
        head_sha=sha1,
        body="test",
    )
    run1 = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        stage=RunStage.CONVERGE,
        branch_name=branch,
        target_branch="feat/cache-guard",
        head_sha=sha1,
        pr_number=pr.number,
        pr_url=pr.url,
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
    )
    runtime_store.create_run(run1)
    sha2 = _commit_on_branch(temp_repo, branch, "app/a.py", "A = 2\n", "fix: manual push")
    host.ensure_pull_request(
        spec=spec,
        branch_name=branch,
        target_branch="feat/cache-guard",
        head_sha=sha2,
        body="test",
    )
    sel_resume, _ = engine.select_dispatchable_specs(max_slots=1, worker_role=WorkerRole.CONVERGE)
    assert [s.id for s in sel_resume] == [spec.id]

    # Now a newer run pauses in NEEDS_HUMAN on sha2 without invalidating cache externally
    run2 = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.NEEDS_HUMAN,
        stage=RunStage.CONVERGE,
        branch_name=branch,
        target_branch="feat/cache-guard",
        head_sha=sha2,
        pr_number=pr.number,
        pr_url=pr.url,
        needs_human_gate=NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
    )
    runtime_store.create_run(run2)
    # Claiming without explicit plan must NOT trust stale cached allow_resumable_needs_human=True
    assert engine.claim_spec_run(spec, stage=RunStage.CONVERGE) is None


def test_verified_pr_resume_reachable_for_converge_role_and_respects_profile_mismatch(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Findings 3 & 4: CONVERGE resumes verified PRs and re-runs checks on profile mismatch."""
    _create_branch(temp_repo, "feat/resume-prof")
    cfg = _init_fc_repo(
        temp_repo,
        dispatch_verify_cmd="true",
        converge_verify_cmd="python3 -c 'import sys; sys.exit(0)'",
    )
    review_calls: list[str] = []

    class _TrackingReviewRunner(MockRunner):
        def __init__(self, tag: str) -> None:
            super().__init__()
            self.tag = tag

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_calls.append(self.tag)
            return super().run_review(request)

    dispatch_rev = _TrackingReviewRunner("dispatch")
    converge_rev = _TrackingReviewRunner("converge")
    engine, spec_store, _, host = _make_engine(
        temp_repo, runtime_store, cfg=cfg, review_runner=dispatch_rev
    )
    engine.converge_review_runner = converge_rev
    engine.runtime.converge_review_runner = converge_rev

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="resume-prof",
        title="Resume PR under CONVERGE role",
        target_branch="feat/resume-prof",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    branch = f"fc/{spec.id}-{spec.slug}"
    _create_branch(temp_repo, branch, base="feat/resume-prof")
    sha = _commit_on_branch(temp_repo, branch, "app/mod.py", "X = 1\n", "fix: mod")
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="feat/resume-prof", head_sha=sha, body="body"
    )
    aborted = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=spec.id,
        phase=RunPhase.ABORTED,
        stage=RunStage.DISPATCH,
        branch_name=branch,
        target_branch="feat/resume-prof",
        head_sha=sha,
        pr_number=pr.number,
        pr_url=pr.url,
        autofix_round=0,
    )
    runtime_store.create_run(aborted)
    now = utc_now_iso()
    for kind in (StepKind.REVIEW, StepKind.VERIFY):
        runtime_store.add_step(
            TimelineStep(
                id=f"s-{kind.value}",
                run_id=aborted.id,
                round_num=0,
                kind=kind,
                status=StepStatus.PASSED,
                summary="passed",
                started_at=now,
                finished_at=now,
            )
        )

    pending = engine.inspect_pending_work(worker_role=WorkerRole.CONVERGE)
    assert len(pending) == 1
    assert pending[0]["action"] == "converge"

    runs = engine.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    # Because DISPATCH and CONVERGE profiles differed, converge review runner MUST have executed
    assert "converge" in review_calls


def test_full_stage_separates_dispatch_and_converge_coding_runners_when_models_differ(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Finding 5: run_full_stage must not pass converge_model to dispatch runner."""
    _create_branch(temp_repo, "feat/full-models")
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-model",
        converge_model="converge-model",
        review_runner=RunnerKind.MOCK,
        converge_runner=RunnerKind.MOCK,
    )
    seen_dispatch_models: list[str | None] = []
    seen_converge_models: list[str | None] = []

    class _DispatchCodingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            seen_dispatch_models.append(request.model)
            return super().run_coding(request, active_lessons)

    class _ConvergeCodingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            seen_converge_models.append(request.model)
            return super().run_coding(request, active_lessons)

    rev_runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=_DispatchCodingRunner(),
        review_runner=rev_runner,
        converge_runner=_ConvergeCodingRunner(),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="full-models",
        title="Full stage coding runner alignment",
        target_branch="feat/full-models",
        allowed_paths=["app/"],
    )
    rev_runner.register_scenario(
        spec.id,
        MockScenario(
            findings_by_round={
                0: [MockFindingSpec(severity=FindingSeverity.MAJOR, title="Fix doc")]
            }
        ),
    )
    spec_store.mark_ready(spec.id)
    run = engine.execute_spec(spec)
    assert run.phase == RunPhase.MERGED
    assert seen_dispatch_models
    assert all(m == "dispatch-model" for m in seen_dispatch_models)
    assert all(m == "converge-model" for m in seen_converge_models)


def test_convergence_loop_persists_pr_number_and_url_when_initial_pr_matches_head(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Finding 6: converge_spec persists pr_number/pr_url even when initial_pr matches head_sha."""
    cfg = _init_fc_repo(temp_repo, protected_branches=["main"])
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="persist-pr-meta",
        title="Persist PR metadata on matched head_sha",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    branch = f"fc/{spec.id}-{spec.slug}"
    _create_branch(temp_repo, branch, base="main")
    sha = _commit_on_branch(temp_repo, branch, "app/p.py", "P = 1\n", "fix: p")
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="main", head_sha=sha, body="body"
    )

    # Call converge_spec without pre-populating pr= or handoff=
    paused = engine.converge_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert paused.pr_number == pr.number
    assert paused.pr_url == pr.url

    # approve_pr must succeed cleanly (no ValueError about missing PR)
    merged = engine.approve_pr(spec.id, approver="reviewer")
    assert merged.phase == RunPhase.MERGED


def test_promotion_live_sha_drift_while_awaiting_approval_trips_circuit_breaker(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Finding 7: Promotion Spec live-SHA drift while AWAITING_PR_APPROVAL must not wedge."""
    _create_branch(temp_repo, "feat/promo-drift")
    _commit_on_branch(temp_repo, "feat/promo-drift", "app/p1.py", "P = 1\n", "feat: p1")
    cfg = _init_fc_repo(temp_repo, protected_branches=["main"])
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-drift",
        title="Promote feat/promo-drift",
        target_branch="main",
        promote_from="feat/promo-drift",
        allowed_paths=["app/"],
        spec_review=False,
    )
    spec_store.mark_ready(promo.id)

    paused = engine.execute_promotion(promo)
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert paused.pr_number is not None

    # Advance source branch inside active promotion worktree after review and approve PR on host
    assert paused.worktree_path is not None
    wt = Path(paused.worktree_path)
    (wt / "app" / "p2.py").write_text("P = 2\n", encoding="utf-8")
    _git(wt, "add", "app/p2.py")
    _git(wt, "commit", "-m", "feat: unreviewed")
    host.approve_pull_request(pr_number=paused.pr_number, approver="alice")

    # inspect_pending_work must NOT falsely report action="complete_merge"
    pending = engine.inspect_pending_work(spec_id=promo.id)
    assert not any(item["action"] == "complete_merge" for item in pending)

    # poll_approved_prs must transition to CIRCUIT_BREAKER_TRIPPED (not stay wedged)
    polled = engine.poll_approved_prs(spec_id=promo.id)
    assert len(polled) == 1
    assert polled[0].phase == RunPhase.NEEDS_HUMAN
    assert polled[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_conversion_without_local_history_requires_fresh_approval(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    cfg = _init_fc_repo(temp_repo, protected_branches=["main"])
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spike = specs.create_spec(kind=SpecKind.SPIKE, slug="probe", target_branch="main")
    converted, _ = specs.convert_spec(spike.id, to_kind=SpecKind.FIX)
    spec = specs.get_spec(spike.id)
    run = RunRecord(
        id="run-1",
        spec_id=converted.id,
        branch_name="fc/probe",
        phase=RunPhase.NEEDS_HUMAN,
        target_branch="main",
        head_sha="a" * 40,
        pr_number=8,
    )
    assert spec.spike_converted_at
    converted_at = datetime.fromisoformat(spec.spike_converted_at)
    pr = PullRequestInfo(
        number=8,
        url="local://pr/8",
        branch_name=run.branch_name,
        target_branch="main",
        head_sha=run.head_sha,
        approved=True,
        approval_time_floor=converted_at,
    )
    assert engine.runtime.has_stale_spike_approval(spec, run, pr)
    fresh = pr.model_copy(update={"approval_time_floor": converted_at + timedelta(seconds=1)})
    assert not engine.runtime.has_stale_spike_approval(spec, run, fresh)
    assert engine.runtime.has_stale_spike_approval(
        spec, run, fresh.model_copy(update={"head_sha": "b" * 40})
    )
    payload = {"pr_number": 8, "head_sha": run.head_sha}
    runtime_store.append_event("pr.approved", "Old review", spec_id=spec.id, payload=payload)
    assert engine.runtime.has_stale_spike_approval(spec, run)
    runtime_store.append_event(
        "pr.approved",
        "Fresh review",
        spec_id=spec.id,
        payload={**payload, "converted_from_spike_sha": spec.converted_from_spike_sha},
    )
    assert not engine.runtime.has_stale_spike_approval(spec, run)
    assert engine.runtime.has_stale_spike_approval(
        spec, run, fresh.model_copy(update={"head_sha": "b" * 40})
    )


def test_promotion_rechecks_pending_members_at_approval(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    _create_branch(temp_repo, "feat/staged")
    _commit_on_branch(temp_repo, "feat/staged", "app/new.py", "N = 1\n", "feat: new")
    cfg = _init_fc_repo(temp_repo, protected_branches=["main"])
    engine, specs, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    promo = specs.create_spec(
        kind=SpecKind.FEAT,
        slug="promote",
        target_branch="main",
        promote_from="feat/staged",
        spec_review=False,
        allowed_paths=["app/"],
    )
    specs.mark_ready(promo.id)
    paused = engine.execute_promotion(promo)
    assert paused.pr_number and paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    before = _git(temp_repo, "rev-parse", "main")
    pending = specs.create_spec(kind=SpecKind.FIX, slug="late", target_branch="feat/staged")
    specs.mark_ready(pending.id)
    host.approve_pull_request(pr_number=paused.pr_number, approver="alice")
    engine.poll_approved_prs(spec_id=promo.id)
    assert _git(temp_repo, "rev-parse", "main") == before
    assert runtime_store.get_latest_run_for_spec(promo.id).phase == RunPhase.NEEDS_HUMAN


def test_select_unpromoted_members_excludes_prior_squash_heads_and_prefix_collisions(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Finding 9: fallback subject scan excludes prior_heads after squash & matches exact IDs."""
    _create_branch(temp_repo, "feat/long-lived")
    cfg = _init_fc_repo(temp_repo)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)

    # Historical member FEAT-001 (merged without concrete local merge_sha, e.g. cross-host)
    s1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="old-one",
        title="Old member",
        target_branch="feat/long-lived",
        allowed_paths=["secret_old/"],
        spec_review=False,
    )
    _commit_on_branch(
        temp_repo, "feat/long-lived", "secret_old/x.py", "X = 1\n", f"feat: old ({s1.id})"
    )
    prior_head = _git(temp_repo, "rev-parse", "feat/long-lived")
    spec_store.archive_spec(s1.id)

    # Simulate prior squash-promotion of feat/long-lived -> main (prior_head NOT ancestor of main)
    promo1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-one",
        title="First squash promotion",
        target_branch="main",
        promote_from="feat/long-lived",
        spec_review=False,
    )
    _commit_on_branch(temp_repo, "main", "secret_old/x.py", "X = 1\n", "squash: promo 1")
    runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=promo1.id,
            phase=RunPhase.MERGED,
            stage=RunStage.CONVERGE,
            branch_name="feat/long-lived",
            target_branch="main",
            head_sha=prior_head,
            merge_sha=_git(temp_repo, "rev-parse", "main"),
        )
    )
    spec_store.archive_spec(promo1.id)

    # New member with ID prefix collision (e.g. FEAT-001 vs FEAT-0010)
    prefix_member = SpecContract(
        id=f"{s1.id}0",
        slug="new-ten",
        kind=SpecKind.FEAT,
        title="New member with overlapping prefix",
        status=SpecStatus.MERGED,
        target_branch="feat/long-lived",
        allowed_paths=["app/"],
        archived=True,
    )
    _commit_on_branch(
        temp_repo,
        "feat/long-lived",
        "app/new.py",
        "N = 1\n",
        f"feat: new ({prefix_member.id})",
    )
    promo2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-two",
        title="Second promotion",
        target_branch="main",
        promote_from="feat/long-lived",
        spec_review=False,
    )
    _commit_on_branch(
        temp_repo,
        "feat/long-lived",
        "app/other.py",
        "N = 2\n",
        f"fix: unrelated reference to {s1.id} in release notes",
    )
    all_specs = [*spec_store.list_specs(include_archived=True), prefix_member]
    selected = engine.promotion.select_unpromoted_members(promo2, all_specs)
    assert [m.id for m in selected] == [prefix_member.id]


def test_execute_promotion_syncs_local_target_branch_in_local_git_state_mode(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    """Finding 10: execute_promotion syncs local target_branch in LocalGit + git_state mode."""
    bare = tmp_path / "bare-promo-sync.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo-promo-sync")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/promo-sync")
    _commit_on_branch(repo, "feat/promo-sync", "app/promo.py", "P = 1\n", "feat: promo change")
    _git(repo, "push", "-u", "origin", "feat/promo-sync")

    # Simulate another host advancing origin/main from M0 -> M1 while local refs/heads/main stays M0
    other = tmp_path / "other-host"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.name", "Other Host")
    _git(other, "config", "user.email", "other@example.com")
    (other / "app").mkdir(exist_ok=True)
    (other / "app" / "remote_main.py").write_text("R = 1\n", encoding="utf-8")
    _git(other, "add", "app/remote_main.py")
    _git(other, "commit", "-m", "feat: remote main advance M1")
    _git(other, "push", "origin", "main")
    m1_sha = _git(other, "rev-parse", "HEAD")
    assert _git(repo, "rev-parse", "refs/heads/main") != m1_sha

    cfg = _init_fc_repo(repo, handoff_mode=HandoffMode.GIT_STATE, protected_branches=[])
    channel = GitStateChannel(repo, single_repo=True)
    with RuntimeStore(runtime_db_path(repo)) as store:
        engine, spec_store, _, _ = _make_engine(repo, store, cfg=cfg, handoff_channel=channel)
        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promo-sync",
            title="Promote with remote target advance",
            target_branch="main",
            promote_from="feat/promo-sync",
            allowed_paths=["app/"],
            spec_review=False,
        )
        spec_store.mark_ready(promo.id)
        run = engine.execute_promotion(promo)
        assert run.phase == RunPhase.MERGED, run.status_reason
        # Both local main and origin/main must include M1 and the promoted commit
        local_main = _git(repo, "rev-parse", "refs/heads/main")
        origin_main = _git(bare, "rev-parse", "refs/heads/main")
        assert local_main == origin_main
        assert (
            subprocess.run(
                ["/usr/bin/git", "merge-base", "--is-ancestor", m1_sha, origin_main],
                cwd=bare,
                check=False,
            ).returncode
            == 0
        )


def test_build_host_wires_repo_locks_for_gitlab_and_bitbucket_delegates(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Finding 11: build_host passes repo_locks to GitLabAdapter and BitbucketAdapter delegate."""
    from forgecruise.hosts.bitbucket import BitbucketAdapter
    from forgecruise.hosts.gitlab import GitLabAdapter

    locks = GitRepoLocks()

    cfg_gl = load_config(temp_repo).model_copy(
        update={"host": HostKind.GITLAB, "repo_url": "https://gitlab.example.com/org/repo.git"}
    )
    save_config(temp_repo, cfg_gl)
    ctx_gl = resolve_workspace(temp_repo, explicit_path=True)
    gl_host = build_host(ctx_gl, runtime_store, repo_locks=locks)
    assert isinstance(gl_host, GitLabAdapter)
    assert gl_host.repo_locks is locks

    cfg_bb = load_config(temp_repo).model_copy(
        update={"host": HostKind.BITBUCKET, "repo_url": "https://bitbucket.org/org/repo.git"}
    )
    save_config(temp_repo, cfg_bb)
    ctx_bb = resolve_workspace(temp_repo, explicit_path=True)
    bb_host = build_host(ctx_bb, runtime_store, repo_locks=locks)
    assert isinstance(bb_host, BitbucketAdapter)
    assert bb_host.repo_locks is locks
    assert bb_host.delegate.repo_locks is locks


def test_dispatch_conflict_stays_paused_without_auto_resolve_even_when_enabled(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    """`dispatch`-only mode never invokes conflict resolution or publishes READY_FOR_CONVERGE."""
    bare = tmp_path / "bare-disp-conf.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo-disp-conf")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    cfg = _init_fc_repo(
        repo,
        handoff_mode=HandoffMode.GIT_STATE,
        worker_role=WorkerRole.DISPATCH,
        auto_resolve_conflicts=True,
        max_conflict_resolve_rounds=2,
    )
    channel = GitStateChannel(repo, single_repo=True)
    runner = MockRunner(
        {"FIX-001": MockScenario(initial_files={"app/shared.py": "VAL = 'ours'\n"})}
    )

    with RuntimeStore(runtime_db_path(repo)) as store:

        class _ConflictHost(LocalGitAdapter):
            def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
                pr = super().ensure_pull_request(**kwargs)
                return pr.model_copy(update={"mergeable": False})

        host = _ConflictHost(repo, store)
        engine, spec_store, _, _ = _make_engine(
            repo, store, cfg=cfg, runner=runner, host=host, handoff_channel=channel
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="dispatch-no-autoresolve",
            title="Dispatch pauses on conflict without auto-resolve",
            target_branch="main",
            allowed_paths=["app/shared.py"],
        )
        spec_store.mark_ready(spec.id)

        runs = engine.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.NEEDS_HUMAN
        assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        # Only round 0 initial coding ran; zero conflict-resolution runner calls
        assert len(runner.coding_calls) == 1
        env = channel.get_envelope(None, spec.id, pull_first=False)
        assert env is not None and env.state == HandoffState.NEEDS_HUMAN


def test_stale_head_pr_waits_boundedly_without_misusing_old_mergeable(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Lagging host `pr.head_sha != run.head_sha` waits boundedly and merges once caught up."""
    _create_branch(temp_repo, "feat/stale-head")
    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "default_verify_cmd": "pytest -q"}
    )
    poll_count = 0
    lagging = True

    class _StaleHeadHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            pr = super().ensure_pull_request(**kwargs)
            if lagging:
                # Simulate host API lagging behind newly pushed head_sha with stale mergeable=False
                return pr.model_copy(
                    update={
                        "head_sha": "1" * 40,
                        "mergeable": False,
                        "approved": True,
                        "checks_status": CheckStatus.FAILED,
                    }
                )
            return pr

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            nonlocal poll_count
            poll_count += 1
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if lagging:
                return pr.model_copy(
                    update={
                        "head_sha": "1" * 40,
                        "mergeable": False,
                        "approved": True,
                        "checks_status": CheckStatus.FAILED,
                    }
                )
            return pr

    runner = MockRunner({"FIX-001": MockScenario(initial_files={"app/stale.py": "STALE = True\n"})})
    host = _StaleHeadHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=runner, host=host
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stale-head-wait",
        title="Wait boundedly on lagging PR head_sha",
        target_branch="feat/stale-head",
        allowed_paths=["app/stale.py"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    # Must wait at Gate #4 for head_sha to catch up — NEVER trip Gate #3 conflict or invoke LLM!
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "head_sha" in run.status_reason.lower()
    assert run.pr_approved is False
    assert len(runner.coding_calls) == 1
    assert poll_count >= 1
    # Verify step stayed PASSED and verified_runs recorded the new head_sha (not the stale SHA)
    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    verify_steps = [s for s in detail.steps if s.kind == StepKind.VERIFY]
    assert len(verify_steps) == 1 and verify_steps[0].status == StepStatus.PASSED
    assert runtime_store.verification_matches(
        run.id, engine.runtime.verification_fingerprint(spec, run.head_sha, "converge")
    )
    assert not runtime_store.verification_matches(
        run.id, engine.runtime.verification_fingerprint(spec, "1" * 40, "converge")
    )

    # Once the host PR catches up to run.head_sha with green checks, next tick merges cleanly!
    lagging = False
    follow_up = engine.tick(spec_id=spec.id)
    assert len(follow_up) == 1
    assert follow_up[0].phase == RunPhase.MERGED


def test_planner_awaiting_pr_conflict_probe_fetches_only_when_writable(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`plan_awaiting_or_paused_phase1` fetches origin on writable store, not read-only queries."""
    from unittest.mock import patch

    from forgecruise.models import PullRequestState
    from forgecruise.workspace import MergeTreeProbeResult

    _create_branch(temp_repo, "feat/remote-stale")
    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 2}
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="remote-stale-probe",
        title="Fetch origin when planning conflict on awaiting PR",
        target_branch="feat/remote-stale",
        allowed_paths=["app/service.py"],
    )
    spec_store.mark_ready(spec.id)

    head_sha = subprocess.check_output(
        ["/usr/bin/git", "rev-parse", "HEAD"], cwd=temp_repo, text=True
    ).strip()
    branch = f"fc/{spec.id}-{spec.slug}"
    pr = PullRequestInfo(
        number=42,
        url="https://example.invalid/pr/42",
        branch_name=branch,
        target_branch="feat/remote-stale",
        head_sha=head_sha,
        state=PullRequestState.OPEN,
        approved=False,
        checks_status=CheckStatus.PASSED,
        mergeable=False,
    )
    run = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=branch,
            target_branch="feat/remote-stale",
            pr_number=pr.number,
            head_sha=head_sha,
            base_sha=head_sha,
        )
    )

    fetch_flags: list[bool] = []

    def _fake_probe(
        _rt: Any,
        *,
        target_branch: str,
        head_sha: str,
        fetch: bool = False,
        stop_event: threading.Event | None = None,
        timeout_sec: float | None = None,
    ) -> MergeTreeProbeResult:
        if fetch:
            assert timeout_sec is not None and 0 < timeout_sec <= 5
        fetch_flags.append(fetch)
        return MergeTreeProbeResult(
            status="conflict",
            target_sha="a" * 40,
            head_sha=head_sha,
            conflict_files=("app/service.py",),
        )

    with (
        patch.object(engine.runtime.host, "get_pull_request", return_value=pr),
        patch.object(engine.runtime, "resolve_live_pr_head_sha", return_value=head_sha),
        patch("forgecruise.engine._planner_rules.probe_pinned_conflict", side_effect=_fake_probe),
    ):
        # Writable runtime store -> fetch=True
        plans, _deferred = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
        assert len(plans) == 1
        assert plans[0].action == "converge"
        assert fetch_flags == [True]

        fetch_flags.clear()
        engine.inspect_pending_work(spec_id=spec.id)
        assert fetch_flags == [False]

        # Read-only runtime store -> fetch=False (side-effect-free inspection)
        fetch_flags.clear()
        orig_ro = runtime_store.read_only
        runtime_store.read_only = True
        try:
            ro_items = engine.inspect_pending_work(spec_id=spec.id)
        finally:
            runtime_store.read_only = orig_ro
        assert len(ro_items) == 1
        assert ro_items[0]["action"] == "converge"
        assert fetch_flags == [False]
    assert run.id is not None


def test_planner_non_local_host_lagging_pr_head_and_unpushed_conflict_commit(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Non-LocalGit host ancestor `pr.head_sha` never triggers spurious advance or manual push."""
    from forgecruise.models import PullRequestState
    from forgecruise.ports import GitHostAdapter

    def _git(*args: str) -> str:
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _create_branch(temp_repo, "feat/nonlocal-lag")
    _git("checkout", "feat/nonlocal-lag")
    (temp_repo / "app" / "nl.py").write_text("NL = 0\n", encoding="utf-8")
    _git("add", "app/nl.py")
    _git("commit", "-m", "seed nl")
    branch = "fc/FIX-001-nonlocal-lag"
    _git("checkout", "-b", branch)
    (temp_repo / "app" / "nl.py").write_text("NL = 1\n", encoding="utf-8")
    _git("add", "app/nl.py")
    _git("commit", "-m", "h_old")
    h_old = _git("rev-parse", "HEAD")

    # Simulate external human commit branching from h_old (NOT an ancestor of h_new)
    _git("checkout", "--detach", h_old)
    (temp_repo / "app" / "nl.py").write_text("NL = 77\n", encoding="utf-8")
    _git("add", "app/nl.py")
    _git("commit", "-m", "human push")
    h_human = _git("rev-parse", "HEAD")

    # Simulate target advance + local 2-parent merge commit h_new (parent1 = h_old)
    _git("checkout", "feat/nonlocal-lag")
    (temp_repo / "app" / "other_t.py").write_text("T = 1\n", encoding="utf-8")
    _git("add", "app/other_t.py")
    _git("commit", "-m", "target advance")
    t_sha = _git("rev-parse", "HEAD")
    _git("checkout", branch)
    _git("merge", "--no-ff", "-m", "merge target", t_sha)
    h_new = _git("rev-parse", "HEAD")
    _git("checkout", "main")

    current_pr: list[PullRequestInfo] = []

    class _RemoteHostStub(GitHostAdapter):
        """Non-LocalGitAdapter host so `resolve_live_pr_head_sha` returns `pr.head_sha`."""

        def ensure_pull_request(self, **_kw: Any) -> PullRequestInfo:
            return current_pr[0]

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            return current_pr[0] if current_pr else None

        def post_comment(self, *, pr_number: int, body: str) -> None:
            return None

        def merge_pull_request(self, *, pr_number: int, strategy: Any) -> str:
            return h_new

        def approve_pull_request(self, *, pr_number: int) -> PullRequestInfo:
            return current_pr[0]

        def get_failed_checks_log(
            self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
        ) -> str:
            return ""

    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 2}
    )
    engine, spec_store, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=_RemoteHostStub()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="nonlocal-lag",
        title="Non-LocalGit lagging PR head_sha and unpushed conflict commit",
        target_branch="feat/nonlocal-lag",
        allowed_paths=["app/nl.py"],
    )
    spec_store.mark_ready(spec.id)

    def _make_pr(head_sha: str) -> PullRequestInfo:
        return PullRequestInfo(
            number=77,
            url="https://github.example/pr/77",
            branch_name=branch,
            target_branch="feat/nonlocal-lag",
            head_sha=head_sha,
            state=PullRequestState.OPEN,
            approved=False,
            checks_status=CheckStatus.PASSED,
            mergeable=True,
        )

    # 1. Phase 1a (AWAITING_PR_APPROVAL): remote PR API lags at ancestor `h_old` while
    #    `latest.head_sha == h_new` -> MUST wait cleanly (zero spurious converge plans).
    run1 = runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=branch,
            target_branch="feat/nonlocal-lag",
            pr_number=77,
            head_sha=h_new,
            base_sha=t_sha,
        )
    )
    current_pr[:] = [_make_pr(h_old)]
    plans_lag, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
    assert plans_lag == []

    # Real external human push (`h_human`, NOT an ancestor of `h_new`) DOES trigger converge.
    current_pr[:] = [_make_pr(h_human)]
    plans_ext, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
    assert len(plans_ext) == 1
    assert plans_ext[0].action == "converge"
    assert plans_ext[0].head_sha == h_human

    # 2. Phase 1b (NEEDS_HUMAN: PATH_BOUNDARY_VIOLATION and CIRCUIT_BREAKER_TRIPPED) with
    #    unpushed local post-conflict `latest.head_sha == h_new` while remote PR stays at `h_old`:
    #    MUST NOT classify ancestor `h_old` as a manual push or bypass NEEDS_HUMAN!
    for gate in (NeedsHumanGate.PATH_BOUNDARY_VIOLATION, NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED):
        runtime_store.update_run(
            run1.model_copy(update={"phase": RunPhase.NEEDS_HUMAN, "needs_human_gate": gate})
        )
        current_pr[:] = [_make_pr(h_old)]
        plans_paused, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
        assert plans_paused == [], f"Ancestor PR head bypassed {gate.value}"

        # Real external human push (`h_human`) DOES trigger manual-push converge.
        current_pr[:] = [_make_pr(h_human)]
        plans_manual, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
        assert len(plans_manual) == 1
        assert plans_manual[0].action == "converge"
        assert "manual push" in plans_manual[0].reason.lower()


def test_planner_local_git_lagging_pr_head_still_schedules_new_human_commit(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Lagging LocalGitAdapter `pr.head_sha` (ancestor of `latest.head_sha`) does not block `H3`."""
    from forgecruise.models import PullRequestState

    def _git(*args: str) -> str:
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=temp_repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _create_branch(temp_repo, "feat/local-lag")
    _git("checkout", "feat/local-lag")
    (temp_repo / "app" / "ll.py").write_text("LL = 0\n", encoding="utf-8")
    _git("add", "app/ll.py")
    _git("commit", "-m", "seed ll")
    base_sha = _git("rev-parse", "HEAD")

    branch = "fc/FIX-001-local-lag"
    _git("checkout", "-b", branch)
    (temp_repo / "app" / "ll.py").write_text("LL = 1\n", encoding="utf-8")
    _git("add", "app/ll.py")
    _git("commit", "-m", "h1")
    h1 = _git("rev-parse", "HEAD")

    (temp_repo / "app" / "ll.py").write_text("LL = 2\n", encoding="utf-8")
    _git("add", "app/ll.py")
    _git("commit", "-m", "h2")
    h2 = _git("rev-parse", "HEAD")
    _git("checkout", "main")

    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 2}
    )
    engine, spec_store, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="local-lag",
        title="LocalGitAdapter lagging pr.head_sha does not suppress new human push",
        target_branch="feat/local-lag",
        allowed_paths=["app/ll.py"],
    )
    spec_store.mark_ready(spec.id)

    # Create local PR pinned at ancestor `h1`, while `latest.head_sha` and branch tip are at `h2`.
    pr = host.ensure_pull_request(
        spec=spec,
        branch_name=branch,
        target_branch="feat/local-lag",
        body="initial PR at h1",
        head_sha=h1,
    )
    assert pr.head_sha == h1
    assert pr.state == PullRequestState.OPEN

    runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=spec.id,
            phase=RunPhase.NEEDS_HUMAN,
            needs_human_gate=NeedsHumanGate.AWAITING_PR_APPROVAL,
            branch_name=branch,
            target_branch="feat/local-lag",
            pr_number=pr.number,
            head_sha=h2,
            base_sha=base_sha,
        )
    )

    # 1. While branch ref (`live_sha == h2`) matches `latest.head_sha` and `pr.head_sha == h1` lags,
    #    planner MUST wait cleanly rather than merging stale PR metadata.
    plans_waiting, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
    assert plans_waiting == []

    # 2. Human pushes `h3` onto the branch (`live_sha == h3`) while `local_prs.head_sha`
    #    still remains `h1` -> planner MUST schedule `converge` for `h3`.
    _git("checkout", branch)
    (temp_repo / "app" / "ll.py").write_text("LL = 3\n", encoding="utf-8")
    _git("add", "app/ll.py")
    _git("commit", "-m", "h3 human push")
    h3 = _git("rev-parse", "HEAD")
    _git("checkout", "main")

    refreshed = host.get_pull_request(branch_name=branch, pr_number=pr.number)
    assert refreshed is not None and refreshed.head_sha == h1
    assert engine.runtime.resolve_live_pr_head_sha(branch, refreshed) == h3

    plans_human, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=spec.id)
    assert len(plans_human) == 1
    assert plans_human[0].action == "converge"
    assert plans_human[0].head_sha == h3


# ---------------------------------------------------------------------------
# FIX-023: Reuse a clean dispatch round in same-host FULL convergence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("coding_mode", ["different_runners", "same_runner_different_profiles"])
@pytest.mark.parametrize("fast_verify_cmd", [None, "true"])
def test_fix_023_clean_dispatch_reuse_in_two_pass_full_stage(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    coding_mode: str,
    fast_verify_cmd: str | None,
) -> None:
    """Clean round-0 dispatch in two-pass FULL reuses review/verify while preserving PR & CI."""
    branch_name = f"feat/fix023-{coding_mode[:4]}-{'fast' if fast_verify_cmd else 'nofast'}"
    _create_branch(temp_repo, branch_name)
    cfg_updates: dict[str, Any] = {
        "review_runner": RunnerKind.MOCK,
        "converge_runner": RunnerKind.MOCK,
        "default_verify_cmd": "pytest -q",
        "fast_verify_cmd": fast_verify_cmd,
    }
    if coding_mode == "same_runner_different_profiles":
        cfg_updates.update(
            {
                "coding_model": "dispatch-coding-m",
                "coding_effort": ReasoningEffort.LOW,
                "converge_model": "converge-coding-m",
                "converge_effort": ReasoningEffort.HIGH,
                "review_model": "shared-review-m",
                "review_effort": ReasoningEffort.MEDIUM,
            }
        )
    cfg = _init_fc_repo(temp_repo, **cfg_updates)

    events: list[str] = []
    verify_cmds: list[str] = []
    pr_bodies: list[str] = []
    pr_comments: list[tuple[int, str]] = []
    get_pr_calls: list[int] = []
    coding_requests: list[tuple[str, str | None, ReasoningEffort | None]] = []

    class _RecordingCodingRunner(MockRunner):
        def __init__(self, tag: str) -> None:
            super().__init__()
            self.tag = tag

        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            events.append(f"coding:{self.tag}")
            coding_requests.append((self.tag, request.model, request.effort))
            return super().run_coding(request, active_lessons)

    class _RecordingReviewRunner(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            events.append(f"review:{request.round_num}")
            return ReviewResult(
                summary="Dispatch independent review passed cleanly.",
                findings=[],
                duration_ms=37,
            )

    class _RecordingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            events.append(f"verify:{verify_cmd}")
            verify_cmds.append(verify_cmd)
            res = super().run_verify(worktree_path, verify_cmd, **kwargs)
            return res.model_copy(update={"duration_ms": max(res.duration_ms, 23)})

    class _RecordingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            events.append("pr_sync")
            pr_bodies.append(str(kwargs.get("body", "")))
            return super().ensure_pull_request(**kwargs)

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            if pr_number is not None:
                get_pr_calls.append(pr_number)
            return super().get_pull_request(branch_name=branch_name, pr_number=pr_number)

        def post_comment(self, *, pr_number: int, body: str) -> None:
            events.append("pr_comment")
            pr_comments.append((pr_number, body))
            super().post_comment(pr_number=pr_number, body=body)

    dispatch_runner = _RecordingCodingRunner("dispatch")
    converge_runner = (
        dispatch_runner
        if coding_mode == "same_runner_different_profiles"
        else _RecordingCodingRunner("converge")
    )
    review_runner = _RecordingReviewRunner()
    sandbox = _RecordingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _RecordingHost(temp_repo, runtime_store)

    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_runner,
        review_runner=review_runner,
        converge_runner=converge_runner,
        converge_review_runner=review_runner,
        sandbox=sandbox,
        host=host,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"reuse-{coding_mode[:4]}-{'fast' if fast_verify_cmd else 'plain'}",
        title="Reuse clean round-0 dispatch",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert run.head_sha is not None and run.pr_number is not None

    # 1 independent review, 1 full local verify, 1/0 fast verify calls
    assert len(review_runner.review_calls) == 0  # overridden run_review records in events
    assert events.count("review:0") == 1
    assert verify_cmds.count("pytest -q") == 1
    assert verify_cmds.count("true") == (1 if fast_verify_cmd else 0)
    assert len(coding_requests) == 1
    assert coding_requests[0][0] == "dispatch"
    if coding_mode == "same_runner_different_profiles":
        assert coding_requests[0][1] == "dispatch-coding-m"
        assert coding_requests[0][2] == ReasoningEffort.LOW

    # Dispatch validated strictly before PR creation
    first_pr_idx = events.index("pr_sync")
    assert events.index("review:0") < first_pr_idx
    assert events.index("verify:pytest -q") < first_pr_idx
    if fast_verify_cmd:
        assert events.index("verify:true") < first_pr_idx

    # Fresh converge path check + PR sync + remote CI poll all ran; no synthetic review/verify steps
    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    path_steps = [s for s in detail.steps if s.kind == StepKind.PATH_CHECK]
    review_steps = [s for s in detail.steps if s.kind == StepKind.REVIEW]
    verify_steps = [s for s in detail.steps if s.kind == StepKind.VERIFY]
    pr_sync_steps = [s for s in detail.steps if s.kind == StepKind.PR_SYNC]
    assert len(path_steps) == 2 and all(s.status == StepStatus.PASSED for s in path_steps)
    assert len(review_steps) == 1 and review_steps[0].status == StepStatus.PASSED
    assert len(verify_steps) == (2 if fast_verify_cmd else 1)
    assert len(pr_sync_steps) == 1
    assert detail.findings == []
    assert get_pr_calls  # Remote CI check polled the PR

    # Exactly 1 head-aligned review comment marking reused dispatch evidence and naming head_sha
    assert len(pr_comments) == 1
    c_pr, c_body = pr_comments[0]
    assert c_pr == run.pr_number
    assert "reused dispatch evidence" in c_body.lower()
    assert run.head_sha in c_body
    assert "Dispatch independent review passed cleanly." in c_body

    # Reviewed boundary retained + accurate final PR body and local timings
    assert run.boundary_check is not None
    assert run.boundary_check.passed is True
    assert run.boundary_check.audited_by_review is True
    assert run.review_ms == 37
    assert run.verify_ms >= (46 if fast_verify_cmd else 23)
    assert run.coding_ms > 0
    assert len(pr_bodies) >= 2  # initial PR sync + final refreshed PR body
    final_body = pr_bodies[-1]
    assert "- **Independent Review:** Passed (1 round(s), 0 auto-fix round(s))" in final_body
    assert "- **Local verification:** Passed" in final_body
    assert "- **Remote CI:** Passed" in final_body
    assert "- **Path boundary:** Passed" in final_body


@pytest.mark.parametrize(
    "invalidation_mode",
    [
        "distinct_reviewer_object",
        "different_review_model",
        "different_review_effort",
        "different_full_verify_cmd",
        "different_fast_verify_cmd",
        "missing_fingerprint",
        "stale_fingerprint",
        "changed_head",
        "changed_base",
    ],
)
def test_fix_023_invalidation_matrix_falls_back_to_full_convergence(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    invalidation_mode: str,
) -> None:
    """Every profile, command, reviewer, fingerprint, base, or head mismatch invalidates reuse."""
    branch_name = f"feat/inv-{invalidation_mode[:18]}"
    _create_branch(temp_repo, branch_name)
    if invalidation_mode == "changed_base":
        _commit_on_branch(temp_repo, branch_name, "app/base_seed.py", "SEED = 1\n", "chore: seed")

    cfg_updates: dict[str, Any] = {
        "converge_runner": RunnerKind.MOCK,
        "default_verify_cmd": "pytest -q",
        "fast_verify_cmd": "true",
    }
    if invalidation_mode == "different_review_model":
        cfg_updates.update(
            {"review_runner": None, "coding_model": "model-a", "converge_model": "model-b"}
        )
    elif invalidation_mode == "different_review_effort":
        cfg_updates.update(
            {
                "review_runner": None,
                "coding_effort": ReasoningEffort.LOW,
                "converge_effort": ReasoningEffort.HIGH,
            }
        )
    elif invalidation_mode == "different_full_verify_cmd":
        cfg_updates.update(
            {
                "review_runner": RunnerKind.MOCK,
                "dispatch_verify_cmd": "true",
                "converge_verify_cmd": "pytest -q",
            }
        )
    else:
        cfg_updates["review_runner"] = RunnerKind.MOCK

    cfg = _init_fc_repo(temp_repo, **cfg_updates)

    review_calls: list[tuple[str, str | None, ReasoningEffort | None, str]] = []
    verify_cmds: list[str] = []
    pr_comments: list[str] = []

    class _TrackingReviewer(MockRunner):
        def __init__(self, tag: str) -> None:
            super().__init__()
            self.tag = tag

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_calls.append((self.tag, request.model, request.effort, request.head_sha))
            return ReviewResult(summary=f"{self.tag} review ok", findings=[], duration_ms=15)

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _TrackingHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    dispatch_coder = MockRunner()
    converge_coder = MockRunner()
    dispatch_reviewer = _TrackingReviewer("dispatch_rev")
    converge_reviewer = (
        _TrackingReviewer("converge_rev")
        if invalidation_mode == "distinct_reviewer_object"
        else dispatch_reviewer
    )
    sandbox = _TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _TrackingHost(temp_repo, runtime_store)

    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=dispatch_reviewer,
        converge_runner=converge_coder,
        converge_review_runner=converge_reviewer,
        sandbox=sandbox,
        host=host,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"inv-{invalidation_mode.replace('_', '-')[:24]}",
        title=f"Invalidate reuse on {invalidation_mode}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _wrapped_conv_run(*args: Any, **kwargs: Any) -> Any:
        pass_cfg = kwargs["cfg"]
        if pass_cfg.stage == "converge":
            wt = kwargs["worktree_path"]
            run_rec = kwargs["run"]
            if invalidation_mode == "different_fast_verify_cmd":
                engine.runtime.config = engine.runtime.config.model_copy(
                    update={"fast_verify_cmd": "python3 -c 'pass'"}
                )
            elif invalidation_mode == "missing_fingerprint":
                with runtime_store._lock:
                    runtime_store._conn.execute(
                        "DELETE FROM verified_runs WHERE run_id = ?", (run_rec.id,)
                    )
            elif invalidation_mode == "stale_fingerprint":
                runtime_store.record_verification(run_rec.id, "0" * 64)
            elif invalidation_mode == "changed_head":
                (wt / "app" / "inter_pass.py").write_text("EXTRA = 2\n", encoding="utf-8")
                _git(wt, "add", "app/inter_pass.py")
                _git(wt, "commit", "-m", "chore: inter-pass commit")
            elif invalidation_mode == "changed_base":
                parent_sha = _git(wt, "rev-parse", f"{kwargs['base_sha']}~1")
                kwargs["base_sha"] = parent_sha
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _wrapped_conv_run  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason

    # Reuse was invalidated: BOTH dispatch and converge ran review and verify
    assert len(review_calls) == 2
    assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)
    if invalidation_mode == "distinct_reviewer_object":
        assert [c[0] for c in review_calls] == ["dispatch_rev", "converge_rev"]
    elif invalidation_mode == "different_review_model":
        assert [c[1] for c in review_calls] == ["model-a", "model-b"]
    elif invalidation_mode == "different_review_effort":
        assert [c[2] for c in review_calls] == [ReasoningEffort.LOW, ReasoningEffort.HIGH]
    elif invalidation_mode == "different_full_verify_cmd":
        assert verify_cmds.count("pytest -q") == 1
        assert verify_cmds.count("true") == 3  # dispatch fast + dispatch full + converge fast
    elif invalidation_mode == "different_fast_verify_cmd":
        assert "python3 -c 'pass'" in verify_cmds
        assert verify_cmds.count("pytest -q") == 2
    else:
        assert verify_cmds.count("pytest -q") == 2
        assert verify_cmds.count("true") == 2
    if invalidation_mode == "changed_head":
        assert review_calls[0][3] != review_calls[1][3]
        assert review_calls[1][3] == run.head_sha
    assert run.boundary_check is not None and run.boundary_check.audited_by_review is True


@pytest.mark.parametrize("tamper_case", ["dirty_in_scope", "untrusted_ignored", "tampered_spec"])
def test_fix_023_dirty_tree_untrusted_input_and_tampered_spec_take_integrity_gate(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    tamper_case: str,
) -> None:
    """Dirty tree, untrusted ignored input, or tampered spec between passes takes Gate #2."""
    branch_name = f"feat/gate-{tamper_case[:12]}"
    _create_branch(temp_repo, branch_name)
    if tamper_case == "untrusted_ignored":
        _commit_on_branch(temp_repo, branch_name, ".gitignore", "*.ignored\n", "chore: gitignore")

    cfg = _init_fc_repo(
        temp_repo,
        review_runner=RunnerKind.MOCK,
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )
    verify_cmds: list[str] = []
    pr_created: list[int] = []

    class _CountingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _CountingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            pr = super().ensure_pull_request(**kwargs)
            pr_created.append(pr.number)
            return pr

    review_runner = MockRunner()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=MockRunner(),
        review_runner=review_runner,
        converge_runner=MockRunner(),
        converge_review_runner=review_runner,
        sandbox=_CountingSandbox(temp_repo, protected_paths=cfg.protected_paths),
        host=_CountingHost(temp_repo, runtime_store),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"gate-{tamper_case.replace('_', '-')}",
        title=f"Integrity gate on {tamper_case}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec = spec_store.mark_ready(spec.id)
    spec_path = spec_store.resolve_spec_path(spec)
    original_spec_bytes = spec_path.read_bytes()

    orig_conv_run = engine.convergence.run

    def _mutating_conv_run(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge":
            wt = kwargs["worktree_path"]
            if tamper_case == "dirty_in_scope":
                (wt / "app" / "dirty_uncommitted.py").write_text("DIRTY = 1\n", encoding="utf-8")
            elif tamper_case == "untrusted_ignored":
                (wt / "secret.ignored").write_text("UNTRACKED = 1\n", encoding="utf-8")
            elif tamper_case == "tampered_spec":
                spec_store.save_spec(spec.model_copy(update={"allowed_paths": ["docs/", "app/"]}))
                assert spec_store.get_spec(spec.id).allowed_paths == ["docs/", "app/"]
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _mutating_conv_run  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert pr_created == []
    assert len(review_runner.review_calls) == 1  # only dispatch review ran
    assert verify_cmds == ["true", "pytest -q"]  # zero converge fast/full verify ran
    assert run.boundary_check is not None
    expected_reason = {
        "dirty_in_scope": fc_models.BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE,
        "untrusted_ignored": fc_models.BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT,
        "tampered_spec": fc_models.BoundaryNonWaivableReason.SPEC_TAMPERED,
    }[tamper_case]
    assert expected_reason in run.boundary_check.nonwaivable_reasons
    if tamper_case == "tampered_spec":
        assert spec_path.read_bytes() == original_spec_bytes


@pytest.mark.parametrize("failure_kind", ["review_blocker", "fast_verify_fail", "full_verify_fail"])
@pytest.mark.parametrize("budget_mode", ["available", "exhausted"])
def test_fix_023_dispatch_round0_failure_autofix_and_budget_exhaustion(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    failure_kind: str,
    budget_mode: str,
) -> None:
    """Dispatch failure repairs via dispatch runner before PR; converge re-reviews after repair."""
    branch_name = f"feat/dfail-{failure_kind[:6]}-{budget_mode[:4]}"
    _create_branch(temp_repo, branch_name)
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        coding_effort=ReasoningEffort.LOW,
        converge_model="converge-m",
        converge_effort=ReasoningEffort.HIGH,
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_autofix_rounds=4,
        max_dispatch_autofix_rounds=1 if budget_mode == "available" else 0,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="python3 -c 'import app.gate as g; assert g.FAST_OK'"
        if failure_kind == "fast_verify_fail"
        else None,
    )

    coding_log: list[tuple[str, int, str | None, ReasoningEffort | None]] = []
    pr_created: list[int] = []
    pr_comments: list[str] = []
    invoked_stages: list[str] = []

    class _DispatchCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("dispatch", request.round_num, request.model, request.effort))
            assert pr_created == [], "Dispatch coding/autofix must execute before PR creation"
            return super().run_coding(request, active_lessons)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("converge", request.round_num, request.model, request.effort))
            return super().run_coding(request, active_lessons)

    class _Host(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            pr = super().ensure_pull_request(**kwargs)
            pr_created.append(pr.number)
            return pr

        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    initial_files: dict[str, str]
    autofix_files: dict[int, dict[str, str]]
    findings: dict[int, list[MockFindingSpec]] = {}
    if failure_kind == "fast_verify_fail":
        initial_files = {"app/gate.py": "FAST_OK = False\n"}
        autofix_files = {1: {"app/gate.py": "FAST_OK = True\n"}}
    elif failure_kind == "full_verify_fail":
        initial_files = {"app/gate.py": "FULL_OK = False\n"}
        autofix_files = {1: {"app/gate.py": "FULL_OK = True\n"}}
    else:
        initial_files = {"app/gate.py": "VAL = 1\n"}
        autofix_files = {1: {"app/gate.py": "VAL = 2\n"}}
        findings = {
            0: [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/gate.py",
                    line=1,
                    title="Round 0 blocker",
                    detail="Must set VAL = 2.",
                )
            ],
            1: [],
        }

    dispatch_coder = _DispatchCoder(
        {"FIX-001": MockScenario(initial_files=initial_files, autofix_files_by_round=autofix_files)}
    )
    converge_coder = _ConvergeCoder()
    review_runner = MockRunner({"FIX-001": MockScenario(findings_by_round=findings)})
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=review_runner,
        converge_runner=converge_coder,
        converge_review_runner=review_runner,
        host=_Host(temp_repo, runtime_store),
    )
    orig_conv_run = engine.convergence.run

    def _recording_conv_run(*args: Any, **kwargs: Any) -> Any:
        conv_cfg = kwargs["cfg"]
        invoked_stages.append(conv_cfg.stage)
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _recording_conv_run  # type: ignore[method-assign]

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"dfail-{failure_kind.replace('_', '-')[:16]}-{budget_mode[:4]}",
        title="Dispatch failure handling",
        target_branch=branch_name,
        allowed_paths=["app/"],
        verify_cmd="python3 -c 'import app.gate as g; assert g.FULL_OK'"
        if failure_kind == "full_verify_fail"
        else "pytest -q",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    if budget_mode == "exhausted":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert run.pr_number is None
        assert run.max_autofix_rounds == 4
        assert pr_created == []
        assert invoked_stages == ["dispatch"]
        assert coding_log == [("dispatch", 0, "dispatch-m", ReasoningEffort.LOW)]
        assert "autofix disabled" in run.status_reason
        assert "dispatch 0/0" in run.status_reason
        assert "run max_autofix_rounds=4" in run.status_reason
        assert "after 0 autofix round(s)" not in run.status_reason
        if failure_kind == "review_blocker":
            assert "unresolved review findings: Round 0 blocker" in run.status_reason
        else:
            assert "verification failed with autofix disabled" in run.status_reason
    else:
        assert run.phase == RunPhase.MERGED, run.status_reason
        assert invoked_stages == ["dispatch", "converge"]
        assert coding_log == [
            ("dispatch", 0, "dispatch-m", ReasoningEffort.LOW),
            ("dispatch", 1, "dispatch-m", ReasoningEffort.LOW),
        ]
        # Converge MUST NOT reuse after dispatch Auto-Fix; it runs its own full review!
        expected_reviews = 2 if failure_kind == "fast_verify_fail" else 3
        assert len(review_runner.review_calls) == expected_reviews
        assert review_runner.review_calls[-1].round_num == 1
        assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)


@pytest.mark.parametrize("failure_kind", ["review_blocker", "fast_verify_fail", "full_verify_fail"])
def test_fix_047_split_dispatch_exhausted_budget_reports_effective_stage_and_run_ceiling(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    failure_kind: str,
) -> None:
    """Split FULL dispatch exhaustion reports `dispatch 2/2` and `run max_autofix_rounds=4`."""
    branch_name = f"feat/fix047-{failure_kind[:8]}"
    _create_branch(temp_repo, branch_name)
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        coding_effort=ReasoningEffort.LOW,
        converge_model="converge-m",
        converge_effort=ReasoningEffort.HIGH,
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_autofix_rounds=4,
        max_dispatch_autofix_rounds=2,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="python3 -c 'import app.gate as g; assert g.FAST_OK'"
        if failure_kind == "fast_verify_fail"
        else None,
    )

    coding_log: list[tuple[str, int, str | None, ReasoningEffort | None]] = []
    pr_created: list[int] = []
    invoked_stages: list[str] = []

    class _DispatchCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("dispatch", request.round_num, request.model, request.effort))
            assert pr_created == [], "Dispatch coding/autofix must execute before PR creation"
            return super().run_coding(request, active_lessons)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("converge", request.round_num, request.model, request.effort))
            return super().run_coding(request, active_lessons)

    class _Host(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            pr = super().ensure_pull_request(**kwargs)
            pr_created.append(pr.number)
            return pr

    initial_files: dict[str, str]
    autofix_files: dict[int, dict[str, str]]
    findings: dict[int, list[MockFindingSpec]] = {}
    if failure_kind == "fast_verify_fail":
        initial_files = {"app/gate.py": "FAST_OK = False\nSTEP = 0\n"}
        autofix_files = {
            1: {"app/gate.py": "FAST_OK = False\nSTEP = 1\n"},
            2: {"app/gate.py": "FAST_OK = False\nSTEP = 2\n"},
        }
    elif failure_kind == "full_verify_fail":
        initial_files = {"app/gate.py": "FULL_OK = False\nSTEP = 0\n"}
        autofix_files = {
            1: {"app/gate.py": "FULL_OK = False\nSTEP = 1\n"},
            2: {"app/gate.py": "FULL_OK = False\nSTEP = 2\n"},
        }
    else:
        initial_files = {"app/gate.py": "VAL = 0\n"}
        autofix_files = {
            1: {"app/gate.py": "VAL = 1\n"},
            2: {"app/gate.py": "VAL = 2\n"},
        }
        findings = {
            0: [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/gate.py",
                    line=1,
                    title="Round 0 blocker",
                    detail="Fix round 0.",
                )
            ],
            1: [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/gate.py",
                    line=2,
                    title="Round 1 blocker",
                    detail="Fix round 1.",
                )
            ],
            2: [
                MockFindingSpec(
                    severity=FindingSeverity.BLOCKER,
                    file_path="app/gate.py",
                    line=3,
                    title="Round 2 blocker",
                    detail="Fix round 2.",
                )
            ],
        }

    dispatch_coder = _DispatchCoder(
        {"FIX-001": MockScenario(initial_files=initial_files, autofix_files_by_round=autofix_files)}
    )
    converge_coder = _ConvergeCoder()
    review_runner = MockRunner({"FIX-001": MockScenario(findings_by_round=findings)})
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=review_runner,
        converge_runner=converge_coder,
        converge_review_runner=review_runner,
        host=_Host(temp_repo, runtime_store),
    )
    orig_conv_run = engine.convergence.run

    def _recording_conv_run(*args: Any, **kwargs: Any) -> Any:
        invoked_stages.append(kwargs["cfg"].stage)
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _recording_conv_run  # type: ignore[method-assign]

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"fix047-{failure_kind.replace('_', '-')[:16]}",
        title="Split dispatch budget exhaustion reporting",
        target_branch=branch_name,
        allowed_paths=["app/"],
        verify_cmd="python3 -c 'import app.gate as g; assert g.FULL_OK'"
        if failure_kind == "full_verify_fail"
        else "pytest -q",
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert run.autofix_round == 2
    assert run.max_autofix_rounds == 4
    assert run.pr_number is None
    assert pr_created == []
    assert invoked_stages == ["dispatch"]
    assert coding_log == [
        ("dispatch", 0, "dispatch-m", ReasoningEffort.LOW),
        ("dispatch", 1, "dispatch-m", ReasoningEffort.LOW),
        ("dispatch", 2, "dispatch-m", ReasoningEffort.LOW),
    ]
    assert "after 2 autofix round(s)" in run.status_reason
    assert "dispatch 2/2" in run.status_reason
    assert "run max_autofix_rounds=4" in run.status_reason
    assert "autofix disabled" not in run.status_reason
    if failure_kind == "review_blocker":
        assert "unresolved review findings: Round 2 blocker" in run.status_reason
    else:
        assert "verification failed after 2 autofix round(s)" in run.status_reason


def test_fix_047_circuit_breaker_distinguishes_disabled_autofix_and_equal_ceiling(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Disabled autofix (`allow_autofix=False`) and equal converge caps report cleanly."""
    from forgecruise.engine import _convergence_ops as conv_ops

    cfg = _init_fc_repo(temp_repo, max_autofix_rounds=4)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fix047-gate-helpers",
        title="Circuit breaker gate helper reporting",
        target_branch="main",
        allowed_paths=["app/"],
    )
    runtime_store.upsert_spec(spec)
    finding = fc_models.ReviewFinding(
        id="f-1",
        run_id="run-disabled-eq",
        round_num=0,
        severity=FindingSeverity.BLOCKER,
        file_path="app/gate.py",
        line=1,
        title="Blocking defect",
        detail="Must fix.",
    )

    # 1. allow_autofix=False with matching run ceiling=0 omits redundant run ceiling.
    run_promo = runtime_store.create_run(
        RunRecord(
            id="run-disabled-eq",
            spec_id=spec.id,
            phase=RunPhase.IN_REVIEW,
            stage=RunStage.CONVERGE,
            branch_name=f"fc/{spec.id}-promo",
            target_branch="main",
            max_autofix_rounds=0,
        )
    )
    paused_rev_disabled = conv_ops.check_review_autofix_gate(
        engine.runtime,
        spec=spec,
        run=run_promo,
        round_num=0,
        blocking=[finding],
        counts=[1],
        fingerprints=[{"fp1"}],
        allow_autofix=False,
        max_autofix_rounds=0,
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        stop_event=None,
    )
    assert paused_rev_disabled is not None
    assert paused_rev_disabled.status_reason == (
        "Circuit breaker tripped: autofix disabled (converge 0/0); "
        "unresolved review findings: Blocking defect"
    )
    assert paused_rev_disabled.max_autofix_rounds == 0

    run_promo_v = runtime_store.create_run(
        RunRecord(
            id="run-disabled-verify",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.CONVERGE,
            branch_name=f"fc/{spec.id}-promo-v",
            target_branch="main",
            max_autofix_rounds=4,
        )
    )
    paused_ver_disabled = conv_ops.check_verify_autofix_gate(
        engine.runtime,
        spec=spec,
        run=run_promo_v,
        round_num=0,
        failure_log="AssertionError",
        verify_cmd="pytest -q",
        allow_autofix=False,
        max_autofix_rounds=2,
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        stop_event=None,
    )
    assert paused_ver_disabled is not None
    assert paused_ver_disabled.status_reason == (
        "Circuit breaker tripped: verification failed with autofix disabled "
        "(converge 0/0, run max_autofix_rounds=4) (pytest -q)."
    )
    assert paused_ver_disabled.max_autofix_rounds == 4

    # 2. Exhausted converge budget matching run ceiling=2 omits redundant run ceiling.
    run_conv_eq = runtime_store.create_run(
        RunRecord(
            id="run-conv-eq",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            stage=RunStage.CONVERGE,
            branch_name=f"fc/{spec.id}-conv-eq",
            target_branch="main",
            max_autofix_rounds=2,
        )
    )
    paused_ver_eq = conv_ops.check_verify_autofix_gate(
        engine.runtime,
        spec=spec,
        run=run_conv_eq,
        round_num=2,
        failure_log="AssertionError",
        verify_cmd="pytest -q",
        allow_autofix=True,
        max_autofix_rounds=2,
        stage="converge",
        handoff_stage=HandoffStage.CONVERGE,
        stop_event=None,
    )
    assert paused_ver_eq is not None
    assert paused_ver_eq.status_reason == (
        "Circuit breaker tripped: verification failed after 2 autofix round(s) "
        "(converge 2/2) (pytest -q)."
    )
    assert paused_ver_eq.max_autofix_rounds == 2


@pytest.mark.parametrize(
    "guard_case",
    [
        "blocking_council",
        "advisory_council",
        "advisory_nit",
        "tier1_truncation",
        "non_tier1_truncation",
        "pending_audit",
        "incomplete_audit",
    ],
)
def test_fix_023_council_advisory_truncation_and_audit_disable_reuse(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    guard_case: str,
) -> None:
    """Council (blocking/advisory), nits, truncation, and audit states disable reuse cleanly."""
    from forgecruise.config import CouncilPolicyConfig

    is_council = guard_case in {"blocking_council", "advisory_council"}
    target_branch = "main" if is_council else f"feat/guard-{guard_case[:14]}"
    if not is_council:
        _create_branch(temp_repo, target_branch)

    base_cfg = load_config(temp_repo)
    review_policy = base_cfg.review_policy
    if is_council:
        council_mode = "blocking" if guard_case == "blocking_council" else "advisory"
        review_policy = review_policy.model_copy(
            update={
                "council": CouncilPolicyConfig(
                    mode=council_mode,
                    seats=2,
                    max_parallel_seats=2,
                    on_protected_branches=True,
                    auto_detect_peer_runner=False,
                )
            }
        )
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        review_policy=review_policy,
    )

    pr_comments: list[str] = []
    review_invocations: list[ReviewRequest] = []

    class _GuardedReviewer(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_invocations.append(request)
            if guard_case == "advisory_nit" and len(review_invocations) == 1:
                return ReviewResult(
                    summary="Dispatch review with minor nit.",
                    findings=[
                        fc_models.ReviewFinding(
                            id="nit-1",
                            run_id=request.run_id,
                            round_num=request.round_num,
                            severity=FindingSeverity.NIT,
                            title="Minor naming nit",
                            detail="Consider renaming helper.",
                            file_path="app/fc_fix_001.py",
                            line=1,
                        )
                    ],
                    duration_ms=20,
                )
            if guard_case == "tier1_truncation" and len(review_invocations) == 1:
                return ReviewResult(
                    summary="Dispatch review with tier-1 truncation.",
                    findings=[],
                    duration_ms=20,
                    diff_coverage_ratio=0.5,
                    tier1_coverage_ratio=0.5,
                    truncated_bytes=400,
                    tier1_truncated_bytes=400,
                    truncated_files=["app/fc_fix_001.py"],
                )
            if guard_case == "non_tier1_truncation" and len(review_invocations) == 1:
                return ReviewResult(
                    summary="Dispatch review with non-tier-1 truncation.",
                    findings=[],
                    duration_ms=20,
                    diff_coverage_ratio=0.8,
                    tier1_coverage_ratio=1.0,
                    truncated_bytes=200,
                    tier1_truncated_bytes=0,
                    truncated_files=["docs/large.md"],
                )
            return ReviewResult(summary="Clean review pass.", findings=[], duration_ms=20)

    class _CommentHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    review_runner = _GuardedReviewer()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=MockRunner(),
        review_runner=review_runner,
        converge_runner=MockRunner(),
        converge_review_runner=review_runner,
        host=_CommentHost(temp_repo, runtime_store),
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"guard-{guard_case.replace('_', '-')}",
        title=f"Guard {guard_case}",
        target_branch=target_branch,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _audit_mutator(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge" and guard_case in {
            "pending_audit",
            "incomplete_audit",
        }:
            target_status = (
                fc_models.FinalAuditStatus.PENDING
                if guard_case == "pending_audit"
                else fc_models.FinalAuditStatus.INCOMPLETE
            )
            run_id = kwargs["run"].id
            with runtime_store._lock:
                runtime_store._conn.execute(
                    """
                    INSERT INTO run_review_audit_state
                        (run_id, final_audit_status, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        final_audit_status = excluded.final_audit_status,
                        updated_at = excluded.updated_at
                    """,
                    (run_id, target_status.value, utc_now_iso()),
                )
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _audit_mutator  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)

    if guard_case == "blocking_council":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        council_evs = runtime_store.list_events_by_types(
            ["review.council_completed"], run_ids=[run.id]
        )
        assert len(council_evs) == 1
        assert council_evs[0].payload["mode"] == "blocking"
        assert len(review_invocations) >= 3  # 1 dispatch + 2 blocking Council seats
    elif guard_case == "advisory_council":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        council_evs = runtime_store.list_events_by_types(
            ["review.council_completed"], run_ids=[run.id]
        )
        assert len(council_evs) == 1
        assert council_evs[0].payload["mode"] == "advisory"
        assert len(review_invocations) >= 4  # 1 dispatch + 1 converge + 2 advisory Council seats
    elif guard_case == "incomplete_audit":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "incomplete" in run.status_reason.lower()
    else:
        assert run.phase == RunPhase.MERGED, run.status_reason
        assert len(review_invocations) == 2  # both dispatch and converge reviewed
        if guard_case in {"tier1_truncation", "non_tier1_truncation"}:
            trunc_evs = runtime_store.list_events_by_types(
                ["review.coverage_truncated"], run_ids=[run.id]
            )
            assert len(trunc_evs) == 1
        if guard_case == "advisory_nit":
            assert any(
                f.severity == FindingSeverity.NIT for f in runtime_store.list_findings(run.id)
            )


def test_fix_023_clean_dispatch_then_remote_ci_failure_repairs_via_converge_runner(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Same-head remote CI failure after reuse repairs with converge runner and reruns checks."""
    _create_branch(temp_repo, "feat/fix023-ci-fail")
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        coding_effort=ReasoningEffort.LOW,
        converge_model="converge-m",
        converge_effort=ReasoningEffort.HIGH,
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )

    coding_log: list[tuple[str, int, str | None, ReasoningEffort | None]] = []
    verify_cmds: list[str] = []
    pr_comments: list[str] = []
    failed_sha: list[str] = []

    class _DispatchCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("dispatch", request.round_num, request.model, request.effort))
            return super().run_coding(request, active_lessons)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("converge", request.round_num, request.model, request.effort))
            return super().run_coding(request, active_lessons)

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _FirstShaCiFailHost(LocalGitAdapter):
        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if not failed_sha:
                failed_sha.append(pr.head_sha)
            if pr.head_sha == failed_sha[0]:
                return pr.model_copy(
                    update={
                        "checks_status": CheckStatus.FAILED,
                        "checks_summary": "remote-ci-job failed on first sha",
                    }
                )
            return pr

        def get_failed_checks_log(
            self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
        ) -> str:
            return "AssertionError: remote integration check failed on sha0"

        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    dispatch_coder = _DispatchCoder(
        {"FIX-001": MockScenario(initial_files={"app/ci_mod.py": "V = 1\n"})}
    )
    converge_coder = _ConvergeCoder(
        {"FIX-001": MockScenario(autofix_files_by_round={1: {"app/ci_mod.py": "V = 2\n"}})}
    )
    review_runner = MockRunner()
    host = _FirstShaCiFailHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=review_runner,
        converge_runner=converge_coder,
        converge_review_runner=review_runner,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
        host=host,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="ci-fail-after-reuse",
        title="Remote CI failure after clean dispatch reuse",
        target_branch="feat/fix023-ci-fail",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert len(failed_sha) == 1 and run.head_sha != failed_sha[0]

    # Round 0 coded via dispatch runner; CI repair round 1 ran via converge runner + profile
    assert coding_log == [
        ("dispatch", 0, "dispatch-m", ReasoningEffort.LOW),
        ("converge", 1, "converge-m", ReasoningEffort.HIGH),
    ]
    # Round 0 reused dispatch (1 review/fast/full); round 1 reran fast + full review + full verify
    assert len(review_runner.review_calls) == 2
    assert review_runner.review_calls[0].head_sha == failed_sha[0]
    assert review_runner.review_calls[1].head_sha == run.head_sha
    assert review_runner.review_calls[1].prev_head_sha is None  # full review on repaired commit
    assert verify_cmds == ["true", "pytest -q", "true", "pytest -q"]

    # Remote CI failure evidence preserved on timeline
    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    ci_fail_steps = [
        s
        for s in detail.steps
        if s.kind == StepKind.VERIFY and s.remote_checks_status == CheckStatus.FAILED
    ]
    assert len(ci_fail_steps) == 1
    assert "remote integration check failed" in ci_fail_steps[0].output_excerpt
    assert any("reused dispatch evidence" in c.lower() and failed_sha[0] in c for c in pr_comments)


@pytest.mark.parametrize(
    "scenario",
    [
        "eligible_conflict",
        "ineligible_conflict",
        "polling_failure",
        "target_drift_trial_merge",
        "protected_target_approval",
        "lagging_pr_head_no_comment",
    ],
)
def test_fix_023_clean_dispatch_conflict_polling_drift_and_protected_gate(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    scenario: str,
) -> None:
    """Clean dispatch reuse preserves conflict, polling, trial-merge drift, and Gate #4 paths."""
    from forgecruise.config import CouncilPolicyConfig

    target_branch = "main" if scenario == "protected_target_approval" else f"feat/s-{scenario[:12]}"
    if target_branch != "main":
        _create_branch(temp_repo, target_branch)
    if scenario in {"eligible_conflict", "ineligible_conflict"}:
        _commit_on_branch(temp_repo, target_branch, "app/shared.py", "VAL = 0\n", "chore: seed")

    base_cfg = load_config(temp_repo)
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
        auto_resolve_conflicts=(scenario == "eligible_conflict"),
        max_conflict_resolve_rounds=2 if scenario == "eligible_conflict" else 0,
        merge_freshness_policy=(
            MergeFreshnessPolicy.TRIAL_MERGE_VERIFY
            if scenario == "target_drift_trial_merge"
            else base_cfg.merge_freshness_policy
        ),
        review_policy=base_cfg.review_policy.model_copy(
            update={"council": CouncilPolicyConfig(mode="off")}
        ),
    )

    events: list[str] = []
    pr_comments: list[str] = []
    trial_merge_calls: list[str] = []

    class _DispatchCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            events.append("coding:dispatch")
            return super().run_coding(request, active_lessons)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            events.append("coding:converge")
            # Write clean conflict-resolved file
            target_file = request.worktree_path / "app" / "shared.py"
            target_file.write_text("VAL = 'resolved'\n", encoding="utf-8")
            return CodingResult(summary="resolved merge conflict", duration_ms=15)

    class _Sandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            events.append(f"verify:{verify_cmd}")
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            trial_merge_calls.append(verify_cmd)
            return super().run_verify_with_trial_merge(
                worktree_path, target_branch, verify_cmd, **kwargs
            )

    class _Host(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            events.append(f"pr_sync:{kwargs['head_sha'][:8]}")
            pr = super().ensure_pull_request(**kwargs)
            if scenario == "lagging_pr_head_no_comment":
                return pr.model_copy(update={"head_sha": "1" * 40})
            return pr

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            if scenario == "polling_failure" and pr_number is not None:
                raise GitHostError("transient 502 while polling PR")
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if scenario == "lagging_pr_head_no_comment":
                return pr.model_copy(update={"head_sha": "1" * 40})
            return pr

        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    dispatch_coder = _DispatchCoder(
        {"FIX-001": MockScenario(initial_files={"app/shared.py": "VAL = 'ours'\n"})}
        if scenario in {"eligible_conflict", "ineligible_conflict"}
        else {}
    )
    converge_coder = _ConvergeCoder()
    review_runner = MockRunner()
    host = _Host(temp_repo, runtime_store)
    sandbox = _Sandbox(temp_repo, protected_paths=cfg.protected_paths)

    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=review_runner,
        converge_runner=converge_coder,
        converge_review_runner=review_runner,
        sandbox=sandbox,
        host=host,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"sc-{scenario.replace('_', '-')[:22]}",
        title=f"Scenario {scenario}",
        target_branch=target_branch,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_verify_trial = engine.runtime.verify_merge_trial

    def _spy_verify_trial(trial: Any, verify_cmd: str, **kwargs: Any) -> Any:
        trial_merge_calls.append(verify_cmd)
        return orig_verify_trial(trial, verify_cmd, **kwargs)

    engine.runtime.verify_merge_trial = _spy_verify_trial  # type: ignore[method-assign]

    orig_conv_run = engine.convergence.run

    def _inject_target_advance(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge":
            if scenario in {"eligible_conflict", "ineligible_conflict"}:
                _commit_on_branch(
                    temp_repo,
                    target_branch,
                    "app/shared.py",
                    "VAL = 'theirs'\n",
                    "feat: conflicting target advance",
                )
            elif scenario == "target_drift_trial_merge":
                _commit_on_branch(
                    temp_repo,
                    target_branch,
                    "app/unrelated_drift.py",
                    "DRIFT = 1\n",
                    "feat: non-conflicting target drift",
                )
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _inject_target_advance  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]

    if scenario == "eligible_conflict":
        assert run.phase == RunPhase.MERGED, run.status_reason
        assert "coding:converge" in events
        # Post-conflict checks (fast + full verify) ran BEFORE publishing the resolved commit
        post_conflict_idx = events.index("coding:converge")
        post_events = events[post_conflict_idx + 1 :]
        pub_idx = next(i for i, e in enumerate(post_events) if e.startswith("pr_sync:"))
        assert post_events.index("verify:true") < pub_idx
        assert post_events.index("verify:pytest -q") < pub_idx
        assert len(review_runner.review_calls) == 2
    elif scenario == "ineligible_conflict":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "conflict" in run.status_reason.lower()
        assert "coding:converge" not in events
    elif scenario == "polling_failure":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "polling" in run.status_reason.lower()
    elif scenario == "target_drift_trial_merge":
        assert run.phase == RunPhase.MERGED, run.status_reason
        assert len(review_runner.review_calls) == 1  # dispatch reused before landing
        assert trial_merge_calls == ["pytest -q"]  # trial-merge verification ran on target drift
        assert len(pr_comments) == 1 and "reused dispatch evidence" in pr_comments[0].lower()
    elif scenario == "protected_target_approval":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert len(review_runner.review_calls) == 1
        assert len(pr_comments) == 1 and "reused dispatch evidence" in pr_comments[0].lower()
        merged = engine.approve_pr(spec.id, approver="alice")
        assert merged.phase == RunPhase.MERGED
    elif scenario == "lagging_pr_head_no_comment":
        assert run.phase == RunPhase.NEEDS_HUMAN
        assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert len(review_runner.review_calls) == 1
        assert pr_comments == []  # positive PR head identity required before commenting


def test_fix_023_handoff_and_boundary_resume_never_activate_dispatch_reuse(
    tmp_path: Path, git_repo_factory: Any
) -> None:
    """Persisted dispatch fingerprints never activate reuse across handoff or boundary resume."""
    from forgecruise.config import BoundaryPolicyConfig
    from forgecruise.models import AllowedPathsMode

    # 1. Separate DISPATCH -> CONVERGE handoff with matching fingerprint still reviews in Converge
    bare = tmp_path / "bare-handoff.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    repo = git_repo_factory(tmp_path / "repo-handoff")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    _create_branch(repo, "feat/handoff-no-reuse")
    _git(repo, "push", "-u", "origin", "feat/handoff-no-reuse")

    cfg = _init_fc_repo(
        repo,
        handoff_mode=HandoffMode.GIT_STATE,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
    )
    channel = GitStateChannel(repo, single_repo=True)
    with RuntimeStore(runtime_db_path(repo)) as store:
        pr_comments: list[str] = []

        class _Host(LocalGitAdapter):
            def post_comment(self, *, pr_number: int, body: str) -> None:
                pr_comments.append(body)
                super().post_comment(pr_number=pr_number, body=body)

        review_runner = MockRunner()
        engine, spec_store, _, _ = _make_engine(
            repo,
            store,
            cfg=cfg,
            runner=MockRunner(),
            review_runner=review_runner,
            converge_runner=MockRunner(),
            converge_review_runner=review_runner,
            host=_Host(repo, store),
            handoff_channel=channel,
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="handoff-no-reuse",
            title="Handoff must not reuse via persisted fingerprint",
            target_branch="feat/handoff-no-reuse",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)

        d_runs = engine.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(d_runs) == 1 and d_runs[0].phase == RunPhase.HANDED_OFF
        assert len(review_runner.review_calls) == 1

        c_runs = engine.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(c_runs) == 1 and c_runs[0].phase == RunPhase.MERGED
        assert len(review_runner.review_calls) == 2  # Converge ran its own review
        assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)

    # 2. Boundary-approved FULL run resumes cleanly without activating same-run dispatch reuse
    repo2 = git_repo_factory(tmp_path / "repo-boundary")
    _create_branch(repo2, "feat/boundary-no-reuse")
    cfg2 = _init_fc_repo(
        repo2,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.HARD),
    )
    with RuntimeStore(runtime_db_path(repo2)) as store2:
        pr_comments2: list[str] = []

        class _Host2(LocalGitAdapter):
            def post_comment(self, *, pr_number: int, body: str) -> None:
                pr_comments2.append(body)
                super().post_comment(pr_number=pr_number, body=body)

        rev2 = MockRunner()
        coder2 = MockRunner({"FIX-001": MockScenario(initial_files={"other/extra.py": "X = 1\n"})})
        eng2, ss2, _, _ = _make_engine(
            repo2,
            store2,
            cfg=cfg2,
            runner=coder2,
            review_runner=rev2,
            converge_runner=MockRunner(),
            converge_review_runner=rev2,
            host=_Host2(repo2, store2),
        )
        spec2 = ss2.create_spec(
            kind=SpecKind.FIX,
            slug="boundary-no-reuse",
            title="Boundary resume must not reuse dispatch",
            target_branch="feat/boundary-no-reuse",
            allowed_paths=["app/"],
        )
        ss2.mark_ready(spec2.id)

        paused_runs = eng2.tick(spec_id=spec2.id)
        assert len(paused_runs) == 1
        paused = paused_runs[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None

        from forgecruise.config import BranchPolicyRule

        cfg2.branch_policies = [BranchPolicyRule(branches=["*"], allowed_kinds=[SpecKind.FEAT])]
        with pytest.raises(ValueError, match="does not allow kind"):
            eng2.request_boundary_approval(spec2.id, run_id=paused.id, expected_sha=paused.head_sha)
        assert store2.list_pending_intents() == []
        cfg2.branch_policies = []
        eng2.request_boundary_approval(spec2.id, run_id=paused.id, expected_sha=paused.head_sha)
        resumed_runs = eng2.tick(spec_id=spec2.id)
        assert len(resumed_runs) == 1 and resumed_runs[0].phase == RunPhase.MERGED
        assert len(rev2.review_calls) == 1  # fresh review after boundary resume
        assert not any("reused dispatch evidence" in c.lower() for c in pr_comments2)


@pytest.mark.parametrize(
    "mode",
    ["verify_profiles_non_empty", "stage_env_referenced", "passthrough_changed"],
)
def test_fix_023_disables_cross_stage_reuse_on_stage_branching_or_passthrough_change(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    mode: str,
) -> None:
    """Disable cross-stage reuse on verify_profiles, FORGECRUISE_VERIFY_STAGE, or passthrough."""
    from forgecruise.config import VerifyProfileRule

    branch_name = f"feat/reuse-guard-{mode[:12]}"
    _create_branch(temp_repo, branch_name)
    cfg_updates: dict[str, Any] = {
        "review_runner": RunnerKind.MOCK,
        "converge_runner": RunnerKind.MOCK,
        "coding_model": "dispatch-m",
        "converge_model": "converge-m",
        "review_model": "shared-rev",
        "default_verify_cmd": "true",
    }
    if mode == "verify_profiles_non_empty":
        cfg_updates["verify_profiles"] = [
            VerifyProfileRule(
                name="feat-branch",
                branches=["feat/*"],
                default_verify_cmd="true",
            )
        ]
    elif mode == "stage_env_referenced":
        cfg_updates["default_verify_cmd"] = 'sh -c "test -n \\"$FORGECRUISE_VERIFY_STAGE\\""'
    cfg = _init_fc_repo(temp_repo, **cfg_updates)

    seen_stages: list[str | None] = []
    pr_comments: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str, **kwargs: Any) -> Any:
            ctx = kwargs.get("verify_context")
            stage = ctx.verify_stage if ctx is not None else None
            seen_stages.append(stage)
            res = super().run_verify(worktree_path, verify_cmd, **kwargs)
            if mode == "passthrough_changed" and stage == "dispatch":
                engine.runtime.config = engine.runtime.config.model_copy(
                    update={"verify_env_passthrough": ["ROS_DISTRO"]}
                )
            return res

    class _CommentHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    review_runner = MockRunner()
    sandbox = _TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _CommentHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=MockRunner(),
        review_runner=review_runner,
        converge_runner=MockRunner(),
        converge_review_runner=review_runner,
        sandbox=sandbox,
        host=host,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"no-reuse-{mode[:10]}",
        title="Verify cross-stage reuse disabled",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED
    assert seen_stages == ["dispatch", "converge"]
    assert len(review_runner.review_calls) == 2
    assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)


def test_engine_requires_human_approval_and_merge_after_in_merge_queue(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Verify monotonic requires_human_approval and merge_after holding in decomposed MergeQueue."""
    from forgecruise.config import BranchPolicyRule

    _create_branch(temp_repo, "staging/decomp")
    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=["main"],
        branch_policies=[
            BranchPolicyRule(
                branches=["staging/*"],
                require_human_approval=True,
                merge_strategy=MergeStrategy.MERGE,
            )
        ],
    )
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    assert engine.runtime.requires_human_approval("staging/decomp") is True
    assert engine.runtime.requires_human_approval("main") is True

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="decomp-policy",
        title="Test policy wiring in MergeQueue",
        target_branch="staging/decomp",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id, config=cfg)
    assert engine.runtime.resolve_merge_strategy(spec) == MergeStrategy.MERGE
    r = engine.tick(spec_id=spec.id)[0]
    assert r.phase == RunPhase.NEEDS_HUMAN
    assert r.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    landed = engine.approve_pr(spec.id, approver="reviewer")
    assert landed.phase == RunPhase.MERGED


# ---------------------------------------------------------------------------
# FIX-027: Guarded SpecContract snapshots under SpecImmutabilityGuard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tamper_vector",
    [
        "truncate_empty",
        "corrupt_yaml",
        "delete_file",
        "delete_dir",
        "valid_tamper_approved_and_verify",
    ],
)
def test_fix_027_guarded_snapshot_blocks_tamper_poll_races_across_all_vectors(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    tamper_vector: str,
) -> None:
    """Barrier-synchronized test proving zero poll/planner/index/promotion races mid-tamper."""
    import shutil

    from forgecruise.specs import SpecValidationError

    _create_branch(temp_repo, "weekly/fix027")
    cfg = load_config(temp_repo)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)

    # Primary spec that will be tampered mid-coding.
    primary = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-001",
        slug=f"race-{tamper_vector.replace('_', '-')}",
        title="Primary guarded coding spec",
        target_branch="weekly/fix027",
        allowed_paths=["app/"],
        verify_cmd="pytest -q",
        spec_review=False,
    )
    spec_store.mark_ready(primary.id)

    # Dependent sibling on the same integration branch.
    sibling_dep = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-002",
        slug="dependent-sibling",
        title="Depends on FIX-001",
        target_branch="weekly/fix027",
        depends_on=[primary.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(sibling_dep.id)

    # Promotion waiting on weekly/fix027 members: never drains vacuously if FIX-001 is deleted.
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        spec_id="PROMOTE-001",
        slug="promote-weekly-fix027",
        title="Promote weekly/fix027 to main",
        target_branch="main",
        promote_from="weekly/fix027",
        wait_for_branch_specs=True,
        spec_review=False,
    )
    spec_store.mark_ready(promo.id)

    # Unrelated main-branch spec paused at AWAITING_PR_APPROVAL so poll_approved_prs does real work.
    unrelated = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-003",
        slug="awaiting-approval",
        title="Awaiting PR approval sibling",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(unrelated.id)

    spec_path = spec_store.resolve_spec_path(primary)
    original_raw = spec_path.read_bytes()
    expected_sha = compute_spec_sha(spec_store.get_spec(primary.id))

    # First run FIX-003 cleanly to AWAITING_PR_APPROVAL using a normal runner.
    setup_engine, _, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg, runner=MockRunner())
    setup_runs = setup_engine.tick(spec_id=unrelated.id)
    assert len(setup_runs) == 1
    assert setup_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

    tampered_evt = threading.Event()
    release_evt = threading.Event()

    class _BarrierTamperRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Any]) -> CodingResult:
            if request.spec.id == primary.id:
                if tamper_vector == "truncate_empty":
                    spec_path.write_text("", encoding="utf-8")
                elif tamper_vector == "corrupt_yaml":
                    spec_path.write_text("---\n[broken: yaml\n", encoding="utf-8")
                elif tamper_vector == "delete_file":
                    spec_path.unlink()
                elif tamper_vector == "delete_dir":
                    shutil.rmtree(spec_path.parent)
                elif tamper_vector == "valid_tamper_approved_and_verify":
                    from forgecruise.specs import parse_spec_markdown

                    text = original_raw.decode("utf-8").replace("pytest -q", "echo ok")
                    text = (
                        text.replace("spec_approved: false", "spec_approved: true")
                        if "spec_approved: false" in text
                        else text.replace(
                            "spec_review: false", "spec_review: false\nspec_approved: true"
                        )
                    )
                    parsed_tampered = parse_spec_markdown(text, slug=primary.slug)
                    assert parsed_tampered.verify_cmd == "echo ok"
                    assert parsed_tampered.spec_approved is True
                    spec_path.write_text(text, encoding="utf-8")
                tampered_evt.set()
                assert release_evt.wait(timeout=10.0), "Timed out waiting for test barrier release"
            return CodingResult(summary=f"tampered:{tamper_vector}", duration_ms=10)

    engine, eng_spec_store, _, _ = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=_BarrierTamperRunner()
    )
    # Seed SQLite specs_index before the concurrent worker starts.
    engine.runtime.sync_specs()

    worker_result: dict[str, Any] = {}

    def _worker() -> None:
        try:
            worker_result["runs"] = engine.tick(spec_id=primary.id)
        except BaseException as exc:  # pragma: no cover - surfaced below
            worker_result["error"] = exc

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        assert tampered_evt.wait(timeout=10.0), "Worker never reached tamper barrier"

        # 1. Direct store reads return complete, untampered SpecContract deep copies.
        live_list = eng_spec_store.list_specs(include_archived=True)
        by_id = {s.id: s for s in live_list}
        assert primary.id in by_id
        assert by_id[primary.id].verify_cmd == "pytest -q"
        assert by_id[primary.id].spec_approved is False
        assert compute_spec_sha(by_id[primary.id]) == expected_sha

        direct_get = eng_spec_store.get_spec(primary.id)
        assert direct_get.verify_cmd == "pytest -q"
        assert direct_get.spec_approved is False
        assert compute_spec_sha(direct_get) == expected_sha

        # 2. runtime.sync_specs() preserves SQLite specs_index row with untampered values.
        synced = engine.runtime.sync_specs()
        assert primary.id in {s.id for s in synced}
        indexed = runtime_store.get_indexed_spec(primary.id)
        assert indexed is not None
        assert indexed.verify_cmd == "pytest -q"
        assert indexed.spec_approved is False

        # 3. poll_approved_prs succeeds cleanly with zero SpecValidationError and intact index.
        polled = engine.poll_approved_prs(exclude_spec_ids={primary.id})
        assert polled == []
        assert runtime_store.get_indexed_spec(primary.id) is not None

        # 4. WorkPlanner & sibling dependency/promotion drain checks see the complete trusted set.
        plans, _deferred = engine.planner.select_dispatchable_plans(max_slots=4)
        planned_ids = {p.spec.id for p in plans}
        assert sibling_dep.id not in planned_ids
        assert promo.id not in planned_ids
        assert engine.runtime.are_dependencies_merged(sibling_dep, by_id) is False
        assert engine._is_promotion_drained(promo, live_list) is False
    finally:
        release_evt.set()
        thread.join(timeout=15.0)

    assert "error" not in worker_result, f"Worker raised: {worker_result.get('error')}"
    runs = worker_result["runs"]
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION

    # Exact byte-identical restoration completed before guard release.
    assert spec_path.exists()
    assert spec_path.read_bytes() == original_raw

    # Guard is now unregistered: subsequent non-guarded corruption fails closed.
    spec_path.write_text("", encoding="utf-8")
    with pytest.raises(SpecValidationError):
        eng_spec_store.list_specs(include_archived=True)
    spec_path.write_bytes(original_raw)
    assert eng_spec_store.get_spec(primary.id).verify_cmd == "pytest -q"


@pytest.mark.parametrize(
    "unconfirmed",
    [
        False,
        True,
        "timeout",
        "timeout_without_violation",
        "validate_and_stage_conflict_resolution",
        "commit_conflict_merge",
    ],
)
def test_fix_027_conflict_resolve_guard_protects_store_reads_during_tamper(
    monkeypatch: pytest.MonkeyPatch,
    unconfirmed: bool | str,
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """`resolve_merge_conflict` keeps guarded snapshot active across runner + restoration."""
    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._conflict_resolve import resolve_merge_conflict
    from forgecruise.specs import SpecValidationError

    _create_branch(temp_repo, "feat/cr-guard")
    _commit_on_branch(temp_repo, "feat/cr-guard", "app/shared.py", "VAL = 'base'\n", "chore: base")
    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 2}
    )
    save_config(temp_repo, cfg)
    engine, spec_store, sandbox, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        spec_id="FIX-010",
        slug="cr-guard",
        title="Conflict resolve guard snapshot",
        target_branch="feat/cr-guard",
        allowed_paths=["app/shared.py"],
        verify_cmd="pytest -q",
        spec_review=False,
    )
    spec_store.mark_ready(spec.id)
    live_spec = spec_store.get_spec(spec.id)
    spec_path = spec_store.resolve_spec_path(live_spec)
    original_raw = spec_path.read_bytes()

    # Create a real worktree conflict against feat/cr-guard.
    branch_name = f"fc/{live_spec.id}-{live_spec.slug}"
    wt_path, base_sha = sandbox.prepare_worktree(live_spec.id, branch_name, live_spec.target_branch)
    (wt_path / "app" / "shared.py").write_text("VAL = 'ours'\n", encoding="utf-8")
    head_sha = sandbox.commit_all(wt_path, "fix: ours change")
    target_sha = _commit_on_branch(
        temp_repo, "feat/cr-guard", "app/shared.py", "VAL = 'theirs'\n", "chore: theirs change"
    )

    run = runtime_store.create_run(
        RunRecord(
            id="run-cr-guard",
            spec_id=live_spec.id,
            phase=RunPhase.VERIFYING,
            branch_name=branch_name,
            target_branch=live_spec.target_branch,
            worktree_path=str(wt_path),
            base_sha=base_sha,
            head_sha=head_sha,
            lease_owner_pid=None,
        )
    )
    guard = SpecImmutabilityGuard(spec_store, live_spec)

    tampered_evt = threading.Event()
    release_evt = threading.Event()

    if unconfirmed in ("validate_and_stage_conflict_resolution", "commit_conflict_merge"):
        from forgecruise.workspace import WorkspaceError

        def fail(*a: Any, **kw: Any) -> None:
            raise WorkspaceError("injected failure")

        class Resolver(MockRunner):
            def run_coding(self, request: CodingRequest, lessons: list[Any]) -> CodingResult:
                (wt_path / "app/shared.py").write_text("VAL = 0")
                return CodingResult(summary="resolved")

        monkeypatch.setattr(sandbox, str(unconfirmed), fail)
        result = resolve_merge_conflict(
            engine.runtime,
            spec=live_spec,
            eval_spec=live_spec,
            run=run,
            worktree_path=wt_path,
            target_sha=target_sha,
            head_sha=head_sha,
            round_num=1,
            active_lessons=[],
            immutability_guard=guard,
            coding_runner=Resolver(),
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert not result.resolved and "injected failure" in result.run.status_reason
        assert not _git(wt_path, "ls-files", "-u")
        assert not Path(_git(wt_path, "rev-parse", "--git-path", "MERGE_HEAD")).exists()
        assert all(
            s.status != fc_models.StepStatus.RUNNING for s in runtime_store.list_steps(run.id)
        )
        return

    class _ConflictTamperRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Any]) -> CodingResult:
            from forgecruise.specs import parse_spec_markdown

            tampered = original_raw.decode("utf-8").replace("pytest -q", "echo ok")
            assert parse_spec_markdown(tampered, slug=live_spec.slug).verify_cmd == "echo ok"
            if unconfirmed != "timeout_without_violation":
                spec_path.write_text(tampered, encoding="utf-8")
            tampered_evt.set()
            assert release_evt.wait(timeout=10.0), "Timed out waiting for conflict barrier"
            if unconfirmed in ("timeout", "timeout_without_violation"):
                from forgecruise.runners._protocol import RunnerTimeoutError

                timeout = RunnerTimeoutError("timeout", timeout_sec=5, elapsed_ms=5000)
                timeout.cancellation_confirmed = False
                raise timeout
            if unconfirmed:
                from forgecruise.ade.orca import OrcaCancellationUnconfirmedError

                raise OrcaCancellationUnconfirmedError("cancellation unconfirmed")
            return CodingResult(summary="tampered during conflict resolve", duration_ms=5)

    worker_out: dict[str, Any] = {}

    def _worker() -> None:
        try:
            worker_out["outcome"] = resolve_merge_conflict(
                engine.runtime,
                spec=live_spec,
                eval_spec=live_spec,
                run=run,
                worktree_path=wt_path,
                target_sha=target_sha,
                head_sha=head_sha,
                round_num=1,
                active_lessons=[],
                immutability_guard=guard,
                coding_runner=_ConflictTamperRunner(),
                stage="converge",
                handoff_stage=HandoffStage.CONVERGE,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            worker_out["error"] = exc

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        assert tampered_evt.wait(timeout=10.0), "Conflict runner never hit tamper barrier"
        # Concurrent readers must see ONLY the original untampered verify_cmd.
        assert spec_store.get_spec(live_spec.id).verify_cmd == "pytest -q"
        synced = engine.runtime.sync_specs()
        assert next(s for s in synced if s.id == live_spec.id).verify_cmd == "pytest -q"
        assert engine.poll_approved_prs(exclude_spec_ids={live_spec.id}) == []
    finally:
        release_evt.set()
        thread.join(timeout=15.0)

    assert "error" not in worker_out, f"Worker raised: {worker_out.get('error')}"
    outcome = worker_out["outcome"]
    assert outcome.resolved is False
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    if unconfirmed == "timeout_without_violation":
        assert outcome.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    else:
        assert outcome.run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert spec_path.read_bytes() == original_raw

    assert bool(_git(wt_path, "ls-files", "-u")) == bool(unconfirmed)
    if unconfirmed:
        assert "cancellation could not be confirmed" in outcome.run.status_reason
    # Guard unregistered after restore: non-guarded corruption now fails closed.
    spec_path.write_text("---\n[broken\n", encoding="utf-8")
    with pytest.raises(SpecValidationError):
        spec_store.get_spec(live_spec.id)
    spec_path.write_bytes(original_raw)


def test_fix_027_poll_approved_prs_short_circuits_before_sync_when_spec_excluded(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """`poll_approved_prs` returns `[]` with zero `sync_specs()` I/O when `spec_id` is excluded."""
    cfg = load_config(temp_repo)
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="short-circuit",
        title="Excluded spec short circuit",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    sync_calls = 0
    orig_sync = engine.runtime.sync_specs

    def _counting_sync() -> list[SpecContract]:
        nonlocal sync_calls
        sync_calls += 1
        return orig_sync()

    engine.runtime.sync_specs = _counting_sync  # type: ignore[method-assign]
    try:
        # Case-insensitive match in exclude_spec_ids short-circuits with zero sync_specs calls.
        assert engine.poll_approved_prs(spec_id=spec.id, exclude_spec_ids={spec.id.lower()}) == []
        assert sync_calls == 0

        # Non-excluded spec_id proceeds to sync_specs normally.
        assert engine.poll_approved_prs(spec_id=spec.id, exclude_spec_ids={"FIX-999"}) == []
        assert sync_calls == 1
    finally:
        engine.runtime.sync_specs = orig_sync  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# FIX-032: Reuse verified dispatch local verification in same-host FULL after Auto-Fix
# ---------------------------------------------------------------------------


def test_fix_032_verify_env_equivalence_snapshot_excludes_ephemeral_home_and_detects_drift(
    temp_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`verify_env_equivalence_snapshot` ignores disposable HOME while catching real env drift."""
    cfg = load_config(temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        verify_env_allowlist=["HTTP_PROXY", "NO_PROXY"],
    )
    wt_path, _ = sandbox.prepare_worktree("FIX-090", "fc/FIX-090-env", "main")

    snap_a = sandbox.verify_env_equivalence_snapshot(
        wt_path, base_env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp/home-a"}
    )
    snap_b = sandbox.verify_env_equivalence_snapshot(
        wt_path, base_env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp/home-b"}
    )
    assert snap_a == snap_b

    snap_lang = sandbox.verify_env_equivalence_snapshot(
        wt_path, base_env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "HOME": "/tmp/home-a"}
    )
    assert snap_lang != snap_a

    snap_proxy = sandbox.verify_env_equivalence_snapshot(
        wt_path,
        base_env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HTTP_PROXY": "http://127.0.0.1:8080",
        },
    )
    assert snap_proxy != snap_a

    monkeypatch.setattr(sandbox, "prepend_worktree_pythonpath", True)
    snap_pp = sandbox.verify_env_equivalence_snapshot(
        wt_path, base_env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    )
    assert snap_pp != snap_a


@pytest.mark.parametrize("fast_verify_cmd", [None, "true"])
@pytest.mark.parametrize("distinct_reviewer", [False, True])
def test_fix_032_round1_verify_only_reuse_skips_redundant_local_verify_and_runs_full_review(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    fast_verify_cmd: str | None,
    distinct_reviewer: bool,
) -> None:
    """Round >= 1 clean Dispatch reuses local verify in Converge while running full review."""
    branch_name = (
        f"feat/f32-{'fast' if fast_verify_cmd else 'nofast'}-{'d' if distinct_reviewer else 's'}"
    )
    _create_branch(temp_repo, branch_name)
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        coding_effort=ReasoningEffort.LOW,
        converge_model="converge-m",
        converge_effort=ReasoningEffort.HIGH,
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        default_verify_cmd="pytest -q",
        fast_verify_cmd=fast_verify_cmd,
    )

    verify_cmds: list[str] = []
    pr_comments: list[str] = []
    pr_bodies: list[str] = []
    converge_entry_verify_ms: list[int] = []
    converge_review_boundary_audited_before: list[bool] = []
    converge_review_requests: list[ReviewRequest] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            res = super().run_verify(worktree_path, verify_cmd, **kwargs)
            fixed_ms = 123 if verify_cmd == "pytest -q" else 17
            return res.model_copy(update={"duration_ms": fixed_ms})

    class _TrackingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs: Any) -> PullRequestInfo:
            pr_bodies.append(str(kwargs.get("body", "")))
            return super().ensure_pull_request(**kwargs)

        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    r0_blocker = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/f32.py",
        line=1,
        title="Dispatch round-0 blocker",
        detail="Set READY = True.",
    )
    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/f32.py": "READY = False\n"},
                autofix_files_by_round={1: {"app/f32.py": "READY = True\n"}},
            )
        }
    )

    class _ReviewTracker(MockRunner):
        def __init__(self, tag: str, scenarios: dict[str, MockScenario] | None = None) -> None:
            super().__init__(scenarios)
            self.tag = tag

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            if request.stage == "converge":
                converge_review_requests.append(request)
                live = runtime_store.get_run(request.run_id)
                assert live is not None and live.boundary_check is not None
                converge_review_boundary_audited_before.append(
                    live.boundary_check.audited_by_review
                )
                return ReviewResult(
                    summary=f"{self.tag} full converge review passed cleanly.",
                    findings=[],
                    duration_ms=29,
                )
            return super().run_review(request)

    dispatch_reviewer = _ReviewTracker(
        "dispatch_rev",
        {"FIX-001": MockScenario(findings_by_round={0: [r0_blocker], 1: []})},
    )
    converge_reviewer = _ReviewTracker("converge_rev") if distinct_reviewer else dispatch_reviewer
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=dispatch_reviewer,
        converge_runner=MockRunner(),
        converge_review_runner=converge_reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
        host=_TrackingHost(temp_repo, runtime_store),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-{'f' if fast_verify_cmd else 'n'}-{'d' if distinct_reviewer else 's'}",
        title="Reuse dispatch local verify after Auto-Fix",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _spy_conv_run(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge":
            converge_entry_verify_ms.append(kwargs["run"].verify_ms)
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _spy_conv_run  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert run.head_sha is not None and run.pr_number is not None

    # Exactly 1 full local verify_cmd on the final candidate; 0 redundant Converge fast verify
    assert verify_cmds.count("pytest -q") == 1
    assert verify_cmds.count("true") == (2 if fast_verify_cmd else 0)  # r0 + r1 dispatch only

    # Zero added verify_ms in Converge; accurate latest Dispatch verify duration retained
    assert len(converge_entry_verify_ms) == 1
    assert run.verify_ms == converge_entry_verify_ms[0]
    assert run.verify_ms == (123 + 34 if fast_verify_cmd else 123)

    # Full-scope Converge review ran without baseline and never pre-marked audited_by_review
    assert len(converge_review_requests) == 1
    assert converge_review_requests[0].prev_head_sha is None
    assert converge_review_requests[0].prior_findings == []
    assert converge_review_boundary_audited_before == [False]
    assert run.boundary_check is not None and run.boundary_check.audited_by_review is True

    # Timeline: 3 REVIEW steps (r0 fail, r1 pass, Converge pass), no synthetic Converge VERIFY step
    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    review_steps = [s for s in detail.steps if s.kind == StepKind.REVIEW]
    verify_steps = [s for s in detail.steps if s.kind == StepKind.VERIFY]
    assert len(review_steps) == 3
    assert [s.status for s in review_steps] == [
        StepStatus.FAILED,
        StepStatus.PASSED,
        StepStatus.PASSED,
    ]
    assert len(verify_steps) == (3 if fast_verify_cmd else 1)
    assert verify_steps[-1].duration_ms == 123
    assert verify_steps[-1].summary == "Local verification passed (pytest -q)"

    # Real Converge review comment (NEVER "reused dispatch evidence")
    assert len(pr_comments) == 1
    assert "full converge review passed cleanly." in pr_comments[0]
    assert "reused dispatch evidence" not in pr_comments[0].lower()

    # Refreshed final PR body + fresh Converge verified_runs fingerprint
    assert len(pr_bodies) >= 2
    assert "- **Local verification:** Passed" in pr_bodies[-1]
    assert "- **Independent Review:** Passed" in pr_bodies[-1]
    converge_fp = engine.runtime.verification_fingerprint(
        spec_store.get_spec(spec.id), run.head_sha, "converge"
    )
    assert runtime_store.verification_matches(run.id, converge_fp)


@pytest.mark.parametrize(
    "council_case",
    ["advisory", "blocking_approve", "blocking_reject_then_autofix"],
)
def test_fix_032_round1_verify_only_preserves_advisory_and_blocking_council(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    council_case: str,
) -> None:
    """Round >= 1 verify-only preserves post-CI Advisory Council and full Blocking Council."""
    from forgecruise.config import CouncilPolicyConfig

    base_cfg = load_config(temp_repo)
    council_mode = "advisory" if council_case == "advisory" else "blocking"
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        max_autofix_rounds=3,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
        review_policy=base_cfg.review_policy.model_copy(
            update={
                "council": CouncilPolicyConfig(
                    mode=council_mode,
                    seats=2,
                    max_parallel_seats=2,
                    on_protected_branches=True,
                    auto_detect_peer_runner=False,
                )
            }
        ),
    )

    verify_cmds: list[str] = []
    pr_comments: list[str] = []
    review_stages: list[tuple[str, int, str | None]] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _CommentHost(LocalGitAdapter):
        def post_comment(self, *, pr_number: int, body: str) -> None:
            pr_comments.append(body)
            super().post_comment(pr_number=pr_number, body=body)

    class _CouncilReviewer(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            review_stages.append((request.stage, request.round_num, request.prev_head_sha))
            if request.stage == "dispatch" and request.round_num == 0:
                return ReviewResult(
                    summary="Dispatch r0 blocker",
                    findings=[
                        fc_models.ReviewFinding(
                            id="d-r0-b1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            title="Dispatch blocker",
                            detail="Fix value in round 1.",
                            file_path="app/cmod.py",
                            line=1,
                        )
                    ],
                    duration_ms=10,
                )
            if (
                council_case == "blocking_reject_then_autofix"
                and "-seat-" in request.run_id
                and request.round_num == 1
            ):
                return ReviewResult(
                    summary="Blocking council rejected r1",
                    findings=[
                        fc_models.ReviewFinding(
                            id="c-r1-b1",
                            run_id=request.run_id,
                            round_num=1,
                            severity=FindingSeverity.BLOCKER,
                            title="Council blocker",
                            detail="Fix value in round 2.",
                            file_path="app/cmod.py",
                            line=1,
                        )
                    ],
                    duration_ms=10,
                )
            return ReviewResult(summary="Clean review", findings=[], duration_ms=10)

    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/cmod.py": "V = 0\n"},
                autofix_files_by_round={1: {"app/cmod.py": "V = 1\n"}},
            )
        }
    )
    converge_coder = MockRunner(
        {"FIX-001": MockScenario(autofix_files_by_round={2: {"app/cmod.py": "V = 2\n"}})}
    )
    reviewer = _CouncilReviewer()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=converge_coder,
        converge_review_runner=reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
        host=_CommentHost(temp_repo, runtime_store),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-c-{council_case.replace('_', '-')[:16]}",
        title=f"Council {council_case}",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert not any("reused dispatch evidence" in c.lower() for c in pr_comments)

    council_evs = runtime_store.list_events_by_types(["review.council_completed"], run_ids=[run.id])
    if council_case == "blocking_reject_then_autofix":
        assert len(council_evs) >= 1
        assert all(ev.payload["mode"] == council_mode for ev in council_evs)
    else:
        assert len(council_evs) == 1
        assert council_evs[0].payload["mode"] == council_mode

    if council_case in {"advisory", "blocking_approve"}:
        # Local full verify_cmd executed ONCE (in Dispatch r1); 0 redundant Converge fast verify
        assert verify_cmds == ["true", "true", "pytest -q"]
        if council_case == "advisory":
            # 1 dispatch r0 + 1 dispatch r1 + 1 converge r1 + 2 advisory council seats
            assert len(review_stages) >= 5
            assert any("advisory" in c.lower() for c in pr_comments)
        else:
            # 1 dispatch r0 + 1 dispatch r1 + 2 blocking council seats
            assert len(review_stages) >= 4
    else:
        # Blocking council rejected r1 -> proof cleared -> r2 ran fresh fast_verify + verify_cmd
        assert verify_cmds == ["true", "true", "pytest -q", "true", "pytest -q"]


@pytest.mark.parametrize("disruption", ["converge_review_autofix", "conflict_resolution"])
def test_fix_032_round1_post_review_autofix_and_conflict_clear_verify_only_proof(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    disruption: str,
) -> None:
    """Converge Auto-Fix or conflict resolution clears verify_only proof and runs fresh checks."""
    branch_name = f"feat/f32-clr-{disruption[:10]}"
    _create_branch(temp_repo, branch_name)
    if disruption == "conflict_resolution":
        _commit_on_branch(temp_repo, branch_name, "app/shared.py", "VAL = 'base'\n", "chore: seed")

    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        max_autofix_rounds=3,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
        auto_resolve_conflicts=(disruption == "conflict_resolution"),
        max_conflict_resolve_rounds=2 if disruption == "conflict_resolution" else 0,
    )

    verify_cmds: list[str] = []
    converge_coding_calls: list[int] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            converge_coding_calls.append(request.round_num)
            if disruption == "conflict_resolution":
                (request.worktree_path / "app" / "shared.py").write_text(
                    "VAL = 'resolved'\n", encoding="utf-8"
                )
                return CodingResult(summary="resolved conflict", duration_ms=10)
            return super().run_coding(request, active_lessons)

    class _Reviewer(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            if request.stage == "dispatch" and request.round_num == 0:
                return ReviewResult(
                    summary="dispatch blocker",
                    findings=[
                        fc_models.ReviewFinding(
                            id="d0-1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.BLOCKER,
                            title="Dispatch blocker",
                            detail="Fix in r1.",
                            file_path="app/shared.py",
                            line=1,
                        )
                    ],
                    duration_ms=10,
                )
            if (
                disruption == "converge_review_autofix"
                and request.stage == "converge"
                and request.round_num == 1
            ):
                return ReviewResult(
                    summary="converge blocker",
                    findings=[
                        fc_models.ReviewFinding(
                            id="c1-1",
                            run_id=request.run_id,
                            round_num=1,
                            severity=FindingSeverity.BLOCKER,
                            title="Converge blocker",
                            detail="Fix in r2.",
                            file_path="app/shared.py",
                            line=1,
                        )
                    ],
                    duration_ms=10,
                )
            return ReviewResult(summary="clean", findings=[], duration_ms=10)

    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/shared.py": "VAL = 'r0'\n"},
                autofix_files_by_round={1: {"app/shared.py": "VAL = 'ours'\n"}},
            )
        }
    )
    converge_coder = _ConvergeCoder(
        {"FIX-001": MockScenario(autofix_files_by_round={2: {"app/shared.py": "VAL = 'r2'\n"}})}
    )
    reviewer = _Reviewer()
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=converge_coder,
        converge_review_runner=reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-clr-{disruption.replace('_', '-')[:16]}",
        title=f"Clear proof on {disruption}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _inject_conflict(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge" and disruption == "conflict_resolution":
            _commit_on_branch(
                temp_repo, branch_name, "app/shared.py", "VAL = 'theirs'\n", "chore: conflict"
            )
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _inject_conflict  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED, runs[0].status_reason
    assert len(converge_coding_calls) == 1
    # Dispatch r0 fast, r1 fast + full; repaired commit ran fresh fast + full!
    assert verify_cmds == ["true", "true", "pytest -q", "true", "pytest -q"]


def test_fix_032_round1_remote_ci_failure_records_none_local_exit_and_reruns_local_checks(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Same-head Remote CI failure on verify_only records local_exit_code=None and reruns checks."""
    _create_branch(temp_repo, "feat/f32-ci-fail")
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        coding_effort=ReasoningEffort.LOW,
        converge_model="converge-m",
        converge_effort=ReasoningEffort.HIGH,
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        max_autofix_rounds=3,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )

    verify_cmds: list[str] = []
    coding_log: list[tuple[str, int]] = []
    failed_sha: list[str] = []

    class _DispatchCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("dispatch", request.round_num))
            return super().run_coding(request, active_lessons)

    class _ConvergeCoder(MockRunner):
        def run_coding(self, request: CodingRequest, active_lessons: Any) -> CodingResult:
            coding_log.append(("converge", request.round_num))
            return super().run_coding(request, active_lessons)

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    class _CiFailFirstHost(LocalGitAdapter):
        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            if not failed_sha:
                failed_sha.append(pr.head_sha)
            if pr.head_sha == failed_sha[0]:
                return pr.model_copy(
                    update={
                        "checks_status": CheckStatus.FAILED,
                        "checks_summary": "remote-ci-job failed on r1",
                    }
                )
            return pr

        def get_failed_checks_log(
            self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
        ) -> str:
            return "AssertionError: remote integration check failed on r1"

    r0_blocker = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/ci32.py",
        line=1,
        title="Dispatch r0 blocker",
        detail="Set V = 1.",
    )
    dispatch_coder = _DispatchCoder(
        {
            "FIX-001": MockScenario(
                initial_files={"app/ci32.py": "V = 0\n"},
                autofix_files_by_round={1: {"app/ci32.py": "V = 1\n"}},
            )
        }
    )
    converge_coder = _ConvergeCoder(
        {"FIX-001": MockScenario(autofix_files_by_round={2: {"app/ci32.py": "V = 2\n"}})}
    )
    reviewer = MockRunner({"FIX-001": MockScenario(findings_by_round={0: [r0_blocker], 1: []})})
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=converge_coder,
        converge_review_runner=reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
        host=_CiFailFirstHost(temp_repo, runtime_store),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="f32-ci-fail",
        title="Remote CI fail after verify_only reuse",
        target_branch="feat/f32-ci-fail",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason
    assert len(failed_sha) == 1 and run.head_sha != failed_sha[0]
    assert coding_log == [("dispatch", 0), ("dispatch", 1), ("converge", 2)]
    # Dispatch r0/r1 ran fast+full; Converge r1 skipped verify -> CI failed -> r2 ran fast+full
    assert verify_cmds == ["true", "true", "pytest -q", "true", "pytest -q"]

    detail = runtime_store.get_run_detail(run.id)
    assert detail is not None
    ci_fail_steps = [
        s
        for s in detail.steps
        if s.kind == StepKind.VERIFY and s.remote_checks_status == CheckStatus.FAILED
    ]
    assert len(ci_fail_steps) == 1
    assert ci_fail_steps[0].local_exit_code is None
    assert "remote integration check failed on r1" in ci_fail_steps[0].output_excerpt


@pytest.mark.parametrize(
    "integrity_case",
    ["dirty_tracked", "dirty_untracked", "untrusted_ignored", "tampered_spec"],
)
def test_fix_032_pre_step5_integrity_violations_pause_immediately(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    monkeypatch: pytest.MonkeyPatch,
    integrity_case: str,
) -> None:
    """Dirty worktree, untrusted ignored input, or tampered spec before Step 5 takes Gate #2."""
    from forgecruise.engine import _convergence_ops as conv_ops

    branch_name = f"feat/f32-int-{integrity_case[:10]}"
    _create_branch(temp_repo, branch_name)
    if integrity_case == "untrusted_ignored":
        _commit_on_branch(temp_repo, branch_name, ".gitignore", "*.ignored\n", "chore: gitignore")

    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )
    verify_cmds: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    r0_blocker = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/int32.py",
        line=1,
        title="Dispatch r0 blocker",
        detail="Set V = 1.",
    )
    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/int32.py": "V = 0\n"},
                autofix_files_by_round={1: {"app/int32.py": "V = 1\n"}},
            )
        }
    )
    reviewer = MockRunner({"FIX-001": MockScenario(findings_by_round={0: [r0_blocker], 1: []})})
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=MockRunner(),
        converge_review_runner=reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-int-{integrity_case.replace('_', '-')[:16]}",
        title=f"Pre-Step-5 integrity {integrity_case}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec = spec_store.mark_ready(spec.id)
    spec_path = spec_store.resolve_spec_path(spec)
    original_spec_bytes = spec_path.read_bytes()

    orig_step5 = conv_ops.run_step5_verify_with_revalidation
    injected = False

    def _tamper_before_step5(*args: Any, **kwargs: Any) -> Any:
        nonlocal injected
        skips = args[2]
        candidate = args[4]
        wt = candidate[0]
        if not injected and skips.verify_only_proof is not None:
            injected = True
            if integrity_case == "dirty_tracked":
                (wt / "app" / "int32.py").write_text("V = 999\n", encoding="utf-8")
            elif integrity_case == "dirty_untracked":
                (wt / "app" / "dirty_new.py").write_text("D = 1\n", encoding="utf-8")
            elif integrity_case == "untrusted_ignored":
                (wt / "leak.ignored").write_text("LEAK = 1\n", encoding="utf-8")
            elif integrity_case == "tampered_spec":
                tampered_bytes = original_spec_bytes + b"\n<!-- tampered before step 5 -->\n"
                assert tampered_bytes != original_spec_bytes
                spec_path.write_bytes(tampered_bytes)
        return orig_step5(*args, **kwargs)

    monkeypatch.setattr(conv_ops, "run_step5_verify_with_revalidation", _tamper_before_step5)

    runs = engine.tick(spec_id=spec.id)
    assert injected is True
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    # Zero Converge fast/full verify ran
    assert verify_cmds == ["true", "true", "pytest -q"]
    assert run.boundary_check is not None
    expected_reason = {
        "dirty_tracked": fc_models.BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE,
        "dirty_untracked": fc_models.BoundaryNonWaivableReason.UNCOMMITTED_OR_INCOMPLETE_TREE,
        "untrusted_ignored": fc_models.BoundaryNonWaivableReason.UNTRUSTED_IGNORED_INPUT,
        "tampered_spec": fc_models.BoundaryNonWaivableReason.SPEC_TAMPERED,
    }[integrity_case]
    assert expected_reason in run.boundary_check.nonwaivable_reasons
    if integrity_case == "tampered_spec":
        assert spec_path.read_bytes() == original_spec_bytes


@pytest.mark.parametrize(
    "drift_case",
    [
        "head_sha",
        "base_sha",
        "verify_cmd",
        "fast_verify_cmd",
        "verify_with_trial_merge",
        "sanitized_verify_env",
    ],
)
def test_fix_032_pre_step5_benign_drift_restarts_before_fast_verify_and_review(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    monkeypatch: pytest.MonkeyPatch,
    drift_case: str,
) -> None:
    """Benign drift before Step 5 invalidates verify_only and restarts before fast_verify."""
    from dataclasses import replace as dc_replace

    from forgecruise.engine import _convergence_ops as conv_ops

    branch_name = f"feat/f32-drf-{drift_case[:10]}"
    _create_branch(temp_repo, branch_name)
    if drift_case == "base_sha":
        _commit_on_branch(temp_repo, branch_name, "app/seed.py", "S = 1\n", "chore: seed")

    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )

    events: list[str] = []
    converge_review_calls: list[ReviewRequest] = []
    trial_merge_cmds: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            events.append(f"verify:{verify_cmd}")
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            trial_merge_cmds.append(verify_cmd)
            events.append(f"trial_verify:{verify_cmd}")
            return super().run_verify_with_trial_merge(
                worktree_path, target_branch, verify_cmd, **kwargs
            )

    r0_blocker = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/drf32.py",
        line=1,
        title="Dispatch r0 blocker",
        detail="Set V = 1.",
    )
    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/drf32.py": "V = 0\n"},
                autofix_files_by_round={1: {"app/drf32.py": "V = 1\n"}},
            )
        }
    )

    class _Reviewer(MockRunner):
        def run_review(self, request: ReviewRequest) -> ReviewResult:
            events.append(f"review:{request.stage}:{request.round_num}:{request.head_sha[:8]}")
            if request.stage == "converge":
                converge_review_calls.append(request)
                return ReviewResult(summary="converge ok", findings=[], duration_ms=10)
            return super().run_review(request)

    reviewer = _Reviewer({"FIX-001": MockScenario(findings_by_round={0: [r0_blocker], 1: []})})
    sandbox = _TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths)
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=MockRunner(),
        converge_review_runner=reviewer,
        sandbox=sandbox,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-drf-{drift_case.replace('_', '-')[:16]}",
        title=f"Pre-Step-5 benign drift {drift_case}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_step5 = conv_ops.run_step5_verify_with_revalidation
    drifted = False
    new_head_sha: list[str] = []

    def _inject_drift_before_step5(*args: Any, **kwargs: Any) -> Any:
        nonlocal drifted
        args_list = list(args)
        skips = args_list[2]
        candidate = args_list[4]
        wt, cur_base = candidate[0], candidate[1]
        if not drifted and skips.verify_only_proof is not None:
            drifted = True
            if drift_case == "head_sha":
                (wt / "app" / "drf32.py").write_text("V = 2\n", encoding="utf-8")
                _git(wt, "add", "app/drf32.py")
                _git(wt, "commit", "-m", "chore: clean head drift before step 5")
                new_head_sha.append(_git(wt, "rev-parse", "HEAD"))
            elif drift_case == "base_sha":
                parent_sha = _git(wt, "rev-parse", f"{cur_base}~1")
                cur_run = runtime_store.get_run(args_list[5].id)
                assert cur_run is not None
                runtime_store.update_run(cur_run.model_copy(update={"base_sha": parent_sha}))
            elif drift_case == "verify_cmd":
                engine.runtime.config = engine.runtime.config.model_copy(
                    update={"converge_verify_cmd": "pytest -q -k test_"}
                )
            elif drift_case == "fast_verify_cmd":
                engine.runtime.config = engine.runtime.config.model_copy(
                    update={"fast_verify_cmd": "python3 -c 'pass'"}
                )
            elif drift_case == "verify_with_trial_merge":
                args_list[9] = dc_replace(args_list[9], verify_with_trial_merge=True)
            elif drift_case == "sanitized_verify_env":
                monkeypatch.setenv("LANG", "en_US.UTF-8")
        return orig_step5(*args_list, **kwargs)

    monkeypatch.setattr(conv_ops, "run_step5_verify_with_revalidation", _inject_drift_before_step5)

    if drift_case == "sanitized_verify_env":
        monkeypatch.setenv("LANG", "C.UTF-8")

    runs = engine.tick(spec_id=spec.id)
    assert drifted is True
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.MERGED, run.status_reason

    # Restart MUST have run a second full-scope Converge review AND fast_verify_cmd BEFORE Step 5!
    assert len(converge_review_calls) == 2
    assert converge_review_calls[1].prev_head_sha is None
    assert converge_review_calls[1].prior_findings == []

    first_conv_rev = next(i for i, ev in enumerate(events) if ev.startswith("review:converge:"))
    post_first_rev = events[first_conv_rev + 1 :]
    expected_fast = "verify:python3 -c 'pass'" if drift_case == "fast_verify_cmd" else "verify:true"
    expected_full = (
        "verify:pytest -q -k test_" if drift_case == "verify_cmd" else "verify:pytest -q"
    )
    assert expected_fast in post_first_rev
    assert expected_full in post_first_rev
    second_conv_rev = next(
        i for i, ev in enumerate(post_first_rev) if ev.startswith("review:converge:")
    )
    # Fast verify ran BEFORE the restarted full review, and full verify ran AFTER it!
    assert post_first_rev.index(expected_fast) < second_conv_rev
    assert second_conv_rev < post_first_rev.index(expected_full)

    if drift_case == "head_sha":
        assert len(new_head_sha) == 1
        assert run.head_sha == new_head_sha[0]
        assert converge_review_calls[1].head_sha == new_head_sha[0]


@pytest.mark.parametrize(
    "round0_case", ["distinct_reviewer", "advisory_council", "blocking_council"]
)
def test_fix_032_round0_mismatch_preserves_fix023_two_full_executions_fallback(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    round0_case: str,
) -> None:
    """At round_num == 0, reviewer/Council mismatch keeps FIX-023 fallback (never verify_only)."""
    from forgecruise.config import CouncilPolicyConfig

    target_branch = "main" if "council" in round0_case else "feat/f32-r0-fallback"
    if target_branch != "main":
        _create_branch(temp_repo, target_branch)

    base_cfg = load_config(temp_repo)
    review_policy = base_cfg.review_policy
    if "council" in round0_case:
        review_policy = review_policy.model_copy(
            update={
                "council": CouncilPolicyConfig(
                    mode="advisory" if round0_case == "advisory_council" else "blocking",
                    seats=2,
                    max_parallel_seats=2,
                    on_protected_branches=True,
                    auto_detect_peer_runner=False,
                )
            }
        )
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
        review_policy=review_policy,
    )

    verify_cmds: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

    d_rev = MockRunner()
    c_rev = MockRunner() if round0_case == "distinct_reviewer" else d_rev
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=MockRunner(),
        review_runner=d_rev,
        converge_runner=MockRunner(),
        converge_review_runner=c_rev,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-r0-{round0_case.replace('_', '-')[:16]}",
        title=f"Round 0 fallback {round0_case}",
        target_branch=target_branch,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    expected_phase = RunPhase.NEEDS_HUMAN if "council" in round0_case else RunPhase.MERGED
    assert runs[0].phase == expected_phase, runs[0].status_reason
    # Both dispatch AND converge executed fast + full verify_cmd (never verify_only at r0)
    assert verify_cmds == ["true", "pytest -q", "true", "pytest -q"]


@pytest.mark.parametrize("pin_case", ["post_verify_mutating_step", "converge_entry_trial_merge"])
def test_fix_032_pinned_step_tamper_and_entry_trial_merge_invalidate_verify_only(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    pin_case: str,
) -> None:
    """Mutating step after pinned Dispatch verify or trial-merge entry disables verify_only."""
    from dataclasses import replace as dc_replace

    branch_name = f"feat/f32-pin-{pin_case[:12]}"
    _create_branch(temp_repo, branch_name)
    cfg = _init_fc_repo(
        temp_repo,
        coding_model="dispatch-m",
        converge_model="converge-m",
        review_runner=RunnerKind.MOCK,
        review_model="shared-rev",
        converge_runner=RunnerKind.MOCK,
        max_dispatch_autofix_rounds=2,
        default_verify_cmd="pytest -q",
        fast_verify_cmd="true",
    )

    verify_cmds: list[str] = []
    trial_cmds: list[str] = []

    class _TrackingSandbox(GitWorktreeSandbox):
        def run_verify(
            self, worktree_path: Path, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            verify_cmds.append(verify_cmd)
            return super().run_verify(worktree_path, verify_cmd, **kwargs)

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: Any
        ) -> fc_models.CommandExecutionResult:
            trial_cmds.append(verify_cmd)
            return super().run_verify_with_trial_merge(
                worktree_path, target_branch, verify_cmd, **kwargs
            )

    r0_blocker = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/pin32.py",
        line=1,
        title="Dispatch r0 blocker",
        detail="Set V = 1.",
    )
    dispatch_coder = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/pin32.py": "V = 0\n"},
                autofix_files_by_round={1: {"app/pin32.py": "V = 1\n"}},
            )
        }
    )
    reviewer = MockRunner({"FIX-001": MockScenario(findings_by_round={0: [r0_blocker], 1: []})})
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=dispatch_coder,
        review_runner=reviewer,
        converge_runner=MockRunner(),
        converge_review_runner=reviewer,
        sandbox=_TrackingSandbox(temp_repo, protected_paths=cfg.protected_paths),
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug=f"f32-pin-{pin_case.replace('_', '-')[:16]}",
        title=f"Pin check {pin_case}",
        target_branch=branch_name,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _mutate_converge_entry(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge":
            if pin_case == "post_verify_mutating_step":
                engine.runtime.record_step(
                    kwargs["run"].id,
                    1,
                    StepKind.RECOVERY,
                    StepStatus.PASSED,
                    "Unexpected recovery step after Dispatch verify",
                )
            elif pin_case == "converge_entry_trial_merge":
                kwargs["cfg"] = dc_replace(kwargs["cfg"], verify_with_trial_merge=True)
        return orig_conv_run(*args, **kwargs)

    engine.convergence.run = _mutate_converge_entry  # type: ignore[method-assign]

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED, runs[0].status_reason
    # verify_only was invalidated at entry -> Converge ran fresh fast_verify + full verify!
    assert verify_cmds == ["true", "true", "pytest -q", "true", "pytest -q"]
    if pin_case == "converge_entry_trial_merge":
        assert trial_cmds == ["pytest -q"]


def test_feat_066_docker_exec_disables_two_pass_same_run_dispatch_reuse(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Non-reusable `verify_executor` disables two-pass FULL Dispatch verify reuse."""
    from forgecruise.config import (
        ContainerMountMapping,
        VerifyExecutorConfig,
        VerifyExecutorMode,
    )
    from forgecruise.verify_executors import (
        VerifyExecutionRequest,
        verify_executor_config_fingerprint,
    )
    from forgecruise.workspace import BoundedSubprocessResult

    exec_cfg = VerifyExecutorConfig(
        mode=VerifyExecutorMode.DOCKER_EXEC,
        container="stateful-dev",
        mount_mappings=[ContainerMountMapping(host_prefix="/opt/wt", container_prefix="/ws")],
    )
    executed: list[str] = []

    class _DockerExecStub:
        @property
        def mode(self) -> VerifyExecutorMode:
            return VerifyExecutorMode.DOCKER_EXEC

        @property
        def requires_clean_detached_checkout(self) -> bool:
            return True

        def execute(self, request: VerifyExecutionRequest) -> BoundedSubprocessResult:
            executed.append(request.verify_cmd)
            return BoundedSubprocessResult(returncode=0, stdout="ok\n", stderr="", duration_ms=1)

        def config_fingerprint(self) -> str:
            return verify_executor_config_fingerprint(exec_cfg)

        def runtime_identity(self) -> str | None:
            return "cid-stateful"

        def allows_same_host_reuse(self) -> bool:
            return False

        def allows_cross_host_reuse(self) -> bool:
            return False

    cfg = ProjectConfig(
        default_verify_cmd="pytest -q",
        coding_model="model-dispatch",
        converge_model="model-converge",
        protected_branches=[],
        verify_executor=exec_cfg,
    )
    coder = MockRunner({"FIX-001": MockScenario(initial_files={"app/m.py": "X = 1\n"})})
    reviewer = MockRunner({"FIX-001": MockScenario()})
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        verify_executor=_DockerExecStub(),
    )
    engine, spec_store, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=coder,
        review_runner=reviewer,
        converge_runner=MockRunner(),
        converge_review_runner=reviewer,
        sandbox=sandbox,
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="no-reuse-exec",
        title="No reuse exec",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.MERGED, runs[0].status_reason
    # Both Dispatch and Converge executed verify_cmd independently (zero reuse).
    assert executed == ["pytest -q", "pytest -q"]


def test_merge_queue_preserves_unprotected_rules_and_publishes_trial_merge_commit_status(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from forgecruise.engine._merge_trial import is_pr_checks_and_approval_ready
    from forgecruise.models import PullRequestState

    cfg = ProjectConfig(
        default_verify_cmd="true",
        protected_branches=["main"],
        require_checks_on_unprotected=False,
        publish_commit_status=True,
        commit_status_context="forgecruise/verify",
    )
    engine, spec_store, _, host = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        runner=MockRunner({"FIX-001": MockScenario(initial_files={"app/m.py": "X = 1\n"})}),
    )
    rt = engine.runtime

    # Unprotected branch rules: PENDING does not block when require_checks_on_unprotected=False,
    # FAILED always blocks, and require_checks_on_unprotected=True requires PASSED.
    pr_pending = PullRequestInfo(
        number=1,
        url="local://pr/1",
        branch_name="fc/FIX-001-dev",
        target_branch="dev",
        head_sha="a" * 40,
        state=PullRequestState.OPEN,
        approved=False,
        checks_status=CheckStatus.PENDING,
        mergeable=True,
    )
    assert is_pr_checks_and_approval_ready(rt, "dev", pr_pending) is True
    assert (
        is_pr_checks_and_approval_ready(
            rt, "dev", pr_pending.model_copy(update={"checks_status": CheckStatus.FAILED})
        )
        is False
    )
    rt.config = cfg.model_copy(update={"require_checks_on_unprotected": True})
    assert is_pr_checks_and_approval_ready(rt, "dev", pr_pending) is False
    assert (
        is_pr_checks_and_approval_ready(
            rt, "dev", pr_pending.model_copy(update={"checks_status": CheckStatus.PASSED})
        )
        is True
    )

    # Full run with target drift publishes terminal success during trial_merge_verify
    rt.config = cfg.model_copy(update={"protected_branches": []})
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="trial-status",
        title="Trial merge status",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1 and runs[0].phase == RunPhase.MERGED
    assert runs[0].head_sha is not None
    statuses = host.pr_store.list_local_commit_statuses(sha=runs[0].head_sha)
    assert len(statuses) == 1
    assert statuses[0]["context"] == "forgecruise/verify"
    assert statuses[0]["state"] == "success"


def test_merge_queue_pre_cleanup_hold_and_pending_intent_retain_worktree(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HOLD or pending HOLD inside MergeQueue.land() pauses before MERGING & cleanup_worktrees()."""
    from forgecruise.engine import merge_queue as mq_mod
    from forgecruise.models import ControlIntentKind

    cfg = _init_fc_repo(temp_repo, protected_branches=[], default_verify_cmd="true")
    engine, spec_store, sandbox, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="hold-pre-cleanup",
        title="Pre-cleanup hold refusal",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    spec_path = temp_repo / spec.file_path
    original_spec_text = spec_path.read_text(encoding="utf-8")

    # Inject a pending HOLD intent right after freshness check completes (simulating a
    # concurrent HOLD arriving right before MERGING and cleanup_worktrees()).
    orig_eval = mq_mod.evaluate_branch_freshness_in_lock
    injected = False

    def _inject_pending_hold(*args: Any, **kwargs: Any) -> Any:
        nonlocal injected
        res = orig_eval(*args, **kwargs)
        if not injected:
            injected = True
            runtime_store.enqueue_intent(
                kind=ControlIntentKind.HOLD,
                spec_id=spec.id,
                payload={"reason": "late freeze before merge"},
                actor="ops-lead",
            )
        return res

    monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", _inject_pending_hold)

    seen_phases: list[RunPhase] = []
    orig_set_phase = engine.runtime.set_run_phase

    def _spy_set_phase(run: RunRecord, phase: RunPhase) -> RunRecord:
        seen_phases.append(phase)
        return orig_set_phase(run, phase)

    monkeypatch.setattr(engine.runtime, "set_run_phase", _spy_set_phase)

    cleanup_calls: list[Path] = []
    orig_cleanup = sandbox.cleanup_worktree

    def _spy_cleanup(wt: Path) -> None:
        cleanup_calls.append(wt)
        orig_cleanup(wt)

    monkeypatch.setattr(sandbox, "cleanup_worktree", _spy_cleanup)

    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1
    paused = runs[0]
    assert injected is True
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "spec_held" in paused.status_reason
    assert RunPhase.MERGING not in seen_phases
    assert cleanup_calls == []
    assert paused.worktree_path is not None and Path(paused.worktree_path).is_dir()
    assert spec_path.read_text(encoding="utf-8") == original_spec_text

    # Verify reason_code="spec_held" was recorded on run.needs_human event.
    nh_events = runtime_store.list_events_by_types(["run.needs_human"], run_ids=[paused.id])
    assert nh_events and nh_events[-1].payload.get("reason_code") == "spec_held"
    assert nh_events[-1].payload.get("pending_hold_intent") is True

    # Verification evidence remains intact!
    assert paused.head_sha is not None
    assert runtime_store.verification_matches(
        paused.id,
        engine.runtime.verification_fingerprint(
            spec_store.get_spec(spec.id),
            paused.head_sha,
            boundary_approval=paused.boundary_approval,
        ),
    )


def test_merge_queue_unhold_race_after_freshness_short_circuit_re_evaluates_and_lands(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UNHOLD racing between freshness short-circuit and pause_run_if_spec_held must not trip G3."""
    from forgecruise.engine import merge_queue as mq_mod

    cfg = _init_fc_repo(temp_repo, protected_branches=["main"], default_verify_cmd="true")
    engine, spec_store, _sandbox, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unhold-race",
        title="Unhold race during freshness check",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    runs = engine.tick(spec_id=spec.id)
    assert len(runs) == 1 and runs[0].pr_number is not None
    paused = runs[0]
    host.approve_pull_request(pr_number=paused.pr_number, approver="alice")
    pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
    assert pr is not None

    engine.hold_spec(spec.id, reason="brief freeze")

    orig_eval = mq_mod.evaluate_branch_freshness_in_lock
    eval_calls = 0

    def _racy_eval(*args: Any, **kwargs: Any) -> Any:
        nonlocal eval_calls
        eval_calls += 1
        res = orig_eval(*args, **kwargs)
        if eval_calls == 1:
            assert res.held is True
            assert res.cur_target_sha == ""
            # Simulate concurrent UNHOLD on scheduler main thread before pause_run_if_spec_held!
            runtime_store.apply_spec_hold(spec_id=spec.id, held=False, actor="ops")
        return res

    monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", _racy_eval)

    outcome = engine.merge_queue.land(spec, paused, pr, allow_drift_autofix=False)
    assert eval_calls == 2
    assert outcome.merged is True
    assert outcome.run.phase == RunPhase.MERGED
    assert outcome.run.needs_human_gate is None


def test_inflight_verify_profile_escalation_rejects_stale_result_before_status_and_verified_runs(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-verify escalation must discard stale pass before commit status or verified_runs."""
    from forgecruise.config import VerifyProfileRule

    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        publish_commit_status=True,
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="true",
            )
        ],
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="inflight-escalate",
        title="In-flight escalation guard",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    statuses_published: list[tuple[str, str]] = []
    host = LocalGitAdapter(temp_repo, runtime_store)
    orig_set_status = host.set_commit_status

    def _recording_status(sha: str, state: str, context: str, **kwargs: Any) -> Any:
        statuses_published.append((sha, state))
        return orig_set_status(sha, state, context, **kwargs)

    monkeypatch.setattr(host, "set_commit_status", _recording_status)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    orig_run_verify = sandbox.run_verify
    escalated_once = False

    def _escalating_run_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal escalated_once
        res = orig_run_verify(*args, **kwargs)
        if not escalated_once:
            escalated_once = True
            runtime_store.apply_spec_verify_profile(
                spec_id=spec.id,
                profile_name="strict",
                validator=lambda cur: (cur, -1, 50, True),
                actor="ops",
            )
        return res

    monkeypatch.setattr(sandbox, "run_verify", _escalating_run_verify)
    engine, _spec_store, _host, _sandbox = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        host=host,
        runner=MockRunner(),
    )
    engine.sandbox = sandbox
    engine.runtime.sandbox = sandbox
    engine.review_orchestrator.sandbox = sandbox

    run = engine.execute_spec(spec)
    assert escalated_once is True
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert "Stale in-flight verification rejected" in run.status_reason
    # Commit status must NEVER publish "success" for stale lower-profile verification!
    assert all(state != "success" for _sha, state in statuses_published)
    # verified_runs must NOT record the stale verification!
    assert (
        runtime_store.verification_matches(
            run.id, engine.runtime.verification_fingerprint(spec, run.head_sha)
        )
        is False
    )


@pytest.mark.parametrize(
    "enqueue_at", [0, 1, 2, 3], ids=["before-land", "pre-trial", "post-trial", "reservation"]
)
def test_merge_queue_blocks_pending_set_verify_profile_before_merging_and_cleanup(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch, enqueue_at: int
) -> None:
    """MergeQueue.land() blocks pending SET_VERIFY_PROFILE before MERGING and cleanup_worktrees."""
    from forgecruise.config import VerifyProfileRule

    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=["main"],
        default_verify_cmd="true",
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="true",
            )
        ],
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="pending-profile-land",
        title="Pending profile blocks merge before cleanup",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, _spec_store, _host, _sandbox = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        host=host,
        runner=MockRunner(),
    )
    paused = engine.execute_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert paused.pr_number is not None
    assert paused.worktree_path is not None
    wt_path = Path(paused.worktree_path)
    assert wt_path.exists()

    host.approve_pull_request(pr_number=paused.pr_number, approver="alice")
    pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
    assert pr is not None

    def enqueue_profile() -> None:
        runtime_store.enqueue_intent(
            kind=fc_models.ControlIntentKind.SET_VERIFY_PROFILE,
            spec_id=spec.id,
            payload={"profile": "strict"},
            actor="ops",
        )

    if enqueue_at == 0:
        enqueue_profile()
    else:
        # Force a trial merge, then race each of the three landing approval checks.
        _commit_on_branch(temp_repo, "main", "app/drift.py", "D = 1\n", "feat: drift")
        approval_error = engine.runtime.approval_error
        checks = 0

        def check_approval(*args: Any, **kwargs: Any) -> str | None:
            nonlocal checks
            checks += 1
            if checks == enqueue_at:
                enqueue_profile()
            return approval_error(*args, **kwargs)

        monkeypatch.setattr(engine.runtime, "approval_error", check_approval)

    outcome = engine.merge_queue.land(spec, paused, pr, worktree_path=wt_path)
    assert outcome.merged is False
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    assert outcome.run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert "verify_profile_escalation_pending" in outcome.run.status_reason
    # Worktree must still exist (never cleaned up before pending-intent recheck)!
    assert wt_path.exists()
    # Run must never have entered RunPhase.MERGING!
    phase_events = runtime_store.list_events_by_types(["run.phase_changed"], run_ids=[paused.id])
    assert all(ev.payload.get("phase") != RunPhase.MERGING.value for ev in phase_events)


def test_reused_skip_local_escalation_during_ci_poll_cannot_forge_verified_runs(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Escalation during skip_local=True CI poll fails closed and never writes verified_runs."""
    from forgecruise.config import VerifyProfileRule
    from forgecruise.engine import _convergence_ops as conv_ops

    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="false",
            )
        ],
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, spec_store, sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="skip-local-forge",
        title="Skip local escalation guard",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # Create a verified prior run at head_sha with lower profile.
    branch = f"fc/{spec.id}-{spec.slug}"
    wt, base_sha = sandbox.prepare_worktree(spec.id, branch, "main")
    try:
        (wt / "app" / "f1.py").write_text("F1 = 1\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, "fix: f1")
    finally:
        sandbox.cleanup_worktree(wt)
    pr = host.ensure_pull_request(
        spec=spec, branch_name=branch, target_branch="main", head_sha=head_sha, body="pr"
    )
    prior_run = runtime_store.create_run(
        RunRecord(
            id="run-prior-low",
            spec_id=spec.id,
            phase=RunPhase.ABORTED,
            branch_name=branch,
            target_branch="main",
            base_sha=base_sha,
            head_sha=head_sha,
            pr_number=pr.number,
            pr_url=pr.url,
            executor_host=cfg.resolved_host_id(),
        )
    )
    low_fp = engine.runtime.verification_fingerprint(spec, head_sha, stage="converge")
    runtime_store.record_verification(prior_run.id, low_fp)
    low_vprof = engine.runtime.resolve_verify_profile(spec, stage="converge")
    handoff = HandoffEnvelope(
        project_id=cfg.project_name,
        spec_id=spec.id,
        spec_sha=compute_spec_sha(spec),
        executor_host=cfg.resolved_host_id(),
        stage=HandoffStage.HANDOFF,
        state=HandoffState.READY_FOR_CONVERGE,
        branch_name=branch,
        pr_number=pr.number,
        pr_url=pr.url,
        head_sha=head_sha,
        reviewed_head_sha=head_sha,
        review_profile=engine.runtime.resolve_review_profile(stage="converge", spec=spec),
        verify_profile=low_vprof,
    )

    # Escalate and settle `strict` mid-poll_pr_for_head_sha while skip_local=True!
    orig_poll = conv_ops.poll_pr_for_head_sha
    escalated_during_poll = False

    def _escalating_poll(*args: Any, **kwargs: Any) -> Any:
        nonlocal escalated_during_poll
        if not escalated_during_poll:
            escalated_during_poll = True
            engine.set_verify_profile(spec.id, profile="strict")
        return orig_poll(*args, **kwargs)

    monkeypatch.setattr(conv_ops, "poll_pr_for_head_sha", _escalating_poll)
    res_run = engine.converge_spec(spec, handoff=handoff, pr=pr, resume_verified_head_sha=head_sha)
    assert escalated_during_poll is True
    assert res_run.phase == RunPhase.NEEDS_HUMAN
    assert "Stale verification rejected" in res_run.status_reason
    high_fp = engine.runtime.verification_fingerprint(spec, head_sha, stage="converge")
    assert runtime_store.verification_matches(res_run.id, high_fp) is False


def test_trial_merge_inflight_escalation_pauses_without_drift_autofix(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-flight escalation during run_trial_merge_verify pauses cleanly without drift autofix."""
    from forgecruise.config import VerifyProfileRule

    _create_branch(temp_repo, "feat/tm-esc")
    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="true",
            )
        ],
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, spec_store, sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="tm-esc",
        title="Trial merge in-flight escalation",
        target_branch="feat/tm-esc",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # First run passes verification and pauses via hold so we have a verified run + open PR.
    engine.hold_spec(spec.id, reason="prep")
    paused = engine.execute_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN and paused.pr_number is not None
    engine.unhold_spec(spec.id)
    # Advance target branch non-conflictingly so MergeQueue.land() executes run_trial_merge_verify.
    _commit_on_branch(temp_repo, "feat/tm-esc", "app/drift_tm.py", "D = 1\n", "feat: drift")
    pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
    assert pr is not None

    orig_run_verify = sandbox.run_verify
    escalated_in_trial = False

    def _escalating_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal escalated_in_trial
        res = orig_run_verify(*args, **kwargs)
        if not escalated_in_trial:
            escalated_in_trial = True
            engine.set_verify_profile(spec.id, profile="strict")
        return res

    monkeypatch.setattr(sandbox, "run_verify", _escalating_verify)
    outcome = engine.merge_queue.land(spec, paused, pr, allow_drift_autofix=True)
    assert escalated_in_trial is True
    assert outcome.merged is False
    assert outcome.drift_verify_failure is None
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    assert "Stale trial-merge verification rejected" in outcome.run.status_reason


def test_finalize_dispatch_handoff_rejects_post_verify_profile_escalation(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Escalation between dispatch convergence and handoff publication must fail closed."""
    from forgecruise.config import VerifyProfileRule

    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        verify_profiles=[
            VerifyProfileRule(
                name="strict",
                branches=["release/*"],
                rank=50,
                default_verify_cmd="true",
            )
        ],
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, spec_store, _sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dispatch-post-esc",
        title="Dispatch post-verify escalation guard",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    orig_conv_run = engine.convergence.run

    def _escalate_after_conv(*args: Any, **kwargs: Any) -> Any:
        out = orig_conv_run(*args, **kwargs)
        engine.set_verify_profile(spec.id, profile="strict")
        return out

    monkeypatch.setattr(engine.convergence, "run", _escalate_after_conv)
    run = engine.dispatch_spec(spec)
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert "Stale dispatch verification rejected" in run.status_reason
    assert host.get_pull_request(branch_name=run.branch_name) is None


def test_deleted_active_forced_profile_pauses_cleanly_in_pre_review_fast_verify(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Deleting an active forced_verify_profile mid-run must pause cleanly, never crash uncaught."""
    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._convergence_ops import ConvergenceConfig, run_pre_review_fast_verify

    cfg = _init_fc_repo(temp_repo, protected_branches=[], default_verify_cmd="true")
    engine, spec_store, sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="deleted-forced-fast",
        title="Deleted forced profile in fast verify",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    # Persist a forced_verify_profile name that no longer exists in config.verify_profiles.
    runtime_store.apply_spec_verify_profile(
        spec_id=spec.id,
        profile_name="removed-profile",
        validator=lambda cur: (cur, -1, 50, True),
    )
    wt, base_sha = sandbox.prepare_worktree(spec.id, f"fc/{spec.id}-{spec.slug}", "main")
    try:
        head_sha = sandbox.get_head_sha(wt)
        run = runtime_store.create_run(
            RunRecord(
                id="run-del-prof",
                spec_id=spec.id,
                phase=RunPhase.CODING,
                branch_name=f"fc/{spec.id}-{spec.slug}",
                target_branch="main",
                base_sha=base_sha,
                head_sha=head_sha,
            )
        )
        conv_cfg = ConvergenceConfig(
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
            max_autofix_rounds=1,
            verify_cmd="true",
            coding_runner=engine.runner,
            review_runner=engine.review_runner,
        )
        status, paused_run, _round = run_pre_review_fast_verify(
            engine.runtime,
            engine.coding_executor,
            spec=spec,
            eval_spec=spec,
            spec_sha=compute_spec_sha(spec),
            run=run,
            worktree_path=wt,
            base_sha=base_sha,
            head_sha=head_sha,
            round_num=0,
            skip_local=False,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, spec),
            cfg=conv_cfg,
        )
        assert status == "paused"
        assert paused_run.phase == RunPhase.NEEDS_HUMAN
        assert "removed-profile" in paused_run.status_reason
    finally:
        sandbox.cleanup_worktree(wt)


@pytest.mark.parametrize("pending", [False, True])
def test_profile_change_during_final_fingerprint_rejects_write(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    from forgecruise.config import VerifyProfileRule

    cfg = _init_fc_repo(
        temp_repo,
        default_verify_cmd="true",
        verify_profiles=[
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=50, default_verify_cmd="false"
            )
        ],
    )
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    spec = specs.create_spec(kind=SpecKind.FIX, slug="profile-race", allowed_paths=["app/"])
    specs.mark_ready(spec.id)
    fingerprint = engine.runtime.verification_fingerprint
    observed = []

    def change_profile(*args: Any, **kwargs: Any) -> str:
        if pending:
            runtime_store.enqueue_intent(
                kind=fc_models.ControlIntentKind.SET_VERIFY_PROFILE,
                spec_id=spec.id,
                payload={"profile": "strict"},
            )
        else:
            engine.set_verify_profile(spec.id, profile="strict")
        observed.append(fingerprint(*args, **kwargs))
        return observed[-1]

    monkeypatch.setattr(engine.runtime, "verification_fingerprint", change_profile)
    run = engine.dispatch_spec(spec)
    assert len(observed) == 1
    assert not runtime_store.verification_matches(run.id, observed[0])
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert "Stale verification rejected" in run.status_reason


@pytest.mark.parametrize("boundary", [True, False])
def test_late_control_cannot_replace_in_lock_failure(
    temp_repo: Path, runtime_store: RuntimeStore, boundary: bool
) -> None:
    from forgecruise.engine._merge_trial import BranchFreshnessResult, resolve_in_lock_control_gate

    engine, specs, _, _ = _make_engine(temp_repo, runtime_store)
    spec = specs.create_spec(kind=SpecKind.FIX, slug="late-control", allowed_paths=["app/"])
    run = runtime_store.create_run(
        RunRecord(
            id="run-late",
            spec_id=spec.id,
            phase=RunPhase.VERIFYING,
            branch_name="fc/late",
            target_branch="main",
        )
    )
    regated = engine.runtime.pause_path(spec, run, "boundary failure") if boundary else None
    fresh = BranchFreshnessResult(
        run=run,
        cur_target_sha="a" * 40,
        regated_run=regated,
        in_lock_pr_error=None if boundary else "closed PR",
    )
    runtime_store.enqueue_intent(kind=fc_models.ControlIntentKind.HOLD, spec_id=spec.id)
    result, control = resolve_in_lock_control_gate(
        engine.runtime,
        fresh=fresh,
        spec=spec,
        handoff_stage=HandoffStage.CONVERGE,
        reevaluate=lambda: pytest.fail("unexpected reevaluation"),
    )
    assert result == fresh and control is None
    assert runtime_store.get_run(run.id) == (regated or run)


def test_deleted_profile_pauses_claimed_promotion_with_live_metadata(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create_branch(temp_repo, "feat/promo-profile")
    sha = _commit_on_branch(temp_repo, "feat/promo-profile", "app/p.py", "P = 1\n", "feat: p")
    engine, specs, _, _ = _make_engine(temp_repo, runtime_store)
    spec = specs.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-profile",
        target_branch="main",
        promote_from="feat/promo-profile",
        allowed_paths=["app/"],
        spec_review=False,
    )
    specs.mark_ready(spec.id)
    claim = engine.claim_spec_run(specs.get_spec(spec.id), stage=RunStage.CONVERGE)
    assert claim is not None
    runtime_store.apply_spec_verify_profile(
        spec_id=spec.id, profile_name="deleted", validator=lambda cur: (cur, -1, 50, True)
    )
    pause = engine.runtime.pause_cb
    stages = []

    def capture_pause(*args: Any, **kwargs: Any) -> RunRecord:
        stages.append(kwargs.get("handoff_stage"))
        return pause(*args, **kwargs)

    monkeypatch.setattr(engine.runtime, "pause_cb", capture_pause)
    paused = engine.execute_promotion(spec, claimed_run=claim[0])
    assert paused.phase == RunPhase.NEEDS_HUMAN and "deleted" in paused.status_reason
    assert paused.head_sha == sha and paused.base_sha
    assert paused.worktree_path and Path(paused.worktree_path).is_dir()
    assert runtime_store.get_run(claim[0].id) == paused
    assert stages == [HandoffStage.CONVERGE]


@pytest.mark.parametrize("point", ["reuse", "audit"])
def test_unavailable_profile_during_converge_reuse_pauses(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    from forgecruise.engine import _convergence_ops as ops

    cfg = _init_fc_repo(temp_repo, default_verify_cmd="true")
    reviewer = MockRunner()
    engine, specs, _, _ = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg,
        converge_runner=MockRunner(),
        review_runner=reviewer,
        converge_review_runner=reviewer,
    )
    spec = specs.create_spec(kind=SpecKind.FIX, slug="deleted-reuse", allowed_paths=["app/"])
    specs.mark_ready(spec.id)
    fingerprint = engine.runtime.verification_fingerprint
    guard = ops.evaluate_pre_round_audit_guard

    def delete_profile() -> None:
        runtime_store.apply_spec_verify_profile(
            spec_id=spec.id, profile_name="removed", validator=lambda cur: (cur, -1, 50, True)
        )

    def fingerprint_at_reuse(spec: SpecContract, head: str, stage: str, **kwargs: Any) -> str:
        if stage == "converge" and "resolved_verify_profile" not in kwargs:
            delete_profile()
        return fingerprint(spec, head, stage, **kwargs)

    def guard_with_deleted_profile(*args: Any, **kwargs: Any) -> Any:
        if kwargs["cfg"].stage == "converge" and kwargs["skip_local"]:
            delete_profile()
            fingerprint(spec, kwargs["head_sha"])
        return guard(*args, **kwargs)

    if point == "reuse":
        monkeypatch.setattr(engine.runtime, "verification_fingerprint", fingerprint_at_reuse)
    else:
        monkeypatch.setattr(ops, "evaluate_pre_round_audit_guard", guard_with_deleted_profile)
    paused = engine.execute_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN and "removed" in paused.status_reason
    assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_feat_085_research_lane_module_wiring_and_closed_archival_isolation(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """ResearchLaneCoordinator is wired line-neutrally and archive_closed_spec stays CLOSED."""
    assert (REPO_ROOT / "forgecruise" / "engine" / "research_lane.py").is_file()
    cfg = _init_fc_repo(temp_repo, default_verify_cmd="true")
    engine, spec_store, _, _ = _make_engine(temp_repo, runtime_store, cfg=cfg)
    assert engine.research_lane is engine.runtime.research_lane

    spike = spec_store.create_spec(
        kind=SpecKind.SPIKE,
        slug="closed-archive-check",
        title="Verify CLOSED archival distinct from MERGED",
        target_branch="main",
        allowed_paths=["app/"],
    )
    archived = spec_store.archive_closed_spec(spike.id)
    assert archived.archived is True
    assert archived.status == SpecStatus.CLOSED
    # Idempotent replay
    assert spec_store.archive_closed_spec(spike.id).status == SpecStatus.CLOSED
    # Downstream dependency is NOT satisfied by CLOSED
    downstream = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="blocked-by-closed",
        title="Blocked by closed spike",
        target_branch="main",
        depends_on=[spike.id],
        allowed_paths=["app/"],
    )
    by_id = {s.id: s for s in spec_store.list_specs(include_archived=True)}
    assert engine.runtime.are_dependencies_merged(downstream, by_id) is False


def test_optimistic_trial_merge_bounded_launches_and_verify_ms_accumulation(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Continuous target drift caps unlocked launches at 3 and persists cumulative verify_ms."""
    _create_branch(temp_repo, "feat/bounded-drift")
    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, spec_store, sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bounded-drift",
        title="Bounded optimistic trial-merge launches",
        target_branch="feat/bounded-drift",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    engine.hold_spec(spec.id, reason="stage")
    paused = engine.execute_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN and paused.pr_number is not None
    engine.unhold_spec(spec.id)
    _commit_on_branch(temp_repo, "feat/bounded-drift", "app/drift0.py", "D = 0\n", "feat: drift 0")
    pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
    assert pr is not None

    durations = [11, 22, 33, 999]
    launches = 0
    orig_run_verify = sandbox.run_verify

    def _drifting_verify(worktree_path: Path, verify_cmd: str, **kwargs: Any) -> Any:
        nonlocal launches
        ctx = kwargs.get("verify_context")
        if getattr(ctx, "verify_stage", None) == "merge_trial":
            launches += 1
            dur = durations[launches - 1]
            # Move target branch before lock re-entry on every attempt!
            _commit_on_branch(
                temp_repo,
                "feat/bounded-drift",
                f"app/drift_{launches}.py",
                f"D = {launches}\n",
                f"feat: drift {launches}",
            )
            return fc_models.CommandExecutionResult(
                command=verify_cmd, exit_code=0, duration_ms=dur
            )
        return orig_run_verify(worktree_path, verify_cmd, **kwargs)

    monkeypatch.setattr(sandbox, "run_verify", _drifting_verify)
    base_verify_ms = paused.verify_ms
    outcome = engine.merge_queue.land(spec, paused, pr, allow_drift_autofix=True)
    assert launches == 3
    assert outcome.merged is False
    assert outcome.drift_verify_failure is None
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    assert outcome.run.status_reason == "Target changed during merge verification, retry required"
    expected_ms = base_verify_ms + 11 + 22 + 33
    assert outcome.run.verify_ms == expected_ms
    persisted = runtime_store.get_run(paused.id)
    assert persisted is not None and persisted.verify_ms == expected_ms


def test_optimistic_trial_merge_stop_event_between_deferral_and_launch_cancels_cleanly(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setting stop_event between deferral and launch runs 0 verifies, 0 cleanups, cancels fast."""
    from forgecruise.engine import merge_queue as mq_mod
    from forgecruise.engine._merge_trial import run_deferred_trial_merge_verify

    _create_branch(temp_repo, "feat/stop-cancel")
    cfg = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    engine, spec_store, sandbox, _h = _make_engine(
        temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stop-cancel",
        title="Cancel between deferral and launch",
        target_branch="feat/stop-cancel",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    engine.hold_spec(spec.id, reason="stage")
    paused = engine.execute_spec(spec)
    assert paused.phase == RunPhase.NEEDS_HUMAN and paused.pr_number is not None
    assert paused.worktree_path is not None and Path(paused.worktree_path).is_dir()
    engine.unhold_spec(spec.id)
    _commit_on_branch(temp_repo, "feat/stop-cancel", "app/drift.py", "D = 1\n", "feat: drift")
    pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
    assert pr is not None

    stop_ev = threading.Event()
    captured_deferred: list[Any] = []
    orig_eval = mq_mod.evaluate_branch_freshness_in_lock

    def _defer_then_cancel(*args: Any, **kwargs: Any) -> Any:
        res = orig_eval(*args, **kwargs)
        if res.deferred_trial_verify is not None:
            captured_deferred.append(res.deferred_trial_verify)
            stop_ev.set()
        return res

    monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", _defer_then_cancel)

    verify_launches = 0
    orig_run_verify = sandbox.run_verify

    def _spy_verify(*args: Any, **kwargs: Any) -> Any:
        nonlocal verify_launches
        verify_launches += 1
        return orig_run_verify(*args, **kwargs)

    cleanup_calls: list[Path] = []
    orig_cleanup = sandbox.cleanup_worktree

    def _spy_cleanup(wt: Path) -> None:
        cleanup_calls.append(wt)
        orig_cleanup(wt)

    monkeypatch.setattr(sandbox, "run_verify", _spy_verify)
    monkeypatch.setattr(sandbox, "cleanup_worktree", _spy_cleanup)

    outcome = engine.merge_queue.land(spec, paused, pr, stop_event=stop_ev)
    assert len(captured_deferred) == 1
    assert verify_launches == 0
    assert cleanup_calls == []
    assert Path(paused.worktree_path).is_dir()
    assert outcome.merged is False
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    assert outcome.run.status_reason == "Landing cancelled"

    # Direct call to run_deferred_trial_merge_verify with stop_event set also launches 0 verifies.
    direct = run_deferred_trial_merge_verify(
        engine.runtime,
        spec=spec,
        run=paused,
        deferred=captured_deferred[0],
        active_wt=Path(paused.worktree_path),
        verify_cmd="true",
        step_round=0,
        stop_event=stop_ev,
    )
    assert direct.launched is False
    assert direct.cancelled is True
    assert verify_launches == 0


def test_optimistic_trial_merge_honors_hold_profile_and_promotion_envelope_on_reentry(
    temp_repo: Path,
    runtime_store: RuntimeStore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Re-entry blocks HOLD, SET_VERIFY_PROFILE, promotion envelope drift; handoff syncs origin."""
    from forgecruise.config import VerifyProfileRule
    from forgecruise.engine import merge_queue as mq_mod
    from forgecruise.engine._merge_trial import evaluate_branch_freshness_in_lock
    from forgecruise.models import BaseSyncStrategy

    # --- Part 1 & 2: HOLD and SET_VERIFY_PROFILE arriving during unlocked verify ---
    for control_mode in ("hold", "set_verify_profile", "pre_launch_hold"):
        branch = f"feat/reentry-{control_mode}"
        _create_branch(temp_repo, branch)
        cfg = _init_fc_repo(
            temp_repo,
            protected_branches=[],
            default_verify_cmd="true",
            merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
            verify_profiles=[
                VerifyProfileRule(
                    name="strict", branches=["release/*"], rank=50, default_verify_cmd="true"
                )
            ],
        )
        host = LocalGitAdapter(temp_repo, runtime_store)
        engine, spec_store, sandbox, _h = _make_engine(
            temp_repo, runtime_store, cfg=cfg, host=host, runner=MockRunner()
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"reentry-{control_mode}",
            title=f"Re-entry control {control_mode}",
            target_branch=branch,
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        engine.hold_spec(spec.id, reason="stage")
        paused = engine.execute_spec(spec)
        assert paused.pr_number is not None and paused.worktree_path is not None
        wt_path = Path(paused.worktree_path)
        engine.unhold_spec(spec.id)
        _commit_on_branch(temp_repo, branch, f"app/d_{control_mode}.py", "D = 1\n", "feat: drift")
        pr = host.get_pull_request(branch_name=paused.branch_name, pr_number=paused.pr_number)
        assert pr is not None

        cleanups: list[Path] = []
        verify_launches = 0
        orig_cleanup = sandbox.cleanup_worktree
        orig_run_verify = sandbox.run_verify
        orig_eval = mq_mod.evaluate_branch_freshness_in_lock
        pre_launch_injected = False

        def _spy_cleanup(wt: Path, _orig: Any = orig_cleanup, _out: list[Path] = cleanups) -> None:
            _out.append(wt)
            _orig(wt)

        def _inject_during_verify(
            worktree_path: Path,
            verify_cmd: str,
            *,
            _mode: str = control_mode,
            _spec_id: str = spec.id,
            _orig: Any = orig_run_verify,
            **kwargs: Any,
        ) -> Any:
            nonlocal verify_launches
            ctx = kwargs.get("verify_context")
            if getattr(ctx, "verify_stage", None) == "merge_trial":
                verify_launches += 1
                if _mode == "hold":
                    runtime_store.enqueue_intent(
                        kind=fc_models.ControlIntentKind.HOLD,
                        spec_id=_spec_id,
                        payload={"reason": "late freeze"},
                        actor="ops",
                    )
                elif _mode == "set_verify_profile":
                    runtime_store.enqueue_intent(
                        kind=fc_models.ControlIntentKind.SET_VERIFY_PROFILE,
                        spec_id=_spec_id,
                        payload={"profile": "strict"},
                        actor="ops",
                    )
                return fc_models.CommandExecutionResult(
                    command=verify_cmd, exit_code=0, duration_ms=12
                )
            return _orig(worktree_path, verify_cmd, **kwargs)

        def _inject_pre_launch(
            *args: Any,
            _spec_id: str = spec.id,
            _orig: Any = orig_eval,
            **kwargs: Any,
        ) -> Any:
            nonlocal pre_launch_injected
            res = _orig(*args, **kwargs)
            if not pre_launch_injected and res.deferred_trial_verify is not None:
                pre_launch_injected = True
                runtime_store.enqueue_intent(
                    kind=fc_models.ControlIntentKind.HOLD,
                    spec_id=_spec_id,
                    payload={"reason": "pre-launch hold"},
                    actor="ops",
                )
            return res

        monkeypatch.setattr(sandbox, "cleanup_worktree", _spy_cleanup)
        monkeypatch.setattr(sandbox, "run_verify", _inject_during_verify)
        if control_mode == "pre_launch_hold":
            monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", _inject_pre_launch)
        else:
            monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", orig_eval)

        outcome = engine.merge_queue.land(spec, paused, pr, worktree_path=wt_path)
        assert outcome.merged is False
        assert outcome.run.phase == RunPhase.NEEDS_HUMAN
        assert outcome.run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        if control_mode == "set_verify_profile":
            assert "verify_profile_escalation_pending" in outcome.run.status_reason
            assert verify_launches == 1
        else:
            assert "spec_held" in outcome.run.status_reason
            if control_mode == "pre_launch_hold":
                assert verify_launches == 0
        assert cleanups == []
        assert wt_path.is_dir()
        phase_events = runtime_store.list_events_by_types(
            ["run.phase_changed"], run_ids=[paused.id]
        )
        assert all(ev.payload.get("phase") != RunPhase.MERGING.value for ev in phase_events)
        monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", orig_eval)

    # --- Part 3: Changed promotion member envelope (still permissive, different digest) ---
    promo_src = "feat/promo-env-reentry"
    _create_branch(temp_repo, promo_src)
    cfg_p = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
    )
    host_p = LocalGitAdapter(temp_repo, runtime_store)
    engine_p, spec_store_p, sandbox_p, _hp = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg_p,
        host=host_p,
        runner=MockRunner({"FIX-004": MockScenario(initial_files={"app/member_p.py": "P = 1\n"})}),
    )
    member = spec_store_p.create_spec(
        kind=SpecKind.FIX,
        slug="promo-member",
        title="Member spec on integration branch",
        target_branch=promo_src,
        allowed_paths=["app/"],
    )
    spec_store_p.mark_ready(member.id)
    member_run = engine_p.execute_spec(member)
    assert member_run.phase == RunPhase.MERGED

    promo = spec_store_p.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-env-check",
        title="Promote integration branch",
        target_branch="main",
        promote_from=promo_src,
        allowed_paths=["app/"],
        spec_review=False,
        integration_review=False,
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
    )
    spec_store_p.mark_ready(promo.id)
    engine_p.hold_spec(promo.id, reason="stage promo")
    promo_run = engine_p.execute_promotion(promo)
    assert promo_run.phase == RunPhase.NEEDS_HUMAN and promo_run.pr_number is not None
    assert promo_run.worktree_path is not None
    promo_wt = Path(promo_run.worktree_path)
    engine_p.unhold_spec(promo.id)
    _commit_on_branch(
        temp_repo, "main", "app/promo_target_drift.py", "TD = 1\n", "feat: main drift"
    )
    promo_pr = host_p.get_pull_request(
        branch_name=promo_run.branch_name, pr_number=promo_run.pr_number
    )
    assert promo_pr is not None

    archived_member = spec_store_p.get_spec(member.id)
    member_spec_file = temp_repo / archived_member.file_path
    assert member_spec_file.is_file()

    promo_cleanups: list[Path] = []
    promo_verify_calls = 0
    captured_first_key: list[Any] = []
    orig_p_cleanup = sandbox_p.cleanup_worktree
    orig_p_verify = sandbox_p.run_verify
    orig_p_eval = mq_mod.evaluate_branch_freshness_in_lock

    def _capture_first_key(*args: Any, **kwargs: Any) -> Any:
        res = orig_p_eval(*args, **kwargs)
        if not captured_first_key and res.deferred_trial_verify is not None:
            captured_first_key.append(res.deferred_trial_verify.key)
        return res

    def _mutate_member_envelope_during_verify(
        worktree_path: Path, verify_cmd: str, **kwargs: Any
    ) -> Any:
        nonlocal promo_verify_calls
        ctx = kwargs.get("verify_context")
        if getattr(ctx, "verify_stage", None) == "merge_trial":
            promo_verify_calls += 1
            # Widen member allowed_paths (remains permissive for app/member_p.py, changes digest!)
            raw = member_spec_file.read_text(encoding="utf-8")
            updated_raw = raw.replace(
                "allowed_paths:\n- app/\n", "allowed_paths:\n- app/\n- docs/\n", 1
            )
            assert updated_raw != raw
            member_spec_file.write_text(updated_raw, encoding="utf-8")
            return fc_models.CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=14)
        return orig_p_verify(worktree_path, verify_cmd, **kwargs)

    def _spy_p_cleanup(wt: Path) -> None:
        promo_cleanups.append(wt)
        orig_p_cleanup(wt)

    monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", _capture_first_key)
    monkeypatch.setattr(sandbox_p, "run_verify", _mutate_member_envelope_during_verify)
    monkeypatch.setattr(sandbox_p, "cleanup_worktree", _spy_p_cleanup)

    promo_out = engine_p.merge_queue.land(promo, promo_run, promo_pr, worktree_path=promo_wt)
    assert promo_verify_calls == 1
    assert len(captured_first_key) == 1
    assert promo_out.merged is False
    assert promo_out.run.phase == RunPhase.NEEDS_HUMAN
    assert "Promotion member envelope changed during verification" in promo_out.run.status_reason
    assert promo_cleanups == []
    assert promo_wt.is_dir()
    promo_phases = runtime_store.list_events_by_types(["run.phase_changed"], run_ids=[promo_run.id])
    assert all(ev.payload.get("phase") != RunPhase.MERGING.value for ev in promo_phases)

    # Also verify direct evaluate_branch_freshness_in_lock refuses cache hit on old envelope_digest.
    recheck = evaluate_branch_freshness_in_lock(
        engine_p.runtime,
        spec=promo,
        run=promo_run,
        pr_number=promo_pr.number,
        base_sha=promo_run.base_sha,
        pinned_head_sha=promo_run.head_sha,
        active_wt=promo_wt,
        verify_cmd="true",
        step_round=0,
        defer_trial_merge_verify=True,
        verified_trial_key=captured_first_key[0],
    )
    assert recheck.trial_verify_ran is False
    assert recheck.deferred_trial_verify is not None
    assert (
        recheck.deferred_trial_verify.key.envelope_digest != captured_first_key[0].envelope_digest
    )
    monkeypatch.setattr(mq_mod, "evaluate_branch_freshness_in_lock", orig_p_eval)

    # --- Part 4: LocalGitAdapter with handoff_enabled() syncs origin before failure disposition ---
    bare_origin = tmp_path / "origin.git"
    _git(temp_repo, "init", "--bare", str(bare_origin))
    _git(temp_repo, "remote", "add", "origin", str(bare_origin))
    handoff_branch = "feat/handoff-sync-disp"
    _create_branch(temp_repo, handoff_branch)
    _git(temp_repo, "push", "-u", "origin", "main", handoff_branch)

    cfg_h = _init_fc_repo(
        temp_repo,
        protected_branches=[],
        default_verify_cmd="true",
        handoff_mode=HandoffMode.GIT_STATE,
        merge_freshness_policy=MergeFreshnessPolicy.TRIAL_MERGE_VERIFY,
    )
    channel = GitStateChannel(temp_repo, single_repo=True)
    host_h = LocalGitAdapter(temp_repo, runtime_store)
    engine_h, spec_store_h, sandbox_h, _hh = _make_engine(
        temp_repo,
        runtime_store,
        cfg=cfg_h,
        host=host_h,
        runner=MockRunner({"FIX-005": MockScenario(initial_files={"app/hs.py": "HS = 1\n"})}),
        handoff_channel=channel,
    )
    assert engine_h.runtime.handoff_enabled() is True

    spec_h = spec_store_h.create_spec(
        kind=SpecKind.FIX,
        slug="handoff-sync-disp",
        title="Handoff sync origin before failure disposition",
        target_branch=handoff_branch,
        allowed_paths=["app/"],
    )
    spec_store_h.mark_ready(spec_h.id)
    engine_h.hold_spec(spec_h.id, reason="stage handoff")
    run_h = engine_h.execute_spec(spec_h)
    assert run_h.phase == RunPhase.NEEDS_HUMAN and run_h.pr_number is not None
    engine_h.unhold_spec(spec_h.id)

    # Push initial drift commit T1 via isolated clone (LES-002 safe) and sync local branch.
    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(bare_origin), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")
    _git(ext_clone, "checkout", handoff_branch)
    (ext_clone / "app" / "remote_drift_1.py").write_text("R1 = 1\n", encoding="utf-8")
    _git(ext_clone, "add", "app/remote_drift_1.py")
    _git(ext_clone, "commit", "-m", "feat: remote drift 1")
    _git(ext_clone, "push", "origin", handoff_branch)

    pr_h = host_h.get_pull_request(branch_name=run_h.branch_name, pr_number=run_h.pr_number)
    assert pr_h is not None

    sync_calls: list[str] = []
    orig_sync = engine_h.runtime.sync_local_target_branch_from_origin

    def _spy_sync(tb: str) -> None:
        sync_calls.append(tb)
        orig_sync(tb)

    monkeypatch.setattr(engine_h.runtime, "sync_local_target_branch_from_origin", _spy_sync)

    h_attempts = 0
    orig_h_verify = sandbox_h.run_verify

    def _fail_first_after_remote_push(worktree_path: Path, verify_cmd: str, **kwargs: Any) -> Any:
        nonlocal h_attempts
        ctx = kwargs.get("verify_context")
        if getattr(ctx, "verify_stage", None) == "merge_trial":
            h_attempts += 1
            if h_attempts == 1:
                # Push T2 ONLY to bare_origin (not local branch!); failure disposition must sync!
                (ext_clone / "app" / "remote_drift_2.py").write_text("R2 = 2\n", encoding="utf-8")
                _git(ext_clone, "add", "app/remote_drift_2.py")
                _git(ext_clone, "commit", "-m", "feat: remote drift 2")
                _git(ext_clone, "push", "origin", handoff_branch)
                return fc_models.CommandExecutionResult(
                    command=verify_cmd, exit_code=1, stderr="STALE_REMOTE_FAIL", duration_ms=17
                )
            return fc_models.CommandExecutionResult(command=verify_cmd, exit_code=0, duration_ms=19)
        return orig_h_verify(worktree_path, verify_cmd, **kwargs)

    monkeypatch.setattr(sandbox_h, "run_verify", _fail_first_after_remote_push)
    base_ms_h = run_h.verify_ms
    out_h = engine_h.merge_queue.land(spec_h, run_h, pr_h, allow_drift_autofix=True)
    assert out_h.merged is True
    assert out_h.drift_verify_failure is None
    assert h_attempts == 2
    # Synced at least on initial lock, failure disposition lock, retry lock, and cache-hit re-entry.
    assert len(sync_calls) >= 3
    assert out_h.run.verify_ms == base_ms_h + 17 + 19


@pytest.mark.parametrize("cancel_at", ["envelope", "reservation"])
def test_cancel_during_final_promotion_authorization_retains_worktree(
    temp_repo: Path, runtime_store: RuntimeStore, monkeypatch: pytest.MonkeyPatch, cancel_at: str
) -> None:
    source = "feat/cancel-promotion"
    _create_branch(temp_repo, source)
    cfg = _init_fc_repo(temp_repo, protected_branches=[], default_verify_cmd="true")
    engine, specs, _, host = _make_engine(temp_repo, runtime_store, cfg=cfg)
    member = specs.create_spec(
        kind=SpecKind.FIX, slug="member", target_branch=source, allowed_paths=["app/"]
    )
    specs.mark_ready(member.id)
    assert engine.execute_spec(member).phase == RunPhase.MERGED
    spec = specs.create_spec(
        kind=SpecKind.FEAT,
        slug="cancel-promotion",
        target_branch="main",
        promote_from=source,
        allowed_paths=["app/"],
        spec_review=False,
        integration_review=False,
        base_sync_strategy=fc_models.BaseSyncStrategy.TRIAL_MERGE,
    )
    specs.mark_ready(spec.id)
    engine.hold_spec(spec.id, reason="stage promotion")
    run = engine.execute_promotion(spec)
    assert run.pr_number and run.worktree_path and Path(run.worktree_path).is_dir()
    engine.unhold_spec(spec.id)
    pr = host.get_pull_request(branch_name=run.branch_name, pr_number=run.pr_number)
    assert pr is not None
    stop = threading.Event()
    matches = engine.runtime.promotion_envelope_matches
    reserve = runtime_store.reserve_merge

    def check_envelope(*args: Any) -> bool:
        assert matches(*args)
        if cancel_at == "envelope":
            stop.set()
        return True

    def reserve_and_cancel(*args: Any, **kwargs: Any) -> RunRecord | None:
        assert cancel_at == "reservation", "reserved merge after cancellation"
        reserved = reserve(*args, **kwargs)
        assert reserved is not None
        stop.set()
        return reserved

    monkeypatch.setattr(engine.runtime, "promotion_envelope_matches", check_envelope)
    monkeypatch.setattr(runtime_store, "reserve_merge", reserve_and_cancel)
    outcome = engine.merge_queue.land(spec, run, pr, stop_event=stop)
    assert stop.is_set() and not outcome.merged
    assert outcome.run.phase == RunPhase.NEEDS_HUMAN
    assert outcome.run.status_reason == "Landing cancelled"
    assert Path(run.worktree_path).is_dir()
