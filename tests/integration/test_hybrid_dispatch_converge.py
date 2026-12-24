"""End-to-end two-host integration tests for Dispatch (Stage 1) and Converge (Stage 2)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from forgecruise.config import (
    HandoffMode,
    PrCreationMode,
    ProjectConfig,
    WorkerRole,
    load_config,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine import PathBoundaryViolationError, WorkflowEngine
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    DispatchMode,
    FindingSeverity,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
    ReviewMode,
    RunPhase,
    RunStage,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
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


def _init_hybrid_two_host_env(
    tmp_path: Path,
    *,
    pr_creation_mode: PrCreationMode = PrCreationMode.LOCAL_BOT,
    dispatch_verify_cmd: str = "pytest -q",
    converge_verify_cmd: str = "pytest -q",
    max_dispatch_autofix_rounds: int = 2,
    max_autofix_rounds: int = 2,
) -> dict[str, Path]:
    """Create bare Spec repo + bare Target repo + Host A & Host B clones + shared PR DB."""
    bare_specs = tmp_path / "bare-specs.git"
    bare_target = tmp_path / "bare-target.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_specs))
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_target))

    # Bootstrap target repo seed and push to bare_target
    target_seed = tmp_path / "target-seed"
    target_seed.mkdir()
    _git(target_seed, "init", "-b", "main")
    _git(target_seed, "config", "user.name", "Seed")
    _git(target_seed, "config", "user.email", "seed@forgecruise.local")
    (target_seed / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (target_seed / "app").mkdir()
    (target_seed / "app" / "__init__.py").write_text("", encoding="utf-8")
    (target_seed / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (target_seed / "tests").mkdir()
    (target_seed / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n\n"
        "def test_greet() -> None:\n"
        "    assert greet('world') == 'hello world'\n",
        encoding="utf-8",
    )
    (target_seed / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")
    _git(target_seed, "add", ".")
    _git(target_seed, "commit", "-m", "chore: bootstrap target repo")
    _git(target_seed, "remote", "add", "origin", str(bare_target))
    _git(target_seed, "push", "-u", "origin", "main")

    # Bootstrap control-plane specs repo seed and push to bare_specs
    specs_seed = tmp_path / "specs-seed"
    specs_seed.mkdir()
    _git(specs_seed, "init", "-b", "main")
    _git(specs_seed, "config", "user.name", "Spec Seed")
    _git(specs_seed, "config", "user.email", "specs@forgecruise.local")
    (specs_seed / ".gitignore").write_text(
        ".forgecruise/state/\n.forgecruise/local.yaml\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig(
        project_name="hybrid-app",
        default_branch="main",
        default_verify_cmd="pytest -q",
        dispatch_verify_cmd=dispatch_verify_cmd,
        converge_verify_cmd=converge_verify_cmd,
        max_dispatch_autofix_rounds=max_dispatch_autofix_rounds,
        max_autofix_rounds=max_autofix_rounds,
        handoff_mode=HandoffMode.GIT_STATE,
        pr_creation_mode=pr_creation_mode,
    )
    save_config(specs_seed, cfg)
    FilesystemSpecStore(specs_root_path(specs_seed, cfg), repo_root=specs_seed).ensure_dirs()
    (specs_seed / "specs" / "active" / ".gitkeep").write_text("", encoding="utf-8")
    _git(specs_seed, "add", ".")
    _git(specs_seed, "commit", "-m", "chore: bootstrap specs control plane")
    _git(specs_seed, "remote", "add", "origin", str(bare_specs))
    _git(specs_seed, "push", "-u", "origin", "main")

    # Clone separate Host A (laptop) and Host B (shared converge server) checkouts
    host_a_specs = tmp_path / "host-a-specs"
    host_b_specs = tmp_path / "host-b-specs"
    host_a_target = tmp_path / "host-a-target"
    host_b_target = tmp_path / "host-b-target"
    _git(tmp_path, "clone", str(bare_specs), str(host_a_specs))
    _git(tmp_path, "clone", str(bare_specs), str(host_b_specs))
    _git(tmp_path, "clone", str(bare_target), str(host_a_target))
    _git(tmp_path, "clone", str(bare_target), str(host_b_target))
    for clone in (host_a_specs, host_b_specs, host_a_target, host_b_target):
        _git(clone, "config", "user.name", "ForgeCruise Worker")
        _git(clone, "config", "user.email", "worker@forgecruise.local")

    return {
        "bare_specs": bare_specs,
        "bare_target": bare_target,
        "host_a_specs": host_a_specs,
        "host_b_specs": host_b_specs,
        "host_a_target": host_a_target,
        "host_b_target": host_b_target,
        "shared_pr_db": tmp_path / "shared-host-prs.db",
    }


class _RecordingWorktreeObserver:
    """WorktreeObserver recording status, PR references, and ADE metadata."""

    def __init__(self, *, provider: str = "orca") -> None:
        self.provider = provider
        self.status_reports: list[tuple[Path, str, str, bool]] = []
        self.attached_refs: list[tuple[Path, str, str]] = []

    def worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        return {
            "ade_provider": self.provider,
            "ade_workspace_ref": f"{self.provider}-ws-{worktree_path.name}",
        }

    def on_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_human: bool = False,
    ) -> None:
        self.status_reports.append((worktree_path, status, comment, needs_human))

    def on_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        self.attached_refs.append((worktree_path, url, kind))


class _RecordingAdeSandbox(GitWorktreeSandbox):
    """GitWorktreeSandbox paired with a recording WorktreeObserver for hybrid tests."""

    def __init__(self, repo_root: Path, *, protected_paths: list[str], provider: str = "orca"):
        super().__init__(repo_root, protected_paths=protected_paths)
        self.observer = _RecordingWorktreeObserver(provider=provider)
        self.status_reports = self.observer.status_reports
        self.attached_refs = self.observer.attached_refs


class _SessionMockRunner(MockRunner):
    """MockRunner emitting deterministic CodingResult.session_ref for continuity checks."""

    def __init__(
        self,
        scenarios: dict[str, MockScenario] | None = None,
        *,
        session_prefix: str = "sess",
    ) -> None:
        super().__init__(scenarios)
        self.session_prefix = session_prefix

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        res = super().run_coding(request, lessons)
        return res.model_copy(
            update={"session_ref": request.session_ref or f"{self.session_prefix}-{request.run_id}"}
        )


def test_hybrid_two_host_end_to_end_dispatch_handoff_converge_approve_merge_archive(
    tmp_path: Path,
) -> None:
    """Host A (dispatch) -> fc/state + Bot PR -> Host B (converge) -> approve -> merge."""
    env = _init_hybrid_two_host_env(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        dispatch_verify_cmd="python3 -c \"print('fast laptop verify ok')\"",
        converge_verify_cmd="pytest -q",
    )

    # Create and push a ready Spec contract on the shared Spec repo
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="hybrid-feature",
        title="Deliver feature via hybrid dispatch and converge",
        target_branch="main",
        allowed_paths=["app/"],
        owner="alice",
        dispatch_mode=DispatchMode.LOCAL,
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    active_lesson = Lesson(
        id="LES-001",
        title="Use pure helper functions",
        status=LessonStatus.ACTIVE,
        cue="Editing app/*.py",
        guidance="Keep helpers deterministic.",
    )

    # Host A: inner loop catches a round-0 review blocker, autofixes in round 1, passes verify
    runner_a = _SessionMockRunner(
        {
            spec.id: MockScenario(
                initial_files={"app/hybrid.py": "def compute() -> int:\n    return 1\n"},
                autofix_files_by_round={
                    1: {"app/hybrid.py": "def compute() -> int:\n    return 2\n"}
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/hybrid.py",
                            line=2,
                            title="Return value must be >= 2",
                            detail="Expected 2.",
                        )
                    ],
                    1: [],
                },
                coding_duration_ms=120,
                review_duration_ms=35,
            )
        },
        session_prefix="laptop-sess",
    )

    # Host B: decoupled converge_review_runner catches an authoritative issue, converge_runner fixes
    converge_fix_runner = _SessionMockRunner(
        {
            spec.id: MockScenario(
                autofix_files_by_round={
                    1: {
                        "app/hybrid.py": (
                            'def compute() -> int:\n    """Authoritative version."""\n'
                            "    return 3\n"
                        )
                    }
                },
                coding_duration_ms=90,
            )
        },
        session_prefix="server-sess",
    )
    converge_review_runner = MockRunner(
        {
            spec.id: MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/hybrid.py",
                            line=1,
                            title="Missing docstring on public compute()",
                            detail="Add a concise docstring.",
                        )
                    ],
                    1: [],
                },
                review_duration_ms=50,
            )
        }
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        sandbox_a = _RecordingAdeSandbox(
            env["host_a_target"], protected_paths=cfg_a.protected_paths, provider="orca"
        )
        host_a = LocalGitAdapter(env["host_a_target"], shared_pr_store)
        channel_a = GitStateChannel(env["host_a_specs"], single_repo=True)
        syncer_a = ControlPlaneSyncer(
            env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
        )
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=sandbox_a,
            worktree_observer=sandbox_a.observer,
            runner=runner_a,
            host=host_a,
            lesson_provider=lambda _s: [active_lesson],
            handoff_channel=channel_a,
            control_plane_syncer=syncer_a,
        )

        # 1. Host A dispatches: inner review -> autofix -> verify -> opens PR -> publishes fc/state
        pending_a = engine_a.inspect_pending_work(worker_role=WorkerRole.DISPATCH)
        assert [item["spec_id"] for item in pending_a] == [spec.id]
        assert pending_a[0]["action"] == "dispatch"

        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        dispatch_run = runs_a[0]
        assert dispatch_run.stage == RunStage.DISPATCH
        assert dispatch_run.autofix_round == 1
        assert dispatch_run.pr_number == 1
        assert dispatch_run.head_sha is not None
        assert dispatch_run.finished_at is not None
        assert dispatch_run.ade_provider == "orca"
        assert dispatch_run.ade_workspace_ref == f"orca-ws-{spec.id}"
        assert dispatch_run.coding_session_ref == f"laptop-sess-{dispatch_run.id}"

        # Session ref flowed into round-1 autofix CodingRequest, NEVER into ReviewRequest
        assert len(runner_a.coding_calls) == 2
        assert runner_a.coding_calls[0][0].session_ref is None
        assert runner_a.coding_calls[1][0].session_ref == f"laptop-sess-{dispatch_run.id}"
        for rev_req in runner_a.review_calls:
            assert not hasattr(rev_req, "session_ref")
            assert not hasattr(rev_req, "lessons")

        # ADE hooks fired for status + PR reference attachment
        statuses_a = [s for _, s, _, _ in sandbox_a.status_reports]
        assert "in_progress" in statuses_a
        assert "in_review" in statuses_a
        assert len(sandbox_a.attached_refs) >= 1
        assert sandbox_a.attached_refs[0][1] == dispatch_run.pr_url

        # Clean PR body without legacy HTML metadata comments (`fc/state` is single source of truth)
        pr_body = host_a.pr_store.get_local_pr_body(pr_number=dispatch_run.pr_number)
        assert pr_body is not None
        assert spec.id in pr_body
        assert "<!-- forgecruise:v1" not in pr_body
        assert dispatch_run.phase == RunPhase.HANDED_OFF

        # fc/state envelope published to bare_specs
        env_after_a = channel_a.get_envelope(None, spec.id, pull_first=True)
        assert env_after_a is not None
        assert env_after_a.stage == HandoffStage.HANDOFF
        assert env_after_a.state == HandoffState.READY_FOR_CONVERGE
        assert env_after_a.pr_number == 1
        assert env_after_a.coding_ms == 240  # 120 initial + 120 autofix
        assert env_after_a.local_review_ms == 105  # 35 * (FULL + LEDGER_AUDIT + DELTA_ATTACK)
        assert env_after_a.lessons_used == ["LES-001"]

        # Re-ticking Host A does NOT re-dispatch the already handed-off Spec
        assert engine_a.tick(worker_role=WorkerRole.DISPATCH) == []

        # 2. Host B (role=converge) picks up ready_for_converge from fc/state
        cfg_b = load_config(env["host_b_specs"]).model_copy(
            update={"worker_role": WorkerRole.CONVERGE, "host_id": "shared-b"}
        )
        spec_store_b = FilesystemSpecStore(
            specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
        )
        sandbox_b = _RecordingAdeSandbox(
            env["host_b_target"], protected_paths=cfg_b.protected_paths, provider="server"
        )
        host_b = LocalGitAdapter(env["host_b_target"], shared_pr_store)
        channel_b = GitStateChannel(env["host_b_specs"], single_repo=True)
        syncer_b = ControlPlaneSyncer(
            env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=sandbox_b,
            worktree_observer=sandbox_b.observer,
            runner=MockRunner(),
            converge_runner=converge_fix_runner,
            converge_review_runner=converge_review_runner,
            host=host_b,
            lesson_provider=lambda _s: [],
            handoff_channel=channel_b,
            control_plane_syncer=syncer_b,
        )

        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        conv_run = runs_b[0]
        assert conv_run.stage == RunStage.CONVERGE
        assert conv_run.phase == RunPhase.NEEDS_HUMAN
        assert conv_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert conv_run.autofix_round == 1
        # Imported telemetry from Host A handoff envelope
        assert conv_run.coding_ms == 240
        assert conv_run.lessons_used == ["LES-001"]
        assert conv_run.autofix_ms == 90
        # Decoupled converge_review_runner ran 2 rounds (FULL -> LEDGER_AUDIT + DELTA_ATTACK)
        assert [c.review_mode for c in converge_review_runner.review_calls] == [
            ReviewMode.FULL,
            ReviewMode.LEDGER_AUDIT,
            ReviewMode.DELTA_ATTACK,
        ]
        assert len(converge_fix_runner.coding_calls) == 1
        assert any(s == "needs_human" and attn for _, s, _, attn in sandbox_b.status_reports)

        # 3. Human approves PR on protected `main` -> Host B merges, archives Spec, clears fc/state
        merged_run = engine_b.approve_pr(spec.id, approver="bob")
        assert merged_run.phase == RunPhase.MERGED
        assert merged_run.merge_sha is not None
        assert any(s == "completed" for _, s, _, _ in sandbox_b.status_reports)

        # fc/state envelope cleared after merge
        assert channel_b.get_envelope(None, spec.id, pull_first=True) is None

        # Spec archive commit pushed to bare_specs -> Host A sees archived/merged Spec after sync
        syncer_a.sync_specs_branch()
        archived_on_a = spec_store_a.get_spec(spec.id)
        assert archived_on_a.archived is True
        assert archived_on_a.status == SpecStatus.MERGED

        # Target bare repo main branch contains Host B's authoritative fixed file
        _git(env["host_a_target"], "fetch", "origin")
        merged_content = _git(env["host_a_target"], "show", "origin/main:app/hybrid.py")
        assert "Authoritative version." in merged_content
        assert "return 3" in merged_content


def test_hybrid_dispatch_failures_push_zero_prs_and_share_failure_via_fc_state(
    tmp_path: Path,
) -> None:
    """Path violation and inner circuit breaker never push branches/PRs and share via fc/state."""
    env = _init_hybrid_two_host_env(tmp_path, max_dispatch_autofix_rounds=1)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec_path_fail = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="bad-path",
        title="Touches protected tests directory",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_breaker_fail = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="inner-breaker",
        title="Fails inner review circuit breaker",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec_path_fail.id)
    spec_store_a.mark_ready(spec_breaker_fail.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", "feat(specs): add failing specs")
    _git(env["host_a_specs"], "push", "origin", "main")

    persistent_bug = MockFindingSpec(
        severity=FindingSeverity.BLOCKER,
        file_path="app/broken.py",
        line=1,
        title="Unresolved invariant bug",
        detail="Still broken.",
    )
    runner_a = MockRunner(
        {
            spec_path_fail.id: MockScenario(
                initial_files={
                    "app/ok.py": "X = 1\n",
                    "tests/test_service.py": "def test_tampered() -> None:\n    assert True\n",
                }
            ),
            spec_breaker_fail.id: MockScenario(
                initial_files={"app/broken.py": "X = 1\n"},
                autofix_files_by_round={1: {"app/broken.py": "X = 2\n"}},
                findings_by_round={0: [persistent_bug], 1: [persistent_bug]},
            ),
        }
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=runner_a,
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )

        runs = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs) == 2
        by_spec = {r.spec_id: r for r in runs}
        assert by_spec[spec_path_fail.id].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert by_spec[spec_path_fail.id].pr_number is None
        assert (
            by_spec[spec_breaker_fail.id].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        )
        assert by_spec[spec_breaker_fail.id].pr_number is None

        # ZERO broken PRs created and ZERO fc/* branches pushed to bare_target
        assert engine_a.host.list_open_pull_requests() == []
        remote_heads = _git(env["bare_target"], "for-each-ref", "--format=%(refname:short)")
        assert "fc/" not in remote_heads

        # Host B pulls specs + fc/state and immediately observes both failures under Needs You
        syncer_b = ControlPlaneSyncer(
            env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_a)
        )
        syncer_b.sync_specs_branch()
        channel_b = GitStateChannel(env["host_b_specs"], single_repo=True)
        envelopes_b = {e.spec_id: e for e in channel_b.list_envelopes(pull_first=True)}
        assert set(envelopes_b) == {spec_path_fail.id, spec_breaker_fail.id}
        assert envelopes_b[spec_path_fail.id].stage == HandoffStage.DISPATCH
        assert envelopes_b[spec_path_fail.id].state == HandoffState.NEEDS_HUMAN
        assert envelopes_b[spec_path_fail.id].gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert envelopes_b[spec_path_fail.id].executor_host == "laptop-a"
        assert envelopes_b[spec_breaker_fail.id].gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert envelopes_b[spec_breaker_fail.id].pr_number is None

        spec_store_b = FilesystemSpecStore(
            specs_root_path(env["host_b_specs"], cfg_a), repo_root=env["host_b_specs"]
        )
        from forgecruise.projections import build_spec_views

        views_b = {
            v.id: v
            for v in build_spec_views(
                store_b, spec_store_b.list_specs(), handoff_envelopes=envelopes_b
            )
        }
        assert views_b[spec_path_fail.id].status == SpecStatus.NEEDS_HUMAN
        assert views_b[spec_path_fail.id].active_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert views_b[spec_breaker_fail.id].status == SpecStatus.NEEDS_HUMAN
        assert views_b[spec_breaker_fail.id].active_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED


def test_converge_resumes_cleanly_after_manual_push_following_circuit_breaker(
    tmp_path: Path,
) -> None:
    """When Host B trips converge breaker and engineer pushes a fix, Host B resumes converge."""
    env = _init_hybrid_two_host_env(
        tmp_path,
        pr_creation_mode=PrCreationMode.SHARED_BOT,
        dispatch_verify_cmd="python3 -c \"print('dispatch ok')\"",
        converge_verify_cmd=(
            'python3 -c "import pathlib, sys; '
            "text = pathlib.Path('app/manual.py').read_text(); "
            "sys.exit(0 if 'MANUAL_OK = True' in text else 1)\""
        ),
        max_autofix_rounds=0,
    )
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    _git(env["host_a_target"], "checkout", "-b", "feat/manual-resume")
    _git(env["host_a_target"], "push", "-u", "origin", "feat/manual-resume")
    _git(env["host_a_target"], "checkout", "main")

    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="manual-resume",
        title="Recover converge after manual fix push",
        target_branch="feat/manual-resume",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    runner_a = MockRunner(
        {spec.id: MockScenario(initial_files={"app/manual.py": "MANUAL_OK = False\n"})}
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=runner_a,
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )

        # 1. Host A dispatches in `shared_bot` mode (pushes branch ONLY, pr_number=None)
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        assert runs_a[0].pr_number is None
        assert len(runner_a.coding_calls) == 1

        # 2. Host B opens Bot PR, fails converge_verify_cmd -> trips Gate #3
        cfg_b = load_config(env["host_b_specs"]).model_copy(
            update={"worker_role": WorkerRole.CONVERGE, "host_id": "shared-b"}
        )
        spec_store_b = FilesystemSpecStore(
            specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(env["host_b_target"], protected_paths=cfg_b.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_b_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_b_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
            ),
        )

        runs_b1 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        failed_conv = runs_b1[0]
        assert failed_conv.pr_number == 1  # Shared Bot created the PR!
        assert failed_conv.phase == RunPhase.NEEDS_HUMAN
        assert failed_conv.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED

        # Idempotent: re-ticking without new push does nothing
        assert engine_b.tick(worker_role=WorkerRole.CONVERGE) == []

        # 3. Engineer pushes a manual fix commit directly to fc/<ID>-<slug> on bare_target
        branch_name = f"fc/{spec.id}-{spec.slug}"
        eng_clone = tmp_path / "engineer-clone"
        _git(tmp_path, "clone", str(env["bare_target"]), str(eng_clone))
        _git(eng_clone, "config", "user.name", "Engineer")
        _git(eng_clone, "config", "user.email", "eng@forgecruise.local")
        _git(eng_clone, "checkout", "-b", branch_name, f"origin/{branch_name}")
        (eng_clone / "app" / "manual.py").write_text("MANUAL_OK = True\n", encoding="utf-8")
        _git(eng_clone, "add", "app/manual.py")
        _git(eng_clone, "commit", "-m", "fix: manual engineer fix")
        _git(eng_clone, "push", "origin", branch_name)

        # 4. Host B detects new head_sha and resumes converge cleanly WITHOUT restarting dispatch
        runs_b2 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b2) == 1
        assert runs_b2[0].stage == RunStage.CONVERGE
        assert runs_b2[0].phase == RunPhase.MERGED
        assert len(runner_a.coding_calls) == 1  # Dispatch was NOT restarted!
        assert spec_store_b.get_spec(spec.id).archived is True


def test_converge_detects_spec_sha_drift_and_pauses_cleanly(tmp_path: Path) -> None:
    """Modifying the Spec contract after Dispatch handoff causes Converge to pause on drift."""
    env = _init_hybrid_two_host_env(tmp_path)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="drift-check",
        title="Original spec title",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )
        assert len(engine_a.tick(worker_role=WorkerRole.DISPATCH)) == 1

        # Mutate spec contract on Spec repo after Dispatch handoff
        loaded = spec_store_a.get_spec(spec.id)
        spec_store_a.save_spec(loaded.model_copy(update={"title": "Changed after handoff"}))
        _git(env["host_a_specs"], "add", "specs/")
        _git(env["host_a_specs"], "commit", "-m", "chore(specs): edit title after handoff")
        _git(env["host_a_specs"], "push", "origin", "main")

        cfg_b = load_config(env["host_b_specs"]).model_copy(
            update={"worker_role": WorkerRole.CONVERGE, "host_id": "shared-b"}
        )
        spec_store_b = FilesystemSpecStore(
            specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(env["host_b_target"], protected_paths=cfg_b.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_b_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_b_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
            ),
        )
        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        assert runs_b[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "drift" in runs_b[0].status_reason.lower()


def test_role_owner_dispatch_mode_promotion_routing_and_reusable_stage_primitives(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Verify inspect_pending_work, role/owner/dispatch_mode/promotion routing, and helpers."""
    _git(temp_repo, "branch", "feat/routed")
    cfg = load_config(temp_repo).model_copy(
        update={
            "dispatch_verify_cmd": "python3 -c \"print('dispatch-verify')\"",
            "converge_verify_cmd": "python3 -c \"print('converge-verify')\"",
        }
    )
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(temp_repo, runtime_store)
    primary_runner = MockRunner()
    custom_review_runner = MockRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=primary_runner,
        review_runner=custom_review_runner,
        host=host,
    )

    s_local_alice = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="local-alice",
        title="Local spec owned by Alice",
        target_branch="feat/routed",
        owner="alice",
        dispatch_mode=DispatchMode.LOCAL,
        allowed_paths=["app/"],
    )
    s_shared_bob = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="shared-bob",
        title="Shared spec owned by Bob",
        target_branch="feat/routed",
        owner="bob",
        dispatch_mode=DispatchMode.SHARED,
        allowed_paths=["app/"],
    )
    s_promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-routed",
        title="Promote feat/routed into main",
        target_branch="main",
        promote_from="feat/routed",
        wait_for_branch_specs=False,
    )
    for item in (s_local_alice, s_shared_bob, s_promo):
        spec_store.mark_ready(item.id)

    # 1. dispatch-only skips shared specs and Promotion Specs; owner_filter narrows cleanly
    dispatch_pending = engine.inspect_pending_work(worker_role=WorkerRole.DISPATCH)
    assert [i["spec_id"] for i in dispatch_pending] == [s_local_alice.id]
    assert dispatch_pending[0]["action"] == "dispatch"

    alice_pending = engine.inspect_pending_work(worker_role=WorkerRole.ALL, owner_filter="alice")
    assert [i["spec_id"] for i in alice_pending] == [s_local_alice.id]

    bob_pending = engine.inspect_pending_work(worker_role=WorkerRole.ALL, owner_filter="bob")
    assert [i["spec_id"] for i in bob_pending] == [s_shared_bob.id]

    # inspect_pending_work is strictly side-effect-free (no runs or events created)
    assert runtime_store.list_runs() == []
    assert runtime_store.list_events() == []

    # 2. Reusable stage primitives: check_worktree_paths, verify_worktree, review_worktree, handoff
    wt_path, base_sha = sandbox.prepare_worktree(
        s_local_alice.id,
        f"fc/{s_local_alice.id}-{s_local_alice.slug}",
        s_local_alice.target_branch,
    )
    (wt_path / "app" / "prim.py").write_text("VALUE = 7\n", encoding="utf-8")

    # Path check passes for allowed path and rejects unauthorized protected path
    assert engine.check_worktree_paths(s_local_alice, wt_path, base_sha=base_sha).passed is True
    (wt_path / "tests" / "bad.py").write_text("BAD = 1\n", encoding="utf-8")
    assert engine.check_worktree_paths(s_local_alice, wt_path, base_sha=base_sha).passed is False
    with pytest.raises(PathBoundaryViolationError):
        engine.handoff_worktree(s_local_alice, wt_path, base_sha=base_sha)
    (wt_path / "tests" / "bad.py").unlink()

    # verify_worktree selects dispatch vs converge verify_cmd automatically
    res_disp = engine.verify_worktree(s_local_alice, wt_path, stage="dispatch")
    assert res_disp.succeeded and "dispatch-verify" in res_disp.stdout
    res_conv = engine.verify_worktree(s_local_alice, wt_path, stage="converge")
    assert res_conv.succeeded and "converge-verify" in res_conv.stdout

    # review_worktree delegates to ReviewOrchestrator with decoupled review_runner
    sandbox.commit_all(wt_path, "fix: add prim helper")
    rev_res = engine.review_worktree(
        s_local_alice,
        wt_path,
        base_sha=base_sha,
        review_mode=ReviewMode.FULL,
    )
    assert rev_res.passed is True
    assert len(custom_review_runner.review_calls) == 1
    assert len(primary_runner.review_calls) == 0

    # handoff_worktree opens PR with PullRequestMetadata comment and returns HandoffEnvelope
    env = engine.handoff_worktree(
        s_local_alice,
        wt_path,
        base_sha=base_sha,
        coding_ms=55,
        local_review_ms=15,
        dispatch_rounds=0,
        lessons_used=["LES-001"],
    )
    assert env.stage == HandoffStage.HANDOFF
    assert env.state == HandoffState.READY_FOR_CONVERGE
    assert env.pr_number == 1
    assert env.coding_ms == 55
    sandbox.cleanup_worktree(wt_path)

    # 3. Promotion Spec is routed strictly to Converge (skipped on dispatch-only)
    merged_alice = engine.converge_spec(s_local_alice, handoff=env, worker_role=WorkerRole.CONVERGE)
    assert merged_alice.phase == RunPhase.MERGED
    assert engine.inspect_pending_work(worker_role=WorkerRole.DISPATCH, spec_id=s_promo.id) == []
    conv_promo_pending = engine.inspect_pending_work(
        worker_role=WorkerRole.CONVERGE, spec_id=s_promo.id
    )
    assert [i["action"] for i in conv_promo_pending] == ["promotion"]
    promo_runs = engine.tick(worker_role=WorkerRole.CONVERGE, spec_id=s_promo.id)
    assert len(promo_runs) == 1
    assert promo_runs[0].spec_id == s_promo.id
    assert promo_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL


