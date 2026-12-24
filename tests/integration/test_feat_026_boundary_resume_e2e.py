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
    BoundaryApprovalGrant,
    ControlIntentStatus,
    FindingSeverity,
    NeedsHumanGate,
    RunPhase,
    SpecKind,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.projections import build_spec_views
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
        spec_store.mark_ready(spec2.id)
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
        assert view_b.suggested_cli is not None and "host-a" in view_b.suggested_cli
        assert not view_b.suggested_cli.startswith("forgecruise run approve-boundary")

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
