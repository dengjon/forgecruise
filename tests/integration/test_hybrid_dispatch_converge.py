"""End-to-end two-host hybrid Dispatch/Converge integration tests over bare Git repos."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    HandoffMode,
    PrCreationMode,
    ProjectConfig,
    RunnerKind,
    WorkerRole,
    save_config,
)
from forgecruise.engine import WorkflowEngine, _remote_git_env
from forgecruise.handoff import ClaimConflictError, ControlPlaneSyncer, GitStateChannel
from forgecruise.models import (
    CheckStatus,
    DispatchMode,
    FindingSeverity,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    parse_pr_metadata_comment,
)
from forgecruise.runners.mock import MockFindingSpec, MockRunner, MockScenario
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


@dataclass
class _SharedPRRecord:
    number: int
    url: str
    branch_name: str
    target_branch: str
    head_sha: str
    body: str
    state: PullRequestState = PullRequestState.OPEN
    approved: bool = False
    checks_status: CheckStatus = CheckStatus.PASSED
    checks_summary: str = "checks passed"
    mergeable: bool = True
    comments: list[str] = field(default_factory=list)


class _SharedRemoteGitHost:
    """In-memory cross-host GitHub/GitLab/Bitbucket PR service backed by a bare Git remote."""

    def __init__(self, bare_repo: Path) -> None:
        self.bare_repo = bare_repo
        self._next_number = 1
        self._prs: dict[int, _SharedPRRecord] = {}
        self.statuses: list[tuple[str, str, str, str]] = []
        self.ensure_pr_calls: list[tuple[str, bool]] = []

    def bind(self, local_clone: Path) -> _BoundSharedHost:
        return _BoundSharedHost(self, local_clone)

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        base_sha = _git(self.bare_repo, "rev-parse", f"refs/heads/{base_branch}")
        _git(self.bare_repo, "update-ref", f"refs/heads/{branch_name}", base_sha)
        return base_sha

    def _to_info(self, rec: _SharedPRRecord) -> PullRequestInfo:
        head_sha = rec.head_sha
        if rec.state == PullRequestState.OPEN:
            probe = subprocess.run(
                [
                    "/usr/bin/git",
                    "-c",
                    "core.hooksPath=/dev/null",
                    "rev-parse",
                    "--verify",
                    f"refs/heads/{rec.branch_name}",
                ],
                cwd=self.bare_repo,
                capture_output=True,
                text=True,
                check=False,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                head_sha = probe.stdout.strip()
                rec.head_sha = head_sha
        return PullRequestInfo(
            number=rec.number,
            url=rec.url,
            branch_name=rec.branch_name,
            target_branch=rec.target_branch,
            head_sha=head_sha,
            state=rec.state,
            approved=rec.approved,
            checks_status=rec.checks_status,
            checks_summary=rec.checks_summary,
            mergeable=rec.mergeable,
        )

    def ensure_pull_request(
        self,
        *,
        local_clone: Path,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
    ) -> PullRequestInfo:
        self.ensure_pr_calls.append((branch_name, force_push))
        args = ["push"]
        if force_push:
            args.append("--force")
        args.extend(["origin", f"{head_sha}:refs/heads/{branch_name}"])
        _git(local_clone, *args)

        for rec in self._prs.values():
            if rec.branch_name == branch_name and rec.state == PullRequestState.OPEN:
                rec.head_sha = head_sha
                rec.body = body
                return self._to_info(rec)

        number = self._next_number
        self._next_number += 1
        rec = _SharedPRRecord(
            number=number,
            url=f"https://git.example.test/org/repo/pull/{number}",
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            body=body,
        )
        self._prs[number] = rec
        return self._to_info(rec)

    def get_pull_request(
        self,
        *,
        branch_name: str | None = None,
        pr_number: int | None = None,
    ) -> PullRequestInfo | None:
        if pr_number is not None:
            rec = self._prs.get(pr_number)
            return self._to_info(rec) if rec is not None else None
        if branch_name is not None:
            for rec in sorted(self._prs.values(), key=lambda r: r.number, reverse=True):
                if rec.branch_name == branch_name:
                    return self._to_info(rec)
        return None

    def list_open_pull_requests(self, *, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        return [
            self._to_info(rec)
            for rec in sorted(self._prs.values(), key=lambda r: r.number)
            if rec.state == PullRequestState.OPEN and rec.branch_name.startswith(branch_prefix)
        ]

    def post_comment(self, *, pr_number: int, body: str) -> None:
        self._prs[pr_number].comments.append(body)

    def set_commit_status(
        self,
        *,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        self.statuses.append((sha, state, context, description))

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        rec = self._prs[pr_number]
        rec.approved = True
        return self._to_info(rec)

    def merge_pull_request(
        self,
        *,
        local_clone: Path,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
    ) -> str:
        rec = self._prs[pr_number]
        _git(local_clone, "fetch", "origin", "--prune")
        _git(local_clone, "checkout", "-B", target_branch, f"origin/{target_branch}")
        if merge_strategy == MergeStrategy.SQUASH:
            _git(local_clone, "merge", "--squash", f"origin/{rec.branch_name}")
            _git(
                local_clone,
                "-c",
                "user.name=ForgeCruise Bot",
                "-c",
                "user.email=bot@forgecruise.local",
                "commit",
                "-m",
                commit_title,
            )
        else:
            _git(
                local_clone,
                "-c",
                "user.name=ForgeCruise Bot",
                "-c",
                "user.email=bot@forgecruise.local",
                "merge",
                "--no-ff",
                "-m",
                commit_title,
                f"origin/{rec.branch_name}",
            )
        merge_sha = _git(local_clone, "rev-parse", "HEAD")
        _git(local_clone, "push", "origin", f"{target_branch}:refs/heads/{target_branch}")
        rec.state = PullRequestState.MERGED
        return merge_sha


class _BoundSharedHost:
    def __init__(self, hub: _SharedRemoteGitHost, local_clone: Path) -> None:
        self.hub = hub
        self.local_clone = local_clone

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        return self.hub.ensure_branch(branch_name=branch_name, base_branch=base_branch)

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
    ) -> PullRequestInfo:
        return self.hub.ensure_pull_request(
            local_clone=self.local_clone,
            spec=spec,
            branch_name=branch_name,
            target_branch=target_branch,
            head_sha=head_sha,
            body=body,
            force_push=force_push,
        )

    def get_pull_request(
        self,
        *,
        branch_name: str | None = None,
        pr_number: int | None = None,
    ) -> PullRequestInfo | None:
        return self.hub.get_pull_request(branch_name=branch_name, pr_number=pr_number)

    def list_open_pull_requests(self, *, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        return self.hub.list_open_pull_requests(branch_prefix=branch_prefix)

    def post_comment(self, *, pr_number: int, body: str) -> None:
        self.hub.post_comment(pr_number=pr_number, body=body)

    def set_commit_status(
        self,
        *,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        self.hub.set_commit_status(
            sha=sha,
            state=state,
            context=context,
            description=description,
            target_url=target_url,
        )

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        return self.hub.approve_pull_request(pr_number=pr_number, approver=approver)

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
    ) -> str:
        return self.hub.merge_pull_request(
            local_clone=self.local_clone,
            pr_number=pr_number,
            target_branch=target_branch,
            commit_title=commit_title,
            merge_strategy=merge_strategy,
        )


def _init_two_host_repos(tmp_path: Path) -> dict[str, Path]:
    """Create shared bare Spec repo + bare Target repo and independent Host A / Host B clones."""
    spec_bare = tmp_path / "spec-bare.git"
    target_bare = tmp_path / "target-bare.git"
    spec_bare.mkdir()
    target_bare.mkdir()
    _git(spec_bare, "init", "--bare", "-b", "main")
    _git(target_bare, "init", "--bare", "-b", "main")

    # Seed target repo
    seed_target = tmp_path / "seed-target"
    seed_target.mkdir()
    _git(seed_target, "init", "-b", "main")
    _git(seed_target, "config", "user.name", "Seed")
    _git(seed_target, "config", "user.email", "seed@example.test")
    (seed_target / "app").mkdir()
    (seed_target / "app" / "__init__.py").write_text("", encoding="utf-8")
    (seed_target / "app" / "core.py").write_text("VERSION = 1\n", encoding="utf-8")
    (seed_target / "tests").mkdir()
    (seed_target / "tests" / "test_core.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _git(seed_target, "add", ".")
    _git(seed_target, "commit", "-m", "chore: initial target repo")
    _git(seed_target, "remote", "add", "origin", str(target_bare))
    _git(seed_target, "push", "-u", "origin", "main")

    # Seed spec control-plane repo
    seed_spec = tmp_path / "seed-spec"
    seed_spec.mkdir()
    _git(seed_spec, "init", "-b", "main")
    _git(seed_spec, "config", "user.name", "Seed")
    _git(seed_spec, "config", "user.email", "seed@example.test")
    (seed_spec / "specs" / "active").mkdir(parents=True)
    (seed_spec / "specs" / "archive").mkdir(parents=True)
    (seed_spec / "specs" / "lessons").mkdir(parents=True)
    (seed_spec / "README.md").write_text("# Control Plane Specs\n", encoding="utf-8")
    _git(seed_spec, "add", ".")
    _git(seed_spec, "commit", "-m", "chore: init spec control plane")
    _git(seed_spec, "remote", "add", "origin", str(spec_bare))
    _git(seed_spec, "push", "-u", "origin", "main")

    paths: dict[str, Path] = {
        "spec_bare": spec_bare,
        "target_bare": target_bare,
    }
    for label in ("host_a", "host_b"):
        spec_clone = tmp_path / f"{label}-spec"
        target_clone = tmp_path / f"{label}-target"
        _git(tmp_path, "clone", str(spec_bare), str(spec_clone))
        _git(tmp_path, "clone", str(target_bare), str(target_clone))
        for clone in (spec_clone, target_clone):
            _git(clone, "config", "user.name", f"Engineer {label}")
            _git(clone, "config", "user.email", f"{label}@example.test")
        paths[f"{label}_spec"] = spec_clone
        paths[f"{label}_target"] = target_clone

    return paths


def _make_host_engine(
    *,
    spec_clone: Path,
    target_clone: Path,
    db_path: Path,
    worktrees_dir: Path,
    host_hub: _SharedRemoteGitHost,
    host_id: str,
    worker_role: WorkerRole,
    runner: MockRunner,
    converge_runner: MockRunner | None = None,
    pr_creation_mode: PrCreationMode = PrCreationMode.LOCAL_BOT,
    dispatch_verify_cmd: str | None = None,
    converge_verify_cmd: str | None = None,
    max_dispatch_autofix_rounds: int = 2,
    max_autofix_rounds: int = 2,
    owner_filter: str | None = None,
    lessons: list[Lesson] | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, RuntimeStore, GitStateChannel]:
    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        protected_branches=["main"],
        protected_paths=["tests/"],
        runner=RunnerKind.MOCK,
        worker_role=worker_role,
        handoff_mode=HandoffMode.GIT_STATE,
        handoff_branch="fc/state",
        pr_creation_mode=pr_creation_mode,
        host_id=host_id,
        dispatch_verify_cmd=dispatch_verify_cmd,
        converge_verify_cmd=converge_verify_cmd,
        max_dispatch_autofix_rounds=max_dispatch_autofix_rounds,
        max_autofix_rounds=max_autofix_rounds,
        owner_filter=owner_filter,
        default_verify_cmd="python3 -c 'import sys; sys.exit(0)'",
    )
    save_config(target_clone, cfg)
    spec_store = FilesystemSpecStore(spec_clone / "specs", repo_root=spec_clone)
    store = RuntimeStore(db_path)
    sandbox = GitWorktreeSandbox(
        target_clone,
        protected_paths=cfg.protected_paths,
        worktrees_root=worktrees_dir,
    )
    channel = GitStateChannel(
        spec_clone,
        handoff_branch="fc/state",
        worktree_path=spec_clone / ".forgecruise" / "state" / "handoff-wt",
        single_repo=False,
    )
    syncer = ControlPlaneSyncer(spec_clone, specs_root=spec_clone / "specs")
    engine = WorkflowEngine(
        repo_root=target_clone,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner,
        converge_runner=converge_runner,
        host=host_hub.bind(target_clone),
        lesson_provider=(lambda _spec: list(lessons)) if lessons else None,
        handoff_channel=channel,
        control_plane_syncer=syncer,
        project_id="demo",
    )
    return engine, spec_store, store, channel


def _commit_and_push_specs(spec_clone: Path, message: str = "feat: add spec") -> None:
    _git(spec_clone, "add", "specs")
    _git(spec_clone, "commit", "-m", message)
    _git(spec_clone, "push", "origin", "main")


def test_two_host_hybrid_dispatch_inner_loop_handoff_and_converge_merge(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    active_lesson = Lesson(
        id="LES-001",
        title="Always validate input",
        status=LessonStatus.ACTIVE,
        cue="core helper",
        guidance="Validate inputs explicitly.",
    )

    host_a_runner = MockRunner(
        {
            "FEAT-001": MockScenario(
                initial_files={"app/feature.py": "def value() -> int:\n    return 0\n"},
                autofix_files_by_round={
                    1: {"app/feature.py": "def value() -> int:\n    return 1\n"}
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/feature.py",
                            line=2,
                            title="Return value must be non-zero",
                            detail="Return 1 instead of 0.",
                        )
                    ],
                    1: [],
                },
            )
        }
    )
    host_b_runner = MockRunner(
        {
            "FEAT-001": MockScenario(
                autofix_files_by_round={
                    1: {"app/feature.py": "def value() -> int:\n    return 42\n"}
                },
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            file_path="app/feature.py",
                            line=2,
                            title="Authoritative review expects answer 42",
                            detail="Update value() to return 42.",
                        )
                    ],
                    1: [],
                },
            )
        }
    )

    engine_a, spec_store_a, store_a, channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "host_a.db",
        worktrees_dir=tmp_path / "wt_a",
        host_hub=hub,
        host_id="laptop-alice",
        worker_role=WorkerRole.DISPATCH,
        runner=host_a_runner,
        dispatch_verify_cmd="python3 -c 'import app.feature; assert app.feature.value() == 1'",
        lessons=[active_lesson],
    )
    engine_b, spec_store_b, store_b, channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "host_b.db",
        worktrees_dir=tmp_path / "wt_b",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=host_b_runner,
        converge_runner=host_b_runner,
        converge_verify_cmd="python3 -c 'import app.feature; assert app.feature.value() == 42'",
    )

    try:
        spec = spec_store_a.create_spec(
            kind=SpecKind.FEAT,
            slug="hybrid-collab",
            title="Hybrid two-host feature delivery",
            target_branch="main",
            allowed_paths=["app/"],
            owner="alice",
        )
        spec_store_a.approve_spec(spec.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add FEAT-001")

        # 1. Host A runs Dispatch inner loop (code -> review -> autofix -> verify -> Bot PR)
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        run_a = runs_a[0]
        assert run_a.stage == RunStage.DISPATCH
        assert run_a.phase == RunPhase.IN_REVIEW
        assert run_a.autofix_round == 1
        assert run_a.pr_number == 1
        assert run_a.executor_host == "laptop-alice"
        assert run_a.lessons_used == ["LES-001"]
        assert len(host_a_runner.review_calls) == 2

        # Verify PR description carries parseable PullRequestMetadata comment
        pr_record = hub._prs[1]
        parsed_meta = parse_pr_metadata_comment(pr_record.body)
        assert parsed_meta is not None
        assert parsed_meta.spec_id == spec.id
        assert parsed_meta.dispatch_host == "laptop-alice"
        assert parsed_meta.dispatch_rounds == 1
        assert parsed_meta.lessons_used == ["LES-001"]

        # Verify fc/state published ready_for_converge
        handoff_env = channel_b.get_envelope("demo", spec.id, pull_first=True)
        assert handoff_env is not None
        assert handoff_env.stage == HandoffStage.HANDOFF
        assert handoff_env.state == HandoffState.READY_FOR_CONVERGE
        assert handoff_env.pr_number == 1
        assert handoff_env.executor_host == "laptop-alice"

        # 2. Host B runs Converge outer loop (review -> autofix -> verify -> Gate #4 approval)
        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        run_b = runs_b[0]
        assert run_b.stage == RunStage.CONVERGE
        assert run_b.phase == RunPhase.NEEDS_HUMAN
        assert run_b.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert run_b.autofix_round == 1
        assert run_b.lessons_used == ["LES-001"]
        assert len(host_b_runner.review_calls) == 2
        detail_b = store_b.get_run_detail(run_b.id)
        assert detail_b is not None
        assert StepKind.AUTOFIX in [step.kind for step in detail_b.steps]

        # 3. Human approves PR on `main` -> Host B merges, archives Spec, and clears fc/state
        merged = engine_b.approve_pr(spec.id, approver="bob")
        assert merged.phase == RunPhase.MERGED
        assert merged.merge_sha is not None
        assert spec_store_b.get_spec(spec.id).archived is True
        assert channel_b.get_envelope("demo", spec.id, pull_first=True) is None

        # Verify archive commit propagated back to Host A via Spec bare repo
        engine_a.sync_control_plane()
        assert spec_store_a.get_spec(spec.id).archived is True
        assert spec_store_a.get_spec(spec.id).status == SpecStatus.MERGED
    finally:
        store_a.close()
        store_b.close()


def test_host_a_dispatch_failures_share_via_fc_state_without_illegal_commits_or_prs(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    runner_a = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"tests/test_core.py": "# unauthorized edit\n"},
            ),
            "FIX-002": MockScenario(
                initial_files={"app/broken.py": "X = 0\n"},
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/broken.py",
                            line=1,
                            title="Persistent blocker",
                            detail="Still broken.",
                        )
                    ],
                },
            ),
        }
    )

    engine_a, spec_store_a, store_a, channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "fail_a.db",
        worktrees_dir=tmp_path / "fail_wt_a",
        host_hub=hub,
        host_id="laptop-alice",
        worker_role=WorkerRole.DISPATCH,
        runner=runner_a,
        max_dispatch_autofix_rounds=0,
    )
    _engine_b, _spec_store_b, store_b, channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "fail_b.db",
        worktrees_dir=tmp_path / "fail_wt_b",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=MockRunner(),
    )

    try:
        spec_path = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="illegal-path",
            title="Touch unauthorized protected file",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store_a.mark_ready(spec_path.id)

        spec_cb = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="inner-breaker",
            title="Trip inner dispatch circuit breaker",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store_a.mark_ready(spec_cb.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add failing specs")

        runs = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs) == 2

        by_spec = {run.spec_id: run for run in runs}
        assert by_spec[spec_path.id].phase == RunPhase.NEEDS_HUMAN
        assert by_spec[spec_path.id].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert by_spec[spec_path.id].pr_number is None

        assert by_spec[spec_cb.id].phase == RunPhase.NEEDS_HUMAN
        assert by_spec[spec_cb.id].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert by_spec[spec_cb.id].pr_number is None

        # Zero PRs created and zero feature branches pushed to bare Target repo
        assert hub.list_open_pull_requests() == []
        remote_heads = _git(repos["target_bare"], "for-each-ref", "--format=%(refname:short)")
        assert remote_heads.splitlines() == ["main"]

        # Host B observes both Dispatch failure envelopes via fc/state
        env_path = channel_b.get_envelope("demo", spec_path.id, pull_first=True)
        assert env_path is not None
        assert env_path.stage == HandoffStage.DISPATCH
        assert env_path.state == HandoffState.NEEDS_HUMAN
        assert env_path.gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
        assert env_path.executor_host == "laptop-alice"
        assert env_path.pr_number is None
        assert "tests/test_core.py" in env_path.reason

        env_cb = channel_b.get_envelope("demo", spec_cb.id, pull_first=False)
        assert env_cb is not None
        assert env_cb.stage == HandoffStage.DISPATCH
        assert env_cb.state == HandoffState.NEEDS_HUMAN
        assert env_cb.gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Persistent blocker" in env_cb.error_excerpt
    finally:
        store_a.close()
        store_b.close()


def test_converge_resumes_idempotently_after_manual_developer_push(tmp_path: Path) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    # Make target branch unprotected so Converge auto-merges once green
    _git(repos["host_a_target"], "checkout", "-b", "feat/manual-resume")
    _git(repos["host_a_target"], "push", "origin", "feat/manual-resume")
    _git(repos["host_b_target"], "fetch", "origin")

    runner_a = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/calc.py": "RESULT = 'bad'\n"},
            )
        }
    )
    runner_b = MockRunner()

    engine_a, spec_store_a, store_a, channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "res_a.db",
        worktrees_dir=tmp_path / "res_wt_a",
        host_hub=hub,
        host_id="laptop-alice",
        worker_role=WorkerRole.DISPATCH,
        runner=runner_a,
    )
    engine_b, spec_store_b, store_b, _channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "res_b.db",
        worktrees_dir=tmp_path / "res_wt_b",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=runner_b,
        converge_runner=runner_b,
        converge_verify_cmd="python3 -c \"import app.calc; assert app.calc.RESULT == 'good'\"",
        max_autofix_rounds=0,
    )

    try:
        spec = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="manual-push-fix",
            title="Resume converge after manual developer push",
            target_branch="feat/manual-resume",
            allowed_paths=["app/"],
        )
        spec_store_a.mark_ready(spec.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add manual push spec")

        # 1. Host A dispatches & hands off PR #1
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1
        assert runs_a[0].pr_number == 1

        # 2. Host B trips Converge circuit breaker because RESULT != 'good'
        runs_b1 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b1) == 1
        assert runs_b1[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        old_head = runs_b1[0].head_sha
        assert old_head is not None

        # Without a new push, Host B stays idempotently idle
        assert engine_b.tick(worker_role=WorkerRole.CONVERGE) == []

        # 3. Engineer pushes a manual fix commit to fc/FIX-001-... on origin
        branch_name = runs_b1[0].branch_name
        _git(repos["host_a_target"], "fetch", "origin", branch_name)
        _git(repos["host_a_target"], "checkout", "-B", branch_name, f"origin/{branch_name}")
        (repos["host_a_target"] / "app" / "calc.py").write_text(
            "RESULT = 'good'\n", encoding="utf-8"
        )
        _git(repos["host_a_target"], "add", "app/calc.py")
        _git(repos["host_a_target"], "commit", "-m", "fix: manual engineer fix")
        _git(repos["host_a_target"], "push", "origin", f"{branch_name}:refs/heads/{branch_name}")
        new_head = _git(repos["host_a_target"], "rev-parse", "HEAD")
        assert new_head != old_head

        # 4. Host B detects advanced head_sha and resumes Converge cleanly without re-dispatching
        runs_b2 = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b2) == 1
        assert runs_b2[0].stage == RunStage.CONVERGE
        assert runs_b2[0].phase == RunPhase.MERGED
        assert runs_b2[0].head_sha == new_head
        assert len(runner_a.coding_calls) == 1  # Dispatch was NOT restarted
        assert spec_store_b.get_spec(spec.id).archived is True
    finally:
        store_a.close()
        store_b.close()


def test_shared_bot_pr_creation_spec_sha_drift_and_owner_dispatch_mode_routing(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    _git(repos["host_a_target"], "checkout", "-b", "feat/routing-test")
    _git(repos["host_a_target"], "push", "origin", "feat/routing-test")
    _git(repos["host_b_target"], "fetch", "origin")

    engine_a, spec_store_a, store_a, channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "rt_a.db",
        worktrees_dir=tmp_path / "rt_wt_a",
        host_hub=hub,
        host_id="laptop-alice",
        worker_role=WorkerRole.DISPATCH,
        runner=MockRunner(),
        pr_creation_mode=PrCreationMode.SHARED_BOT,
        owner_filter="alice",
    )
    engine_b, spec_store_b, store_b, _channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "rt_b.db",
        worktrees_dir=tmp_path / "rt_wt_b",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=MockRunner(),
        pr_creation_mode=PrCreationMode.SHARED_BOT,
    )

    try:
        # Bob's spec and shared-only spec must be skipped by Alice's local dispatch node
        spec_bob = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="bobs-task",
            title="Owned by Bob",
            target_branch="feat/routing-test",
            allowed_paths=["app/"],
            owner="bob",
        )
        spec_store_a.mark_ready(spec_bob.id)

        spec_shared = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="shared-only",
            title="Shared host only dispatch",
            target_branch="feat/routing-test",
            allowed_paths=["app/"],
            owner="alice",
            dispatch_mode=DispatchMode.SHARED,
        )
        spec_store_a.mark_ready(spec_shared.id)

        spec_alice = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="alice-shared-bot",
            title="Alice local dispatch with shared_bot PR",
            target_branch="feat/routing-test",
            allowed_paths=["app/"],
            owner="alice",
            dispatch_mode=DispatchMode.LOCAL,
        )
        spec_store_a.mark_ready(spec_alice.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add routing specs")

        # 1. Host A dispatches ONLY spec_alice, pushing branch WITHOUT creating PR (shared_bot)
        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert [r.spec_id for r in runs_a] == [spec_alice.id]
        assert runs_a[0].pr_number is None
        assert hub.list_open_pull_requests() == []
        saved_handoff = channel_a.get_envelope("demo", spec_alice.id, pull_first=False)
        assert saved_handoff is not None
        assert saved_handoff.state == HandoffState.READY_FOR_CONVERGE

        # 2. Mutate spec_alice on Spec repo before Host B converges -> spec_sha drift pauses safely
        spec_path_a = spec_store_a.resolve_spec_path(spec_alice)
        original_content = spec_path_a.read_text(encoding="utf-8")
        spec_path_a.write_text(
            original_content + "\n<!-- mutated after handoff -->\n", encoding="utf-8"
        )
        _commit_and_push_specs(repos["host_a_spec"], "chore: simulate spec drift")

        drift_runs = engine_b.tick(worker_role=WorkerRole.CONVERGE, spec_id=spec_alice.id)
        assert len(drift_runs) == 1
        assert drift_runs[0].phase == RunPhase.NEEDS_HUMAN
        assert drift_runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "drift" in drift_runs[0].status_reason.lower()

        # Restore original spec contract, abort paused run on Host B, and re-publish handoff
        spec_path_a.write_text(original_content, encoding="utf-8")
        _commit_and_push_specs(repos["host_a_spec"], "chore: restore spec")
        store_b.update_run(
            drift_runs[0].model_copy(
                update={"phase": RunPhase.ABORTED, "finished_at": "2026-01-01T00:00:00Z"}
            )
        )
        channel_a.publish_envelope(saved_handoff)

        # Converge creates the Bot PR cleanly in shared_bot mode and merges
        conv_runs = engine_b.tick(worker_role=WorkerRole.CONVERGE, spec_id=spec_alice.id)
        assert len(conv_runs) == 1
        assert conv_runs[0].phase == RunPhase.MERGED
        assert conv_runs[0].pr_number == 1  # Converge created the Bot PR in shared_bot mode
    finally:
        store_a.close()
        store_b.close()


def test_direct_handoff_worktree_omits_unverified_profiles_and_runs_converge_gates(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    _git(repos["host_a_target"], "checkout", "-b", "feat/direct-handoff")
    _git(repos["host_a_target"], "push", "origin", "feat/direct-handoff")

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            file_path="app/direct.py",
                            line=1,
                            title="Must not bypass Converge review",
                            detail="Direct handoff_worktree caller never ran review or verify.",
                        )
                    ],
                },
            )
        }
    )
    engine, spec_store, store, _channel = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "direct.db",
        worktrees_dir=tmp_path / "direct_wt",
        host_hub=hub,
        host_id="solo-host",
        worker_role=WorkerRole.ALL,
        runner=runner,
        max_autofix_rounds=0,
        dispatch_verify_cmd="python3 -c 'import sys; sys.exit(1)'",
        converge_verify_cmd="python3 -c 'import sys; sys.exit(1)'",
    )

    try:
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="direct-primitive-handoff",
            title="Direct handoff_worktree without review or verify",
            target_branch="feat/direct-handoff",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(spec.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add direct handoff spec")

        branch_name = f"fc/{spec.id}-{spec.slug}"
        worktree_path, base_sha = engine.sandbox.prepare_worktree(
            spec.id, branch_name, spec.target_branch
        )
        (worktree_path / "app" / "direct.py").write_text("VALUE = 1\n", encoding="utf-8")

        # Direct FEAT-009 primitive call WITHOUT reviewed_head_sha / review_profile / verify_profile
        envelope = engine.handoff_worktree(
            spec,
            worktree_path,
            base_sha=base_sha,
            branch_name=branch_name,
        )
        assert envelope.reviewed_head_sha is None
        assert envelope.review_profile is None
        assert envelope.verify_profile is None
        assert envelope.pr_number == 1

        parsed_meta = parse_pr_metadata_comment(hub._prs[1].body)
        assert parsed_meta is not None
        assert parsed_meta.review_profile is None
        assert parsed_meta.verify_profile is None

        # Same-host role=all Converge MUST NOT skip Independent Review or verify_cmd
        converged = engine.converge_spec(spec, envelope=envelope, worker_role=WorkerRole.ALL)
        assert converged is not None
        assert converged.phase == RunPhase.NEEDS_HUMAN
        assert converged.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert len(runner.review_calls) == 1
    finally:
        store.close()


def test_updated_awaiting_approval_promotion_pr_routes_through_execute_promotion(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    # Create integration branch with a commit touching app/ (allowed by merged member, not promo)
    _git(repos["host_a_target"], "checkout", "-b", "feat/promo-train")
    (repos["host_a_target"] / "app" / "member_part.py").write_text("PART = 1\n", encoding="utf-8")
    _git(repos["host_a_target"], "add", "app/member_part.py")
    _git(repos["host_a_target"], "commit", "-m", "feat: member change")
    _git(repos["host_a_target"], "push", "origin", "feat/promo-train")
    _git(repos["host_a_target"], "checkout", "main")

    engine, spec_store, store, _channel = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "promo.db",
        worktrees_dir=tmp_path / "promo_wt",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=MockRunner(),
    )

    try:
        # Merged member Spec owns `app/`
        member = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="member-app",
            title="Merged member owning app/",
            target_branch="feat/promo-train",
            allowed_paths=["app/"],
        )
        spec_store.archive_spec(member.id)

        # Promotion Spec itself only declares `docs/` so bare path check would fail on `app/`
        promo = spec_store.create_spec(
            kind=SpecKind.FEAT,
            slug="promote-train",
            title="Promote train to main",
            target_branch="main",
            promote_from="feat/promo-train",
            allowed_paths=["docs/"],
            integration_review=True,
        )
        spec_store.approve_spec(promo.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add promotion spec")

        # 1. Initial promotion run pauses at Gate #4 awaiting approval on protected `main`
        runs1 = engine.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs1) == 1
        assert runs1[0].spec_id == promo.id
        assert runs1[0].phase == RunPhase.NEEDS_HUMAN
        assert runs1[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        first_head = runs1[0].head_sha
        assert first_head is not None
        assert hub._prs[1].body.startswith("Consolidated Promotion Pull Request")

        # 2. Push a new commit to feat/promo-train from Host B touching `app/extra.py`
        _git(repos["host_b_target"], "fetch", "origin", "feat/promo-train")
        _git(
            repos["host_b_target"],
            "checkout",
            "-B",
            "feat/promo-train",
            "origin/feat/promo-train",
        )
        (repos["host_b_target"] / "app" / "extra.py").write_text("EXTRA = 2\n", encoding="utf-8")
        _git(repos["host_b_target"], "add", "app/extra.py")
        _git(repos["host_b_target"], "commit", "-m", "feat: follow-up on promo train")
        _git(repos["host_b_target"], "push", "origin", "feat/promo-train")
        second_head = _git(repos["host_b_target"], "rev-parse", "HEAD")
        assert second_head != first_head

        # 3. With an unmerged active member targeting feat/promo-train, Branch Drain Guard blocks it
        blocking_member = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug="pending-member",
            title="Unmerged member still on train",
            target_branch="feat/promo-train",
            allowed_paths=["app/"],
        )
        spec_store.mark_ready(blocking_member.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add unmerged member")

        assert engine.inspect_pending_work(worker_role=WorkerRole.CONVERGE) == []
        assert engine.tick(worker_role=WorkerRole.CONVERGE) == []

        # 4. Close the blocking member -> drain guard clears -> resumes via execute_promotion()
        spec_store.set_status(blocking_member.id, SpecStatus.CLOSED)
        _commit_and_push_specs(repos["host_a_spec"], "chore: close blocking member")

        pending = engine.inspect_pending_work(worker_role=WorkerRole.CONVERGE)
        assert [item["action"] for item in pending] == ["promotion_resume"]

        runs2 = engine.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs2) == 1
        assert runs2[0].spec_id == promo.id
        assert runs2[0].phase == RunPhase.NEEDS_HUMAN
        assert runs2[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
        assert runs2[0].head_sha == second_head
        assert hub._prs[1].body.startswith("Consolidated Promotion Pull Request")
        # Promotion NEVER force-pushes shared integration branch
        promo_push_flags = [
            force for branch, force in hub.ensure_pr_calls if branch == "feat/promo-train"
        ]
        assert promo_push_flags
        assert all(force is False for force in promo_push_flags)
    finally:
        store.close()


def test_same_host_full_continuation_holds_converging_lock_against_remote_takeover(
    tmp_path: Path,
) -> None:
    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])

    _git(repos["host_a_target"], "checkout", "-b", "feat/full-lock")
    _git(repos["host_a_target"], "push", "origin", "feat/full-lock")
    _git(repos["host_b_target"], "fetch", "origin")

    engine_a, spec_store_a, store_a, _channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "lock_a.db",
        worktrees_dir=tmp_path / "lock_wt_a",
        host_hub=hub,
        host_id="shared-all-host",
        worker_role=WorkerRole.ALL,
        runner=MockRunner(),
        dispatch_verify_cmd="python3 -c 'import sys; sys.exit(0)'",
        converge_verify_cmd="python3 -c 'assert 1 + 1 == 2'",
    )
    engine_b, _spec_store_b, store_b, channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "lock_b.db",
        worktrees_dir=tmp_path / "lock_wt_b",
        host_hub=hub,
        host_id="remote-converge-host",
        worker_role=WorkerRole.CONVERGE,
        runner=MockRunner(),
    )

    try:
        spec = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="full-lock-test",
            title="Ensure RunStage.FULL holds CONVERGING lock on fc/state",
            target_branch="feat/full-lock",
            allowed_paths=["app/"],
        )
        spec_store_a.mark_ready(spec.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add full lock spec")

        observed_states: list[tuple[HandoffStage, HandoffState, str]] = []
        remote_takeover_runs: list[int] = []
        claim_conflict_seen: list[bool] = []

        orig_verify = engine_a.verify_worktree

        def spy_verify(
            target_spec: SpecContract,
            worktree_path: Path,
            *,
            stage: str = "dispatch",
            verify_cmd: str | None = None,
        ) -> Any:
            if stage == "converge":
                env_seen = channel_b.get_envelope("demo", target_spec.id, pull_first=True)
                assert env_seen is not None
                observed_states.append((env_seen.stage, env_seen.state, env_seen.executor_host))
                # Concurrent remote Converge worker MUST fail to claim or take over the Spec
                remote_takeover_runs.append(len(engine_b.tick(worker_role=WorkerRole.CONVERGE)))
                try:
                    channel_b.claim_spec(
                        HandoffEnvelope(
                            project_id="demo",
                            spec_id=target_spec.id,
                            spec_sha=env_seen.spec_sha,
                            executor_host="remote-converge-host",
                            stage=HandoffStage.CONVERGE,
                            state=HandoffState.CONVERGING,
                        )
                    )
                except ClaimConflictError:
                    claim_conflict_seen.append(True)
            return orig_verify(target_spec, worktree_path, stage=stage, verify_cmd=verify_cmd)

        engine_a.verify_worktree = spy_verify  # type: ignore[method-assign]

        runs_a = engine_a.tick(worker_role=WorkerRole.ALL)
        assert len(runs_a) == 1
        assert runs_a[0].phase == RunPhase.MERGED
        assert observed_states == [
            (HandoffStage.CONVERGE, HandoffState.CONVERGING, "shared-all-host")
        ]
        assert remote_takeover_runs == [0]
        assert claim_conflict_seen == [True]
    finally:
        store_a.close()
        store_b.close()


def test_remote_git_helpers_preserve_auth_env_and_surface_fetch_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as mp:
        mp.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
        mp.setenv("SSH_AGENT_PID", "4242")
        mp.setenv("GIT_SSH_COMMAND", "ssh -i /tmp/id_ed25519")
        mp.setenv("GIT_ASKPASS", "/usr/bin/true")
        mp.setenv("GH_TOKEN", "ghs_test_token")
        mp.setenv("GITHUB_TOKEN", "ghp_test_token")
        mp.setenv("GITLAB_TOKEN", "glpat_test_token")
        mp.setenv("GH_ENTERPRISE_TOKEN", "ghe_test_token")
        mp.setenv("GIT_DIR", "/tmp/bad-git-dir")
        mp.setenv("GIT_WORK_TREE", "/tmp/bad-worktree")
        mp.setenv("GIT_INDEX_FILE", "/tmp/bad-index")
        mp.setenv(ENV_GITHUB_APP_PRIVATE_KEY, "secret-pem")
        mp.setenv(ENV_GITHUB_APP_PRIVATE_KEY_B64, "c2VjcmV0")
        mp.setenv(ENV_GITHUB_APP_PRIVATE_KEY_PATH, "/tmp/secret.pem")

        env = _remote_git_env()
        assert env["SSH_AUTH_SOCK"] == "/tmp/ssh-agent.sock"
        assert env["SSH_AGENT_PID"] == "4242"
        assert env["GIT_SSH_COMMAND"] == "ssh -i /tmp/id_ed25519"
        assert env["GIT_ASKPASS"] == "/usr/bin/true"
        assert env["GH_TOKEN"] == "ghs_test_token"
        assert env["GITHUB_TOKEN"] == "ghp_test_token"
        assert env["GITLAB_TOKEN"] == "glpat_test_token"
        assert env["GH_ENTERPRISE_TOKEN"] == "ghe_test_token"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        for stripped in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            ENV_GITHUB_APP_PRIVATE_KEY,
            ENV_GITHUB_APP_PRIVATE_KEY_B64,
            ENV_GITHUB_APP_PRIVATE_KEY_PATH,
        ):
            assert stripped not in env

    repos = _init_two_host_repos(tmp_path)
    hub = _SharedRemoteGitHost(repos["target_bare"])
    engine_a, spec_store_a, store_a, _channel_a = _make_host_engine(
        spec_clone=repos["host_a_spec"],
        target_clone=repos["host_a_target"],
        db_path=tmp_path / "auth_a.db",
        worktrees_dir=tmp_path / "auth_wt_a",
        host_hub=hub,
        host_id="laptop-alice",
        worker_role=WorkerRole.DISPATCH,
        runner=MockRunner(),
    )
    engine_b, _spec_store_b, store_b, _channel_b = _make_host_engine(
        spec_clone=repos["host_b_spec"],
        target_clone=repos["host_b_target"],
        db_path=tmp_path / "auth_b.db",
        worktrees_dir=tmp_path / "auth_wt_b",
        host_hub=hub,
        host_id="shared-converge",
        worker_role=WorkerRole.CONVERGE,
        runner=MockRunner(),
    )

    try:
        # Verify _fetch_origin_branches & _push_branch_to_origin preserve auth env in subprocesses
        captured_envs: list[tuple[list[str], dict[str, str]]] = []
        orig_run = subprocess.run

        def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(cmd, list) and "env" in kwargs and isinstance(kwargs["env"], dict):
                captured_envs.append((list(cmd), dict(kwargs["env"])))
            return orig_run(cmd, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
            mp.setenv("GH_TOKEN", "ghs_test_token")
            mp.setenv(ENV_GITHUB_APP_PRIVATE_KEY, "secret-pem")
            mp.setattr("forgecruise.engine.subprocess.run", spy_run)
            engine_b._fetch_origin_branches(["main"])
            engine_a._push_branch_to_origin(repos["host_a_target"], "main", force=False)

        fetch_envs = [env for cmd, env in captured_envs if "fetch" in cmd]
        push_envs = [env for cmd, env in captured_envs if "push" in cmd]
        assert fetch_envs and push_envs
        for sub_env in (*fetch_envs, *push_envs):
            assert sub_env["SSH_AUTH_SOCK"] == "/tmp/ssh-agent.sock"
            assert sub_env["GH_TOKEN"] == "ghs_test_token"
            assert ENV_GITHUB_APP_PRIVATE_KEY not in sub_env

        # _fetch_origin_branches raises WorkspaceError on non-zero exit instead of silent ignore
        with pytest.raises(WorkspaceError, match="Failed to fetch branch"):
            engine_b._fetch_origin_branches(["nonexistent-remote-branch"])

        spec = spec_store_a.create_spec(
            kind=SpecKind.FIX,
            slug="fetch-failure-surface",
            title="Surface remote fetch failures in converge_spec",
            target_branch="main",
            allowed_paths=["app/"],
        )
        spec_store_a.mark_ready(spec.id)
        _commit_and_push_specs(repos["host_a_spec"], "feat: add fetch failure spec")

        runs_a = engine_a.tick(worker_role=WorkerRole.DISPATCH)
        assert len(runs_a) == 1

        # Break Host B's target origin URL so remote fetch fails cleanly
        _git(repos["host_b_target"], "remote", "set-url", "origin", str(tmp_path / "missing.git"))

        runs_b = engine_b.tick(worker_role=WorkerRole.CONVERGE)
        assert len(runs_b) == 1
        assert runs_b[0].phase == RunPhase.NEEDS_HUMAN
        assert runs_b[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert "Failed to fetch branch" in runs_b[0].status_reason
    finally:
        store_a.close()
        store_b.close()