def test_dispatch_tick_skips_cleanly_on_concurrent_fc_state_claim_conflict(
    tmp_path: Path,
) -> None:
    """When another host claims the Spec first on fc/state, tick() skips cleanly without error."""
    from forgecruise.handoff import ClaimConflictError
    from forgecruise.models import HandoffEnvelope, compute_spec_sha

    env = _init_hybrid_two_host_env(tmp_path)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="claim-race",
        title="Skip cleanly when another host already claimed on fc/state",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    # Host B pre-claims the Spec on fc/state
    channel_b = GitStateChannel(env["host_b_specs"], single_repo=True)
    channel_b.claim_spec(
        HandoffEnvelope(
            project_id=cfg_a.project_name,
            spec_id=spec.id,
            spec_sha=compute_spec_sha(spec),
            executor_host="laptop-b",
            stage=HandoffStage.DISPATCH,
            state=HandoffState.RUNNING,
            branch_name=f"fc/{spec.id}-{spec.slug}",
        )
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
    ):
        channel_a = GitStateChannel(env["host_a_specs"], single_repo=True)
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=channel_a,
        )

        # tick() pulls fc/state and skips cleanly with 0 runs and 0 errors
        assert engine_a.tick(worker_role=WorkerRole.DISPATCH) == []
        assert store_a.list_runs() == []

        # Direct dispatch_spec() raises ClaimConflictError cleanly without creating a run
        with pytest.raises(ClaimConflictError):
            engine_a.dispatch_spec(spec)
        assert store_a.list_runs() == []


