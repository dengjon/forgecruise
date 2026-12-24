"""End-to-end tests for FEAT-026 atomic approve-boundary resume, CLI, dual-host, and promotions."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from forgecruise.cli.main import app as cli_app
from forgecruise.config import (
    BoundaryPolicyConfig,
    HandoffMode,
    HostKind,
    ProjectConfig,
    RunnerKind,
    WorkerRole,
    save_config,
)
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.handoff import ClaimConflictError, GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    ControlIntentStatus,
    FindingSeverity,
    HandoffState,
    NeedsHumanGate,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.scheduler import ConcurrentScheduler, ProcessFileLock, ScheduledProject
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox
from typer.testing import CliRunner

cli_runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path, *, branches: tuple[str, ...] = ()) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Engineer")
    _git(repo, "config", "user.email", "test@forgecruise.local")
    (repo / "app").mkdir(parents=True, exist_ok=True)
    (repo / "app" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: init")
    head = _git(repo, "rev-parse", "HEAD")
    for br in branches:
        _git(repo, "branch", br)
    return head


def _build_engine_env(
    repo: Path,
    *,
    runner: MockRunner,
    protected_paths: list[str] | None = None,
    protected_branches: list[str] | None = None,
    boundary_policy: BoundaryPolicyConfig | None = None,
    max_autofix_rounds: int = 2,
    handoff_mode: HandoffMode = HandoffMode.NONE,
    host_id: str | None = None,
    handoff_channel: GitStateChannel | None = None,
    worker_role: WorkerRole = WorkerRole.ALL,
    project_id: str = "demo",
) -> tuple[WorkflowEngine, FilesystemSpecStore, RuntimeStore]:
    cfg = ProjectConfig(
        project_name=project_id,
        default_branch="main",
        runner=RunnerKind.MOCK,
        host=HostKind.LOCAL,
        host_id=host_id,
        worker_role=worker_role,
        handoff_mode=handoff_mode,
        protected_branches=protected_branches if protected_branches is not None else [],
        protected_paths=(
            protected_paths if protected_paths is not None else [".github/", ".forgecruise/"]
        ),
        boundary_policy=boundary_policy
        or BoundaryPolicyConfig(
            allowed_paths_mode=AllowedPathsMode.ADVISORY,
            test_integrity_mode=IntegrityMode.AUDIT,
        ),
        default_verify_cmd="python3 -c 'print(1)'",
        max_autofix_rounds=max_autofix_rounds,
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    store = RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db")
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        boundary_policy=cfg.boundary_policy,
        worktrees_root=repo / ".forgecruise" / "worktrees",
    )
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        host=LocalGitAdapter(repo, store),
        handoff_channel=handoff_channel,
        project_id=project_id,
    )
    return engine, spec_store, store


def _create_ready_spec(
    spec_store: FilesystemSpecStore,
    store: RuntimeStore,
    spec_id: str,
    *,
    target_branch: str = "main",
    allowed_paths: list[str] | None = None,
    promote_from: str | None = None,
) -> SpecContract:
    created = spec_store.create_spec(
        spec_id=spec_id,
        kind=SpecKind.FIX,
        slug=spec_id.lower(),
        title=f"Task {spec_id}",
        target_branch=target_branch,
        promote_from=promote_from,
        spec_review=False,
        allowed_paths=allowed_paths if allowed_paths is not None else ["app/"],
        verify_cmd="python3 -c 'print(1)'",
        body_markdown=f"## Goal\nComplete {spec_id}.\n",
    )
    ready = spec_store.set_status(created.id, SpecStatus.READY)
    store.sync_specs(spec_store.list_specs(include_archived=True))
    return ready


def test_lossless_approve_boundary_idle_duplicate_crash_and_retry_no_inheritance(
    tmp_path: Path,
) -> None:
    """Idle resume, duplicate intents, zero coding replay, spec immutability, retry isolation."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    runner = MockRunner(
        {
            "FIX-300": MockScenario(
                initial_files={
                    "app/core.py": "VALUE = 2\n",
                    ".github/workflows/ci.yml": "name: CI Updated\n",
                }
            )
        }
    )
    engine, spec_store, store = _build_engine_env(repo, runner=runner)
    spec = _create_ready_spec(spec_store, store, "FIX-300")
    spec_file = spec_store.resolve_spec_path(spec)
    original_spec_bytes = spec_file.read_bytes()

    # Step 1: Initial run pauses at Gate #2 (waivable protected path).
    runs = engine.tick(spec_id="FIX-300")
    assert len(runs) == 1
    paused = runs[0]
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused.pause_revision == 1
    assert paused.head_sha and len(paused.head_sha) == 40
    assert paused.boundary_check is not None and paused.boundary_check.waivable is True
    assert len(runner.coding_calls) == 1

    # Short SHA is rejected fail-closed.
    with pytest.raises(ValueError, match="full 40-character"):
        engine.request_boundary_approval(
            "FIX-300", run_id=paused.id, expected_sha=paused.head_sha[:8]
        )

    # Step 2: Queue TWO duplicate approve-boundary intents while idle.
    # Neither mutates run.phase directly (crash-before-submit leaves run safely in NEEDS_HUMAN!).
    intent1 = engine.request_boundary_approval(
        "FIX-300", run_id=paused.id, expected_sha=paused.head_sha
    )
    intent2 = engine.request_boundary_approval(
        "FIX-300", run_id=paused.id, expected_sha=paused.head_sha
    )
    still_paused = store.get_run(paused.id)
    assert still_paused is not None
    assert still_paused.phase == RunPhase.NEEDS_HUMAN
    assert still_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION

    # Step 3: Next `run once` (`tick`) atomically consumes intent1, fails duplicate intent2,
    # resumes SAME run_id directly into Review/Verify/Merge WITHOUT re-running Coding!
    resumed_runs = engine.tick(spec_id="FIX-300")
    assert len(resumed_runs) == 1
    merged = resumed_runs[0]
    assert merged.id == paused.id
    assert merged.phase == RunPhase.MERGED
    assert merged.had_human_intervention is True
    assert merged.needs_human_gate is None
    assert len(runner.coding_calls) == 1  # Initial coding invoked ONLY ONCE!
    assert spec_file.exists() is False  # Archived on merge; check archive spec bytes unchanged!
    archived_spec = spec_store.get_spec("FIX-300")
    assert archived_spec.body_markdown.strip() in original_spec_bytes.decode("utf-8")

    # Exact-once run.boundary_approved event; intent1 APPLIED, duplicate intent2 FAILED.
    approved_events = store.list_events_by_types(("run.boundary_approved",), run_ids=[paused.id])
    assert len(approved_events) == 1
    final_i1 = store.get_intent(intent1.id)
    final_i2 = store.get_intent(intent2.id)
    assert final_i1 is not None and final_i1.status == ControlIntentStatus.APPLIED
    assert final_i2 is not None and final_i2.status == ControlIntentStatus.FAILED

    # Step 4: Abort/retry with identical content NEVER inherits a BoundaryApprovalGrant!
    runner.register_scenario(
        "FIX-301",
        MockScenario(
            initial_files={
                "app/core.py": "VALUE = 3\n",
                ".github/workflows/ci.yml": "name: CI Retry Check\n",
            }
        ),
    )
    _create_ready_spec(spec_store, store, "FIX-301")
    first_paused = engine.tick(spec_id="FIX-301")[0]
    assert first_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    # Retry discards the paused run; fresh run MUST trip Gate #2 again with boundary_approval=None.
    engine.retry_spec("FIX-301")
    second_paused = engine.tick(spec_id="FIX-301")[0]
    assert second_paused.id != first_paused.id
    assert second_paused.phase == RunPhase.NEEDS_HUMAN
    assert second_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert second_paused.boundary_approval is None

    # Step 5: Crash mid-IN_REVIEW on pre-PR boundary-resumed run preserves worktree!
    assert second_paused.head_sha is not None and second_paused.worktree_path is not None
    intent_crash = engine.request_boundary_approval(
        "FIX-301", run_id=second_paused.id, expected_sha=second_paused.head_sha
    )
    from forgecruise.models import BoundaryApprovalGrant

    grant = BoundaryApprovalGrant.model_validate(intent_crash.payload["grant"])
    expired = (datetime.now(UTC) - timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
    claimed = store.claim_boundary_resume(
        intent_id=intent_crash.id,
        spec_id="FIX-301",
        run_id=second_paused.id,
        expected_pause_revision=second_paused.pause_revision,
        expected_head_sha=second_paused.head_sha,
        grant=grant,
    )
    assert claimed is not None and claimed.phase == RunPhase.IN_REVIEW
    store.update_run(
        claimed.model_copy(update={"lease_expires_at": expired}), preserve_newer_lease=False
    )
    wt_dir = Path(second_paused.worktree_path)
    assert wt_dir.is_dir()
    recovered = engine.reconcile_interrupted_runs()
    assert len(recovered) == 1
    assert recovered[0].id == second_paused.id
    assert recovered[0].phase == RunPhase.NEEDS_HUMAN
    assert wt_dir.is_dir()  # Pre-PR boundary-resumed worktree PRESERVED, not wiped!
    store.close()


def test_autofix_modifying_or_chmodding_approved_path_retriggers_gate2(tmp_path: Path) -> None:
    """Subsequent Auto-Fix edit or chmod on the SAME approved path immediately re-trips Gate 2."""
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Round 0 touches .github/workflows/ci.yml -> pauses at Gate #2.
    # After approval, Round 0 review emits a blocker on app/core.py.
    # Auto-Fix Round 1 edits app/core.py AND modifies .github/workflows/ci.yml -> Gate #2 re-trips!
    runner = MockRunner(
        {
            "FIX-302": MockScenario(
                initial_files={
                    "app/core.py": "VALUE = 10\n",
                    ".github/workflows/ci.yml": "name: CI v1\n",
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            title="Fix VALUE constant",
                            detail="VALUE should be 20.",
                            file_path="app/core.py",
                            line=1,
                            evidence_trace="app/core.py:1 VALUE=10 != 20",
                        )
                    ]
                },
                autofix_files_by_round={
                    1: {
                        "app/core.py": "VALUE = 20\n",
                        ".github/workflows/ci.yml": "name: CI v2 TAMPERED\n",
                    }
                },
            )
        }
    )
    engine, spec_store, store = _build_engine_env(repo, runner=runner)
    _create_ready_spec(spec_store, store, "FIX-302")

    p1 = engine.tick(spec_id="FIX-302")[0]
    assert p1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert p1.pause_revision == 1 and p1.head_sha is not None

    engine.request_boundary_approval("FIX-302", run_id=p1.id, expected_sha=p1.head_sha)
    p2 = engine.tick(spec_id="FIX-302")[0]
    assert p2.id == p1.id
    assert p2.phase == RunPhase.NEEDS_HUMAN
    assert p2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert p2.pause_revision == 2
    assert p2.head_sha != p1.head_sha

    # Verify chmod on an approved path also fails verify_boundary_grant!
    assert p2.worktree_path is not None and p2.head_sha is not None and p2.base_sha is not None
    wt = Path(p2.worktree_path)
    i2 = engine.request_boundary_approval("FIX-302", run_id=p2.id, expected_sha=p2.head_sha)
    from forgecruise.models import BoundaryApprovalGrant

    grant2 = BoundaryApprovalGrant.model_validate(i2.payload["grant"])
    # Simulate chmod +x commit on the approved path:
    ci_file = wt / ".github" / "workflows" / "ci.yml"
    os.chmod(ci_file, ci_file.stat().st_mode | stat.S_IXUSR)
    _git(wt, "add", ".github/workflows/ci.yml")
    _git(wt, "commit", "-m", "chore: chmod approved workflow")
    chmod_sha = _git(wt, "rev-parse", "HEAD")
    verified = engine.sandbox.verify_boundary_grant(
        wt,
        p2.base_sha,
        chmod_sha,
        grant2.spec_sha,
        grant2.policy_digest,
        grant2,
    )
    assert ".github/workflows/ci.yml" not in verified

    # Verify deleting an approved path also fails verify_boundary_grant!
    ci_file.unlink()
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "chore: delete approved workflow")
    del_sha = _git(wt, "rev-parse", "HEAD")
    verified_del = engine.sandbox.verify_boundary_grant(
        wt,
        p2.base_sha,
        del_sha,
        grant2.spec_sha,
        grant2.policy_digest,
        grant2,
    )
    assert ".github/workflows/ci.yml" not in verified_del

    # Verify stale pause_revision fails claim_boundary_resume atomically.
    stale_claim = store.claim_boundary_resume(
        intent_id=i2.id,
        spec_id="FIX-302",
        run_id=p2.id,
        expected_pause_revision=p2.pause_revision - 1,
        expected_head_sha=p2.head_sha,
        grant=grant2,
    )
    assert stale_claim is None
    store.close()


