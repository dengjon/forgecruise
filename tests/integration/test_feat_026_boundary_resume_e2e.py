"""End-to-end tests for FEAT-026: atomic approve-boundary resume, dual-host fc/state, Promotion."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    BoundaryPolicyConfig,
    HandoffMode,
    PathOverlapPolicy,
    PrCreationMode,
    ProjectConfig,
    WorkerRole,
    load_config,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    BaseSyncStrategy,
    BoundaryApprovalGrant,
    CodeAnchor,
    CodingRequest,
    CodingResult,
    ControlIntentStatus,
    FindingSeverity,
    LedgerResolutionVerdict,
    Lesson,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.ports import AgentRunner
from forgecruise.projections import build_spec_views
from forgecruise.runners._protocol import RunnerTimeoutError
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.scheduler import ConcurrentScheduler, ProcessFileLock, ScheduledProject
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from typer.testing import CliRunner


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Engineer")
    _git(path, "config", "user.email", "engineer@example.com")
    (path / "app").mkdir(exist_ok=True)
    (path / "tests").mkdir(exist_ok=True)
    (path / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (path / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n', encoding="utf-8"
    )
    (path / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n"
        "def test_greet() -> None:\n"
        '    assert greet("A") == "Hello, A!"\n',
        encoding="utf-8",
    )
    (path / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "chore: initial commit")
    return path


def _build_single_engine(
    repo: Path,
    store: RuntimeStore,
    runner: MockRunner,
    *,
    cfg: ProjectConfig | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore]:
    eff_cfg = cfg or load_config(repo)
    save_config(repo, eff_cfg)
    spec_store = FilesystemSpecStore(specs_root_path(repo, eff_cfg), repo_root=repo)
    spec_store.ensure_dirs()
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=eff_cfg.protected_paths,
        boundary_policy=eff_cfg.boundary_policy,
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=eff_cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=LocalGitAdapter(repo, store),
    )
    return engine, spec_store


def test_lossless_approve_boundary_idle_duplicate_reconciler_retry_and_re_gate(
    temp_repo: Path,
) -> None:
    """Full Gate #2 lifecycle: pause -> approve-boundary -> exact-once resume -> re-gate & retry."""
    _git(temp_repo, "branch", "feat/boundary-e2e")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
        }
    )

    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = MockRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"Hi, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: CI v2\n",
                    }
                )
            }
        )
        engine, spec_store = _build_single_engine(temp_repo, store, runner, cfg=cfg)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="approve-ci",
            title="Update service and CI workflow",
            target_branch="feat/boundary-e2e",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        spec_path = spec_store.resolve_spec_path(spec)
        original_spec_bytes = spec_path.read_bytes()

        # 1. Initial tick pauses at Gate #2 with waivable boundary_check and 40-hex head_sha.
        runs_1 = engine.tick()
        assert len(runs_1) == 1
        paused = runs_1[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None and len(paused.head_sha) == 40
        assert paused.boundary_check is not None
        assert paused.boundary_check.waivable is True
        assert paused.pause_revision == 1
        assert len(runner.coding_calls) == 1
        assert spec_path.read_bytes() == original_spec_bytes

        # Even a clean substitute with the exact branch and SHA is not this linked worktree.
        assert paused.worktree_path
        wt = Path(paused.worktree_path)
        saved = wt.with_name("saved-retained")
        wt.rename(saved)
        try:
            wt.symlink_to(saved, target_is_directory=True)
            with pytest.raises(ValueError, match="retained worktree root"):
                engine.request_boundary_approval(spec.id, expected_sha=paused.head_sha)
            wt.unlink()
            _git(temp_repo, "clone", "--branch", paused.branch_name, str(temp_repo), str(wt))
            assert _git(wt, "rev-parse", "HEAD") == paused.head_sha
            with pytest.raises(ValueError, match="retained worktree root"):
                engine.request_boundary_approval(spec.id, expected_sha=paused.head_sha)
            wt.rename(wt.with_name("substitute"))
        finally:
            saved.rename(wt)

        # 2. Short SHA rejected fail-closed.
        with pytest.raises(ValueError, match="full 40-character"):
            engine.request_boundary_approval(spec.id, expected_sha=paused.head_sha[:12])

        # 3. Queue two duplicate intents (request_boundary_approval NEVER mutates run.phase!).
        intent_1 = engine.request_boundary_approval(
            spec.id, run_id=paused.id, expected_sha=paused.head_sha
        )
        intent_2 = engine.request_boundary_approval(
            spec.id, run_id=paused.id, expected_sha=paused.head_sha
        )
        assert intent_1.status == ControlIntentStatus.PENDING
        assert intent_2.status == ControlIntentStatus.PENDING
        still_paused = store.get_run(paused.id)
        assert still_paused is not None
        assert still_paused.phase == RunPhase.NEEDS_HUMAN
        # spec.md never mutated by request_boundary_approval!
        assert spec_path.read_bytes() == original_spec_bytes

        # 4. Run once consumes intent atomically -> resumes SAME run_id WITHOUT re-coding!
        runs_2 = engine.tick()
        assert len(runs_2) == 1
        merged = runs_2[0]
        assert merged.id == paused.id
        assert merged.phase == RunPhase.MERGED
        assert merged.had_human_intervention is True
        assert merged.boundary_approval is not None
        assert len(runner.coding_calls) == 1  # coding invoked ONLY ONCE!
        # Archived spec.md never mutated to widen allowed_paths / authorized_protected_paths
        archived_spec = spec_store.get_spec(spec.id)
        assert archived_spec.allowed_paths == ["app/"]
        assert archived_spec.authorized_protected_paths == []

        # Run one more scheduler cycle so duplicate intent_2 is drained cleanly without re-running.
        engine.tick()
        boundary_events = store.list_events_by_types(["run.boundary_approved"], run_ids=[paused.id])
        assert len(boundary_events) == 1
        assert store.get_intent(intent_1.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
        assert store.get_intent(intent_2.id).status in {  # type: ignore[union-attr]
            ControlIntentStatus.APPLIED,
            ControlIntentStatus.FAILED,
        }

        # 5. Subsequent Auto-Fix edit / chmod to the SAME approved path re-triggers Gate #2!
        spec2 = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="re-gate-same-path",
            title="Auto-fix modifies approved path and re-triggers Gate 2",
            target_branch="feat/boundary-e2e",
            allowed_paths=["app/"],
        )
        spec2 = spec_store.mark_ready(spec2.id)
        runner.register_scenario(
            spec2.id,
            MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return f"V1, {name}!"\n',
                    ".github/workflows/ci.yml": "name: CI v3\n",
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="correctness",
                            file_path="app/service.py",
                            line=2,
                            title="Needs autofix adjustment",
                            detail="Adjust greeting.",
                        )
                    ],
                },
                autofix_files_by_round={
                    1: {
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"V2, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: CI v3 tampered in autofix\n",
                    }
                },
            ),
        )
        p2 = engine.tick(spec_id=spec2.id)[0]
        assert p2.phase == RunPhase.NEEDS_HUMAN
        assert p2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p2.head_sha is not None
        engine.request_boundary_approval(spec2.id, run_id=p2.id, expected_sha=p2.head_sha)
        re_gated = engine.tick(spec_id=spec2.id)[0]
        assert re_gated.id == p2.id
        assert re_gated.phase == RunPhase.NEEDS_HUMAN
        assert re_gated.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert re_gated.pause_revision == p2.pause_revision + 1
        assert re_gated.autofix_round == 1

        # 6. Retry with identical SHA NEVER inherits BoundaryApprovalGrant!
        engine.retry_spec(spec2.id)
        runner.register_scenario(
            spec2.id,
            MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return f"V1, {name}!"\n',
                    ".github/workflows/ci.yml": "name: CI v3\n",
                },
            ),
        )
        retried = engine.tick(spec_id=spec2.id)[0]
        assert retried.id != p2.id
        assert retried.boundary_approval is None
        assert retried.phase == RunPhase.NEEDS_HUMAN
        assert retried.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION

        # 7. Crash mid-IN_REVIEW on pre-PR boundary-resumed run preserves worktree -> NEEDS_HUMAN!
        assert retried.worktree_path is not None
        assert retried.head_sha is not None
        retried_wt = Path(retried.worktree_path)
        intent_crash = engine.request_boundary_approval(
            spec2.id, run_id=retried.id, expected_sha=retried.head_sha
        )
        grant_crash = BoundaryApprovalGrant.model_validate(intent_crash.payload["grant"])
        claimed = store.claim_boundary_resume(
            intent_id=intent_crash.id,
            spec_id=spec2.id,
            run_id=retried.id,
            expected_pause_revision=retried.pause_revision,
            expected_head_sha=retried.head_sha,
            grant=grant_crash,
        )
        assert claimed is not None
        crashed_run, _ev = claimed
        # Simulate expired lease crash before PR creation
        store.update_run(
            crashed_run.model_copy(update={"lease_expires_at": "2020-01-01T00:00:00Z"}),
            preserve_newer_lease=False,
        )
        recovered = engine.reconcile_interrupted_runs()
        assert len(recovered) == 1
        assert recovered[0].id == retried.id
        assert recovered[0].phase == RunPhase.NEEDS_HUMAN
        assert retried_wt.is_dir()  # Worktree preserved!


def test_chmod_on_approved_path_re_triggers_gate2_and_tightening_policy_invalidates_verified(
    temp_repo: Path,
) -> None:
    (temp_repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (temp_repo / ".github" / "workflows" / "ci.yml").write_text("name: CI base\n", encoding="utf-8")
    _git(temp_repo, "add", ".github/workflows/ci.yml")
    _git(temp_repo, "commit", "-m", "ci: seed workflow")
    _git(temp_repo, "branch", "feat/chmod-gate")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
        }
    )
    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = MockRunner(
            {
                "FIX-001": MockScenario(
                    initial_files={".github/workflows/ci.yml": "name: CI chmod\n"}
                )
            }
        )
        engine, spec_store = _build_single_engine(temp_repo, store, runner, cfg=cfg)
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="chmod-recheck",
            title="Chmod invalidates literal blob mode",
            target_branch="feat/chmod-gate",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        paused = engine.tick()[0]
        assert paused.head_sha is not None and paused.worktree_path is not None
        wt = Path(paused.worktree_path)

        # Queue approval, then chmod +x on the approved file & commit -> claim fails closed!
        intent = engine.request_boundary_approval(
            spec.id, run_id=paused.id, expected_sha=paused.head_sha
        )
        grant = BoundaryApprovalGrant.model_validate(intent.payload["grant"])
        os.chmod(wt / ".github" / "workflows" / "ci.yml", 0o755)
        engine.sandbox.commit_all(wt, "chore: chmod approved file")

        engine.tick()
        failed_intent = store.get_intent(intent.id)
        assert failed_intent is not None
        assert failed_intent.status == ControlIntentStatus.FAILED

        # Deleting the approved file also fails PathGuard grant re-verification!
        (wt / ".github" / "workflows" / "ci.yml").unlink()
        engine.sandbox.commit_all(wt, "chore: delete approved file")
        delete_check = engine.sandbox.check_path_boundaries(
            wt,
            paused.base_sha or "",
            spec,
            grant=grant,
            spec_sha=grant.spec_sha,
        )
        assert delete_check.passed is False
        assert ".github/workflows/ci.yml" in delete_check.unauthorized_protected

        # Tightening boundary_policy changes verification_fingerprint (invalidating stale approvals)
        fp_advisory = engine.runtime.verification_fingerprint(spec, paused.head_sha)
        engine.config = cfg.model_copy(
            update={
                "boundary_policy": BoundaryPolicyConfig(
                    allowed_paths_mode=AllowedPathsMode.HARD,
                    test_integrity_mode=IntegrityMode.HARD,
                )
            }
        )
        engine.runtime.config = engine.config
        fp_hard = engine.runtime.verification_fingerprint(spec, paused.head_sha)
        assert fp_advisory != fp_hard