def test_execute_spec_converge_claim_conflict_cleans_worktree_and_slot(
    tmp_path: Path,
) -> None:
    """ClaimConflictError inside execute_spec -> converge_spec cleans worktree & frees slot."""
    from forgecruise.models import HandoffEnvelope, compute_spec_sha

    env = _init_hybrid_two_host_env(tmp_path)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={
            "worker_role": WorkerRole.ALL,
            "host_id": "shared-a",
            "max_concurrent_runs": 1,
        }
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec_1 = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="race-slot-one",
        title="Spec 1 hits concurrent converge claim",
        target_branch="main",
        allowed_paths=["app/spec_one.py"],
    )
    spec_2 = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="race-slot-two",
        title="Spec 2 verifies concurrency slot is not leaked",
        target_branch="main",
        allowed_paths=["app/spec_two.py"],
    )
    spec_store_a.mark_ready(spec_1.id)
    spec_store_a.mark_ready(spec_2.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", "feat(specs): add two specs for claim race")
    _git(env["host_a_specs"], "push", "origin", "main")

    channel_a = GitStateChannel(env["host_a_specs"], single_repo=True)
    channel_b = GitStateChannel(env["host_b_specs"], single_repo=True)
    orig_claim = channel_a.claim_spec

    def _raced_claim(envelope: HandoffEnvelope, **kwargs: object) -> HandoffEnvelope:
        # Simulate concurrent Converge worker claiming Spec 1 right before Host A claims converge
        if envelope.spec_id == spec_1.id and envelope.stage == HandoffStage.CONVERGE:
            channel_b.claim_spec(
                HandoffEnvelope(
                    project_id=cfg_a.project_name,
                    spec_id=spec_1.id,
                    spec_sha=compute_spec_sha(spec_1),
                    executor_host="converge-worker-b",
                    stage=HandoffStage.CONVERGE,
                    state=HandoffState.CONVERGING,
                    branch_name=envelope.branch_name,
                    head_sha=envelope.head_sha,
                ),
                allow_same_host_reclaim=False,
            )
        return orig_claim(envelope, **kwargs)  # type: ignore[arg-type]

    channel_a.claim_spec = _raced_claim  # type: ignore[method-assign]

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=channel_a,
        )

        # Tick 1: Spec 1 hits concurrent claim conflict -> ClaimConflictError -> aborted cleanly
        runs_1 = engine_a.tick(spec_id=spec_1.id, worker_role=WorkerRole.ALL)
        assert runs_1 == []

        run_1 = store_a.get_latest_run_for_spec(spec_1.id)
        assert run_1 is not None
        assert run_1.phase == RunPhase.ABORTED
        assert run_1.finished_at is not None
        assert not engine_a.sandbox.worktree_path_for(spec_1.id).exists()

        # Pending work does NOT re-queue Spec 1 while converge-worker-b owns CONVERGING
        pending = engine_a.inspect_pending_work(worker_role=WorkerRole.ALL)
        assert [item["spec_id"] for item in pending] == [spec_2.id]

        # Tick 2: max_concurrent_runs=1 is NOT leaked, so Spec 2 executes immediately
        runs_2 = engine_a.tick(worker_role=WorkerRole.ALL)
        assert len(runs_2) == 1
        assert runs_2[0].spec_id == spec_2.id
        assert runs_2[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL


def test_manual_push_recovery_refreshes_mergeability_and_invalidates_approval(
    tmp_path: Path,
) -> None:
    """Manual pushes post-conflict and post-approval refresh LocalGitAdapter PR state cleanly."""
    env = _init_hybrid_two_host_env(tmp_path)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    cfg_b = load_config(env["host_b_specs"]).model_copy(
        update={"worker_role": WorkerRole.CONVERGE, "host_id": "shared-b"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec_store_b = FilesystemSpecStore(
        specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="manual-push-refresh",
        title="Manual push refreshes mergeability and invalidates stale approval",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    runner_a = MockRunner(
        scenarios={
            spec.id: MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"hello {name}"  # branch edit\n'
                    )
                }
            )
        }
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=runner_a,
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(env["host_b_target"], protected_paths=cfg_b.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_b_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_b_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
            ),
        )

        # 1. Host A dispatches cleanly
        assert len(engine_a.tick(worker_role=WorkerRole.DISPATCH)) == 1
        branch_name = f"fc/{spec.id}-{spec.slug}"

        # 2. Introduce a conflicting commit on origin/main before Host B converges
        eng_clone = tmp_path / "engineer-conflict-clone"
        _git(tmp_path, "clone", str(env["bare_target"]), str(eng_clone))
        _git(eng_clone, "config", "user.name", "Engineer")
        _git(eng_clone, "config", "user.email", "eng@example.com")
        (eng_clone / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return f"hello {name}"  # main edit\n',
            encoding="utf-8",
        )
        _git(eng_clone, "add", "app/service.py")
        _git(eng_clone, "commit", "-m", "main: conflicting edit")
        _git(eng_clone, "push", "origin", "main")

        # 3. Host B detects merge conflict and trips Gate #3
        runs_b1 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        assert runs_b1[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "conflict" in runs_b1[0].status_reason.lower()

        # 4. Engineer resolves conflict by merging origin/main into fc/<ID>-<slug> and pushing
        _git(eng_clone, "fetch", "origin")
        _git(eng_clone, "checkout", "-B", branch_name, f"origin/{branch_name}")
        _git(eng_clone, "merge", "-X", "ours", "origin/main", "-m", "resolve conflict")
        (eng_clone / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return f"hello {name}"  # resolved\n',
            encoding="utf-8",
        )
        _git(eng_clone, "add", "app/service.py")
        _git(eng_clone, "commit", "--amend", "--no-edit")
        resolved_sha = _git(eng_clone, "rev-parse", "HEAD")
        _git(eng_clone, "push", "--force", "origin", branch_name)

        # 5. Host B refreshes mergeability post-checkout and advances to AWAITING_PR_APPROVAL
        runs_b2 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b2) == 1
        assert runs_b2[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b2[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert runs_b2[0].head_sha == resolved_sha

        pr_after_resolve = engine_b.host.get_pull_request(branch_name=branch_name)
        assert pr_after_resolve is not None
        assert pr_after_resolve.head_sha == resolved_sha

        # 6. Mark PR approved at resolved_sha, then engineer pushes another commit before merge
        engine_b.host.approve_pull_request(pr_number=pr_after_resolve.number, approver="reviewer")
        approved_pr = engine_b.host.get_pull_request(branch_name=branch_name)
        assert approved_pr is not None and approved_pr.approved is True

        (eng_clone / "app" / "extra.py").write_text("X = 2\n", encoding="utf-8")
        _git(eng_clone, "add", "app/extra.py")
        _git(eng_clone, "commit", "-m", "manual followup after approval")
        followup_sha = _git(eng_clone, "rev-parse", "HEAD")
        _git(eng_clone, "push", "origin", branch_name)

        # 7. Host B must re-converge, invalidate stale approval, and pause at AWAITING_PR_APPROVAL
        runs_b3 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b3) == 1
        assert runs_b3[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b3[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert runs_b3[0].head_sha == followup_sha
        assert runs_b3[0].pr_approved is False

        pr_after_followup = engine_b.host.get_pull_request(branch_name=branch_name)
        assert pr_after_followup is not None
        assert pr_after_followup.head_sha == followup_sha
        assert pr_after_followup.approved is False


def test_retry_spec_aborts_completed_dispatch_and_unblocks_redispatch(
    tmp_path: Path,
) -> None:
    """Clearing fc/state via retry on Host B or Host A never deadlocks re-dispatch on Host A."""
    env = _init_hybrid_two_host_env(tmp_path)
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    cfg_b = load_config(env["host_b_specs"]).model_copy(
        update={
            "worker_role": WorkerRole.CONVERGE,
            "host_id": "shared-b",
            "max_autofix_rounds": 0,
            "converge_verify_cmd": "python3 -c \"import sys; print('fail'); sys.exit(1)\"",
        }
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec_store_b = FilesystemSpecStore(
        specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="retry-redispatch",
        title="Verify retry unblocks re-dispatch across hosts",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(env["host_b_target"], protected_paths=cfg_b.protected_paths),
            runner=MockRunner(),
            host=LocalGitAdapter(env["host_b_target"], shared_pr_store),
            handoff_channel=GitStateChannel(env["host_b_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
            ),
        )

        # 1. Host A dispatches; Host B fails converge -> NEEDS_HUMAN
        runs_a1 = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a1) == 1
        assert runs_a1[0].stage == RunStage.DISPATCH
        assert runs_a1[0].finished_at is not None

        runs_b1 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        assert runs_b1[0].phase == RunPhase.NEEDS_HUMAN

        # 2. Retry on Host B clears fc/state while Host A still has its completed DISPATCH run
        engine_b.retry_spec(spec.id)
        runs_a2 = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a2) == 1
        assert runs_a2[0].id != runs_a1[0].id
        assert runs_a2[0].stage == RunStage.DISPATCH

        # 3. Retry directly on Host A aborts its completed DISPATCH run & clears fc/state
        engine_a.retry_spec(spec.id)
        aborted_a2 = store_a.get_run(runs_a2[0].id)
        assert aborted_a2 is not None
        assert aborted_a2.phase == RunPhase.ABORTED

        runs_a3 = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a3) == 1
        assert runs_a3[0].id != runs_a2[0].id
        assert runs_a3[0].stage == RunStage.DISPATCH


def test_hybrid_dispatch_round1_delta_attack_catches_regression_and_converges_round2(
    tmp_path: Path,
) -> None:
    """Hybrid dispatch catches Round-1 regression [A] -> [B] -> [] with zero review lessons."""
    from forgecruise.models import CodeAnchor, LedgerResolutionVerdict, StepKind

    env = _init_hybrid_two_host_env(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        dispatch_verify_cmd="python3 -c \"print('dispatch ok')\"",
        converge_verify_cmd="pytest -q",
        max_dispatch_autofix_rounds=2,
    )
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-a"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="hybrid-delta-attack",
        title="Catch Round-1 regression in hybrid dispatch and converge in Round 2",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    active_lesson = Lesson(
        id="LES-001",
        title="Use CAS ref updates",
        status=LessonStatus.ACTIVE,
        cue="Updating refs",
        guidance="Always pass expected old SHA.",
    )
    runner_a = MockRunner(
        {
            spec.id: MockScenario(
                initial_files={"app/hybrid_fix.py": "def run() -> str:\n    return 'bug_a'\n"},
                autofix_files_by_round={
                    1: {"app/hybrid_fix.py": "def run() -> str:\n    return 'bug_b'\n"},
                    2: {"app/hybrid_fix.py": "def run() -> str:\n    return 'clean'\n"},
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/hybrid_fix.py",
                            line=2,
                            title="Defect A",
                            detail="Initial defect A.",
                        )
                    ]
                },
                ledger_resolutions_by_round={
                    1: [
                        LedgerResolutionVerdict(
                            finding_id="run-001-dispatch-r0-f1",
                            status="resolved",
                            rationale="Replaced bug_a.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/hybrid_fix.py",
                                    start_line=2,
                                    end_line=2,
                                    quote="return 'bug_b'",
                                )
                            ],
                        )
                    ],
                    2: [
                        LedgerResolutionVerdict(
                            finding_id="run-001-dispatch-r1-f1",
                            status="resolved",
                            rationale="Replaced bug_b with clean.",
                            anchors=[
                                CodeAnchor(
                                    side="head",
                                    file_path="app/hybrid_fix.py",
                                    start_line=2,
                                    end_line=2,
                                    quote="return 'clean'",
                                )
                            ],
                        )
                    ],
                },
                delta_attack_findings_by_round={
                    1: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/hybrid_fix.py",
                            line=2,
                            title="Regression B",
                            detail="Round-1 repair introduced Regression B.",
                            evidence_trace="app/hybrid_fix.py:2 -> run() -> returns bug_b",
                        )
                    ],
                    2: [],
                },
            )
        }
    )

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
    ):
        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=runner_a,
            host=LocalGitAdapter(env["host_a_target"], shared_pr_store),
            lesson_provider=lambda _s: [active_lesson],
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )
        runs = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.HANDED_OFF
        assert runs[0].autofix_round == 2
        assert [c.review_mode for c in runner_a.review_calls] == [
            ReviewMode.FULL,
            ReviewMode.LEDGER_AUDIT,
            ReviewMode.DELTA_ATTACK,
            ReviewMode.LEDGER_AUDIT,
            ReviewMode.DELTA_ATTACK,
        ]
        detail = store_a.get_run_detail(runs[0].id)
        assert detail is not None
        review_steps = [step for step in detail.steps if step.kind == StepKind.REVIEW]
        assert len(review_steps) == 3
        assert all(step.lessons_injected == [] for step in review_steps)


