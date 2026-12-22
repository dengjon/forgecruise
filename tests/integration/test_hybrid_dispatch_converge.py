"""Two-host end-to-end integration tests for hybrid Dispatch (Host A) + Converge (Host B)."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from forgecruise.config import (
    HandoffMode,
    PrCreationMode,
    ProjectConfig,
    WorkerRole,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import ControlPlaneSyncer, GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    DispatchMode,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    NeedsHumanGate,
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
    compute_spec_sha,
    parse_pr_metadata,
)
from forgecruise.ports import AgentRunner
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _remote_branches(bare_repo: Path) -> set[str]:
    out = _git(bare_repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return {line.strip() for line in out.splitlines() if line.strip()}


@dataclass
class HostNode:
    """Isolated simulated machine with its own Spec clone, Target clone, and RuntimeStore."""

    name: str
    specs_repo: Path
    specs_root: Path
    target_repo: Path
    store: RuntimeStore
    spec_store: FilesystemSpecStore
    channel: GitStateChannel
    syncer: ControlPlaneSyncer
    sandbox: GitWorktreeSandbox
    host: LocalGitAdapter
    config: ProjectConfig

    def build_engine(
        self,
        *,
        runner: AgentRunner | None = None,
        review_runner: AgentRunner | None = None,
        converge_runner: AgentRunner | None = None,
        converge_review_runner: AgentRunner | None = None,
        lessons: list[Lesson] | None = None,
    ) -> WorkflowEngine:
        active_lessons = list(lessons or [])
        return WorkflowEngine(
            repo_root=self.target_repo,
            config=self.config,
            spec_store=self.spec_store,
            store=self.store,
            sandbox=self.sandbox,
            runner=runner or MockRunner(),
            review_runner=review_runner,
            converge_runner=converge_runner,
            converge_review_runner=converge_review_runner,
            host=self.host,
            lesson_provider=lambda _spec: active_lessons,
            handoff_channel=self.channel,
            control_plane_syncer=self.syncer,
            project_id="demo-app",
        )

    def sync_all(self) -> None:
        self.syncer.sync_specs_branch()
        self.channel.pull()
        _git(self.target_repo, "fetch", "origin", "--prune")

    def close(self) -> None:
        self.store.close()


@dataclass
class HybridCluster:
    """Two-host cluster sharing a bare Spec repo, bare Target repo, and shared PR host."""

    root: Path
    specs_bare: Path
    target_bare: Path
    shared_pr_store: RuntimeStore
    host_a: HostNode
    host_b: HostNode

    def push_spec_changes_from_a(self, message: str = "chore: publish specs") -> None:
        _git(self.host_a.specs_repo, "add", "-A")
        _git(self.host_a.specs_repo, "commit", "-m", message)
        _git(self.host_a.specs_repo, "push", "origin", "main")
        self.host_b.sync_all()

    def close(self) -> None:
        self.host_a.close()
        self.host_b.close()
        self.shared_pr_store.close()


def _create_hybrid_cluster(
    tmp_path: Path,
    *,
    pr_creation_mode: PrCreationMode = PrCreationMode.LOCAL_BOT,
    dispatch_verify_cmd: str | None = None,
    converge_verify_cmd: str | None = None,
    max_dispatch_autofix_rounds: int = 2,
    max_autofix_rounds: int = 2,
) -> HybridCluster:
    specs_bare = tmp_path / "specs-origin.git"
    target_bare = tmp_path / "target-origin.git"
    subprocess.run(
        ["/usr/bin/git", "init", "--bare", "-b", "main", str(specs_bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["/usr/bin/git", "init", "--bare", "-b", "main", str(target_bare)],
        check=True,
        capture_output=True,
    )

    # Seed target repo
    target_seed = tmp_path / "target-seed"
    subprocess.run(
        ["/usr/bin/git", "clone", str(target_bare), str(target_seed)],
        check=True,
        capture_output=True,
    )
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
    _git(target_seed, "commit", "-m", "chore: seed target repo")
    _git(target_seed, "push", "-u", "origin", "main")

    # Seed specs control-plane repo
    specs_seed = tmp_path / "specs-seed"
    subprocess.run(
        ["/usr/bin/git", "clone", str(specs_bare), str(specs_seed)],
        check=True,
        capture_output=True,
    )
    _git(specs_seed, "config", "user.name", "Seed")
    _git(specs_seed, "config", "user.email", "seed@forgecruise.local")
    (specs_seed / ".gitignore").write_text(".forgecruise/state/\n", encoding="utf-8")
    seed_specs_root = specs_seed / "projects" / "demo-app" / "specs"
    FilesystemSpecStore(seed_specs_root, repo_root=specs_seed).ensure_dirs()
    (seed_specs_root / "active" / ".gitkeep").write_text("", encoding="utf-8")
    (seed_specs_root / "archive" / ".gitkeep").write_text("", encoding="utf-8")
    (seed_specs_root / "lessons" / ".gitkeep").write_text("", encoding="utf-8")
    _git(specs_seed, "add", ".")
    _git(specs_seed, "commit", "-m", "chore: seed specs repo")
    _git(specs_seed, "push", "-u", "origin", "main")

    shared_pr_store = RuntimeStore(tmp_path / "shared_prs.db")

    def _make_node(name: str, role: WorkerRole) -> HostNode:
        node_dir = tmp_path / f"node-{name}"
        specs_clone = node_dir / "specs"
        target_clone = node_dir / "target"
        subprocess.run(
            ["/usr/bin/git", "clone", str(specs_bare), str(specs_clone)],
            check=True,
            capture_output=True,
        )
        _git(specs_clone, "config", "user.name", f"Node {name}")
        _git(specs_clone, "config", "user.email", f"{name}@forgecruise.local")
        subprocess.run(
            ["/usr/bin/git", "clone", str(target_bare), str(target_clone)],
            check=True,
            capture_output=True,
        )
        _git(target_clone, "config", "user.name", f"Node {name}")
        _git(target_clone, "config", "user.email", f"{name}@forgecruise.local")

        cfg = ProjectConfig(
            project_name="demo-app",
            default_branch="main",
            default_verify_cmd="pytest -q",
            dispatch_verify_cmd=dispatch_verify_cmd,
            converge_verify_cmd=converge_verify_cmd,
            max_dispatch_autofix_rounds=max_dispatch_autofix_rounds,
            max_autofix_rounds=max_autofix_rounds,
            worker_role=role,
            handoff_mode=HandoffMode.GIT_STATE,
            handoff_branch="fc/state",
            pr_creation_mode=pr_creation_mode,
            host_id=name,
        )
        specs_root = specs_clone / "projects" / "demo-app" / "specs"
        spec_store = FilesystemSpecStore(specs_root, repo_root=specs_clone)
        store = RuntimeStore(node_dir / "runtime.db")
        channel = GitStateChannel(
            specs_clone,
            handoff_branch="fc/state",
            single_repo=False,
            author_name=f"Node {name}",
            author_email=f"{name}@forgecruise.local",
        )
        syncer = ControlPlaneSyncer(
            specs_clone,
            specs_root=specs_root,
            author_name=f"Node {name}",
            author_email=f"{name}@forgecruise.local",
        )
        sandbox = GitWorktreeSandbox(
            target_clone,
            protected_paths=cfg.protected_paths,
            worktrees_root=node_dir / "worktrees",
            author_name=f"Node {name}",
            author_email=f"{name}@forgecruise.local",
        )
        host = LocalGitAdapter(target_clone, shared_pr_store, push_branch=True)
        return HostNode(
            name=name,
            specs_repo=specs_clone,
            specs_root=specs_root,
            target_repo=target_clone,
            store=store,
            spec_store=spec_store,
            channel=channel,
            syncer=syncer,
            sandbox=sandbox,
            host=host,
            config=cfg,
        )

    return HybridCluster(
        root=tmp_path,
        specs_bare=specs_bare,
        target_bare=target_bare,
        shared_pr_store=shared_pr_store,
        host_a=_make_node("laptop-a", WorkerRole.DISPATCH),
        host_b=_make_node("shared-b", WorkerRole.CONVERGE),
    )


def test_hybrid_two_host_end_to_end_dispatch_handoff_converge_merge_archive(
    tmp_path: Path,
) -> None:
    """Host A runs inner review->fix->verify + Bot PR + fc/state; Host B converges & archives."""
    cluster = _create_hybrid_cluster(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        dispatch_verify_cmd="pytest -q",
        converge_verify_cmd=(
            "python3 -B -c \"import app.hybrid_mod as m; assert m.READY == 'v2_converged'\""
        ),
    )
    try:
        # 1. Author and approve FEAT-001 targeting protected `main`
        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="hybrid-delivery",
            title="Hybrid dual-loop delivery",
            target_branch="main",
            allowed_paths=["app/"],
            owner="dennis",
            dispatch_mode=DispatchMode.LOCAL,
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.host_a.spec_store.approve_spec(spec.id)
        cluster.push_spec_changes_from_a("spec: add FEAT-001")

        active_lesson = Lesson(
            id="LES-001",
            title="Always export READY marker",
            status=LessonStatus.ACTIVE,
            cue="Adding modules under app/",
            guidance="Define READY constant clearly.",
        )

        # Host A runner: round 0 creates v0 -> inner reviewer flags Blocker -> round 1 fixes to v1
        host_a_review_requests: list[ReviewRequest] = []
        host_a_coding_sessions: list[str | None] = []

        class HostARunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                assert [les.id for les in lessons] == ["LES-001"]
                host_a_coding_sessions.append(request.session_ref)
                target = request.worktree_path / "app" / "hybrid_mod.py"
                if not request.is_autofix:
                    target.write_text("READY = 'v0'\n", encoding="utf-8")
                    return CodingResult(
                        summary="initial hybrid_mod v0",
                        duration_ms=300,
                        session_ref="laptop-sess-42",
                    )
                target.write_text("READY = 'v1'\n", encoding="utf-8")
                return CodingResult(
                    summary="fixed hybrid_mod to v1",
                    duration_ms=150,
                    session_ref="laptop-sess-42",
                )

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                host_a_review_requests.append(request)
                assert not hasattr(request, "lessons")
                assert not hasattr(request, "session_ref")
                if request.round_num == 0:
                    return ReviewResult(
                        summary="v0 is incomplete",
                        findings=[
                            ReviewFinding(
                                id="a-f1",
                                run_id=request.run_id,
                                round_num=0,
                                severity=FindingSeverity.BLOCKER,
                                title="Upgrade READY to v1",
                                detail="Local inner review requires v1.",
                                file_path="app/hybrid_mod.py",
                                line=1,
                            )
                        ],
                        duration_ms=40,
                    )
                return ReviewResult(summary="Inner review clean", findings=[], duration_ms=35)

        engine_a = cluster.host_a.build_engine(
            runner=HostARunner(),
            lessons=[active_lesson],
        )

        # Host A dispatches FEAT-001
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH, owner_filter="dennis")
        assert len(runs_a) == 1
        run_a = runs_a[0]
        assert run_a.stage == RunStage.DISPATCH
        assert run_a.phase == RunPhase.IN_REVIEW
        assert run_a.finished_at is not None
        assert run_a.autofix_round == 1
        assert run_a.pr_number == 1
        assert run_a.head_sha is not None
        assert run_a.coding_session_ref == "laptop-sess-42"
        assert host_a_coding_sessions == [None, "laptop-sess-42"]
        assert len(host_a_review_requests) == 2

        # Completed dispatch run must NOT be falsely recovered as crashed on restart
        assert engine_a.reconcile_interrupted_runs() == []

        # Verify PR metadata comment & fc/state handoff envelope
        pr_after_a = cluster.host_a.host.get_pull_request(
            branch_name=run_a.branch_name, pr_number=1
        )
        assert pr_after_a is not None
        pr_meta = parse_pr_metadata(pr_after_a.body)
        assert pr_meta is not None
        assert pr_meta.spec_id == spec.id
        assert pr_meta.dispatch_host == "laptop-a"
        assert pr_meta.dispatch_rounds == 1
        assert pr_meta.coding_ms == 300
        assert pr_meta.lessons_used == ["LES-001"]

        env_a = cluster.host_b.channel.get_envelope("demo-app", spec.id, pull_first=True)
        assert env_a is not None
        assert env_a.stage == HandoffStage.HANDOFF
        assert env_a.state == HandoffState.READY_FOR_CONVERGE
        assert env_a.pr_number == 1
        assert env_a.head_sha == run_a.head_sha
        assert env_a.reviewed_head_sha == run_a.head_sha
        assert env_a.coding_ms == 300
        assert env_a.lessons_used == ["LES-001"]

        # 2. Host B (`role=converge`) runs authoritative review & verify + Converge Auto-Fix!
        #    Note: Host A delivered READY='v1', while Host B's authoritative converge_verify_cmd
        #    requires READY='v2' -> Host B runs Converge Auto-Fix pushing v2 as Bot!
        host_b_review_calls: list[ReviewRequest] = []
        host_b_autofix_calls: list[CodingRequest] = []

        class HostBConvergeRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                host_b_autofix_calls.append(request)
                (request.worktree_path / "app" / "hybrid_mod.py").write_text(
                    "READY = 'v2_converged'\n", encoding="utf-8"
                )
                return CodingResult(summary="converge autofix -> v2", duration_ms=90)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                raise AssertionError("converge_review_runner should be used instead")

        class HostBConvergeReviewer:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                raise AssertionError("reviewer must not run coding")

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                host_b_review_calls.append(request)
                assert not hasattr(request, "lessons")
                assert not hasattr(request, "session_ref")
                return ReviewResult(
                    summary=f"Converge review ok (round {request.round_num})",
                    findings=[],
                    duration_ms=45,
                )

        cluster.host_b.sync_all()
        engine_b = cluster.host_b.build_engine(
            converge_runner=HostBConvergeRunner(),
            converge_review_runner=HostBConvergeReviewer(),
            lessons=[active_lesson],
        )

        # inspect_pending_work sees the ready_for_converge handoff cleanly
        pending_b = engine_b.inspect_pending_work(worker_role=WorkerRole.CONVERGE)
        assert [p["spec_id"] for p in pending_b] == [spec.id]
        assert pending_b[0]["action"] == "converge"

        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        run_b = runs_b[0]
        assert run_b.stage == RunStage.CONVERGE
        assert run_b.phase == RunPhase.NEEDS_HUMAN
        assert run_b.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert run_b.autofix_round == 1
        assert run_b.coding_ms == 300  # Imported from Host A handoff envelope
        assert "LES-001" in run_b.lessons_used
        assert len(host_b_autofix_calls) == 1
        assert len(host_b_review_calls) == 2  # Round 0 (v1) + Round 1 (v2)
        assert run_b.head_sha is not None and run_b.head_sha != run_a.head_sha
        assert (
            cluster.host_b.host.commit_statuses[(run_b.head_sha, "forgecruise/converge")]["state"]
            == "success"
        )

        # 3. Human approves PR #1 -> Host B merges, archives Spec, pushes archive, clears fc/state!
        cluster.host_b.host.approve_pull_request(pr_number=1, approver="dennis")
        merged_runs = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(merged_runs) == 1
        assert merged_runs[0].phase == RunPhase.MERGED
        assert merged_runs[0].merge_sha is not None

        # Spec archived on Host B AND pushed to bare specs origin
        archived_b = cluster.host_b.spec_store.get_spec(spec.id)
        assert archived_b.archived is True
        assert archived_b.status == SpecStatus.MERGED

        # Host A pulls specs & sees archived spec + cleared fc/state envelope
        cluster.host_a.sync_all()
        archived_a = cluster.host_a.spec_store.get_spec(spec.id)
        assert archived_a.archived is True
        assert cluster.host_a.channel.get_envelope("demo-app", spec.id, pull_first=True) is None

        # Bare target repo main branch contains the converged v2 module!
        verify_clone = tmp_path / "verify-main"
        subprocess.run(
            ["/usr/bin/git", "clone", str(cluster.target_bare), str(verify_clone)],
            check=True,
            capture_output=True,
        )
        assert (verify_clone / "app" / "hybrid_mod.py").read_text(encoding="utf-8") == (
            "READY = 'v2_converged'\n"
        )
    finally:
        cluster.close()


def test_hybrid_dispatch_failures_push_zero_target_branches_and_share_needs_you(
    tmp_path: Path,
) -> None:
    """Host A path violation & circuit breaker never touch Target repo and sync to fc/state."""
    cluster = _create_hybrid_cluster(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        max_dispatch_autofix_rounds=1,
    )
    try:
        s_path = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="bad-path",
            title="Unauthorized protected path edit",
            target_branch="main",
            allowed_paths=["app/"],
            owner="dennis",
        )
        s_breaker = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="inner-breaker",
            title="Unresolved inner review findings",
            target_branch="main",
            allowed_paths=["app/"],
            owner="dennis",
        )
        cluster.host_a.spec_store.mark_ready(s_path.id)
        cluster.host_a.spec_store.mark_ready(s_breaker.id)
        cluster.push_spec_changes_from_a("spec: add failure test specs")

        persistent_blocker = [
            MockFindingSpec(
                severity=FindingSeverity.BLOCKER,
                title="Persistent inner logic bug",
                detail="Cannot pass local review.",
            )
        ]
        runner_a = MockRunner(
            {
                s_path.id: MockScenario(
                    initial_files={
                        "app/service.py": "def greet(name: str) -> str:\n    return name\n",
                        "tests/test_service.py": "def test_greet() -> None:\n    assert True\n",
                    }
                ),
                s_breaker.id: MockScenario(
                    findings_by_round={
                        0: persistent_blocker,
                        1: persistent_blocker,
                    }
                ),
            }
        )
        engine_a = cluster.host_a.build_engine(runner=runner_a)

        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 2
        by_spec = {r.spec_id: r for r in runs_a}
        assert by_spec[s_path.id].phase == RunPhase.NEEDS_HUMAN
        assert by_spec[s_path.id].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert by_spec[s_path.id].pr_number is None

        assert by_spec[s_breaker.id].phase == RunPhase.NEEDS_HUMAN
        assert by_spec[s_breaker.id].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert by_spec[s_breaker.id].pr_number is None

        # ZERO fc/* branches pushed to bare Target repo & ZERO PRs opened!
        assert _remote_branches(cluster.target_bare) == {"main"}
        assert cluster.shared_pr_store.list_local_prs(state=PullRequestState.OPEN) == []

        # Host B pulls fc/state and immediately projects both failures under Needs You
        cluster.host_b.sync_all()
        envelopes = {
            e.spec_id: e for e in cluster.host_b.channel.list_envelopes("demo-app", pull_first=True)
        }
        assert set(envelopes.keys()) == {s_path.id, s_breaker.id}
        assert envelopes[s_path.id].stage == HandoffStage.DISPATCH
        assert envelopes[s_path.id].state == HandoffState.NEEDS_HUMAN
        assert envelopes[s_path.id].gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert envelopes[s_path.id].executor_host == "laptop-a"
        assert "tests/test_service.py" in envelopes[s_path.id].error_excerpt

        assert envelopes[s_breaker.id].stage == HandoffStage.DISPATCH
        assert envelopes[s_breaker.id].state == HandoffState.NEEDS_HUMAN
        assert envelopes[s_breaker.id].gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert envelopes[s_breaker.id].executor_host == "laptop-a"

        views = {
            v.id: v
            for v in cluster.host_b.store.build_spec_views(
                cluster.host_b.spec_store.list_specs(),
                handoff_envelopes=envelopes,
            )
        }
        assert views[s_path.id].status == SpecStatus.NEEDS_HUMAN
        assert views[s_path.id].active_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert views[s_path.id].executor_host == "laptop-a"
        assert views[s_breaker.id].status == SpecStatus.NEEDS_HUMAN
        assert views[s_breaker.id].active_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    finally:
        cluster.close()


def test_hybrid_shared_bot_pr_and_manual_push_head_sha_recovery_on_converge(
    tmp_path: Path,
) -> None:
    """Host A pushes branch only (shared_bot); Host B trips breaker then resumes on manual push."""
    cluster = _create_hybrid_cluster(
        tmp_path,
        pr_creation_mode=PrCreationMode.SHARED_BOT,
        dispatch_verify_cmd="pytest -q",
        converge_verify_cmd=('python3 -B -c "import app.recover_mod as m; assert m.FIXED is True"'),
        max_autofix_rounds=1,
    )
    try:
        # Use non-protected integration branch so recovery merges automatically once green
        _git(cluster.host_a.target_repo, "branch", "feat/recovery")
        _git(cluster.host_a.target_repo, "push", "origin", "feat/recovery")
        cluster.host_b.sync_all()

        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="manual-recovery",
            title="Recover converge after manual push",
            target_branch="feat/recovery",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.push_spec_changes_from_a("spec: add recovery spec")

        host_a_coding_count = [0]

        class HostAOnlyRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                host_a_coding_count[0] += 1
                (request.worktree_path / "app" / "recover_mod.py").write_text(
                    "FIXED = False\n", encoding="utf-8"
                )
                return CodingResult(summary="initial unfixed module", duration_ms=100)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="local review clean", findings=[])

        engine_a = cluster.host_a.build_engine(runner=HostAOnlyRunner())
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        assert runs_a[0].pr_number is None  # shared_bot mode: branch pushed, PR not yet created
        assert f"fc/{spec.id}-manual-recovery" in _remote_branches(cluster.target_bare)
        assert cluster.shared_pr_store.list_local_prs(state=PullRequestState.OPEN) == []

        # Host B (`role=converge`) creates Bot PR, fails converge_verify_cmd -> trips breaker
        class StubbornConvergeRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                # Autofix still fails to set FIXED = True
                (request.worktree_path / "app" / "recover_mod.py").write_text(
                    "FIXED = False  # still broken\n", encoding="utf-8"
                )
                return CodingResult(summary="still broken", duration_ms=50)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="review clean", findings=[])

        cluster.host_b.sync_all()
        engine_b = cluster.host_b.build_engine(converge_runner=StubbornConvergeRunner())
        runs_b1 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        assert runs_b1[0].pr_number == 1  # Host B created Bot PR under shared_bot mode!
        assert runs_b1[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        tripped_sha = runs_b1[0].head_sha
        assert tripped_sha is not None

        # Idempotency: ticking Converge again with unchanged head_sha does nothing
        assert engine_b.tick(worker_role=WorkerRole.CONVERGE) == []

        # Engineer manually checks out fc/<ID>-<slug>, pushes a fix commit to bare Target repo
        dev_clone = tmp_path / "engineer-clone"
        subprocess.run(
            ["/usr/bin/git", "clone", str(cluster.target_bare), str(dev_clone)],
            check=True,
            capture_output=True,
        )
        _git(dev_clone, "config", "user.name", "Engineer")
        _git(dev_clone, "config", "user.email", "eng@forgecruise.local")
        branch_name = f"fc/{spec.id}-manual-recovery"
        _git(dev_clone, "checkout", "-B", branch_name, f"origin/{branch_name}")
        (dev_clone / "app" / "recover_mod.py").write_text("FIXED = True\n", encoding="utf-8")
        _git(dev_clone, "add", "app/recover_mod.py")
        _git(dev_clone, "commit", "-m", "fix: set FIXED = True manually")
        manual_sha = _git(dev_clone, "rev-parse", "HEAD")
        assert manual_sha != tripped_sha
        _git(dev_clone, "push", "origin", branch_name)

        # Host B detects advanced head_sha and resumes Converge cleanly WITHOUT restarting Dispatch
        runs_b2 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b2) == 1
        assert runs_b2[0].phase == RunPhase.MERGED
        assert runs_b2[0].head_sha == manual_sha
        assert host_a_coding_count[0] == 1  # Dispatch was NEVER restarted!
        assert cluster.host_b.spec_store.get_spec(spec.id).archived is True
        assert cluster.host_b.channel.get_envelope("demo-app", spec.id, pull_first=True) is None
    finally:
        cluster.close()


def test_hybrid_spec_sha_drift_claim_conflict_and_promotion_routed_strictly_to_converge(
    tmp_path: Path,
) -> None:
    """Verify spec_sha drift guard, claim conflict skip, and Promotion Spec converge-only rule."""
    cluster = _create_hybrid_cluster(tmp_path)
    try:
        # 1. Create an integration branch with a commit ahead of main + Promotion Spec
        _git(cluster.host_a.target_repo, "checkout", "-b", "feat/release-train")
        (cluster.host_a.target_repo / "app" / "train.py").write_text(
            "TRAIN = 1\n", encoding="utf-8"
        )
        _git(cluster.host_a.target_repo, "add", "app/train.py")
        _git(cluster.host_a.target_repo, "commit", "-m", "feat: train commit")
        _git(cluster.host_a.target_repo, "push", "-u", "origin", "feat/release-train")
        _git(cluster.host_a.target_repo, "checkout", "main")
        cluster.host_b.sync_all()

        promo = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promote-train",
            title="Promote feat/release-train into main",
            target_branch="main",
            promote_from="feat/release-train",
            allowed_paths=["app/"],
            spec_review=False,
        )
        cluster.host_a.spec_store.mark_ready(promo.id)

        drift_spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="drift-check",
            title="Initial title before drift",
            target_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(drift_spec.id)
        cluster.push_spec_changes_from_a("spec: add promotion and drift specs")

        engine_a = cluster.host_a.build_engine()
        engine_b = cluster.host_b.build_engine()

        # Promotion Spec is NEVER picked up by Dispatch (inspect_pending_work or tick)
        pending_a = engine_a.inspect_pending_work(worker_role=WorkerRole.DISPATCH)
        assert [p["spec_id"] for p in pending_a] == [drift_spec.id]
        assert engine_a.tick(spec_id=promo.id, worker_role=WorkerRole.DISPATCH) == []

        # Promotion Spec IS picked up by Converge and pauses cleanly at AWAITING_PR_APPROVAL on main
        pending_b_promo = engine_b.inspect_pending_work(
            spec_id=promo.id, worker_role=WorkerRole.CONVERGE
        )
        assert len(pending_b_promo) == 1
        assert pending_b_promo[0]["action"] == "promote"
        promo_runs = engine_b.tick(spec_id=promo.id, worker_role=WorkerRole.CONVERGE)
        assert len(promo_runs) == 1
        assert promo_runs[0].stage == RunStage.CONVERGE
        assert promo_runs[0].phase == RunPhase.NEEDS_HUMAN
        assert promo_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

        # 2. Host A dispatches drift_spec -> then spec contract is modified before Host B converges
        dispatch_runs = engine_a.tick(spec_id=drift_spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(dispatch_runs) == 1
        assert dispatch_runs[0].stage == RunStage.DISPATCH

        # Mutate drift_spec on Host B's synced spec store to simulate contract drift
        loaded: SpecContract = cluster.host_b.spec_store.get_spec(drift_spec.id)
        cluster.host_b.spec_store.save_spec(
            loaded.model_copy(update={"title": "Modified contract title after dispatch"})
        )
        cluster.host_b.channel.pull()
        drift_runs = engine_b.tick(spec_id=drift_spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(drift_runs) == 1
        assert drift_runs[0].phase == RunPhase.NEEDS_HUMAN
        assert drift_runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Spec contract drift detected" in drift_runs[0].status_reason

        # 3. ClaimConflictError skips cleanly without raising during Dispatch
        claimed_spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="claim-race",
            title="Already claimed by another worker",
            target_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(claimed_spec.id)
        cluster.push_spec_changes_from_a("spec: add claim-race spec")

        # Another host already claimed claimed_spec on fc/state; Host A skips cleanly
        from forgecruise.models import HandoffEnvelope, compute_spec_sha

        cluster.host_b.channel.claim_spec(
            HandoffEnvelope(
                project_id="demo-app",
                spec_id=claimed_spec.id,
                spec_sha=compute_spec_sha(claimed_spec),
                executor_host="other-laptop",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
            )
        )
        assert engine_a.tick(spec_id=claimed_spec.id, worker_role=WorkerRole.DISPATCH) == []
    finally:
        cluster.close()


def test_hybrid_retry_unblocks_redispatch_on_host_a_after_converge_failure(
    tmp_path: Path,
) -> None:
    """Retry on Host B (clearing fc/state) or Host A unblocks re-dispatch after finished Stage 1."""
    cluster = _create_hybrid_cluster(tmp_path)
    try:
        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="retry-redispatch",
            title="Initial contract",
            target_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.push_spec_changes_from_a("spec: add retry-redispatch")

        engine_a = cluster.host_a.build_engine()
        engine_b = cluster.host_b.build_engine()

        # 1. Host A completes Stage 1 dispatch cleanly (phase=IN_REVIEW, finished_at set)
        runs_a1 = engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(runs_a1) == 1
        assert runs_a1[0].stage == RunStage.DISPATCH
        assert runs_a1[0].phase == RunPhase.IN_REVIEW
        assert runs_a1[0].finished_at is not None

        # While fc/state holds ready_for_converge, Host A does NOT spuriously re-dispatch
        assert engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH) == []

        # 2. Simulate Converge failure on Host B (spec_sha drift) followed by retry_spec on Host B
        loaded = cluster.host_b.spec_store.get_spec(spec.id)
        cluster.host_b.spec_store.save_spec(
            loaded.model_copy(update={"title": "Updated contract before retry"})
        )
        cluster.host_b.channel.pull()
        drift_runs = engine_b.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(drift_runs) == 1
        assert drift_runs[0].phase == RunPhase.NEEDS_HUMAN

        engine_b.retry_spec(spec.id)
        assert cluster.host_b.channel.get_envelope("demo-app", spec.id, pull_first=True) is None

        # 3. Host A syncs fc/state and cleanly re-dispatches despite finished local DISPATCH run
        cluster.host_a.channel.pull()
        runs_a2 = engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(runs_a2) == 1
        assert runs_a2[0].id != runs_a1[0].id
        assert runs_a2[0].stage == RunStage.DISPATCH
        assert runs_a2[0].phase == RunPhase.IN_REVIEW
        assert runs_a2[0].finished_at is not None

        # 4. Calling retry_spec directly on Host A aborts the finished DISPATCH run cleanly
        engine_a.retry_spec(spec.id)
        aborted = cluster.host_a.store.get_run(runs_a2[0].id)
        assert aborted is not None
        assert aborted.phase == RunPhase.ABORTED
    finally:
        cluster.close()


def test_hybrid_manual_push_recovery_on_protected_branch_persists_head_sha_and_merges(
    tmp_path: Path,
) -> None:
    """Manual push after Converge breaker on protected main persists head_sha so approval merges."""
    cluster = _create_hybrid_cluster(
        tmp_path,
        pr_creation_mode=PrCreationMode.LOCAL_BOT,
        dispatch_verify_cmd="pytest -q",
        converge_verify_cmd='python3 -B -c "import app.prot_mod as m; assert m.OK is True"',
        max_autofix_rounds=0,
    )
    try:
        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="protected-manual-recovery",
            title="Manual push recovery on protected main",
            target_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.push_spec_changes_from_a("spec: add protected-manual-recovery")

        class InitialBrokenRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                (request.worktree_path / "app" / "prot_mod.py").write_text(
                    "OK = False\n", encoding="utf-8"
                )
                return CodingResult(summary="initial broken prot_mod", duration_ms=50)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="review clean", findings=[])

        engine_a = cluster.host_a.build_engine(runner=InitialBrokenRunner())
        runs_a = engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        assert runs_a[0].pr_number == 1

        # Host B fails converge_verify_cmd on round 0 (max_autofix_rounds=0) -> breaker trips
        cluster.host_b.sync_all()
        engine_b = cluster.host_b.build_engine()
        runs_b1 = engine_b.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        assert runs_b1[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED

        # Engineer pushes manual fix commit SHA_2 to fc/<ID>-<slug>
        dev_clone = tmp_path / "dev-protected"
        subprocess.run(
            ["/usr/bin/git", "clone", str(cluster.target_bare), str(dev_clone)],
            check=True,
            capture_output=True,
        )
        _git(dev_clone, "config", "user.name", "Engineer")
        _git(dev_clone, "config", "user.email", "eng@forgecruise.local")
        branch_name = f"fc/{spec.id}-protected-manual-recovery"
        _git(dev_clone, "checkout", "-B", branch_name, f"origin/{branch_name}")
        (dev_clone / "app" / "prot_mod.py").write_text("OK = True\n", encoding="utf-8")
        _git(dev_clone, "add", "app/prot_mod.py")
        _git(dev_clone, "commit", "-m", "fix: set OK = True")
        manual_sha = _git(dev_clone, "rev-parse", "HEAD")
        _git(dev_clone, "push", "origin", branch_name)

        # Host B detects SHA_2, passes round 0, and pauses at AWAITING_PR_APPROVAL on main
        runs_b2 = engine_b.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(runs_b2) == 1
        assert runs_b2[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b2[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert runs_b2[0].head_sha == manual_sha

        # Human approves PR #1 -> persisted head_sha stays SHA_2, approval survives refresh & merges
        approved_pr = cluster.host_b.host.approve_pull_request(pr_number=1, approver="dennis")
        assert approved_pr.approved is True
        assert approved_pr.head_sha == manual_sha

        refreshed_pr = cluster.host_b.host.get_pull_request(branch_name=branch_name, pr_number=1)
        assert refreshed_pr is not None
        assert refreshed_pr.approved is True
        assert refreshed_pr.head_sha == manual_sha

        runs_b3 = engine_b.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(runs_b3) == 1
        assert runs_b3[0].phase == RunPhase.MERGED
        assert runs_b3[0].merge_sha is not None
    finally:
        cluster.close()


def test_checkout_existing_branch_prefers_origin_ref_when_sandbox_fetch_fails(
    tmp_path: Path,
) -> None:
    """When unauthenticated sandbox fetch fails, checkout_existing_branch still prefers origin."""
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["/usr/bin/git", "init", "--bare", "-b", "main", str(bare)],
        check=True,
        capture_output=True,
    )
    clone = tmp_path / "repo"
    subprocess.run(
        ["/usr/bin/git", "clone", str(bare), str(clone)],
        check=True,
        capture_output=True,
    )
    _git(clone, "config", "user.name", "Tester")
    _git(clone, "config", "user.email", "test@forgecruise.local")
    (clone / "app.txt").write_text("v0\n", encoding="utf-8")
    _git(clone, "add", "app.txt")
    _git(clone, "commit", "-m", "init")
    _git(clone, "push", "-u", "origin", "main")

    branch = "fc/FIX-001-remote-pref"
    _git(clone, "checkout", "-b", branch)
    (clone / "app.txt").write_text("v1-stale-local\n", encoding="utf-8")
    _git(clone, "add", "app.txt")
    _git(clone, "commit", "-m", "v1")
    sha1 = _git(clone, "rev-parse", "HEAD")
    _git(clone, "push", "-u", "origin", branch)

    # Create newer commit v2 on origin and fetch into refs/remotes/origin/<branch>
    # while leaving local refs/heads/<branch> at stale sha1
    peer = tmp_path / "peer"
    subprocess.run(
        ["/usr/bin/git", "clone", str(bare), str(peer)],
        check=True,
        capture_output=True,
    )
    _git(peer, "config", "user.name", "Peer")
    _git(peer, "config", "user.email", "peer@forgecruise.local")
    _git(peer, "checkout", "-B", branch, f"origin/{branch}")
    (peer / "app.txt").write_text("v2-fresh-origin\n", encoding="utf-8")
    _git(peer, "add", "app.txt")
    _git(peer, "commit", "-m", "v2")
    sha2 = _git(peer, "rev-parse", "HEAD")
    _git(peer, "push", "origin", branch)

    _git(clone, "checkout", "main")
    _git(clone, "fetch", "origin", branch)
    assert _git(clone, "rev-parse", f"refs/heads/{branch}") == sha1
    assert _git(clone, "rev-parse", f"refs/remotes/origin/{branch}") == sha2

    # Break origin URL so unauthenticated sandbox `git fetch origin` fails (private HTTPS)
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "nonexistent-origin.git"))

    sandbox = GitWorktreeSandbox(
        clone,
        protected_paths=["tests/"],
        worktrees_root=tmp_path / "worktrees",
    )
    wt, _base_sha = sandbox.checkout_existing_branch("FIX-001", branch, "main")
    try:
        assert sandbox.get_head_sha(wt) == sha2
        assert (wt / "app.txt").read_text(encoding="utf-8") == "v2-fresh-origin\n"
    finally:
        sandbox.cleanup_worktree(wt)


def test_same_host_dispatch_then_converge_under_handoff_mode_none(
    tmp_path: Path,
) -> None:
    """Under handoff_mode=none, same-host DISPATCH runs are picked up by converge and all."""
    repo = tmp_path / "solo-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Solo")
    _git(repo, "config", "user.email", "solo@forgecruise.local")
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_service.py").write_text(
        "from app.service import greet\n\n\n"
        "def test_greet() -> None:\n"
        "    assert greet('world') == 'hello world'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".forgecruise/state/\n__pycache__/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: seed solo repo")
    _git(repo, "branch", "feat/integration")

    active_lesson = Lesson(
        id="LES-001",
        title="Export marker cleanly",
        status=LessonStatus.ACTIVE,
        cue="Editing app/",
        guidance="Keep app/ modules clean.",
    )

    # Case 1: `pr_creation_mode=local_bot` -> `role=dispatch` followed by `role=converge`
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    store = RuntimeStore(tmp_path / "runtime-local.db")
    try:
        cfg_local = ProjectConfig(
            project_name="solo-app",
            default_branch="main",
            default_verify_cmd="pytest -q",
            worker_role=WorkerRole.ALL,
            handoff_mode=HandoffMode.NONE,
            pr_creation_mode=PrCreationMode.LOCAL_BOT,
            host_id="solo-host",
        )
        sandbox = GitWorktreeSandbox(
            repo,
            protected_paths=cfg_local.protected_paths,
            worktrees_root=tmp_path / "wt-local",
        )
        host = LocalGitAdapter(repo, store, push_branch=False)

        class TimedRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                assert [les.id for les in lessons] == ["LES-001"]
                (request.worktree_path / "app" / f"{request.spec.slug}.py").write_text(
                    "VALUE = 1\n", encoding="utf-8"
                )
                return CodingResult(
                    summary="wrote module",
                    duration_ms=250,
                    session_ref="solo-sess-1",
                )

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="clean review", findings=[], duration_ms=20)

        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg_local,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=TimedRunner(),
            host=host,
            lesson_provider=lambda _spec: [active_lesson],
            project_id="solo-app",
        )

        spec_local = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="local_bot_mod",
            title="Same-host local_bot dispatch then converge",
            target_branch="feat/integration",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec_local.id)

        dispatched = engine.tick(spec_id=spec_local.id, worker_role=WorkerRole.DISPATCH)
        assert len(dispatched) == 1
        assert dispatched[0].stage == RunStage.DISPATCH
        assert dispatched[0].phase == RunPhase.IN_REVIEW
        assert dispatched[0].finished_at is not None
        assert dispatched[0].pr_number == 1

        # Re-ticking Dispatch does not re-dispatch; Converge & All both see it as converge work
        assert engine.tick(spec_id=spec_local.id, worker_role=WorkerRole.DISPATCH) == []
        for role in (WorkerRole.CONVERGE, WorkerRole.ALL):
            pending = engine.inspect_pending_work(spec_id=spec_local.id, worker_role=role)
            assert len(pending) == 1
            assert pending[0]["action"] == "converge"
            assert pending[0]["pr_number"] == 1
            assert pending[0]["head_sha"] == dispatched[0].head_sha

        converged = engine.tick(spec_id=spec_local.id, worker_role=WorkerRole.CONVERGE)
        assert len(converged) == 1
        assert converged[0].stage == RunStage.CONVERGE
        assert converged[0].phase == RunPhase.MERGED
        assert converged[0].coding_ms == 250
        assert "LES-001" in converged[0].lessons_used
        assert converged[0].coding_session_ref == "solo-sess-1"
        assert spec_store.get_spec(spec_local.id).archived is True
        # Subsequent tick is idempotent
        assert engine.tick(spec_id=spec_local.id, worker_role=WorkerRole.CONVERGE) == []

        # Case 2: `pr_creation_mode=shared_bot` (no PR yet!) -> `role=dispatch` then `role=all`
        cfg_shared = cfg_local.model_copy(update={"pr_creation_mode": PrCreationMode.SHARED_BOT})
        engine_shared = WorkflowEngine(
            repo_root=repo,
            config=cfg_shared,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=TimedRunner(),
            host=host,
            lesson_provider=lambda _spec: [active_lesson],
            project_id="solo-app",
        )
        spec_shared = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="shared_bot_mod",
            title="Same-host shared_bot dispatch then all",
            target_branch="feat/integration",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec_shared.id)

        dispatched_shared = engine_shared.tick(
            spec_id=spec_shared.id, worker_role=WorkerRole.DISPATCH
        )
        assert len(dispatched_shared) == 1
        assert dispatched_shared[0].stage == RunStage.DISPATCH
        assert dispatched_shared[0].phase == RunPhase.IN_REVIEW
        assert dispatched_shared[0].finished_at is not None
        assert dispatched_shared[0].pr_number is None

        pending_all = engine_shared.inspect_pending_work(
            spec_id=spec_shared.id, worker_role=WorkerRole.ALL
        )
        assert len(pending_all) == 1
        assert pending_all[0]["action"] == "converge"
        assert pending_all[0]["pr_number"] is None
        assert pending_all[0]["head_sha"] == dispatched_shared[0].head_sha

        converged_all = engine_shared.tick(spec_id=spec_shared.id, worker_role=WorkerRole.ALL)
        assert len(converged_all) == 1
        assert converged_all[0].stage == RunStage.CONVERGE
        assert converged_all[0].phase == RunPhase.MERGED
        assert converged_all[0].pr_number == 2
        assert converged_all[0].coding_ms == 250
        assert "LES-001" in converged_all[0].lessons_used
        assert spec_store.get_spec(spec_shared.id).archived is True
    finally:
        store.close()


def test_shared_host_full_claims_converging_and_crash_recovery_updates_fc_state(
    tmp_path: Path,
) -> None:
    """Shared-host `execute_spec` holds `CONVERGING` in `fc/state` and recovery clears/updates."""
    cluster = _create_hybrid_cluster(tmp_path)
    try:
        # 1. Shared-host `worker_role=all` + `handoff_mode=git_state` with distinct converge runner
        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="shared-converging-lock",
            title="Verify fc/state holds CONVERGING during shared-host Stage 2",
            target_branch="feat/integration",
            base_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.push_spec_changes_from_a("spec: add shared-converging-lock")

        observed_states: list[HandoffState | None] = []

        class DispatchRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                (request.worktree_path / "app" / "shared_lock.py").write_text(
                    "LOCKED = True\n", encoding="utf-8"
                )
                return CodingResult(summary="wrote shared_lock", duration_ms=40)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="dispatch review clean", findings=[])

        class InspectingConvergeRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = request, lessons
                return CodingResult(summary="unused", duration_ms=10)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                env = cluster.host_a.channel.get_envelope("demo-app", spec.id)
                observed_states.append(env.state if env is not None else None)
                return ReviewResult(summary="converge review clean", findings=[])

        cluster.host_a.config = cluster.host_a.config.model_copy(
            update={"worker_role": WorkerRole.ALL}
        )
        engine_all = cluster.host_a.build_engine(
            runner=DispatchRunner(),
            converge_runner=InspectingConvergeRunner(),
        )
        runs = engine_all.tick(spec_id=spec.id, worker_role=WorkerRole.ALL)
        assert len(runs) == 1
        assert runs[0].phase == RunPhase.MERGED
        assert observed_states == [HandoffState.CONVERGING]

        # 2. Pre-PR CODING crash clears stale fc/state claim so Spec can re-dispatch immediately
        spec_pre = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="pre-pr-crash",
            title="Clear fc/state claim on pre-PR crash",
            target_branch="feat/integration",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec_pre.id)
        cluster.push_spec_changes_from_a("spec: add pre-pr-crash")
        cluster.host_a.channel.claim_spec(
            HandoffEnvelope(
                project_id="demo-app",
                spec_id=spec_pre.id,
                spec_sha=compute_spec_sha(spec_pre),
                executor_host="laptop-a",
                stage=HandoffStage.DISPATCH,
                state=HandoffState.RUNNING,
                branch_name=f"fc/{spec_pre.id}-pre-pr-crash",
            )
        )
        cluster.host_a.store.create_run(
            RunRecord(
                id=cluster.host_a.store.next_run_id(),
                spec_id=spec_pre.id,
                phase=RunPhase.CODING,
                branch_name=f"fc/{spec_pre.id}-pre-pr-crash",
                target_branch="feat/integration",
                stage=RunStage.DISPATCH,
                executor_host="laptop-a",
            )
        )
        recovered_pre = engine_all.reconcile_interrupted_runs()
        assert any(r.spec_id == spec_pre.id and r.phase == RunPhase.ABORTED for r in recovered_pre)
        assert cluster.host_a.channel.get_envelope("demo-app", spec_pre.id) is None

        # 3. Mid-flight Converge crash publishes NEEDS_HUMAN in fc/state
        spec_mid = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="mid-flight-crash",
            title="Publish NEEDS_HUMAN in fc/state on mid-flight crash",
            target_branch="feat/integration",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec_mid.id)
        cluster.push_spec_changes_from_a("spec: add mid-flight-crash")
        cluster.host_a.channel.claim_spec(
            HandoffEnvelope(
                project_id="demo-app",
                spec_id=spec_mid.id,
                spec_sha=compute_spec_sha(spec_mid),
                executor_host="laptop-a",
                stage=HandoffStage.CONVERGE,
                state=HandoffState.CONVERGING,
                branch_name=f"fc/{spec_mid.id}-mid-flight-crash",
                pr_number=99,
            )
        )
        cluster.host_a.store.create_run(
            RunRecord(
                id=cluster.host_a.store.next_run_id(),
                spec_id=spec_mid.id,
                phase=RunPhase.VERIFYING,
                branch_name=f"fc/{spec_mid.id}-mid-flight-crash",
                target_branch="feat/integration",
                pr_number=99,
                stage=RunStage.CONVERGE,
                executor_host="laptop-a",
            )
        )
        recovered_mid = engine_all.reconcile_interrupted_runs()
        assert any(
            r.spec_id == spec_mid.id and r.phase == RunPhase.NEEDS_HUMAN for r in recovered_mid
        )
        mid_env = cluster.host_a.channel.get_envelope("demo-app", spec_mid.id)
        assert mid_env is not None
        assert mid_env.state == HandoffState.NEEDS_HUMAN
        assert mid_env.gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    finally:
        cluster.close()


def test_snapshot_worktree_state_catches_binary_and_unicode_untracked_mutations(
    tmp_path: Path,
) -> None:
    """`snapshot_worktree_state` detects binary tracked changes and non-ASCII untracked files."""
    repo = tmp_path / "bin-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "test@forgecruise.local")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
    _git(repo, "add", "blob.bin")
    _git(repo, "commit", "-m", "init binary")

    sandbox = GitWorktreeSandbox(repo, protected_paths=["tests/"], worktrees_root=tmp_path / "wt")

    # Mutate tracked binary file once, snapshot, then mutate its bytes again
    (repo / "blob.bin").write_bytes(b"\x00\x01\xff\x03")
    snap_bin_1 = sandbox.snapshot_worktree_state(repo)
    (repo / "blob.bin").write_bytes(b"\x00\x01\xfe\x03")
    snap_bin_2 = sandbox.snapshot_worktree_state(repo)
    assert snap_bin_1 != snap_bin_2

    # Non-ASCII untracked filename (which git C-quotes without `-z`)
    unicode_file = repo / "笔记.txt"
    unicode_file.write_text("v1\n", encoding="utf-8")
    snap_uni_1 = sandbox.snapshot_worktree_state(repo)
    unicode_file.write_text("v2\n", encoding="utf-8")
    snap_uni_2 = sandbox.snapshot_worktree_state(repo)
    assert snap_uni_1 != snap_uni_2
    diff_text = sandbox.get_diff(repo, _git(repo, "rev-parse", "HEAD"))
    assert "v2" in diff_text


def test_converge_stale_head_mismatch_and_dirty_host_a_no_redispatch(tmp_path: Path) -> None:
    """Converge pauses on stale checked-out HEAD; dirty Host A never re-dispatches merged Specs."""
    cluster = _create_hybrid_cluster(tmp_path)
    try:
        # 1. Host A dispatches & Host B merges into unprotected integration branch
        spec = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="no-redispatch-dirty",
            title="Avoid re-dispatch after merge when Host A specs repo is dirty",
            target_branch="feat/integration",
            base_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec.id)
        cluster.push_spec_changes_from_a("spec: add no-redispatch-dirty")

        class SimpleRunner:
            def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
                _ = lessons
                (request.worktree_path / "app" / "no_redispatch.py").write_text(
                    "DONE = True\n", encoding="utf-8"
                )
                return CodingResult(summary="done", duration_ms=20)

            def run_review(self, request: ReviewRequest) -> ReviewResult:
                _ = request
                return ReviewResult(summary="clean", findings=[])

        engine_a = cluster.host_a.build_engine(runner=SimpleRunner())
        dispatched = engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH)
        assert len(dispatched) == 1
        assert dispatched[0].pr_number == 1

        cluster.host_b.sync_all()
        engine_b = cluster.host_b.build_engine(runner=SimpleRunner())
        merged = engine_b.tick(spec_id=spec.id, worker_role=WorkerRole.CONVERGE)
        assert len(merged) == 1
        assert merged[0].phase == RunPhase.MERGED

        # Host A has uncommitted dirty edits in its specs repo -> sync_specs_branch skips
        # while fc/state pull clears the envelope; Host A must NOT re-dispatch the merged Spec!
        (cluster.host_a.specs_repo / "scratch.tmp").write_text("dirty\n", encoding="utf-8")
        cluster.host_a.channel.pull()
        assert cluster.host_a.channel.get_envelope("demo-app", spec.id) is None
        assert engine_a.tick(spec_id=spec.id, worker_role=WorkerRole.DISPATCH) == []

        # 2. Converge pauses cleanly if checked-out HEAD does not match PR head_sha
        (cluster.host_a.specs_repo / "scratch.tmp").unlink()
        cluster.host_a.sync_all()
        spec2 = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="stale-head-guard",
            title="Pause converge if checked-out branch lags PR head_sha",
            target_branch="feat/integration",
            base_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec2.id)
        cluster.push_spec_changes_from_a("spec: add stale-head-guard")

        d2 = engine_a.tick(spec_id=spec2.id, worker_role=WorkerRole.DISPATCH)
        assert len(d2) == 1
        stale_sha = d2[0].head_sha
        assert stale_sha is not None

        cluster.host_b.sync_all()
        # Simulate PR reporting a newer un-fetched head_sha while Host B only has stale_sha
        pr2 = cluster.host_b.host.get_pull_request(
            branch_name=d2[0].branch_name, pr_number=d2[0].pr_number
        )
        assert pr2 is not None
        newer_pr = pr2.model_copy(update={"head_sha": "f" * 40})
        paused = engine_b.converge_spec(
            cluster.host_b.spec_store.get_spec(spec2.id),
            handoff=cluster.host_b.channel.get_envelope("demo-app", spec2.id),
            pr=newer_pr,
            worker_role=WorkerRole.CONVERGE,
        )
        assert paused.phase == RunPhase.NEEDS_HUMAN
        assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "stale commit" in paused.status_reason

        # 3. approve_pr() must refuse to merge if an unverified commit was pushed after verification
        spec3 = cluster.host_a.spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="approve-head-guard",
            title="Refuse approve_pr merge when unverified commit arrives on PR branch",
            target_branch="main",
            allowed_paths=["app/"],
        )
        cluster.host_a.spec_store.mark_ready(spec3.id)
        cluster.push_spec_changes_from_a("spec: add approve-head-guard")

        d3 = engine_a.tick(spec_id=spec3.id, worker_role=WorkerRole.DISPATCH)
        assert len(d3) == 1
        cluster.host_b.sync_all()
        awaiting = engine_b.tick(spec_id=spec3.id, worker_role=WorkerRole.CONVERGE)
        assert len(awaiting) == 1
        assert awaiting[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        verified_sha = awaiting[0].head_sha

        # Push an unreviewed commit to the PR branch before calling approve_pr()
        dev_clone = tmp_path / "dev-sneak"
        subprocess.run(
            ["/usr/bin/git", "clone", str(cluster.target_bare), str(dev_clone)],
            check=True,
            capture_output=True,
        )
        _git(dev_clone, "config", "user.name", "Engineer")
        _git(dev_clone, "config", "user.email", "eng@forgecruise.local")
        _git(dev_clone, "checkout", "-B", d3[0].branch_name, f"origin/{d3[0].branch_name}")
        (dev_clone / "app" / "sneak.py").write_text("UNREVIEWED = True\n", encoding="utf-8")
        _git(dev_clone, "add", "app/sneak.py")
        _git(dev_clone, "commit", "-m", "chore: unreviewed push")
        _git(dev_clone, "push", "origin", d3[0].branch_name)

        res_approve = engine_b.approve_pr(spec3.id, approver="dennis")
        assert res_approve.phase == RunPhase.NEEDS_HUMAN
        assert res_approve.head_sha == verified_sha
        assert res_approve.pr_approved is False
        assert res_approve.merge_sha is None
        pr3_after = cluster.host_b.host.get_pull_request(
            branch_name=d3[0].branch_name, pr_number=d3[0].pr_number
        )
        assert pr3_after is not None
        assert pr3_after.approved is False
    finally:
        cluster.close()