def test_live_concurrent_scheduler_multi_project_and_cli_approve_boundary(
    tmp_path: Path,
) -> None:
    """Live ConcurrentScheduler (--all-projects contention) + CLI approve-boundary."""
    repo_a = _init_repo(tmp_path / "repo-a")
    repo_b = _init_repo(tmp_path / "repo-b")
    _git(repo_a, "branch", "feat/live-a")
    _git(repo_b, "branch", "feat/live-b")

    cfg_a = ProjectConfig(
        project_name="proj-a",
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        default_verify_cmd="python3 -c 'print(1)'",
        path_overlap_policy=PathOverlapPolicy.DEFER,
    )
    cfg_b = cfg_a.model_copy(update={"project_name": "proj-b"})

    with (
        RuntimeStore(runtime_db_path(repo_a)) as store_a,
        RuntimeStore(runtime_db_path(repo_b)) as store_b,
    ):
        runner_a = MockRunner(
            {"FIX-001": MockScenario(initial_files={".github/workflows/ci.yml": "name: A\n"})}
        )
        runner_b = MockRunner(
            {"FIX-001": MockScenario(initial_files={".github/workflows/ci.yml": "name: B\n"})}
        )
        engine_a, spec_store_a = _build_single_engine(repo_a, store_a, runner_a, cfg=cfg_a)
        engine_b, spec_store_b = _build_single_engine(repo_b, store_b, runner_b, cfg=cfg_b)

        spec_a = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="live-a",
            title="Live A",
            target_branch="feat/live-a",
            allowed_paths=["app/"],
            authorized_protected_paths=["tests/shared.py"],
        )
        spec_a_sibling = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="live-a-sib",
            title="Live A sibling overlapping authorized_protected_paths",
            target_branch="feat/live-a",
            allowed_paths=["other/"],
            authorized_protected_paths=["tests/shared.py"],
        )
        spec_store_a.mark_ready(spec_a.id)
        # Verify authorized_protected_paths overlap is caught by planner!
        assert engine_a.find_path_overlap_conflict(spec_a_sibling, [spec_a]) == spec_a.id

        spec_b = spec_store_b.create_spec(
            kind=SpecKind.FIX,
            slug="live-b",
            title="Live B",
            target_branch="feat/live-b",
            allowed_paths=["app/"],
        )
        spec_store_b.mark_ready(spec_b.id)

        paused_a = engine_a.tick()[0]
        paused_b = engine_b.tick()[0]
        assert paused_a.head_sha is not None and paused_b.head_sha is not None

        # Test CLI `run approve-boundary` in idle mode AND when daemon lock is held!
        cli = CliRunner()
        res_cli_a = cli.invoke(
            cli_app,
            [
                "run",
                "approve-boundary",
                spec_a.id,
                "--sha",
                paused_a.head_sha,
                "--run-id",
                paused_a.id,
                "--path",
                str(repo_a),
                "--json",
            ],
        )
        assert res_cli_a.exit_code == 0, res_cli_a.output
        data_a = json.loads(res_cli_a.output)
        assert data_a["ok"] is True
        assert data_a["kind"] == "approve_boundary"
        assert data_a["status"] == "pending"

        # Non-daemon lock refusal on repo_b
        lock_b = repo_b / ".forgecruise" / "state" / "orchestrator.lock"
        with ProcessFileLock(lock_b, mode="run_once", scope="project:proj-b"):
            res_blocked = cli.invoke(
                cli_app,
                [
                    "run",
                    "approve-boundary",
                    spec_b.id,
                    "--sha",
                    paused_b.head_sha,
                    "--path",
                    str(repo_b),
                    "--json",
                ],
            )
            assert res_blocked.exit_code == 1

        # Daemon lock allows enqueueing on repo_b!
        with ProcessFileLock(lock_b, mode="daemon", scope="project:proj-b"):
            res_cli_b = cli.invoke(
                cli_app,
                [
                    "run",
                    "approve-boundary",
                    spec_b.id,
                    "--sha",
                    paused_b.head_sha,
                    "--path",
                    str(repo_b),
                    "--json",
                ],
            )
            assert res_cli_b.exit_code == 0, res_cli_b.output

        # Multi-project ConcurrentScheduler picks up both resumes concurrently under cap=1!
        sched = ConcurrentScheduler(
            projects=[
                ScheduledProject("proj-a", engine_a),
                ScheduledProject("proj-b", engine_b),
            ],
            global_max_concurrent_runs=1,
            interval=0.05,
        )
        summary = sched.run_forever(drain=True)
        assert summary.intents_applied == 2
        assert summary.intents_failed == 0
        assert store_a.get_run(paused_a.id).phase == RunPhase.MERGED  # type: ignore[union-attr]
        assert store_b.get_run(paused_b.id).phase == RunPhase.MERGED  # type: ignore[union-attr]
        assert len(runner_a.coding_calls) == 1
        assert len(runner_b.coding_calls) == 1
        assert (
            len(store_a.list_events_by_types(["run.boundary_approved"], run_ids=[paused_a.id])) == 1
        )
        assert (
            len(store_b.list_events_by_types(["run.boundary_approved"], run_ids=[paused_b.id])) == 1
        )


def test_dual_host_fc_state_owner_only_claim_loss_and_no_converge_grant_inference(
    tmp_path: Path,
) -> None:
    """Two independent SQLite DBs + bare fc/state: owner-only, claim-loss, no Converge inference."""
    bare_target = tmp_path / "bare-target.git"
    bare_specs = tmp_path / "bare-specs.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_target))
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_specs))

    # Seed bare_target with main + feat/dual
    seed_t = _init_repo(tmp_path / "seed-target")
    _git(seed_t, "branch", "feat/dual")
    _git(seed_t, "remote", "add", "origin", str(bare_target))
    _git(seed_t, "push", "origin", "main", "feat/dual")

    # Seed bare_specs control-plane repo
    seed_s = tmp_path / "seed-specs"
    seed_s.mkdir()
    _git(seed_s, "init", "-b", "main")
    _git(seed_s, "config", "user.name", "Engineer")
    _git(seed_s, "config", "user.email", "engineer@example.com")
    (seed_s / "specs" / "active").mkdir(parents=True)
    (seed_s / "specs" / "active" / ".gitkeep").write_text("", encoding="utf-8")
    _git(seed_s, "add", "-A")
    _git(seed_s, "commit", "-m", "init specs")
    _git(seed_s, "remote", "add", "origin", str(bare_specs))
    _git(seed_s, "push", "origin", "main")

    host_a_target = tmp_path / "host-a-target"
    host_b_target = tmp_path / "host-b-target"
    host_a_specs = tmp_path / "host-a-specs"
    host_b_specs = tmp_path / "host-b-specs"
    _git(tmp_path, "clone", str(bare_target), str(host_a_target))
    _git(tmp_path, "clone", str(bare_target), str(host_b_target))
    _git(tmp_path, "clone", str(bare_specs), str(host_a_specs))
    _git(tmp_path, "clone", str(bare_specs), str(host_b_specs))
    for repo in (host_a_target, host_b_target, host_a_specs, host_b_specs):
        _git(repo, "config", "user.name", "Bot")
        _git(repo, "config", "user.email", "bot@example.com")
    _git(host_a_target, "checkout", "-b", "feat/dual", "origin/feat/dual")
    _git(host_b_target, "checkout", "-b", "feat/dual", "origin/feat/dual")

    cfg_a = ProjectConfig(
        project_name="dual-proj",
        default_branch="main",
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        default_verify_cmd="python3 -c 'print(1)'",
        worker_role=WorkerRole.DISPATCH,
        handoff_mode=HandoffMode.GIT_STATE,
        pr_creation_mode=PrCreationMode.SHARED_BOT,
        host_id="host-a",
    )
    # Host B enforces STRICTER protected_paths (including app/secret.py)!
    cfg_b = cfg_a.model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/", "app/secret.py"],
            "worker_role": WorkerRole.CONVERGE,
            "host_id": "host-b",
        }
    )

    spec_store_a = FilesystemSpecStore(host_a_specs / "specs", repo_root=host_a_specs)
    spec_store_a.ensure_dirs()
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="dual-waive",
        title="Dual host waiver and strict converge",
        target_branch="feat/dual",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(host_a_specs, "add", "-A")
    _git(host_a_specs, "commit", "-m", "add spec")
    _git(host_a_specs, "push", "origin", "main")
    _git(host_b_specs, "pull", "--ff-only", "origin", "main")
    spec_store_b = FilesystemSpecStore(host_b_specs / "specs", repo_root=host_b_specs)

    with (
        RuntimeStore(tmp_path / "host-a.db") as store_a,
        RuntimeStore(tmp_path / "host-b.db") as store_b,
    ):
        channel_a = GitStateChannel(host_a_specs, single_repo=True)
        channel_b = GitStateChannel(host_b_specs, single_repo=True)
        runner_a = MockRunner(
            {
                spec.id: MockScenario(
                    initial_files={
                        "app/secret.py": "SECRET = True\n",
                        ".github/workflows/ci.yml": "name: Dual CI\n",
                    }
                )
            }
        )
        engine_a = WorkflowEngine(
            repo_root=host_a_target,
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(
                host_a_target,
                protected_paths=cfg_a.protected_paths,
                boundary_policy=cfg_a.boundary_policy,
            ),
            runner=runner_a,
            host=LocalGitAdapter(host_a_target, store_a),
            handoff_channel=channel_a,
            control_plane_syncer=ControlPlaneSyncer(
                host_a_specs, specs_root=host_a_specs / "specs"
            ),
        )
        engine_b = WorkflowEngine(
            repo_root=host_b_target,
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(
                host_b_target,
                protected_paths=cfg_b.protected_paths,
                boundary_policy=cfg_b.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(host_b_target, store_b),
            handoff_channel=channel_b,
            control_plane_syncer=ControlPlaneSyncer(
                host_b_specs, specs_root=host_b_specs / "specs"
            ),
        )

        # 1. Host A dispatches -> pauses at Gate #2 on .github/workflows/ci.yml
        paused_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)[0]
        assert paused_a.phase == RunPhase.NEEDS_HUMAN
        assert paused_a.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_a.head_sha is not None

        # 2. Host B observes remote pause -> projection shows remote-host indicator (NOT local CLI)
        envs_b = {e.spec_id: e for e in channel_b.list_envelopes(pull_first=True)}
        view_b = build_spec_views(
            store_b,
            spec_store_b.list_specs(),
            handoff_envelopes=envs_b,
            handoff_mode="git_state",
            local_host_id="host-b",
        )[0]
        assert view_b.active_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert view_b.suggested_cli == f"forgecruise run retry {spec.id}"
        assert view_b.boundary_pause is not None
        assert view_b.boundary_pause.executor_host == "host-a"
        assert view_b.boundary_pause.run_id == ""
        assert view_b.boundary_pause.waivable is False
        assert "host-a" in view_b.gate_reason

        # 3. Host B cannot approve Host A's pause
        with pytest.raises(ValueError):
            engine_b.request_boundary_approval(spec.id, expected_sha=paused_a.head_sha)

        # 4. Simulate fc/state claim loss on Host A: external overwrite changes head_sha -> fail!
        intent_lost = engine_a.request_boundary_approval(
            spec.id, run_id=paused_a.id, expected_sha=paused_a.head_sha
        )
        env_a = channel_a.get_envelope(None, spec.id, pull_first=True)
        assert env_a is not None
        channel_a.publish_envelope(
            env_a.model_copy(update={"head_sha": "f" * 40}),
            execution_id=paused_a.id,
        )
        engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert store_a.get_intent(intent_lost.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
        assert store_a.get_run(paused_a.id).phase == RunPhase.NEEDS_HUMAN  # type: ignore[union-attr]

        # Restore matching head_sha on fc/state so Host A resumes cleanly -> HANDED_OFF!
        channel_a.publish_envelope(
            env_a.model_copy(update={"head_sha": paused_a.head_sha}),
            execution_id=paused_a.id,
        )
        engine_a.request_boundary_approval(
            spec.id, run_id=paused_a.id, expected_sha=paused_a.head_sha
        )
        handed_off = engine_a.tick(worker_role=WorkerRole.DISPATCH)[0]
        assert handed_off.id == paused_a.id
        assert handed_off.phase == RunPhase.HANDED_OFF
        assert len(runner_a.coding_calls) == 1

        # 5. Host B picks up READY_FOR_CONVERGE: NEVER infers Host A's grant!
        #    Host B enforces stricter protected_paths (.github/ + app/secret.py) -> Gate #2 on B!
        converge_runs = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(converge_runs) == 1
        paused_b = converge_runs[0]
        assert paused_b.phase == RunPhase.NEEDS_HUMAN
        assert paused_b.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_b.boundary_approval is None
        assert paused_b.boundary_check is not None
        assert "app/secret.py" in paused_b.boundary_check.unauthorized_protected
        assert ".github/workflows/ci.yml" in paused_b.boundary_check.unauthorized_protected


def test_promotion_never_inherits_member_grant_and_invalidates_on_target_drift(
    temp_repo: Path,
) -> None:
    """Member grants never propagate to Promotion; Promotion grant invalidates on target drift."""
    _git(temp_repo, "branch", "feat/stack")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "protected_branches": ["main"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
        }
    )
    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = MockRunner(
            {
                "FEAT-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"Stack, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: Stack CI\n",
                    }
                )
            }
        )
        engine, spec_store = _build_single_engine(temp_repo, store, runner, cfg=cfg)

        member = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="member-ci",
            title="Member touching CI",
            target_branch="feat/stack",
            allowed_paths=["app/"],
        )
        spec_store.approve_spec(member.id)
        spec_store.mark_ready(member.id)

        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promote-stack",
            title="Promote feat/stack into main",
            target_branch="main",
            promote_from="feat/stack",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(promo.id)

        # 1. Member pauses at Gate #2 -> approved -> merges into feat/stack
        m_paused = engine.tick(spec_id=member.id)[0]
        assert m_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert m_paused.head_sha is not None
        engine.request_boundary_approval(
            member.id, run_id=m_paused.id, expected_sha=m_paused.head_sha
        )
        m_merged = engine.tick(spec_id=member.id)[0]
        assert m_merged.phase == RunPhase.MERGED

        # 2. Promotion runs -> MUST NOT inherit member's runtime grant -> pauses at Gate #2!
        p_paused = engine.tick(spec_id=promo.id)[0]
        assert p_paused.phase == RunPhase.NEEDS_HUMAN
        assert p_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused.boundary_approval is None
        assert p_paused.head_sha is not None

        # 3. Queue Promotion-level approval, then advance `main` -> grant invalidated!
        drift_intent = engine.request_boundary_approval(
            promo.id, run_id=p_paused.id, expected_sha=p_paused.head_sha
        )
        # Advance main via a clean commit in the primary checkout (main is not in worktree)
        (temp_repo / "README_DRIFT.txt").write_text("drift\n", encoding="utf-8")
        _git(temp_repo, "add", "README_DRIFT.txt")
        _git(temp_repo, "commit", "-m", "chore: advance main target")

        engine.tick(spec_id=promo.id)
        assert store.get_intent(drift_intent.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
        assert store.get_run(p_paused.id).phase == RunPhase.NEEDS_HUMAN  # type: ignore[union-attr]

        # 4. Retry Promotion against new main -> Gate #2 -> fresh Promotion grant -> Gate #4!
        engine.retry_spec(promo.id)
        p_paused_2 = engine.tick(spec_id=promo.id)[0]
        assert p_paused_2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused_2.head_sha is not None
        engine.request_boundary_approval(
            promo.id, run_id=p_paused_2.id, expected_sha=p_paused_2.head_sha
        )
        p_gate4 = engine.tick(spec_id=promo.id)[0]
        assert p_gate4.id == p_paused_2.id
        # Protected target branch `main`: Gate #4 (AWAITING_PR_APPROVAL) stays strictly separate!
        assert p_gate4.phase == RunPhase.NEEDS_HUMAN
        assert p_gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert p_gate4.pr_number is not None

        # Approving Gate #4 lands Promotion cleanly!
        landed = engine.approve_pr(
            promo.id, expected_run_id=p_gate4.id, expected_head_sha=p_gate4.head_sha
        )
        assert landed.phase == RunPhase.MERGED


def test_second_round_gate2_boundary_approval_preserves_prior_grant_union(
    temp_repo: Path,
) -> None:
    """Round-1 Gate #2 pause with prior grant accepts approve-boundary and unions approved paths."""
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "protected_branches": [],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
        }
    )
    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = MockRunner(
            {
                "FEAT-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"R0, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: CI R0\n",
                    },
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                category="correctness",
                                file_path="app/service.py",
                                line=1,
                                title="Fix greeting in Round 1",
                                detail="Round 1 must update greeting.",
                            )
                        ],
                    },
                    autofix_files_by_round={
                        1: {
                            "app/service.py": (
                                'def greet(name: str) -> str:\n    return f"R1, {name}!"\n'
                            ),
                            ".github/workflows/lint.yml": "name: Lint R1\n",
                        }
                    },
                )
            }
        )
        engine, spec_store = _build_single_engine(temp_repo, store, runner, cfg=cfg)
        spec = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="two-round-gate2",
            title="Two-round Gate #2 approval",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.approve_spec(spec.id)
        spec_store.mark_ready(spec.id)

        # Round 0 pauses on .github/workflows/ci.yml
        paused_r0 = engine.tick(spec_id=spec.id)[0]
        assert paused_r0.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_r0.head_sha is not None
        engine.request_boundary_approval(
            spec.id, run_id=paused_r0.id, expected_sha=paused_r0.head_sha
        )

        # Resume -> Round 0 review fails -> Round 1 Auto-Fix touches .github/workflows/lint.yml
        paused_r1 = engine.tick(spec_id=spec.id)[0]
        assert paused_r1.id == paused_r0.id
        assert paused_r1.phase == RunPhase.NEEDS_HUMAN
        assert paused_r1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_r1.head_sha is not None
        assert paused_r1.head_sha != paused_r0.head_sha
        assert paused_r1.boundary_check is not None
        assert paused_r1.boundary_check.unauthorized_protected == [".github/workflows/lint.yml"]

        # Second-round approval must succeed (no false 'Offending paths drifted') and union grants
        intent_r1 = engine.request_boundary_approval(
            spec.id, run_id=paused_r1.id, expected_sha=paused_r1.head_sha
        )
        grant_r1 = BoundaryApprovalGrant.model_validate(intent_r1.payload["grant"])
        assert sorted(e.path for e in grant_r1.approved_entries) == [
            ".github/workflows/ci.yml",
            ".github/workflows/lint.yml",
        ]

        merged = engine.tick(spec_id=spec.id)[0]
        assert merged.id == paused_r0.id
        assert merged.phase == RunPhase.MERGED
        assert merged.boundary_approval is not None
        assert sorted(e.path for e in merged.boundary_approval.approved_entries) == [
            ".github/workflows/ci.yml",
            ".github/workflows/lint.yml",
        ]