def test_dispatch_then_converge_updates_structured_pr_body_across_stages(
    tmp_path: Path,
) -> None:
    """Dispatch opens PR with Dispatch local passed + Converge Pending; Converge refreshes."""
    from forgecruise.pr_report import validate_pr_body
    from forgecruise.runners._protocol import build_review_prompt

    env = _init_hybrid_two_host_env(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        dispatch_verify_cmd="python3 -c \"print('dispatch fast check ok')\"",
        converge_verify_cmd="pytest -q",
    )
    cfg_a = load_config(env["host_a_specs"]).model_copy(
        update={"worker_role": WorkerRole.DISPATCH, "host_id": "laptop-pr"}
    )
    cfg_b = load_config(env["host_b_specs"]).model_copy(
        update={"worker_role": WorkerRole.CONVERGE, "host_id": "server-pr"}
    )
    spec_store_a = FilesystemSpecStore(
        specs_root_path(env["host_a_specs"], cfg_a), repo_root=env["host_a_specs"]
    )
    spec_store_b = FilesystemSpecStore(
        specs_root_path(env["host_b_specs"], cfg_b), repo_root=env["host_b_specs"]
    )
    spec = spec_store_a.create_spec(
        kind=SpecKind.FIX,
        slug="hybrid-pr-report",
        title="Verify structured PR report across Dispatch and Converge",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store_a.mark_ready(spec.id)
    _git(env["host_a_specs"], "add", "specs/")
    _git(env["host_a_specs"], "commit", "-m", f"feat(specs): add {spec.id}")
    _git(env["host_a_specs"], "push", "origin", "main")

    with (
        RuntimeStore(env["shared_pr_db"]) as shared_pr_store,
        RuntimeStore(runtime_db_path(env["host_a_specs"])) as store_a,
        RuntimeStore(runtime_db_path(env["host_b_specs"])) as store_b,
    ):
        host_a = LocalGitAdapter(env["host_a_target"], shared_pr_store)
        host_b = LocalGitAdapter(env["host_b_target"], shared_pr_store)
        runner_b = MockRunner()

        engine_a = WorkflowEngine(
            repo_root=env["host_a_target"],
            config=cfg_a,
            spec_store=spec_store_a,
            store=store_a,
            sandbox=GitWorktreeSandbox(env["host_a_target"], protected_paths=cfg_a.protected_paths),
            runner=MockRunner(),
            host=host_a,
            handoff_channel=GitStateChannel(env["host_a_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_a_specs"], specs_root=specs_root_path(env["host_a_specs"], cfg_a)
            ),
        )
        engine_b = WorkflowEngine(
            repo_root=env["host_b_target"],
            config=cfg_b,
            spec_store=spec_store_b,
            store=store_b,
            sandbox=GitWorktreeSandbox(env["host_b_target"], protected_paths=cfg_b.protected_paths),
            runner=runner_b,
            host=host_b,
            handoff_channel=GitStateChannel(env["host_b_specs"], single_repo=True),
            control_plane_syncer=ControlPlaneSyncer(
                env["host_b_specs"], specs_root=specs_root_path(env["host_b_specs"], cfg_b)
            ),
        )

        # Stage 1: Dispatch opens PR with honest Dispatch-local passed + Converge Pending
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        assert runs_a[0].phase == RunPhase.HANDED_OFF
        pr_number = runs_a[0].pr_number
        assert pr_number is not None

        dispatch_body = host_a.pr_store.get_local_pr_body(pr_number=pr_number)
        assert dispatch_body is not None
        assert validate_pr_body(dispatch_body).ok is True, validate_pr_body(dispatch_body).errors
        assert "Dispatch local passed" in dispatch_body
        assert "Converge verification **Pending**" in dispatch_body
        assert "<!--" not in dispatch_body

        # Stage 2: Converge runs Independent Review + pytest -q and refreshes PR body
        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        assert runs_b[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

        converge_body = host_b.pr_store.get_local_pr_body(pr_number=pr_number)
        assert converge_body is not None
        assert validate_pr_body(converge_body).ok is True, validate_pr_body(converge_body).errors
        assert "**Local verification:** Passed" in converge_body
        assert "pytest -q" in converge_body
        assert "**Independent Review:** Passed" in converge_body
        assert "0 Lessons injected" in converge_body
        assert "<!--" not in converge_body

        # Review prompt never received coding notes or lessons
        assert len(runner_b.review_calls) == 1
        rev_prompt = build_review_prompt(runner_b.review_calls[0])
        assert "forgecruise-pr-notes" not in rev_prompt