def test_live_concurrent_scheduler_multi_project_approve_boundary(tmp_path: Path) -> None:
    """Live ConcurrentScheduler across 2 projects resumes boundary waiver cleanly."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _init_repo(repo_a)
    _init_repo(repo_b)

    runner_a = MockRunner(
        {
            "FIX-310": MockScenario(
                initial_files={
                    "app/core.py": "VALUE = 100\n",
                    ".github/workflows/ci.yml": "name: CI A\n",
                }
            )
        }
    )
    runner_b = MockRunner({"FIX-311": MockScenario(initial_files={"app/core.py": "VALUE = 200\n"})})
    eng_a, ss_a, st_a = _build_engine_env(repo_a, runner=runner_a, project_id="proj-a")
    eng_b, ss_b, st_b = _build_engine_env(repo_b, runner=runner_b, project_id="proj-b")
    _create_ready_spec(ss_a, st_a, "FIX-310")
    _create_ready_spec(ss_b, st_b, "FIX-311")

    # Pause FIX-310 on Gate #2 first.
    paused = eng_a.tick(spec_id="FIX-310")[0]
    assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused.head_sha is not None
    intent = eng_a.request_boundary_approval(
        "FIX-310", run_id=paused.id, expected_sha=paused.head_sha
    )

    sched = ConcurrentScheduler(
        projects=[
            ScheduledProject(project_id="proj-a", engine=eng_a, max_concurrent_runs=1),
            ScheduledProject(project_id="proj-b", engine=eng_b, max_concurrent_runs=1),
        ],
        global_max_concurrent_runs=2,
        interval=0.05,
    )
    summary = sched.run_forever(drain=True)
    assert summary.intents_applied == 1
    assert summary.intents_failed == 0
    done_a = st_a.get_run(paused.id)
    done_b = st_b.get_latest_run_for_spec("FIX-311")
    assert done_a is not None and done_a.phase == RunPhase.MERGED
    assert done_b is not None and done_b.phase == RunPhase.MERGED
    assert len(runner_a.coding_calls) == 1
    assert len(st_a.list_events_by_types(("run.boundary_approved",), run_ids=[paused.id])) == 1
    final_intent = st_a.get_intent(intent.id)
    assert final_intent is not None and final_intent.status == ControlIntentStatus.APPLIED
    st_a.close()
    st_b.close()


def test_dual_host_fc_state_owner_host_cas_and_no_grant_inference(tmp_path: Path) -> None:
    """Dual-host fc/state: owner-host-only approval, head_sha CAS, and stricter remote converge."""
    bare_target = tmp_path / "target.git"
    bare_ctrl = tmp_path / "ctrl.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_target))
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_ctrl))

    seed = tmp_path / "seed"
    _init_repo(seed)
    _git(seed, "remote", "add", "origin", str(bare_target))
    _git(seed, "push", "-u", "origin", "main")

    host_a_repo = tmp_path / "host_a"
    host_b_repo = tmp_path / "host_b"
    _git(tmp_path, "clone", str(bare_target), str(host_a_repo))
    _git(tmp_path, "clone", str(bare_target), str(host_b_repo))
    for r in (host_a_repo, host_b_repo):
        _git(r, "config", "user.name", "Test Bot")
        _git(r, "config", "user.email", "bot@forgecruise.local")

    ctrl_a = tmp_path / "ctrl_a"
    ctrl_b = tmp_path / "ctrl_b"
    _git(tmp_path, "clone", str(bare_ctrl), str(ctrl_a))
    _git(tmp_path, "clone", str(bare_ctrl), str(ctrl_b))
    for c in (ctrl_a, ctrl_b):
        _git(c, "config", "user.name", "Ctrl Bot")
        _git(c, "config", "user.email", "ctrl@forgecruise.local")

    ch_a = GitStateChannel(ctrl_a, worktree_path=tmp_path / "state_a" / "wt", remote_name="origin")
    ch_b = GitStateChannel(ctrl_b, worktree_path=tmp_path / "state_b" / "wt", remote_name="origin")

    runner_a = MockRunner(
        {
            "FIX-320": MockScenario(
                initial_files={
                    "app/core.py": "VALUE = 42\n",
                    ".github/workflows/ci.yml": "name: CI dual\n",
                }
            )
        }
    )
    runner_b = MockRunner()

    eng_a, ss_a, st_a = _build_engine_env(
        host_a_repo,
        runner=runner_a,
        protected_paths=[".github/", ".forgecruise/"],
        handoff_mode=HandoffMode.GIT_STATE,
        host_id="host-a",
        handoff_channel=ch_a,
        worker_role=WorkerRole.DISPATCH,
    )
    # Host B has STRICTER protected_paths (also protects app/core.py!)
    eng_b, ss_b, st_b = _build_engine_env(
        host_b_repo,
        runner=runner_b,
        protected_paths=[".github/", ".forgecruise/", "app/core.py"],
        handoff_mode=HandoffMode.GIT_STATE,
        host_id="host-b",
        handoff_channel=ch_b,
        worker_role=WorkerRole.CONVERGE,
    )
    _create_ready_spec(ss_a, st_a, "FIX-320")
    _create_ready_spec(ss_b, st_b, "FIX-320")

    # 1. Host A Dispatch pauses at Gate #2 and publishes NEEDS_HUMAN to fc/state.
    paused_a = eng_a.tick(spec_id="FIX-320")[0]
    assert paused_a.phase == RunPhase.NEEDS_HUMAN
    assert paused_a.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_a.head_sha is not None

    # 2. Host B cannot approve Host A's pause (owner-host-only!).
    ch_b.pull()
    with pytest.raises(ValueError, match="no recorded run|owner-host-only"):
        eng_b.request_boundary_approval("FIX-320", expected_sha=paused_a.head_sha)

    # 3. Verify fc/state publish_envelope enforces expected_head_sha CAS fail-closed.
    env_a = ch_a.get_envelope("demo", "FIX-320", pull_first=True)
    assert env_a is not None and env_a.state == HandoffState.NEEDS_HUMAN
    with pytest.raises(ClaimConflictError):
        ch_a.publish_envelope(
            env_a.model_copy(update={"state": HandoffState.RUNNING}),
            expected_state=HandoffState.NEEDS_HUMAN,
            expected_head_sha="0" * 40,
            execution_id=paused_a.id,
        )

    # 4. Owner Host A approves boundary -> resumes Dispatch -> hands off READY_FOR_CONVERGE.
    eng_a.request_boundary_approval("FIX-320", run_id=paused_a.id, expected_sha=paused_a.head_sha)
    handed_off = eng_a.tick(spec_id="FIX-320")[0]
    assert handed_off.id == paused_a.id
    assert handed_off.phase == RunPhase.HANDED_OFF
    assert len(runner_a.coding_calls) == 1

    # 5. Remote Host B Converge picks up READY_FOR_CONVERGE and NEVER infers Host A's grant!
    # Because Host B protects .github/ and app/core.py, Host B pauses independently at Gate #2.
    ch_b.pull()
    paused_b = eng_b.tick(spec_id="FIX-320")[0]
    assert paused_b.phase == RunPhase.NEEDS_HUMAN
    assert paused_b.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_b.boundary_approval is None
    assert paused_b.boundary_check is not None
    assert ".github/workflows/ci.yml" in paused_b.boundary_check.unauthorized_protected
    assert "app/core.py" in paused_b.boundary_check.unauthorized_protected
    st_a.close()
    st_b.close()


def test_promotion_does_not_inherit_member_grant_and_invalidates_on_target_drift(
    tmp_path: Path,
) -> None:
    """Member runtime grants never propagate to Promotions; target drift invalidates promo grant."""
    repo = tmp_path / "repo"
    _init_repo(repo, branches=("feat/stack",))

    # Member FIX-330 lands on feat/stack via runtime boundary approval (.github/workflows/ci.yml).
    runner = MockRunner(
        {
            "FIX-330": MockScenario(
                initial_files={
                    "app/core.py": "VALUE = 7\n",
                    ".github/workflows/ci.yml": "name: CI Stack\n",
                }
            )
        }
    )
    engine, spec_store, store = _build_engine_env(
        repo,
        runner=runner,
        protected_branches=["main"],
    )
    _create_ready_spec(spec_store, store, "FIX-330", target_branch="feat/stack")

    m_paused = engine.tick(spec_id="FIX-330")[0]
    assert m_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert m_paused.head_sha is not None
    engine.request_boundary_approval("FIX-330", run_id=m_paused.id, expected_sha=m_paused.head_sha)
    m_merged = engine.tick(spec_id="FIX-330")[0]
    assert m_merged.phase == RunPhase.MERGED

    # Promotion Spec PROMOTE-330 promotes feat/stack -> main (does NOT authorize .github/).
    _create_ready_spec(
        spec_store,
        store,
        "PROMOTE-330",
        target_branch="main",
        promote_from="feat/stack",
        allowed_paths=["app/"],
    )
    # 1. Member runtime grant MUST NOT propagate -> Promotion pauses at Gate #2!
    p_paused = engine.tick(spec_id="PROMOTE-330")[0]
    assert p_paused.phase == RunPhase.NEEDS_HUMAN
    assert p_paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert p_paused.boundary_check is not None and p_paused.boundary_check.waivable is True
    assert p_paused.head_sha is not None

    # 2. Target branch drift (using isolated clone per LES-002!) invalidates promotion approval.
    promo_intent = engine.request_boundary_approval(
        "PROMOTE-330", run_id=p_paused.id, expected_sha=p_paused.head_sha
    )
    # Advance main in an isolated clone and update main ref via fetch-free local commit on main
    # (main is NOT checked out in the promotion worktree, which holds feat/stack).
    (repo / "README_DRIFT.md").write_text("target drift\n", encoding="utf-8")
    _git(repo, "add", "README_DRIFT.md")
    _git(repo, "commit", "-m", "chore: advance main target branch")

    # Attempting pickup after target drift fails closed and marks the stale intent FAILED!
    engine.tick(spec_id="PROMOTE-330")
    failed_intent = store.get_intent(promo_intent.id)
    assert failed_intent is not None and failed_intent.status == ControlIntentStatus.FAILED
    assert "drifted" in (failed_intent.error or "").lower()

    # 3. Fresh Promotion retry + Promotion-level approve-boundary -> reaches Gate #4 (separate!).
    engine.retry_spec("PROMOTE-330")
    p_paused2 = engine.tick(spec_id="PROMOTE-330")[0]
    assert p_paused2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert p_paused2.head_sha is not None
    engine.request_boundary_approval(
        "PROMOTE-330", run_id=p_paused2.id, expected_sha=p_paused2.head_sha
    )
    p_gate4 = engine.tick(spec_id="PROMOTE-330")[0]
    assert p_gate4.id == p_paused2.id
    assert p_gate4.phase == RunPhase.NEEDS_HUMAN
    assert p_gate4.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    store.close()


def test_cli_approve_boundary_and_enriched_check_paths(tmp_path: Path) -> None:
    """CLI `run approve-boundary` (idle + lock guard) and enriched stateless `check paths`."""
    repo = tmp_path / "repo"
    base_sha = _init_repo(repo)
    save_config(
        repo,
        ProjectConfig(
            project_name="cli-demo",
            default_branch="main",
            runner=RunnerKind.MOCK,
            host=HostKind.LOCAL,
            protected_paths=[".github/", ".forgecruise/"],
            boundary_policy=BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            default_verify_cmd="python3 -c 'print(1)'",
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        spec_id="FIX-340",
        kind=SpecKind.FIX,
        slug="cli-test",
        title="CLI test",
        target_branch="main",
        spec_review=False,
        allowed_paths=["app/"],
        verify_cmd="python3 -c 'print(1)'",
        body_markdown="## Goal\nCLI check.\n",
    )
    spec = spec_store.set_status(spec.id, SpecStatus.READY)

    # 1. Enriched stateless `check paths` on a worktree with advisory + conftest + dot typo.
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", "fc/FIX-340-cli-test", str(wt), "main")
    (wt / "other").mkdir()
    (wt / "other" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (wt / "tests").mkdir()
    (wt / "tests" / "conftest.py").write_text("# control\n", encoding="utf-8")
    (wt / "github" / "workflows").mkdir(parents=True)
    (wt / "github" / "workflows" / "ci.yml").write_text("name: typo\n", encoding="utf-8")

    res_rich = cli_runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            "FIX-340",
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
        ],
    )
    assert res_rich.exit_code == 0, res_rich.output
    assert "allowed_paths_mode=advisory" in res_rich.output
    assert "tests/conftest.py" in res_rich.output
    assert "github/" in res_rich.output

    res_json = cli_runner.invoke(
        cli_app,
        [
            "check",
            "paths",
            "FIX-340",
            "--worktree",
            str(wt),
            "--base-sha",
            base_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.output)
    assert parsed["ok"] is True
    assert parsed["policy"]["allowed_paths_mode"] == "advisory"
    assert "tests/conftest.py" in parsed["verification_control_files"]

    # 2. `run approve-boundary` CLI while idle and under non-daemon lock rejection.
    (wt / ".github" / "workflows" / "ci.yml").write_text("name: CI CLI\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "fix: touch protected workflow")
    head_sha = _git(wt, "rev-parse", "HEAD")

    with RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db") as store:
        store.sync_specs(spec_store.list_specs())
        sb = GitWorktreeSandbox(
            repo,
            protected_paths=[".github/", ".forgecruise/"],
            boundary_policy=BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
        )
        bc = sb.check_path_boundaries(wt, base_sha, spec)
        assert not bc.passed and bc.waivable is True
        run = RunRecord(
            id="run-001",
            spec_id="FIX-340",
            phase=RunPhase.NEEDS_HUMAN,
            branch_name="fc/FIX-340-cli-test",
            target_branch="main",
            worktree_path=str(wt),
            base_sha=base_sha,
            head_sha=head_sha,
            needs_human_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            status_reason=bc.reason,
            boundary_check=bc,
            pause_revision=1,
        )
        store.create_run(run)

    # Non-daemon lock held -> rejected cleanly.
    lock_path = repo / ".forgecruise" / "state" / "orchestrator.lock"
    with ProcessFileLock(lock_path, mode="once", scope="project:cli-demo"):
        locked_res = cli_runner.invoke(
            cli_app,
            [
                "run",
                "approve-boundary",
                "FIX-340",
                "--sha",
                head_sha,
                "--path",
                str(repo),
                "--json",
            ],
        )
        assert locked_res.exit_code == 1
        assert "non-daemon command" in locked_res.output

    # Idle -> enqueues durable intent without mutating run.phase!
    ok_res = cli_runner.invoke(
        cli_app,
        [
            "run",
            "approve-boundary",
            "FIX-340",
            "--run-id",
            "run-001",
            "--sha",
            head_sha,
            "--path",
            str(repo),
            "--json",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output
    data = json.loads(ok_res.output)
    assert data["ok"] is True
    assert data["kind"] == "approve_boundary"
    assert data["status"] == "pending"
    assert data["head_sha"] == head_sha
    with RuntimeStore(repo / ".forgecruise" / "state" / "runtime.db", read_only=True) as reader:
        latest = reader.get_run("run-001")
        assert latest is not None and latest.phase == RunPhase.NEEDS_HUMAN