@pytest.mark.parametrize("dispatch_cmd", ["true", "false"])
def test_full_stage_boundary_resume_uses_converge_runners_when_split(
    temp_repo: Path, dispatch_cmd: str
) -> None:
    """Resume the interrupted Dispatch pass before allowing Converge to run."""
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "protected_branches": [],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
            "dispatch_verify_cmd": dispatch_cmd,
            "converge_verify_cmd": "true",
            "max_dispatch_autofix_rounds": 0,
        }
    )
    save_config(temp_repo, cfg)
    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        dispatch_runner = MockRunner(
            {
                "FEAT-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"D0, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: Split CI\n",
                    }
                )
            }
        )
        dispatch_reviewer = MockRunner()
        converge_runner = MockRunner(
            {
                "FEAT-001": MockScenario(
                    autofix_files_by_round={
                        1: {
                            "app/service.py": (
                                'def greet(name: str) -> str:\n    return f"C1, {name}!"\n'
                            )
                        }
                    }
                )
            }
        )
        converge_reviewer = MockRunner(
            {
                "FEAT-001": MockScenario(
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                category="correctness",
                                file_path="app/service.py",
                                line=1,
                                title="Trigger converge autofix",
                                detail="Converge coding runner should handle Round 1.",
                            )
                        ]
                    }
                )
            }
        )

        spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
        spec_store.ensure_dirs()
        sandbox = GitWorktreeSandbox(
            temp_repo,
            protected_paths=cfg.protected_paths,
            boundary_policy=cfg.boundary_policy,
        )
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=dispatch_runner,
            review_runner=dispatch_reviewer,
            converge_runner=converge_runner,
            converge_review_runner=converge_reviewer,
            host=LocalGitAdapter(temp_repo, store),
        )
        spec = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="split-runners-resume",
            title="Split runners boundary resume",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.approve_spec(spec.id)
        spec_store.mark_ready(spec.id)

        paused = engine.tick(spec_id=spec.id)[0]
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None
        assert len(dispatch_runner.coding_calls) == 1
        assert len(converge_runner.coding_calls) == 0

        engine.request_boundary_approval(spec.id, run_id=paused.id, expected_sha=paused.head_sha)
        merged = engine.tick(spec_id=spec.id)[0]
        assert merged.id == paused.id
        assert len(dispatch_runner.coding_calls) == 1
        assert len(dispatch_reviewer.review_calls) == 1
        if dispatch_cmd == "false":
            assert merged.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            assert not converge_reviewer.review_calls
            assert merged.pr_number is None
            return
        assert merged.phase == RunPhase.MERGED
        assert len(converge_reviewer.review_calls) >= 2
        assert len(converge_runner.coding_calls) == 1


def test_promotion_merge_base_sync_and_post_merge_approve_boundary(temp_repo: Path) -> None:
    """Promotion merge_base executes on boundary resume and records fresh post-merge digest."""
    _git(temp_repo, "branch", "feat/merge-base-stack")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "protected_branches": ["main"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": (
                "python3 -c 'import pathlib; assert pathlib.Path(\"MAIN_SYNC.txt\").exists()'"
            ),
        }
    )
    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = MockRunner(
            {
                "FEAT-001": MockScenario(
                    initial_files={
                        "app/service.py": (
                            'def greet(name: str) -> str:\n    return f"MB, {name}!"\n'
                        ),
                        ".github/workflows/ci.yml": "name: MergeBase CI\n",
                    }
                )
            }
        )
        # Member uses trivial verify_cmd; Promotion requires MAIN_SYNC.txt merged from main!
        member_cfg = cfg.model_copy(update={"default_verify_cmd": "python3 -c 'print(1)'"})
        engine, spec_store = _build_single_engine(temp_repo, store, runner, cfg=member_cfg)

        member = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="mb-member",
            title="Merge-base member",
            target_branch="feat/merge-base-stack",
            allowed_paths=["app/"],
        )
        spec_store.approve_spec(member.id)
        spec_store.mark_ready(member.id)

        m_paused = engine.tick(spec_id=member.id)[0]
        assert m_paused.head_sha is not None
        engine.request_boundary_approval(
            member.id, run_id=m_paused.id, expected_sha=m_paused.head_sha
        )
        assert engine.tick(spec_id=member.id)[0].phase == RunPhase.MERGED

        # Advance main ahead of feat/merge-base-stack with MAIN_SYNC.txt
        (temp_repo / "MAIN_SYNC.txt").write_text("from main\n", encoding="utf-8")
        _git(temp_repo, "add", "MAIN_SYNC.txt")
        _git(temp_repo, "commit", "-m", "chore: advance main with MAIN_SYNC.txt")

        # Create Promotion Spec with merge_base and verify_cmd checking MAIN_SYNC.txt.
        promo_engine, _ = _build_single_engine(temp_repo, store, runner, cfg=cfg)
        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promote-mb",
            title="Promote with merge_base",
            target_branch="main",
            promote_from="feat/merge-base-stack",
            base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(promo.id)

        # Round 0 pauses at Step 1 Gate #2 BEFORE merge_base_hook runs
        p_paused_0 = promo_engine.tick(spec_id=promo.id)[0]
        assert p_paused_0.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused_0.head_sha is not None

        # Approve Round 0 -> resume runs merge_base_hook, creating merge commit M1 with MAIN_SYNC.
        promo_engine.request_boundary_approval(
            promo.id, run_id=p_paused_0.id, expected_sha=p_paused_0.head_sha
        )
        p_paused_1 = promo_engine.tick(spec_id=promo.id)[0]
        assert p_paused_1.id == p_paused_0.id
        assert p_paused_1.phase == RunPhase.NEEDS_HUMAN
        assert p_paused_1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused_1.head_sha is not None
        assert p_paused_1.head_sha != p_paused_0.head_sha
        assert p_paused_1.worktree_path is not None
        assert (Path(p_paused_1.worktree_path) / "MAIN_SYNC.txt").exists()

        # Post-merge approve-boundary MUST succeed (fresh promo_digest for post-merge base/head).
        promo_engine.request_boundary_approval(
            promo.id, run_id=p_paused_1.id, expected_sha=p_paused_1.head_sha
        )
        p_gate4 = promo_engine.tick(spec_id=promo.id)[0]
        assert p_gate4.id == p_paused_0.id
        assert p_gate4.phase == RunPhase.NEEDS_HUMAN
        assert p_gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

        landed = promo_engine.approve_pr(
            promo.id, expected_run_id=p_gate4.id, expected_head_sha=p_gate4.head_sha
        )
        assert landed.phase == RunPhase.MERGED


def test_promotion_autofix_timeout_continuation_and_second_gate2_under_grant(
    temp_repo: Path,
) -> None:
    """Promotion Auto-Fix timeout recheck uses promo_digest and Round-1 Gate #2 approves cleanly."""
    _git(temp_repo, "branch", "feat/autofix-promo")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "protected_branches": ["main"],
            "promotion_autofix": True,
            "max_coding_continuations": 1,
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "python3 -c 'print(1)'",
        }
    )

    class _PromoTimeoutAndSecondGateRunner(AgentRunner):
        def __init__(self) -> None:
            self.promo_autofix_attempts = 0
            self.promo_review_rounds: list[int] = []

        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object | None = None,
        ) -> CodingResult:
            if request.spec.id == "FEAT-001":
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"Promo0, {name}!"\n',
                    encoding="utf-8",
                )
                ci_file = request.worktree_path / ".github" / "workflows" / "ci.yml"
                ci_file.parent.mkdir(parents=True, exist_ok=True)
                ci_file.write_text("name: Promo0 CI\n", encoding="utf-8")
                return CodingResult(summary="member coded")

            # Promotion Auto-Fix Round 1: attempt 0 edits app/service.py and times out;
            # continuation attempt 1 edits app/service.py + touches second protected file!
            self.promo_autofix_attempts += 1
            if request.continuation_attempt == 0:
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"PromoPartial, {name}!"\n',
                    encoding="utf-8",
                )
                raise RunnerTimeoutError(
                    "simulated promotion autofix timeout",
                    timeout_sec=30,
                    elapsed_ms=100,
                    partial_output="partial progress",
                )
            (request.worktree_path / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"PromoFixed, {name}!"\n',
                encoding="utf-8",
            )
            extra = request.worktree_path / ".forgecruise" / "promo-extra.yaml"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text("extra: true\n", encoding="utf-8")
            return CodingResult(summary="promotion autofix continuation completed")

        def run_review(
            self,
            request: ReviewRequest,
            *,
            stop_event: object | None = None,
        ) -> ReviewResult:
            if request.spec.id == "FEAT-001":
                return ReviewResult(summary="member clean")
            self.promo_review_rounds.append(request.round_num)
            if request.review_mode == ReviewMode.LEDGER_AUDIT:
                return ReviewResult(
                    summary="ledger resolved",
                    ledger_resolutions=[
                        LedgerResolutionVerdict(
                            finding_id=item.id,
                            status="resolved",
                            rationale="Greeting updated to PromoFixed.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/service.py",
                                    start_line=2,
                                    end_line=2,
                                    quote='    return f"PromoFixed, {name}!"',
                                )
                            ],
                        )
                        for item in request.prior_findings
                    ],
                )
            if request.round_num == 0:
                from forgecruise.models import ReviewFinding

                return ReviewResult(
                    summary="needs promo autofix",
                    findings=[
                        ReviewFinding(
                            id="promo-r0-1",
                            run_id=request.run_id,
                            round_num=0,
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            file_path="app/service.py",
                            line=1,
                            title="Fix promotion greeting",
                            detail="Greeting must be PromoFixed.",
                            evidence_trace="app/service.py:1 -> greet -> returns Promo0",
                        )
                    ],
                )
            return ReviewResult(summary="promotion clean")

    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        runner = _PromoTimeoutAndSecondGateRunner()
        save_config(temp_repo, cfg)
        spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
        spec_store.ensure_dirs()
        sandbox = GitWorktreeSandbox(
            temp_repo,
            protected_paths=cfg.protected_paths,
            boundary_policy=cfg.boundary_policy,
        )
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=LocalGitAdapter(temp_repo, store),
        )

        member = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promo-af-member",
            title="Promotion autofix member",
            target_branch="feat/autofix-promo",
            allowed_paths=["app/"],
        )
        spec_store.approve_spec(member.id)
        spec_store.mark_ready(member.id)
        m_paused = engine.tick(spec_id=member.id)[0]
        assert m_paused.head_sha is not None
        engine.request_boundary_approval(
            member.id, run_id=m_paused.id, expected_sha=m_paused.head_sha
        )
        assert engine.tick(spec_id=member.id)[0].phase == RunPhase.MERGED

        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promote-af",
            title="Promote with autofix",
            target_branch="main",
            promote_from="feat/autofix-promo",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(promo.id)

        # Round 0 Gate #2 pause on .github/workflows/ci.yml
        p_paused_0 = engine.tick(spec_id=promo.id)[0]
        assert p_paused_0.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused_0.head_sha is not None
        engine.request_boundary_approval(
            promo.id, run_id=p_paused_0.id, expected_sha=p_paused_0.head_sha
        )

        # Resume -> Round 0 review fails -> Round 1 Auto-Fix times out (continuation MUST pass
        # boundary check with promo_digest!) -> continuation touches .forgecruise/promo-extra.yaml
        # -> waivable Round-1 Gate #2 pause!
        p_paused_1 = engine.tick(spec_id=promo.id)[0]
        assert runner.promo_autofix_attempts == 2
        assert p_paused_1.id == p_paused_0.id
        assert p_paused_1.phase == RunPhase.NEEDS_HUMAN
        assert p_paused_1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert p_paused_1.head_sha is not None
        assert p_paused_1.head_sha != p_paused_0.head_sha
        assert p_paused_1.boundary_check is not None
        assert p_paused_1.boundary_check.waivable is True
        assert p_paused_1.boundary_check.unauthorized_protected == [".forgecruise/promo-extra.yaml"]

        # Approve Round-1 Promotion Gate #2 -> MUST succeed with union of both protected files!
        intent_p1 = engine.request_boundary_approval(
            promo.id, run_id=p_paused_1.id, expected_sha=p_paused_1.head_sha
        )
        grant_p1 = BoundaryApprovalGrant.model_validate(intent_p1.payload["grant"])
        assert sorted(e.path for e in grant_p1.approved_entries) == [
            ".forgecruise/promo-extra.yaml",
            ".github/workflows/ci.yml",
        ]

        p_gate4 = engine.tick(spec_id=promo.id)[0]
        assert p_gate4.id == p_paused_0.id
        assert p_gate4.phase == RunPhase.NEEDS_HUMAN
        assert p_gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        landed = engine.approve_pr(
            promo.id, expected_run_id=p_gate4.id, expected_head_sha=p_gate4.head_sha
        )
        assert landed.phase == RunPhase.MERGED


class _RemoteBackedHostProxy:
    """Non-LocalGitAdapter host proxy so `resolve_target_branch_sha` prefers `origin/*`."""

    def __init__(self, inner: LocalGitAdapter) -> None:
        self._inner = inner
        self.pr_calls: int = 0

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        return self._inner.ensure_branch(branch_name=branch_name, base_branch=base_branch)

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
        self.pr_calls += 1
        return self._inner.ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            body=body,
            force_push=force_push,
            refresh_number=refresh_number,
        )

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        return self._inner.get_pull_request(branch_name=branch_name, pr_number=pr_number)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        return self._inner.list_open_pull_requests(branch_prefix=branch_prefix)

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        self._inner.set_commit_status(
            sha, state, context, description=description, target_url=target_url
        )

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        return self._inner.get_failed_checks_log(
            pr_number=pr_number, head_sha=head_sha, max_bytes=max_bytes
        )

    def post_comment(self, *, pr_number: int, body: str) -> None:
        self._inner.post_comment(pr_number=pr_number, body=body)

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        return self._inner.approve_pull_request(pr_number=pr_number, approver=approver)

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
        delete_source_branch: bool = True,
        expected_head_sha: str | None = None,
    ) -> str:
        return self._inner.merge_pull_request(
            pr_number=pr_number,
            target_branch=target_branch,
            commit_title=commit_title,
            merge_strategy=merge_strategy,
            delete_source_branch=delete_source_branch,
            expected_head_sha=expected_head_sha,
        )


def test_promotion_resume_invalidates_grant_on_remote_promote_from_drift(
    tmp_path: Path,
) -> None:
    """Single-host remote-backed Promotion rejects `origin/<promote_from>` drift on resume."""
    origin_bare = tmp_path / "origin.git"
    origin_bare.mkdir(parents=True)
    _git(origin_bare, "init", "--bare")

    repo = _init_repo(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(origin_bare))
    _git(repo, "push", "-u", "origin", "main")

    # Create remote integration branch feat/remote-stack with a protected-path edit (S0).
    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(origin_bare), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")
    _git(ext_clone, "checkout", "-b", "feat/remote-stack", "origin/main")
    (ext_clone / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"Remote0, {name}!"\n', encoding="utf-8"
    )
    (ext_clone / ".github" / "workflows" / "ci.yml").write_text(
        "name: Remote0 CI\n", encoding="utf-8"
    )
    _git(ext_clone, "add", "-A")
    _git(ext_clone, "commit", "-m", "feat: S0 commit on feat/remote-stack")
    s0_sha = _git(ext_clone, "rev-parse", "HEAD")
    _git(ext_clone, "push", "-u", "origin", "feat/remote-stack")

    # Advance origin/main with MAIN_SYNC.txt so merge_base would mutate worktree if allowed!
    _git(ext_clone, "checkout", "main")
    (ext_clone / "MAIN_SYNC.txt").write_text("from remote main\n", encoding="utf-8")
    _git(ext_clone, "add", "MAIN_SYNC.txt")
    _git(ext_clone, "commit", "-m", "chore: advance origin/main")
    _git(ext_clone, "push", "origin", "main")
    _git(repo, "fetch", "origin", "--prune")

    cfg = ProjectConfig(
        handoff_mode=HandoffMode.NONE,
        protected_paths=[".github/", ".forgecruise/"],
        protected_branches=["main"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        default_verify_cmd=(
            "python3 -c 'import pathlib; assert pathlib.Path(\"MAIN_SYNC.txt\").exists()'"
        ),
    )
    save_config(repo, cfg)

    with RuntimeStore(runtime_db_path(repo)) as store:
        runner = MockRunner()
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=cfg.protected_paths,
            boundary_policy=cfg.boundary_policy,
        )
        host = _RemoteBackedHostProxy(LocalGitAdapter(repo, store))
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )

        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="remote-promo-drift",
            title="Promote remote stack",
            target_branch="main",
            promote_from="feat/remote-stack",
            base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(promo.id)

        # 1. Round-0 pauses at Gate #2 on S0 BEFORE merge_base runs.
        paused_0 = engine.tick(spec_id=promo.id)[0]
        assert paused_0.phase == RunPhase.NEEDS_HUMAN
        assert paused_0.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_0.head_sha == s0_sha
        assert paused_0.worktree_path is not None
        wt_path = Path(paused_0.worktree_path)
        assert not (wt_path / "MAIN_SYNC.txt").exists()

        # 2. Queue approve-boundary on S0, then push external commit S1 to origin/feat/remote-stack!
        intent_drift = engine.request_boundary_approval(
            promo.id, run_id=paused_0.id, expected_sha=s0_sha
        )
        _git(ext_clone, "checkout", "feat/remote-stack")
        (ext_clone / "app" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
        _git(ext_clone, "add", "app/extra.py")
        _git(ext_clone, "commit", "-m", "feat: S1 external push on feat/remote-stack")
        s1_sha = _git(ext_clone, "rev-parse", "HEAD")
        _git(ext_clone, "push", "origin", "feat/remote-stack")

        # Worker pickup MUST fetch origin, reject S1 drift, fail intent, and keep worktree intact!
        engine.tick(spec_id=promo.id)
        failed_intent = store.get_intent(intent_drift.id)
        assert failed_intent is not None
        assert failed_intent.status == ControlIntentStatus.FAILED
        assert "drifted" in (failed_intent.error or "").lower()
        still_paused = store.get_run(paused_0.id)
        assert still_paused is not None
        assert still_paused.phase == RunPhase.NEEDS_HUMAN
        assert still_paused.boundary_approval is None
        assert _git(wt_path, "rev-parse", "HEAD") == s0_sha
        assert not (wt_path / "MAIN_SYNC.txt").exists()
        assert host.pr_calls == 0

        # 3. Retry against S1 -> pauses at Gate #2 on S1. Now test TOCTOU window where S2 is
        # pushed AFTER claim succeeds and BEFORE resume_promotion_after_boundary_approval fetches!
        engine.retry_spec(promo.id)
        paused_1 = engine.tick(spec_id=promo.id)[0]
        assert paused_1.phase == RunPhase.NEEDS_HUMAN
        assert paused_1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_1.head_sha == s1_sha
        assert paused_1.worktree_path is not None
        wt_path_1 = Path(paused_1.worktree_path)

        intent_toctou = engine.request_boundary_approval(
            promo.id, run_id=paused_1.id, expected_sha=s1_sha
        )
        # Claim while origin/feat/remote-stack is still at S1 (simulating clean claim before drift).
        plans, _deferred = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
        assert len(plans) == 1
        claimed = engine.claim_spec_run(promo, plan=plans[0])
        assert claimed is not None
        claimed_run, _ = claimed
        assert claimed_run.id == paused_1.id
        assert claimed_run.boundary_approval is not None
        assert store.get_intent(intent_toctou.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]

        # Push S2 to origin/feat/remote-stack during the TOCTOU window!
        (ext_clone / "app" / "extra2.py").write_text("EXTRA2 = 2\n", encoding="utf-8")
        _git(ext_clone, "add", "app/extra2.py")
        _git(ext_clone, "commit", "-m", "feat: S2 TOCTOU push on feat/remote-stack")
        s2_sha = _git(ext_clone, "rev-parse", "HEAD")
        _git(ext_clone, "push", "origin", "feat/remote-stack")

        resumed_after_drift = engine.promotion.resume_promotion_after_boundary_approval(
            promo, claimed_run
        )
        assert resumed_after_drift.id == paused_1.id
        assert resumed_after_drift.phase == RunPhase.NEEDS_HUMAN
        assert resumed_after_drift.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert resumed_after_drift.boundary_approval is None
        assert "drifted" in (resumed_after_drift.status_reason or "").lower()
        # Worktree was NOT mutated by _merge_base_hook and no PR/review ran!
        assert _git(wt_path_1, "rev-parse", "HEAD") == s1_sha
        assert not (wt_path_1 / "MAIN_SYNC.txt").exists()
        assert len(runner.review_calls) == 0
        assert host.pr_calls == 0

        # 4. Retry on S2 -> approve S2 -> merge_base creates unpushed local M1 (origin still S2)
        # -> verify rewind force-push on origin/feat/remote-stack is ALSO caught, while steady S2
        # allows post-merge approve-boundary to pass cleanly!
        engine.retry_spec(promo.id)
        paused_2 = engine.tick(spec_id=promo.id)[0]
        assert paused_2.head_sha == s2_sha
        engine.request_boundary_approval(promo.id, run_id=paused_2.id, expected_sha=s2_sha)

        # Resume runs merge_base -> creates local unpushed M1 containing MAIN_SYNC.txt -> pauses!
        paused_m1 = engine.tick(spec_id=promo.id)[0]
        assert paused_m1.id == paused_2.id
        assert paused_m1.phase == RunPhase.NEEDS_HUMAN
        assert paused_m1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_m1.head_sha is not None
        assert paused_m1.head_sha != s2_sha
        assert paused_m1.worktree_path is not None
        assert (Path(paused_m1.worktree_path) / "MAIN_SYNC.txt").exists()

        # Verify rewind force-push (origin/feat/remote-stack -> ancestor S1) is ALSO rejected!
        intent_rewind = engine.request_boundary_approval(
            promo.id, run_id=paused_m1.id, expected_sha=paused_m1.head_sha
        )
        _git(ext_clone, "push", "--force", "origin", f"{s1_sha}:refs/heads/feat/remote-stack")
        engine.tick(spec_id=promo.id)
        failed_rewind = store.get_intent(intent_rewind.id)
        assert failed_rewind is not None
        assert failed_rewind.status == ControlIntentStatus.FAILED
        assert "drifted" in (failed_rewind.error or "").lower()

        # Restore origin/feat/remote-stack to pinned S2 -> post-merge approval resumes cleanly!
        _git(ext_clone, "push", "--force", "origin", f"{s2_sha}:refs/heads/feat/remote-stack")
        _git(repo, "fetch", "origin", "--prune")
        engine.request_boundary_approval(
            promo.id, run_id=paused_m1.id, expected_sha=paused_m1.head_sha
        )
        gate4 = engine.tick(spec_id=promo.id)[0]
        assert gate4.id == paused_2.id
        assert gate4.phase == RunPhase.NEEDS_HUMAN
        assert gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert len(runner.review_calls) >= 1
        assert host.pr_calls >= 1


def test_promotion_resume_rejects_pre_pause_fetched_remote_drift_under_local_adapter(
    tmp_path: Path,
) -> None:
    """Pinned `promote_from_remote_sha` still enforces remote ancestry under `LocalGitAdapter`."""
    from forgecruise.engine._promotion_ops import lookup_paused_promote_from_remote_sha

    origin_bare = tmp_path / "origin.git"
    origin_bare.mkdir(parents=True)
    _git(origin_bare, "init", "--bare")

    repo = _init_repo(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", str(origin_bare))
    _git(repo, "push", "-u", "origin", "main")

    # Create remote integration branch feat/local-remote-stack at S0 with a protected-path edit.
    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(origin_bare), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")
    _git(ext_clone, "checkout", "-b", "feat/local-remote-stack", "origin/main")
    (ext_clone / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"LocalRemote0, {name}!"\n', encoding="utf-8"
    )
    (ext_clone / ".github" / "workflows" / "ci.yml").write_text(
        "name: LocalRemote0 CI\n", encoding="utf-8"
    )
    _git(ext_clone, "add", "-A")
    _git(ext_clone, "commit", "-m", "feat: S0 commit on feat/local-remote-stack")
    s0_sha = _git(ext_clone, "rev-parse", "HEAD")
    _git(ext_clone, "push", "-u", "origin", "feat/local-remote-stack")

    # Advance origin/main so merge_base would mutate the worktree if resume were wrongly allowed.
    _git(ext_clone, "checkout", "main")
    (ext_clone / "MAIN_SYNC.txt").write_text("from remote main\n", encoding="utf-8")
    _git(ext_clone, "add", "MAIN_SYNC.txt")
    _git(ext_clone, "commit", "-m", "chore: advance origin/main")
    _git(ext_clone, "push", "origin", "main")
    _git(repo, "fetch", "origin", "--prune")
    _git(repo, "branch", "feat/local-remote-stack", "origin/feat/local-remote-stack")

    cfg = ProjectConfig(
        handoff_mode=HandoffMode.NONE,
        protected_paths=[".github/", ".forgecruise/"],
        protected_branches=["main"],
        boundary_policy=BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
    )
    save_config(repo, cfg)

    with RuntimeStore(runtime_db_path(repo)) as store:
        runner = MockRunner()
        spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
        spec_store.ensure_dirs()
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=cfg.protected_paths,
            boundary_policy=cfg.boundary_policy,
        )
        host = LocalGitAdapter(repo, store)
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )

        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="local-remote-pre-pause-drift",
            title="Promote with pre-pause fetched drift",
            target_branch="main",
            promote_from="feat/local-remote-stack",
            base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(promo.id)

        # Simulate concurrent fetch updating origin/feat/local-remote-stack to S1 AFTER
        # prepare_promotion_worktree() checks out S0 and BEFORE pause_path() snapshots the ref.
        s1_holder: list[str] = []
        orig_prepare = sandbox.prepare_promotion_worktree

        def _prepare_then_fetch_s1(*args: object, **kwargs: object) -> object:
            wt = orig_prepare(*args, **kwargs)  # type: ignore[arg-type]
            if not s1_holder:
                _git(ext_clone, "checkout", "feat/local-remote-stack")
                (ext_clone / "app" / "concurrent.py").write_text(
                    "CONCURRENT = 1\n", encoding="utf-8"
                )
                _git(ext_clone, "add", "app/concurrent.py")
                _git(ext_clone, "commit", "-m", "feat: S1 external push before pause")
                s1_holder.append(_git(ext_clone, "rev-parse", "HEAD"))
                _git(ext_clone, "push", "origin", "feat/local-remote-stack")
                _git(repo, "fetch", "origin", "--prune")
            return wt

        sandbox.prepare_promotion_worktree = _prepare_then_fetch_s1  # type: ignore[method-assign]

        paused = engine.tick(spec_id=promo.id)[0]
        assert len(s1_holder) == 1
        s1_sha = s1_holder[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha == s0_sha
        assert paused.worktree_path is not None
        wt_path = Path(paused.worktree_path)
        assert not (wt_path / "MAIN_SYNC.txt").exists()
        # Confirm pause_path() pinned S1 while worktree HEAD and local branch remain at S0.
        assert lookup_paused_promote_from_remote_sha(engine.runtime, paused) == s1_sha
        assert engine.runtime.resolve_target_branch_sha("feat/local-remote-stack") == s0_sha

        # 1. request_boundary_approval() MUST reject stale S0 even though pinned == live == S1.
        with pytest.raises(ValueError, match="drifted"):
            engine.request_boundary_approval(promo.id, run_id=paused.id, expected_sha=s0_sha)

        # 2. Direct resume_promotion_after_boundary_approval() MUST also invalidate any grant
        # and refuse to run _merge_base_hook, review, verify, or PR creation on stale S0.
        stale_grant = BoundaryApprovalGrant(
            run_id=paused.id,
            base_sha=paused.base_sha or "",
            head_sha=s0_sha,
            spec_sha="stale-promo-digest",
            policy_digest=engine.runtime.boundary_policy_digest(),
            approved_entries=[],
        )
        resuming = store.update_run(
            paused.model_copy(
                update={"phase": RunPhase.IN_REVIEW, "boundary_approval": stale_grant}
            )
        )
        resumed = engine.promotion.resume_promotion_after_boundary_approval(promo, resuming)
        assert resumed.id == paused.id
        assert resumed.phase == RunPhase.NEEDS_HUMAN
        assert resumed.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert resumed.boundary_approval is None
        assert "drifted" in (resumed.status_reason or "").lower()
        assert _git(wt_path, "rev-parse", "HEAD") == s0_sha
        assert not (wt_path / "MAIN_SYNC.txt").exists()
        assert len(runner.review_calls) == 0
        assert host.get_pull_request(branch_name=paused.branch_name) is None


def test_missing_or_incomplete_pause_evidence_and_handoff_disable_bypass_rejected(
    tmp_path: Path,
) -> None:
    # Build bare origin + control-plane specs repo so we can test git_state handoff disable bypass
    origin_target = tmp_path / "origin-target.git"
    origin_specs = tmp_path / "origin-specs.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin_target))
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin_specs))

    seed_target = tmp_path / "seed-target"
    _git(tmp_path, "clone", str(origin_target), str(seed_target))
    _git(seed_target, "config", "user.name", "Test")
    _git(seed_target, "config", "user.email", "test@example.com")
    (seed_target / "app").mkdir()
    (seed_target / "app" / "__init__.py").write_text("", encoding="utf-8")
    (seed_target / ".github" / "workflows").mkdir(parents=True)
    (seed_target / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(seed_target, "add", ".")
    _git(seed_target, "commit", "-m", "chore: seed")
    _git(seed_target, "push", "-u", "origin", "main")

    seed_specs = tmp_path / "seed-specs"
    _git(tmp_path, "clone", str(origin_specs), str(seed_specs))
    _git(seed_specs, "config", "user.name", "Test")
    _git(seed_specs, "config", "user.email", "test@example.com")
    spec_store_seed = FilesystemSpecStore(seed_specs / "specs", repo_root=seed_specs)
    spec = spec_store_seed.create_spec(
        kind=SpecKind.FIX,
        slug="pause-evidence-and-handoff-disable",
        title="Require complete pause evidence and enforce persisted host ownership",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_seed.mark_ready(spec.id)
    _git(seed_specs, "add", ".")
    _git(seed_specs, "commit", "-m", "chore: seed spec")
    _git(seed_specs, "push", "-u", "origin", "main")

    host_a_target = tmp_path / "host-a-target"
    host_a_specs = tmp_path / "host-a-specs"
    _git(tmp_path, "clone", str(origin_target), str(host_a_target))
    _git(tmp_path, "clone", str(origin_specs), str(host_a_specs))
    for r in (host_a_target, host_a_specs):
        _git(r, "config", "user.name", "Test")
        _git(r, "config", "user.email", "test@example.com")

    cfg_a = ProjectConfig(
        project_name="proj-sec",
        host_id="host-a",
        handoff_mode=HandoffMode.GIT_STATE,
        protected_paths=[".github/", ".forgecruise/"],
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store_a = FilesystemSpecStore(host_a_specs / "specs", repo_root=host_a_specs)
    db_path = tmp_path / "sec_runtime.db"
    with RuntimeStore(db_path) as store_a:
        channel_a = GitStateChannel(host_a_specs)
        engine_a = WorkflowEngine(
            repo_root=host_a_target,
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(
                host_a_target,
                protected_paths=cfg_a.protected_paths,
                boundary_policy=cfg_a.boundary_policy,
            ),
            runner=MockRunner(
                {
                    spec.id: MockScenario(
                        initial_files={".github/workflows/ci.yml": "name: Modified CI\n"}
                    )
                }
            ),
            host=LocalGitAdapter(host_a_target, store_a),
            handoff_channel=channel_a,
            control_plane_syncer=ControlPlaneSyncer(
                host_a_specs, specs_root=host_a_specs / "specs"
            ),
        )
        paused = engine_a.tick(worker_role=WorkerRole.DISPATCH)[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None

        # 1. Disabling handoff & changing host_id against the same DB/worktree MUST fail closed!
        cfg_disabled_b = cfg_a.model_copy(
            update={"handoff_mode": HandoffMode.NONE, "host_id": "host-b"}
        )
        engine_disabled_b = WorkflowEngine(
            repo_root=host_a_target,
            config=cfg_disabled_b,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(
                host_a_target,
                protected_paths=cfg_disabled_b.protected_paths,
                boundary_policy=cfg_disabled_b.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(host_a_target, store_a),
        )
        with pytest.raises(ValueError, match="owner-host-only"):
            engine_disabled_b.request_boundary_approval(
                spec.id, run_id=paused.id, expected_sha=paused.head_sha
            )

        # Even keeping host_id=host-a while disabling git_state handoff MUST fail closed!
        cfg_disabled_a = cfg_a.model_copy(update={"handoff_mode": HandoffMode.NONE})
        engine_disabled_a = WorkflowEngine(
            repo_root=host_a_target,
            config=cfg_disabled_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(
                host_a_target,
                protected_paths=cfg_disabled_a.protected_paths,
                boundary_policy=cfg_disabled_a.boundary_policy,
            ),
            runner=MockRunner(),
            host=LocalGitAdapter(host_a_target, store_a),
        )
        with pytest.raises(ValueError, match="git_state handoff"):
            engine_disabled_a.request_boundary_approval(
                spec.id, run_id=paused.id, expected_sha=paused.head_sha
            )

        # 2. Missing pause event evidence (e.g. crash between update_run & append_event) MUST fail!
        store_a._conn.execute(  # noqa: SLF001
            "DELETE FROM events WHERE run_id = ? AND event_type = 'run.needs_human'",
            (paused.id,),
        )
        store_a._conn.commit()  # noqa: SLF001
        with pytest.raises(ValueError, match="Missing Gate #2 pause evidence"):
            engine_a.request_boundary_approval(
                spec.id, run_id=paused.id, expected_sha=paused.head_sha
            )

        # 3. Incomplete pause event (missing spec_sha/policy_digest) MUST also fail closed!
        store_a.append_event(
            "run.needs_human",
            "Incomplete event",
            spec_id=spec.id,
            run_id=paused.id,
            payload={
                "gate": NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value,
                "pause_revision": paused.pause_revision,
            },
        )
        with pytest.raises(ValueError, match="Incomplete Gate #2 pause evidence"):
            engine_a.request_boundary_approval(
                spec.id, run_id=paused.id, expected_sha=paused.head_sha
            )


@pytest.mark.parametrize("remote_only", [False, True])
def test_promotion_grant_becomes_stale_when_target_advances_during_gate4(
    tmp_path: Path, remote_only: bool
) -> None:
    repo = _init_repo(tmp_path / "promo-stale")
    _git(repo, "checkout", "-b", "feat/promo-stale")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: Promo CI\n", encoding="utf-8")
    _git(repo, "add", ".github/workflows/ci.yml")
    _git(repo, "commit", "-m", "feat: touch protected path on integration branch")
    _git(repo, "checkout", "main")

    cfg = ProjectConfig(
        project_name="promo-stale",
        protected_branches=["main"],
        protected_paths=[".github/", ".forgecruise/"],
        default_verify_cmd="true",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-stale-grant",
        title="Promotion stale grant on target advance",
        target_branch="main",
        promote_from="feat/promo-stale",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo.id)

    with RuntimeStore(tmp_path / "promo_stale.db") as store:
        sandbox = GitWorktreeSandbox(
            repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
        )
        host = LocalGitAdapter(repo, store)
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=host,
        )
        paused = engine.tick(spec_id=promo.id)[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None

        engine.request_boundary_approval(promo.id, run_id=paused.id, expected_sha=paused.head_sha)
        gate4_run = engine.tick(spec_id=promo.id)[0]
        assert gate4_run.phase == RunPhase.NEEDS_HUMAN
        assert gate4_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert gate4_run.boundary_approval is not None
        assert gate4_run.pr_number is not None

        if remote_only:
            origin = tmp_path / "origin.git"
            _git(tmp_path, "clone", "--bare", str(repo), str(origin))
            _git(repo, "remote", "add", "origin", str(origin))
            _git(repo, "fetch", "origin")
            peer = tmp_path / "peer"
            _git(tmp_path, "clone", str(origin), str(peer))
            _git(
                peer,
                "-c",
                "user.name=Peer",
                "-c",
                "user.email=peer@example.org",
                "commit",
                "--allow-empty",
                "-m",
                "advance remote main",
            )
            _git(peer, "push", "origin", "main")
            assert _git(repo, "rev-parse", "origin/main") != _git(peer, "rev-parse", "main")
            with pytest.raises(ValueError, match="stale"):
                engine.approve_pr(promo.id)
            live = host.get_pull_request(
                branch_name=gate4_run.branch_name, pr_number=gate4_run.pr_number
            )
            assert live is not None and not live.approved
            return

        # Advance main cleanly during Gate #4 -> target-bound promotion digest is now stale!
        (repo / "README.md").write_text("main advanced\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "chore: advance main during Gate #4")

        err = engine.runtime.approval_error(promo, gate4_run)
        assert err is not None and "stale" in err.lower()

        host.approve_pull_request(pr_number=gate4_run.pr_number)
        pr = host.get_pull_request(branch_name=gate4_run.branch_name, pr_number=gate4_run.pr_number)
        assert pr is not None
        outcome = engine.merge_queue.land(promo, gate4_run, pr)
        assert outcome.merged is False
        assert outcome.run.phase == RunPhase.NEEDS_HUMAN
        assert outcome.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "stale" in (outcome.run.status_reason or "").lower()


def test_boundary_resume_rejects_divergent_newer_remote_pr_head(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))

    repo = _init_repo(tmp_path / "local-repo")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")

    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(origin), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")

    cfg = ProjectConfig(
        project_name="remote-pr-head-guard",
        protected_paths=[".github/", ".forgecruise/"],
        default_verify_cmd="true",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="remote-head-guard",
        title="Do not overwrite newer remote PR head on boundary resume",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    with RuntimeStore(tmp_path / "remote_head.db") as store:
        sandbox = GitWorktreeSandbox(
            repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
        )
        host = LocalGitAdapter(repo, store)
        runner = MockRunner(
            {spec.id: MockScenario(initial_files={".github/workflows/ci.yml": "name: Paused CI\n"})}
        )
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )
        paused = engine.tick(spec_id=spec.id)[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.head_sha is not None

        # Queue approval before external contributor pushes to origin/<branch>
        intent = engine.request_boundary_approval(
            spec.id, run_id=paused.id, expected_sha=paused.head_sha
        )
        assert intent.status == ControlIntentStatus.PENDING

        # External contributor pushes a commit on the PR branch to origin
        _git(ext_clone, "checkout", "-b", paused.branch_name, "origin/main")
        (ext_clone / "app" / "contributor.py").write_text("CONTRIB = 1\n", encoding="utf-8")
        _git(ext_clone, "add", "app/contributor.py")
        _git(ext_clone, "commit", "-m", "feat: contributor commit on PR branch")
        ext_sha = _git(ext_clone, "rev-parse", "HEAD")
        _git(ext_clone, "push", "-u", "origin", paused.branch_name)

        # Resume MUST reject overwriting the newer remote head!
        resumed_list = engine.tick(spec_id=spec.id)
        if resumed_list:
            assert resumed_list[0].phase == RunPhase.NEEDS_HUMAN
            assert resumed_list[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
            assert "diverged" in (resumed_list[0].status_reason or "").lower()
        # Verify origin/<branch> still points strictly to contributor's commit (NOT overwritten!)
        assert _git(origin, "rev-parse", f"refs/heads/{paused.branch_name}") == ext_sha


def test_boundary_resume_ignores_historical_closed_pr_and_allows_paused_ancestor_pr_head(
    temp_repo: Path,
) -> None:
    cfg = ProjectConfig(
        project_name="pr-head-provenance",
        protected_paths=[".github/", ".forgecruise/"],
        default_verify_cmd="true",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="closed-and-ancestor-pr",
        title="Ignore historical closed PR on fresh run and allow paused ancestor PR head",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    with RuntimeStore(runtime_db_path(temp_repo)) as store:
        sandbox = GitWorktreeSandbox(
            temp_repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
        )
        host = LocalGitAdapter(temp_repo, store)
        runner = MockRunner(
            {
                spec.id: MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"Hi {name}"\n',
                        ".github/workflows/ci.yml": "name: Retried CI\n",
                    }
                )
            }
        )
        engine = WorkflowEngine(
            repo_root=temp_repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
        )

        # 1. Seed a historical CLOSED PR on the same branch before a fresh run starts.
        branch_name = f"fc/{spec.id}-{spec.slug}"
        main_sha = _git(temp_repo, "rev-parse", "main")
        old_pr = host.ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch="main",
            head_sha=main_sha,
            body="historical",
        )
        host.pr_store.set_local_pr_closed(pr_number=old_pr.number)

        # Fresh run (pr_number=None) pauses at Gate #2 in Round 0.
        paused = engine.tick(spec_id=spec.id)[0]
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused.pr_number is None
        assert paused.head_sha is not None

        # Approving and resuming MUST succeed despite the historical CLOSED PR!
        intent = engine.request_boundary_approval(
            spec.id, run_id=paused.id, expected_sha=paused.head_sha
        )
        assert intent.status == ControlIntentStatus.PENDING
        gate4 = engine.tick(spec_id=spec.id)[0]
        assert gate4.phase == RunPhase.NEEDS_HUMAN
        assert gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert gate4.pr_number is not None
        landed = engine.approve_pr(
            spec.id, expected_run_id=gate4.id, expected_head_sha=gate4.head_sha
        )
        assert landed.phase == RunPhase.MERGED

        # 2. Ancestor OPEN PR without origin/<branch> ref (Drift Auto-Fix / Verified Converge):
        # PR head is at C0, local HEAD advances to C1 (child of M, grandchild of C0) with
        # prev_head_sha=None (or M), and pause_path records paused_pr_head_sha=C0.
        spec2 = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="ancestor-pr-head",
            title="Allow ancestor OPEN PR head recorded at pause time",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec2 = spec_store.mark_ready(spec2.id)
        branch2 = f"fc/{spec2.id}-{spec2.slug}"
        wt2, base2 = sandbox.prepare_worktree(spec2.id, branch2, "main")
        try:
            (wt2 / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"C0 {name}"\n', encoding="utf-8"
            )
            c0 = sandbox.commit_all(wt2, "feat: C0 pushed to PR")
            open_pr = host.ensure_pull_request(
                spec=spec2,
                branch_name=branch2,
                target_branch="main",
                head_sha=c0,
                body="open",
            )

            # Advance local worktree to M (intermediate) and C1 (protected edit -> Gate #2)
            (wt2 / "app" / "extra.py").write_text("M = 1\n", encoding="utf-8")
            m_sha = sandbox.commit_all(wt2, "merge: intermediate M")
            (wt2 / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
            (wt2 / ".github" / "workflows" / "anc.yml").write_text(
                "name: Ancestor PR CI\n", encoding="utf-8"
            )
            c1 = sandbox.commit_all(wt2, "feat: C1 touches protected workflow")
            bc = sandbox.check_path_boundaries(wt2, base2, spec2)
            assert bc.passed is False and bc.waivable is True

            run2 = store.create_run(
                RunRecord(
                    id=store.next_run_id(),
                    spec_id=spec2.id,
                    phase=RunPhase.AUTO_FIXING,
                    stage=RunStage.CONVERGE,
                    branch_name=branch2,
                    target_branch="main",
                    worktree_path=str(wt2),
                    base_sha=base2,
                    head_sha=c1,
                    autofix_round=1,
                    pr_number=open_pr.number,
                    pr_url=open_pr.url,
                )
            )
            # Pause with prev_head_sha=None (Verified Converge) — must record paused_pr_head_sha=C0
            paused2 = engine.runtime.pause_path(
                spec2,
                run2,
                bc.reason,
                boundary_check=bc,
                prev_head_sha=None,
            )
            assert paused2.head_sha == c1
            # `approve-boundary` MUST succeed cleanly when PR head is still at ancestor C0!
            intent2 = engine.request_boundary_approval(spec2.id, run_id=paused2.id, expected_sha=c1)
            assert intent2.status == ControlIntentStatus.PENDING

            # Also verify `prev_head_sha=m_sha` (Drift Auto-Fix) passes live check with C0 PR head!
            from forgecruise.engine._controls import check_boundary_resume_remote_pr_head

            pr_checked, err = check_boundary_resume_remote_pr_head(
                engine.runtime,
                spec2,
                paused2,
                wt_path=wt2,
                local_head_sha=c1,
                paused_pr_head_sha=c0,
                prev_head_sha=m_sha,
                fetch=False,
            )
            assert err is None
            assert pr_checked is not None and pr_checked.number == open_pr.number

            # Closing the bound PR (run2.pr_number is set) MUST still fail closed!
            host.pr_store.set_local_pr_closed(pr_number=open_pr.number)
            _, closed_err = check_boundary_resume_remote_pr_head(
                engine.runtime,
                spec2,
                paused2,
                wt_path=wt2,
                local_head_sha=c1,
                paused_pr_head_sha=c0,
                prev_head_sha=m_sha,
                fetch=False,
            )
            assert closed_err is not None and "closed" in closed_err.lower()
        finally:
            sandbox.cleanup_worktree(wt2)


def test_boundary_resume_pushes_over_superseded_prior_run_head_and_rejects_prior_external_pr_head(
    tmp_path: Path,
) -> None:
    """Superseded prior-run resume uses --force-with-lease; external PR commits never bypass."""
    from forgecruise.engine._controls import inspect_boundary_resume_remote_pr_head

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    specs_origin = tmp_path / "specs-origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(specs_origin))

    repo = _init_repo(tmp_path / "local-repo")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")

    specs_repo = tmp_path / "specs-repo"
    specs_repo.mkdir()
    _git(specs_repo, "init", "-b", "main")
    _git(specs_repo, "config", "user.name", "Spec Admin")
    _git(specs_repo, "config", "user.email", "spec@example.com")
    _git(specs_repo, "remote", "add", "origin", str(specs_origin))
    (specs_repo / "README.md").write_text("# specs\n", encoding="utf-8")
    _git(specs_repo, "add", "README.md")
    _git(specs_repo, "commit", "-m", "init specs")
    _git(specs_repo, "push", "-u", "origin", "main")

    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(origin), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")

    cfg = ProjectConfig(
        project_name="superseded-push-and-ext-guard",
        protected_paths=[".github/", ".forgecruise/"],
        protected_branches=["main"],
        default_verify_cmd="true",
        handoff_mode=HandoffMode.GIT_STATE,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        host_id="host-a",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_repo / "specs", repo_root=specs_repo)
    spec_store.ensure_dirs()
    spec1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="superseded-retry",
        title="Push retried boundary-resumed run over superseded prior run head",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec1.id)
    spec2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="external-pr-not-superseded",
        title="Reject prior paused_pr_head_sha from external contributor",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec2.id)
    _git(specs_repo, "add", "-A")
    _git(specs_repo, "commit", "-m", "add specs")
    _git(specs_repo, "push", "origin", "main")

    with RuntimeStore(tmp_path / "superseded.db") as store:
        sandbox = GitWorktreeSandbox(
            repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
        )
        host = LocalGitAdapter(repo, store)
        channel = GitStateChannel(specs_repo, single_repo=True)
        runner = MockRunner(
            {
                spec1.id: MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"R2 {name}"\n',
                        ".github/workflows/ci.yml": "name: R2 CI\n",
                    }
                ),
                spec2.id: MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"S2 {name}"\n',
                        ".github/workflows/ci.yml": "name: S2 CI\n",
                    }
                ),
            }
        )
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
            handoff_channel=channel,
            control_plane_syncer=ControlPlaneSyncer(specs_repo, specs_root=specs_repo / "specs"),
        )

        # --- Part 1: Superseded prior-run head R1 on origin/<branch> -> R2 pushes cleanly ---
        branch1 = f"fc/{spec1.id}-{spec1.slug}"
        wt1, base1 = sandbox.prepare_worktree(f"{spec1.id}-prior", branch1, "main")
        try:
            (wt1 / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"R1 {name}"\n', encoding="utf-8"
            )
            prior = store.create_run(
                RunRecord(
                    id=store.next_run_id(),
                    spec_id=spec1.id,
                    phase=RunPhase.ABORTED,
                    stage=RunStage.FULL,
                    branch_name=branch1,
                    target_branch="main",
                    base_sha=base1,
                    executor_host="host-a",
                )
            )
            r1_sha = engine.runtime.commit_candidate(prior, wt1, "feat: prior run R1")
            engine.runtime.push_target_branch_to_origin(wt1, branch1, force=False)
            pr1 = host.ensure_pull_request(
                spec=spec1,
                branch_name=branch1,
                target_branch="main",
                head_sha=r1_sha,
                body="prior run PR",
            )
            store.update_run(
                prior.model_copy(
                    update={"head_sha": r1_sha, "pr_number": pr1.number, "pr_url": pr1.url}
                )
            )
            engine.runtime.record_branch_publication(prior, r1_sha)
        finally:
            sandbox.cleanup_worktree(wt1)
        engine.runtime.fetch_target_origin()
        assert _git(origin, "rev-parse", f"refs/heads/{branch1}") == r1_sha

        # Fresh Run 2 (pr_number=None) starts from main, commits divergent R2, pauses at Gate #2.
        paused_r2 = engine.tick(spec_id=spec1.id)[0]
        assert paused_r2.phase == RunPhase.NEEDS_HUMAN
        assert paused_r2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_r2.pr_number is None
        assert paused_r2.head_sha is not None and paused_r2.head_sha != r1_sha
        r2_sha = paused_r2.head_sha

        # Approve & resume Run 2: MUST push R2 over superseded R1 via --force-with-lease!
        intent1 = engine.request_boundary_approval(
            spec1.id, run_id=paused_r2.id, expected_sha=r2_sha
        )
        assert intent1.status == ControlIntentStatus.PENDING
        resumed_r2 = engine.tick(spec_id=spec1.id)[0]
        assert resumed_r2.id == paused_r2.id
        assert resumed_r2.phase == RunPhase.NEEDS_HUMAN
        assert resumed_r2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL, (
            resumed_r2.status_reason
        )
        assert _git(origin, "rev-parse", f"refs/heads/{branch1}") == r2_sha

        # Also test Dispatch stage boundary resume over superseded prior-run head!
        # Rewind origin/<branch1> back to r1_sha isn't needed; test a fresh Dispatch spec directly.
        spec_disp = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="superseded-dispatch",
            title="Dispatch boundary resume pushes over superseded prior run head",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec_disp.id)
        _git(specs_repo, "add", "-A")
        _git(specs_repo, "commit", "-m", "add dispatch spec")
        _git(specs_repo, "push", "origin", "main")
        runner.scenarios[spec_disp.id] = MockScenario(
            initial_files={
                "app/service.py": 'def greet(name: str) -> str:\n    return f"D2 {name}"\n',
                ".github/workflows/ci.yml": "name: D2 CI\n",
            }
        )
        branch_disp = f"fc/{spec_disp.id}-{spec_disp.slug}"
        wt_d, base_d = sandbox.prepare_worktree(f"{spec_disp.id}-prior", branch_disp, "main")
        try:
            (wt_d / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"D1 {name}"\n', encoding="utf-8"
            )
            prior = store.create_run(
                RunRecord(
                    id=store.next_run_id(),
                    spec_id=spec_disp.id,
                    phase=RunPhase.ABORTED,
                    stage=RunStage.DISPATCH,
                    branch_name=branch_disp,
                    target_branch="main",
                    base_sha=base_d,
                    executor_host="host-a",
                )
            )
            d1_sha = engine.runtime.commit_candidate(prior, wt_d, "feat: prior dispatch D1")
            engine.runtime.push_target_branch_to_origin(wt_d, branch_disp, force=False)
            engine.runtime.record_branch_publication(prior, d1_sha)
        finally:
            sandbox.cleanup_worktree(wt_d)
        engine.runtime.fetch_target_origin()

        paused_d2 = engine.tick(spec_id=spec_disp.id, worker_role=WorkerRole.DISPATCH)[0]
        assert paused_d2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_d2.head_sha is not None and paused_d2.head_sha != d1_sha
        d2_sha = paused_d2.head_sha
        engine.request_boundary_approval(spec_disp.id, run_id=paused_d2.id, expected_sha=d2_sha)
        handed_off = engine.tick(spec_id=spec_disp.id, worker_role=WorkerRole.DISPATCH)[0]
        assert handed_off.id == paused_d2.id
        assert handed_off.phase == RunPhase.HANDED_OFF, handed_off.status_reason
        assert _git(origin, "rev-parse", f"refs/heads/{branch_disp}") == d2_sha

        # --- Part 2: External contributor commit recorded in Run 1's paused_pr_head_sha MUST NOT
        #             bypass divergent-remote-head protection on retried Run 2! ---
        branch2 = f"fc/{spec2.id}-{spec2.slug}"
        _git(ext_clone, "fetch", "origin")
        _git(ext_clone, "checkout", "-b", branch2, "origin/main")
        (ext_clone / "app" / "ext_contrib.py").write_text("EXT = True\n", encoding="utf-8")
        _git(ext_clone, "add", "app/ext_contrib.py")
        _git(ext_clone, "commit", "-m", "feat: external contributor commit on PR")
        ext_sha = _git(ext_clone, "rev-parse", "HEAD")
        _git(ext_clone, "push", "-u", "origin", branch2)
        engine.runtime.fetch_target_origin()

        ext_pr = host.ensure_pull_request(
            spec=spec2,
            branch_name=branch2,
            target_branch="main",
            head_sha=ext_sha,
            body="PR with external commit",
        )
        # A previous Converge run observed EXT without authoring or publishing it.
        observed = store.create_run(
            RunRecord(
                id=store.next_run_id(),
                spec_id=spec2.id,
                phase=RunPhase.ABORTED,
                stage=RunStage.CONVERGE,
                branch_name=branch2,
                target_branch="main",
                base_sha=base1,
                head_sha=ext_sha,
                pr_number=ext_pr.number,
                pr_url=ext_pr.url,
                executor_host="host-a",
            )
        )
        engine.runtime.record_branch_publication(observed, ext_sha)
        assert not store.list_events_by_types(["run.branch_published"], run_ids=[observed.id])

        prior_r1 = store.create_run(
            observed.model_copy(
                update={"id": store.next_run_id(), "stage": RunStage.FULL, "head_sha": r1_sha}
            )
        )
        store.append_event(
            "run.needs_human",
            "Prior run paused while external contributor commit was on PR",
            spec_id=spec2.id,
            run_id=prior_r1.id,
            payload={
                "gate": NeedsHumanGate.PATH_BOUNDARY_VIOLATION.value,
                "pause_revision": 1,
                "head_sha": r1_sha,
                "paused_pr_head_sha": ext_sha,
                "paused_remote_branch_sha": ext_sha,
            },
        )

        # Fresh Run 2 (pr_number=None) pauses at Gate #2 while origin & PR are still at EXT.
        paused_s2 = engine.tick(spec_id=spec2.id)[0]
        assert paused_s2.phase == RunPhase.NEEDS_HUMAN
        assert paused_s2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_s2.pr_number is None
        assert paused_s2.head_sha is not None and paused_s2.worktree_path is not None

        # MUST reject approve-boundary and live check because EXT was not ForgeCruise-authored!
        with pytest.raises(ValueError, match="diverged"):
            engine.request_boundary_approval(
                spec2.id, run_id=paused_s2.id, expected_sha=paused_s2.head_sha
            )
        live_check = inspect_boundary_resume_remote_pr_head(
            engine.runtime,
            spec2,
            paused_s2,
            wt_path=Path(paused_s2.worktree_path),
            local_head_sha=paused_s2.head_sha,
            paused_remote_branch_sha=ext_sha,
            paused_pr_head_sha=ext_sha,
            fetch=False,
        )
        assert live_check.error is not None and "diverged" in live_check.error.lower()
        assert live_check.supersedes_prior_run_head is False
        assert live_check.superseded_origin_sha is None
        assert _git(origin, "rev-parse", f"refs/heads/{branch2}") == ext_sha


def test_boundary_resume_pinned_force_push_blocks_mid_run_external_commits_and_downgrades(
    tmp_path: Path,
) -> None:
    """Pinned --force-with-lease=<ref>:<sha> + post-push downgrade protect external commits."""
    from forgecruise.engine._controls import inspect_boundary_resume_remote_pr_head
    from forgecruise.engine._git_ops import TargetGitOps
    from forgecruise.workspace import GitRepoLocks

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    specs_origin = tmp_path / "specs-origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(specs_origin))

    repo = _init_repo(tmp_path / "local-repo")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")

    specs_repo = tmp_path / "specs-repo"
    specs_repo.mkdir()
    _git(specs_repo, "init", "-b", "main")
    _git(specs_repo, "config", "user.name", "Spec Admin")
    _git(specs_repo, "config", "user.email", "spec@example.com")
    _git(specs_repo, "remote", "add", "origin", str(specs_origin))
    (specs_repo / "README.md").write_text("# specs\n", encoding="utf-8")
    _git(specs_repo, "add", "README.md")
    _git(specs_repo, "commit", "-m", "init specs")
    _git(specs_repo, "push", "-u", "origin", "main")

    ext_clone = tmp_path / "ext-clone"
    _git(tmp_path, "clone", str(origin), str(ext_clone))
    _git(ext_clone, "config", "user.name", "External Dev")
    _git(ext_clone, "config", "user.email", "ext@example.com")

    cfg = ProjectConfig(
        project_name="pinned-lease-guard",
        protected_paths=[".github/", ".forgecruise/"],
        protected_branches=["main"],
        default_verify_cmd="true",
        handoff_mode=HandoffMode.GIT_STATE,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        host_id="host-a",
        boundary_policy=BoundaryPolicyConfig(allowed_paths_mode=AllowedPathsMode.ADVISORY),
    )
    spec_store = FilesystemSpecStore(specs_repo / "specs", repo_root=specs_repo)
    spec_store.ensure_dirs()
    spec_disp = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dispatch-race-ext",
        title="Pinned lease blocks external commit pushed during Dispatch review",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_disp.id)
    spec_full = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="full-round1-downgrade",
        title="Downgraded Round 1+ push blocks external commit pushed after Round 0",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_full.id)
    _git(specs_repo, "add", "-A")
    _git(specs_repo, "commit", "-m", "add specs")
    _git(specs_repo, "push", "origin", "main")

    with RuntimeStore(tmp_path / "pinned.db") as store:
        sandbox = GitWorktreeSandbox(
            repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
        )
        host = LocalGitAdapter(repo, store)
        channel = GitStateChannel(specs_repo, single_repo=True)
        branch_disp = f"fc/{spec_disp.id}-{spec_disp.slug}"
        branch_full = f"fc/{spec_full.id}-{spec_full.slug}"

        # Track external commit SHAs pushed mid-run
        ext_shas: dict[str, str] = {}

        class _RaceSimulatingRunner(MockRunner):
            def __init__(self, scenarios: dict[str, MockScenario]) -> None:
                super().__init__(scenarios)
                self.engine_ref: WorkflowEngine | None = None

            def run_review(self, request: ReviewRequest, **kwargs: object) -> ReviewResult:
                if request.spec.id == spec_disp.id and "disp" not in ext_shas:
                    # Simulate external commit pushed to origin/<branch_disp> + scheduler fetch
                    # while Dispatch review is running (before _finalize_dispatch_handoff pushes).
                    _git(ext_clone, "fetch", "origin")
                    _git(ext_clone, "checkout", "-B", branch_disp, f"origin/{branch_disp}")
                    (ext_clone / "app" / "ext_disp.py").write_text("X = 1\n", encoding="utf-8")
                    _git(ext_clone, "add", "app/ext_disp.py")
                    _git(ext_clone, "commit", "-m", "feat: external commit during dispatch")
                    ext_shas["disp"] = _git(ext_clone, "rev-parse", "HEAD")
                    _git(ext_clone, "push", "origin", branch_disp)
                    assert self.engine_ref is not None
                    self.engine_ref.runtime.fetch_target_origin()
                return super().run_review(request, **kwargs)

            def run_coding(
                self, request: CodingRequest, lessons: list[Lesson], **kwargs: object
            ) -> CodingResult:
                if (
                    request.spec.id == spec_full.id
                    and request.round_num >= 1
                    and "full" not in ext_shas
                ):
                    # After Round 0 already replaced R1 with R2 on origin/<branch_full>,
                    # an external dev pushes onto origin/<branch_full> + scheduler fetches!
                    _git(ext_clone, "fetch", "origin")
                    _git(ext_clone, "checkout", "-B", branch_full, f"origin/{branch_full}")
                    (ext_clone / "app" / "ext_full.py").write_text("Y = 2\n", encoding="utf-8")
                    _git(ext_clone, "add", "app/ext_full.py")
                    _git(ext_clone, "commit", "-m", "feat: external commit after round 0")
                    ext_shas["full"] = _git(ext_clone, "rev-parse", "HEAD")
                    _git(ext_clone, "push", "origin", branch_full)
                    assert self.engine_ref is not None
                    self.engine_ref.runtime.fetch_target_origin()
                return super().run_coding(request, lessons, **kwargs)

        runner = _RaceSimulatingRunner(
            {
                spec_disp.id: MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"D2 {name}"\n',
                        ".github/workflows/ci.yml": "name: D2 CI\n",
                    }
                ),
                spec_full.id: MockScenario(
                    initial_files={
                        "app/service.py": 'def greet(name: str) -> str:\n    return f"F2 {name}"\n',
                        ".github/workflows/ci.yml": "name: F2 CI\n",
                    },
                    findings_by_round={
                        0: [
                            MockFindingSpec(
                                severity=FindingSeverity.MAJOR,
                                category="correctness",
                                file_path="app/service.py",
                                line=1,
                                title="Refine greeting wording",
                                detail="Update greeting text in Round 1 Auto-Fix.",
                            )
                        ]
                    },
                    autofix_files_by_round={
                        1: {
                            "app/service.py": (
                                'def greet(name: str) -> str:\n    return f"F2-fix {name}"\n'
                            ),
                        }
                    },
                ),
            }
        )
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=runner,
            host=host,
            handoff_channel=channel,
            control_plane_syncer=ControlPlaneSyncer(specs_repo, specs_root=specs_repo / "specs"),
        )
        runner.engine_ref = engine

        # --- Case 1: Deferred Dispatch handoff race + concurrent fetch ---
        wt_d, base_d = sandbox.prepare_worktree(f"{spec_disp.id}-prior", branch_disp, "main")
        try:
            (wt_d / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"D1 {name}"\n', encoding="utf-8"
            )
            prior = store.create_run(
                RunRecord(
                    id=store.next_run_id(),
                    spec_id=spec_disp.id,
                    phase=RunPhase.ABORTED,
                    stage=RunStage.DISPATCH,
                    branch_name=branch_disp,
                    target_branch="main",
                    base_sha=base_d,
                    executor_host="host-a",
                )
            )
            d1_sha = engine.runtime.commit_candidate(prior, wt_d, "feat: prior dispatch D1")
            engine.runtime.push_target_branch_to_origin(wt_d, branch_disp, force=False)
            engine.runtime.record_branch_publication(prior, d1_sha)
        finally:
            sandbox.cleanup_worktree(wt_d)
        engine.runtime.fetch_target_origin()

        paused_d2 = engine.tick(spec_id=spec_disp.id, worker_role=WorkerRole.DISPATCH)[0]
        assert paused_d2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_d2.head_sha is not None and paused_d2.worktree_path is not None
        check_d = inspect_boundary_resume_remote_pr_head(
            engine.runtime,
            spec_disp,
            paused_d2,
            wt_path=Path(paused_d2.worktree_path),
            local_head_sha=paused_d2.head_sha,
            paused_remote_branch_sha=d1_sha,
            fetch=False,
        )
        assert check_d.error is None
        assert check_d.supersedes_prior_run_head is True
        assert check_d.superseded_origin_sha == d1_sha

        engine.request_boundary_approval(
            spec_disp.id, run_id=paused_d2.id, expected_sha=paused_d2.head_sha
        )
        resumed_d2 = engine.tick(spec_id=spec_disp.id, worker_role=WorkerRole.DISPATCH)[0]
        assert "disp" in ext_shas
        assert resumed_d2.phase == RunPhase.NEEDS_HUMAN
        assert resumed_d2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert _git(origin, "rev-parse", f"refs/heads/{branch_disp}") == ext_shas["disp"]

        # --- Case 2: FULL Round 0 pushes over R1, downgrades, Round 1 blocks external commit ---
        wt_f, base_f = sandbox.prepare_worktree(f"{spec_full.id}-prior", branch_full, "main")
        try:
            (wt_f / "app" / "service.py").write_text(
                'def greet(name: str) -> str:\n    return f"F1 {name}"\n', encoding="utf-8"
            )
            prior = store.create_run(
                RunRecord(
                    id=store.next_run_id(),
                    spec_id=spec_full.id,
                    phase=RunPhase.ABORTED,
                    stage=RunStage.FULL,
                    branch_name=branch_full,
                    target_branch="main",
                    base_sha=base_f,
                    executor_host="host-a",
                )
            )
            f1_sha = engine.runtime.commit_candidate(prior, wt_f, "feat: prior full F1")
            engine.runtime.push_target_branch_to_origin(wt_f, branch_full, force=False)
            engine.runtime.record_branch_publication(prior, f1_sha)
        finally:
            sandbox.cleanup_worktree(wt_f)
        engine.runtime.fetch_target_origin()

        paused_f2 = engine.tick(spec_id=spec_full.id)[0]
        assert paused_f2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert paused_f2.head_sha is not None
        engine.request_boundary_approval(
            spec_full.id, run_id=paused_f2.id, expected_sha=paused_f2.head_sha
        )
        resumed_f2 = engine.tick(spec_id=spec_full.id)[0]
        assert "full" in ext_shas
        assert resumed_f2.phase == RunPhase.NEEDS_HUMAN
        assert resumed_f2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert _git(origin, "rev-parse", f"refs/heads/{branch_full}") == ext_shas["full"]

        # --- Case 3: Remote host adapter receives exact pinned --force-with-lease=<ref>:<sha> ---
        captured_cmds: list[list[str]] = []

        class _FakeRemoteHost:
            push_branch = True

            def _run_git(self, args: list[str], *, check: bool = True) -> None:
                _ = check
                captured_cmds.append(list(args))

        git_ops = TargetGitOps(
            repo_root=repo,
            sandbox=sandbox,
            host=_FakeRemoteHost(),  # type: ignore[arg-type]
            repo_locks=GitRepoLocks(),
        )
        git_ops.push_branch_with_pinned_lease(repo, branch_full, expected_remote_sha=f1_sha)
        assert captured_cmds == [
            [
                "push",
                f"--force-with-lease=refs/heads/{branch_full}:{f1_sha}",
                "origin",
                f"refs/heads/{branch_full}:refs/heads/{branch_full}",
            ]
        ]
