"""End-to-end integration tests for integration branch provisioning and Promotion Specs."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forgecruise.config import (
    BoundaryPolicyConfig,
    HandoffMode,
    ProjectConfig,
    load_config,
    specs_root_path,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.handoff import GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    AllowedPathsMode,
    BaseSyncStrategy,
    CheckStatus,
    FindingSeverity,
    HandoffStage,
    HandoffState,
    Lesson,
    LessonStatus,
    MergeStrategy,
    NeedsHumanGate,
    PullRequestInfo,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    StepKind,
    StepOutcomeCode,
    StepStatus,
)
from forgecruise.models import TestIntegrityMode as IntegrityMode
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


def _commit_on_branch(repo: Path, branch: str, files: dict[str, str], message: str) -> str:
    """Create a commit directly on `branch` (restoring previous checkout afterward)."""
    prev = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", branch)
    try:
        for rel, content in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        _git(repo, "add", *files.keys())
        _git(repo, "commit", "-m", message)
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", prev)


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    config: ProjectConfig | None = None,
    runner: MockRunner | None = None,
    host: LocalGitAdapter | None = None,
    lessons: list[Lesson] | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore, MockRunner, GitWorktreeSandbox]:
    cfg = config or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    sandbox = GitWorktreeSandbox(
        repo, protected_paths=cfg.protected_paths, boundary_policy=cfg.boundary_policy
    )
    resolved_host = host or LocalGitAdapter(repo, store)
    resolved_runner = runner or MockRunner()
    lesson_list = list(lessons or [])
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=resolved_runner,
        host=resolved_host,
        lesson_provider=lambda _spec: list(lesson_list),
    )
    return engine, spec_store, resolved_runner, sandbox


def test_full_integration_branch_and_promotion_lifecycle_with_autofix_and_merge_commit(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """End-to-end integration branch -> Drain Guard -> holistic review -> autofix -> merge."""
    active_lesson = Lesson(
        id="LES-001",
        title="Keep billing math pure",
        status=LessonStatus.ACTIVE,
        cue="Editing app/billing_*.py",
        guidance="Return integer cents.",
    )
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/billing_a.py": "def price_a() -> int:\n    return 10\n"}
            ),
            "FIX-002": MockScenario(
                initial_files={
                    "app/billing_b.py": (
                        "from app.billing_a import price_a\n\n"
                        "def total() -> int:\n    return price_a() + 5\n"
                    )
                }
            ),
            "PROMOTE-001": MockScenario(
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.MAJOR,
                            title="Add explicit docstring on billing total",
                            file_path="app/billing_b.py",
                            line=3,
                        )
                    ],
                    1: [],
                },
                autofix_files_by_round={
                    1: {
                        "app/billing_b.py": (
                            "from app.billing_a import price_a\n\n"
                            'def total() -> int:\n    """Return total cents."""\n'
                            "    return price_a() + 5\n"
                        )
                    }
                },
            ),
        }
    )
    cfg = load_config(temp_repo).model_copy(update={"max_concurrent_runs": 1})
    engine, spec_store, runner, sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, lessons=[active_lesson]
    )

    # Create sub-Specs and Promotion Spec upfront BEFORE `feat/billing` branch exists
    sub1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="billing-a",
        title="Add billing component A",
        target_branch="feat/billing",
        allowed_paths=["app/billing_a.py"],
        owner="alice",
    )
    sub2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="billing-b",
        title="Add billing component B",
        target_branch="feat/billing",
        depends_on=[sub1.id],
        allowed_paths=["app/billing_b.py"],
        owner="bob",
    )
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-billing",
        title="Promote billing to main",
        target_branch="main",
        promote_from="feat/billing",
    )
    assert promo.id == "PROMOTE-001"
    assert promo.spec_review is False

    spec_store.mark_ready(sub1.id)
    spec_store.mark_ready(sub2.id)
    spec_store.mark_ready(promo.id)

    # Branch does not exist yet; Branch Drain Guard holds PROMOTE-001 back
    assert not sandbox.branch_exists("feat/billing")
    assert engine.tick(spec_id=promo.id) == []

    # Tick 1: sub1 auto-provisions `feat/billing` from active Promotion Spec's target_branch `main`
    runs_1 = engine.tick()
    assert [r.spec_id for r in runs_1] == [sub1.id]
    assert runs_1[0].phase == RunPhase.MERGED
    assert sandbox.branch_exists("feat/billing")

    # Branch Drain Guard STILL holds PROMOTE-001 back because sub2 is not merged yet
    assert engine.tick(spec_id=promo.id) == []

    # Tick 2: sub2 merges into `feat/billing`
    runs_2 = engine.tick()
    assert [r.spec_id for r in runs_2] == [sub2.id]
    assert runs_2[0].phase == RunPhase.MERGED

    # Tick 3: All sub-Specs drained -> PROMOTE-001 runs holistic review + autofix -> Gate #4
    runs_3 = engine.tick()
    assert [r.spec_id for r in runs_3] == [promo.id]
    promo_run = runs_3[0]
    assert promo_run.phase == RunPhase.NEEDS_HUMAN
    assert promo_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert promo_run.branch_name == "feat/billing"
    assert promo_run.autofix_round == 1
    assert promo_run.pr_number is not None

    # Verify holistic review had ZERO lessons injected while promotion autofix received LES-001
    promo_detail = runtime_store.get_run_detail(promo_run.id)
    assert promo_detail is not None
    review_steps = [s for s in promo_detail.steps if s.kind == StepKind.REVIEW]
    autofix_steps = [s for s in promo_detail.steps if s.kind == StepKind.AUTOFIX]
    assert len(review_steps) == 2
    assert all(step.lessons_injected == [] for step in review_steps)
    assert len(autofix_steps) == 1
    assert autofix_steps[0].lessons_injected == ["LES-001"]

    # Verify Promotion PR body includes structured 8-section report + Included Specs table
    from forgecruise.pr_report import validate_pr_body

    assert isinstance(engine.host, LocalGitAdapter)
    pr_body = engine.host.pr_store.get_local_pr_body(pr_number=promo_run.pr_number)
    assert pr_body is not None
    assert validate_pr_body(pr_body).ok is True, validate_pr_body(pr_body).errors
    assert "## Summary (ELI5)" in pr_body
    assert "## What Changed" in pr_body
    assert "### Included Specs (2)" in pr_body
    assert "FIX-001" in pr_body and "alice" in pr_body
    assert "FIX-002" in pr_body and "bob" in pr_body
    assert "**Holistic Promotion Review:** Passed" in pr_body
    assert "**Local verification:** Passed" in pr_body
    assert "`trial_merge`" in pr_body
    assert "0 Lessons injected" in pr_body
    assert "git revert -m 1 <merge_sha>" in pr_body
    assert "<!--" not in pr_body

    # Approve Promotion PR -> default `merge` strategy produces a 2-parent merge commit on `main`
    merged_promo = engine.approve_pr(promo.id, approver="lead")
    assert merged_promo.phase == RunPhase.MERGED
    assert merged_promo.merge_sha is not None
    assert spec_store.get_spec(promo.id).archived is True
    assert spec_store.get_spec(promo.id).status == SpecStatus.MERGED

    # Verify 2-parent merge commit preserving individual sub-Spec commits in `main` history
    parents = _git(temp_repo, "rev-list", "--parents", "-n", "1", merged_promo.merge_sha).split()
    assert len(parents) == 3  # commit + 2 parents
    main_log = _git(temp_repo, "log", "--format=%s", "main")
    assert "FIX-001" in main_log
    assert "FIX-002" in main_log
    assert (temp_repo / "app" / "billing_a.py").is_file()
    assert (temp_repo / "app" / "billing_b.py").is_file()


def test_promotion_aggregate_path_audit_blocks_out_of_band_edits_before_pr(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    engine, spec_store, _runner, _sandbox = _build_engine(temp_repo, runtime_store)

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="scoped-sub",
        target_branch="feat/audited",
        base_branch="main",
        allowed_paths=["app/scoped.py"],
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick()[0].phase == RunPhase.MERGED

    # Out-of-band edit outside allowed_paths committed directly to `feat/audited`
    _commit_on_branch(
        temp_repo,
        "feat/audited",
        {"scripts/unauthorized.sh": "#!/bin/sh\necho oops\n"},
        "chore: sneaky out-of-band edit",
    )

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-audited",
        target_branch="main",
        promote_from="feat/audited",
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert runs[0].pr_number is None  # Blocked BEFORE opening PR
    assert "scripts/unauthorized.sh" in runs[0].status_reason


def test_promotion_trial_merge_catches_main_drift_and_restores_worktree_cleanly(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`trial_merge` catches semantic drift on `main`, leaves branch clean, and autofix fixes it."""
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/adapter.py": (
                        "from app.service import greet\n\n"
                        "def shout(name: str) -> str:\n    return greet(name).upper()\n"
                    )
                }
            ),
            "PROMOTE-001": MockScenario(
                autofix_files_by_round={
                    1: {
                        "app/adapter.py": (
                            "from app.service import greet\n\n"
                            "def shout(name: str) -> str:\n"
                            '    return greet(name, "!").upper()\n'
                        )
                    }
                }
            ),
        }
    )
    engine, spec_store, _runner, sandbox = _build_engine(temp_repo, runtime_store, runner=runner)

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="add-adapter",
        target_branch="feat/drift",
        base_branch="main",
        allowed_paths=["app/adapter.py"],
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick()[0].phase == RunPhase.MERGED

    # Advance `main` with a new required arg on `greet()` + updated test (no textual conflict)
    _commit_on_branch(
        temp_repo,
        "main",
        {
            "app/service.py": (
                'def greet(name: str, suffix: str) -> str:\n    return f"hello {name}{suffix}"\n'
            ),
            "tests/test_service.py": (
                "from app.service import greet\n\n\n"
                "def test_greet() -> None:\n"
                '    assert greet("world", "!") == "hello world!"\n'
            ),
        },
        "feat: require suffix in greet()",
    )

    # First verify trial_merge directly fails AND restores worktree HEAD/branch untouched
    wt_path, _mb, before_head = sandbox.prepare_promotion_worktree(
        "CHECK-001", "feat/drift", "main"
    )
    try:
        verify_cmd = "python3 -c \"from app.adapter import shout; assert shout('x') == 'HELLO X!'\""
        res = sandbox.run_verify_with_trial_merge(wt_path, "main", verify_cmd)
        assert res.succeeded is False
        assert sandbox.get_head_sha(wt_path) == before_head
        assert _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD") == "feat/drift"
    finally:
        sandbox.cleanup_worktree(wt_path)

    # Now run Promotion Spec with trial_merge: fails round 0 -> autofix adapts -> passes round 1
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-drift",
        target_branch="main",
        promote_from="feat/drift",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        verify_cmd=(
            'pytest -q && python3 -c "from app.adapter import shout; '
            "assert shout('world') == 'HELLO WORLD!'\""
        ),
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert runs[0].autofix_round == 1

    merged = engine.approve_pr(promo.id)
    assert merged.phase == RunPhase.MERGED


def test_promotion_rebase_strategy_and_merge_base_sync(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    engine, spec_store, _runner, _sandbox = _build_engine(temp_repo, runtime_store)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="rebase-one",
        target_branch="feat/rebased",
        base_branch="main",
        allowed_paths=["app/r1.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="rebase-two",
        target_branch="feat/rebased",
        depends_on=[s1.id],
        allowed_paths=["app/r2.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)
    engine.tick()

    # Advance `main` cleanly on an unrelated file
    _commit_on_branch(temp_repo, "main", {"app/unrelated.py": "X = 1\n"}, "chore: advance main")

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-rebase",
        target_branch="main",
        promote_from="feat/rebased",
        merge_strategy=MergeStrategy.REBASE,
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

    merged = engine.approve_pr(promo.id)
    assert merged.phase == RunPhase.MERGED
    assert merged.merge_sha is not None

    # Rebased tip on `main` has strictly 1 parent (linear history, no merge commit)
    parents = _git(temp_repo, "rev-list", "--parents", "-n", "1", merged.merge_sha).split()
    assert len(parents) == 2
    assert (temp_repo / "app" / "r1.py").is_file()
    assert (temp_repo / "app" / "r2.py").is_file()
    assert (temp_repo / "app" / "unrelated.py").is_file()


def test_promotion_merge_conflict_pauses_at_circuit_breaker_with_file_list(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return f"hi {name}"\n'
                }
            )
        }
    )
    cfg = load_config(temp_repo).model_copy(update={"auto_resolve_conflicts": False})
    engine, spec_store, _runner, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner
    )

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="edit-greet",
        target_branch="feat/conflict",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick()[0].phase == RunPhase.MERGED

    # Conflicting edit on `main`
    _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"hola {name}"\n'},
        "feat: conflicting greet change on main",
    )

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-conflict",
        target_branch="main",
        promote_from="feat/conflict",
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick()
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "app/service.py" in runs[0].status_reason

    # Also verify promotion_autofix=False fails closed with the file list even when
    # auto_resolve_conflicts=True.
    engine.retry_spec(promo.id)
    cfg_no_promo_autofix = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "promotion_autofix": False}
    )
    engine2, _, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg_no_promo_autofix, runner=runner
    )
    runs2 = engine2.tick(spec_id=promo.id)
    assert len(runs2) == 1
    assert runs2[0].phase == RunPhase.NEEDS_HUMAN
    assert runs2[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "app/service.py" in runs2[0].status_reason


def test_safe_retry_abort_recovery_and_cross_branch_guards(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    engine, spec_store, _runner, sandbox = _build_engine(temp_repo, runtime_store)

    # 1. Missing protected branch is NOT auto-provisioned
    prot_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="missing-release",
        target_branch="release/9.9",
        base_branch="main",
    )
    spec_store.mark_ready(prot_spec.id)
    prot_run = engine.tick(spec_id=prot_spec.id)[0]
    assert prot_run.phase == RunPhase.NEEDS_HUMAN
    assert not sandbox.branch_exists("release/9.9")

    # 2. Cross-branch depends_on checks is_ancestor(dep_merge_sha, target_branch)
    _git(temp_repo, "branch", "feat/stale", "main")
    dep_main = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="main-dep",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(dep_main.id)
    paused_dep = engine.tick(spec_id=dep_main.id)[0]
    assert paused_dep.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    engine.approve_pr(dep_main.id)

    stale_child = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="stale-child",
        target_branch="feat/stale",
        base_branch="main",
        depends_on=[dep_main.id],
    )
    spec_store.mark_ready(stale_child.id)
    stale_run = engine.tick(spec_id=stale_child.id)[0]
    assert stale_run.phase == RunPhase.NEEDS_HUMAN
    assert "does not contain merged dependency" in stale_run.status_reason

    # 3. Safe retry, abort, and pre-PR crash recovery NEVER delete or reset promote_from
    _git(temp_repo, "branch", "feat/preserve", "main")
    expected_tip = _commit_on_branch(
        temp_repo,
        "feat/preserve",
        {"app/keep.py": "KEEP = True\n"},
        "feat: precious integration commit",
    )
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-preserve",
        target_branch="main",
        promote_from="feat/preserve",
    )
    spec_store.set_status(promo.id, SpecStatus.ACTIVE)
    runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=promo.id,
            phase=RunPhase.VERIFYING,
            branch_name="feat/preserve",
            target_branch="main",
            pr_number=None,
        )
    )
    recovered = engine.reconcile_interrupted_runs()
    assert any(r.spec_id == promo.id and r.phase == RunPhase.ABORTED for r in recovered)
    assert spec_store.get_spec(promo.id).status == SpecStatus.READY
    assert _git(temp_repo, "rev-parse", "refs/heads/feat/preserve") == expected_tip

    # Execute -> pauses at Gate #4 -> retry_spec and abort_spec keep `feat/preserve` intact
    paused_promo = engine.tick(spec_id=promo.id)[0]
    assert paused_promo.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    engine.retry_spec(promo.id)
    assert spec_store.get_spec(promo.id).status == SpecStatus.READY
    assert _git(temp_repo, "rev-parse", "refs/heads/feat/preserve") == expected_tip

    engine.abort_spec(promo.id)
    assert spec_store.get_spec(promo.id).status == SpecStatus.CLOSED
    assert _git(temp_repo, "rev-parse", "refs/heads/feat/preserve") == expected_tip


def test_remote_authoritative_resolve_target_sha_and_require_checks_on_unprotected(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    # 1. _resolve_target_sha prefers refs/remotes/origin/<branch> over diverged local branch
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=[])
    local_sha = _git(temp_repo, "rev-parse", "refs/heads/main")
    remote_sha = _commit_on_branch(
        temp_repo,
        "main",
        {"app/remote_only.py": "REMOTE = 1\n"},
        "feat: remote rebased commit",
    )
    # Move local main back and point refs/remotes/origin/main at remote_sha (diverged/rebased)
    _git(temp_repo, "update-ref", "refs/remotes/origin/main", remote_sha)
    _git(temp_repo, "reset", "--hard", local_sha)
    diverged_local = _commit_on_branch(
        temp_repo,
        "main",
        {"app/local_stale.py": "STALE = 1\n"},
        "chore: stale local commit",
    )
    assert diverged_local != remote_sha
    assert sandbox._resolve_target_sha("main") == remote_sha  # noqa: SLF001

    # Clean up fake remote ref so LocalGitAdapter works purely on local refs below
    _git(temp_repo, "update-ref", "-d", "refs/remotes/origin/main")

    # 2. require_checks_on_unprotected=True waits while checks are PENDING, then merges on PASSED
    class PendingThenPassedHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.checks_status = CheckStatus.PENDING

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
            pr = super().ensure_pull_request(
                spec=spec,
                branch_name=branch_name,
                target_branch=target_branch,
                head_sha=head_sha,
                body=body,
                force_push=force_push,
                refresh_number=refresh_number,
            )
            return pr.model_copy(update={"checks_status": self.checks_status})

        def get_pull_request(
            self, *, branch_name: str, pr_number: int | None = None
        ) -> PullRequestInfo | None:
            pr = super().get_pull_request(branch_name=branch_name, pr_number=pr_number)
            if pr is None:
                return None
            return pr.model_copy(update={"checks_status": self.checks_status})

    host = PendingThenPassedHost(temp_repo, runtime_store)
    cfg = load_config(temp_repo).model_copy(update={"require_checks_on_unprotected": True})
    engine, spec_store, _runner, _sb = _build_engine(
        temp_repo, runtime_store, config=cfg, host=host
    )
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wait-checks",
        target_branch="feat/gated-ci",
        base_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    # First tick pauses while checks are PENDING on unprotected branch
    paused = engine.tick(spec_id=spec.id)[0]
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL

    # Once checks turn PASSED, tick() auto-merges WITHOUT requiring human PR approval
    host.checks_status = CheckStatus.PASSED
    resumed = engine.tick(spec_id=spec.id)[0]
    assert resumed.phase == RunPhase.MERGED


def test_pre_pr_promotion_recovery_does_not_match_prior_merged_pr_on_reused_branch(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Interrupted pre-PR Promotion on a reused branch resets to ready instead of false-merging."""
    engine, spec_store, runner, _sb = _build_engine(temp_repo, runtime_store)
    dev_branch = "feat/reused-train"

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-one",
        target_branch=dev_branch,
        base_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s1.id)
    runner.scenarios[s1.id] = MockScenario(initial_files={"app/w1.py": "W1 = 1\n"})
    assert engine.tick(spec_id=s1.id)[0].phase == RunPhase.MERGED

    p1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-wave-one",
        promote_from=dev_branch,
        target_branch="main",
        depends_on=[s1.id],
        integration_review=False,
    )
    spec_store.mark_ready(p1.id)
    assert engine.tick(spec_id=p1.id)[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert engine.approve_pr(p1.id).phase == RunPhase.MERGED

    # Second wave on the same integration branch: simulate crash during VERIFYING before PR opens
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="wave-two",
        target_branch=dev_branch,
        base_branch="main",
        depends_on=[s1.id],
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(s2.id)
    runner.scenarios[s2.id] = MockScenario(initial_files={"app/w2.py": "W2 = 2\n"})
    assert engine.tick(spec_id=s2.id)[0].phase == RunPhase.MERGED

    p2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-wave-two",
        promote_from=dev_branch,
        target_branch="main",
        depends_on=[s2.id],
        integration_review=False,
    )
    spec_store.mark_ready(p2.id)
    crashed_run = RunRecord(
        id=runtime_store.next_run_id(),
        spec_id=p2.id,
        phase=RunPhase.VERIFYING,
        branch_name=dev_branch,
        target_branch="main",
        pr_number=None,
    )
    runtime_store.create_run(crashed_run)

    recovered = engine.reconcile_interrupted_runs()
    assert len(recovered) == 1
    assert recovered[0].id == crashed_run.id
    assert recovered[0].phase == RunPhase.ABORTED
    refreshed_p2 = spec_store.get_spec(p2.id)
    assert refreshed_p2.status == SpecStatus.READY
    assert refreshed_p2.archived is False

    # Subsequent tick actually promotes wave two through Gate #4 and merges cleanly
    p2_run = engine.tick(spec_id=p2.id)[0]
    assert p2_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert engine.approve_pr(p2.id).phase == RunPhase.MERGED
    assert (temp_repo / "app" / "w2.py").is_file()


def test_promotion_final_blocker_audit_catches_cross_module_blocker_zero_provisional_comment(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """E2E Promotion catches cross-module blocker in FINAL_BLOCKER_AUDIT with atomic PR comment."""
    from forgecruise.models import FinalAuditStatus, ReviewMode

    active_lesson = Lesson(
        id="LES-009",
        title="Validate cross-module auth boundary",
        status=LessonStatus.ACTIVE,
        cue="Editing app/auth_*.py",
        guidance="Require non-empty token before granting access.",
    )

    class _RecordingHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.comments: list[tuple[int, str]] = []

        def post_comment(self, *, pr_number: int, body: str) -> None:
            self.comments.append((pr_number, body))
            super().post_comment(pr_number=pr_number, body=body)

    runner = MockRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/auth_core.py": (
                        "def verify_token(tok: str) -> bool:\n    return tok != 'bad'\n"
                    )
                }
            ),
            "FIX-002": MockScenario(
                initial_files={
                    "app/auth_api.py": (
                        "from app.auth_core import verify_token\n\n"
                        "def can_access(tok: str) -> bool:\n    return verify_token(tok)\n"
                    )
                }
            ),
            "PROMOTE-001": MockScenario(
                # Round 0 holistic unified discovery catches cross-module empty-token bug;
                # Auto-Fix round 1 fixes it cleanly and Round 1 scoped follow-up closes it.
                findings_by_round={
                    0: [
                        MockFindingSpec(
                            severity=FindingSeverity.BLOCKER,
                            category="security",
                            file_path="app/auth_core.py",
                            line=2,
                            title="Empty token bypasses cross-module auth check",
                            detail="can_access('') passes verify_token('') because '' != 'bad'.",
                            evidence_trace=(
                                "app/auth_api.py:4 -> app/auth_core.py:2 -> "
                                "verify_token('') is True"
                            ),
                        )
                    ],
                    1: [],
                },
                autofix_files_by_round={
                    1: {
                        "app/auth_core.py": (
                            "def verify_token(tok: str) -> bool:\n"
                            "    return bool(tok) and tok != 'bad'\n"
                        )
                    }
                },
            ),
        }
    )
    host = _RecordingHost(temp_repo, runtime_store)
    cfg = load_config(temp_repo).model_copy(update={"max_concurrent_runs": 1})
    engine, spec_store, runner, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, host=host, lessons=[active_lesson]
    )

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="auth-core",
        title="Add auth core",
        target_branch="feat/auth-stack",
        allowed_paths=["app/auth_core.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="auth-api",
        title="Add auth API caller",
        target_branch="feat/auth-stack",
        depends_on=[s1.id],
        allowed_paths=["app/auth_api.py"],
    )
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-auth",
        title="Promote auth stack to main",
        target_branch="main",
        promote_from="feat/auth-stack",
    )
    for item in (s1, s2, promo):
        spec_store.mark_ready(item.id)

    assert engine.tick()[0].phase == RunPhase.MERGED
    assert engine.tick()[0].phase == RunPhase.MERGED

    host.comments.clear()
    runner.review_calls.clear()
    promo_runs = engine.tick()
    assert len(promo_runs) == 1
    promo_run = promo_runs[0]
    assert promo_run.phase == RunPhase.NEEDS_HUMAN
    assert promo_run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert promo_run.autofix_round == 1

    # Unified Round 0 baseline DISCOVERY -> Auto-Fix -> Round 1 scoped follow-up DISCOVERY
    assert [(c.review_mode, c.scoped_followup) for c in runner.review_calls] == [
        (ReviewMode.DISCOVERY, False),
        (ReviewMode.DISCOVERY, True),
    ]
    # Zero provisional clean PR comment in Round 0 before reporting the blocker!
    r0_comments = [body for _pr, body in host.comments if "[Round 0 " in body]
    assert len(r0_comments) == 1
    assert "passed" not in r0_comments[0].lower()

    # Strict 0-Lessons Epistemic Reviewer Isolation on all review steps; Auto-Fix gets LES-009
    detail = runtime_store.get_run_detail(promo_run.id)
    assert detail is not None
    review_steps = [s for s in detail.steps if s.kind == StepKind.REVIEW]
    autofix_steps = [s for s in detail.steps if s.kind == StepKind.AUTOFIX]
    assert len(review_steps) == 2
    assert all(step.lessons_injected == [] for step in review_steps)
    assert len(autofix_steps) == 1
    assert autofix_steps[0].lessons_injected == ["LES-009"]

    # Retired FINAL_BLOCKER_AUDIT writes zero CAS transitions
    audit_state = runtime_store.get_review_audit_state(promo_run.id)
    assert audit_state.final_audit_status == FinalAuditStatus.NOT_REQUIRED

    merged = engine.approve_pr(promo.id, approver="lead")
    assert merged.phase == RunPhase.MERGED
    assert "bool(tok)" in (temp_repo / "app" / "auth_core.py").read_text(encoding="utf-8")


def test_trial_merge_exhausted_transient_failure_pauses_directly_in_both_drift_modes(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Exhausted transient trial-merge verify pauses directly for allow_drift_autofix=True/False."""
    bare_origin = tmp_path / "bare-origin-tm.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_origin))
    _git(temp_repo, "remote", "add", "origin", str(bare_origin))
    _git(temp_repo, "push", "-u", "origin", "main")
    _git(temp_repo, "branch", "feat/drift-target")
    _git(temp_repo, "push", "-u", "origin", "feat/drift-target")

    cfg = load_config(temp_repo).model_copy(
        update={
            "handoff_mode": HandoffMode.GIT_STATE,
            "verify_transient_retries": 1,
            "default_verify_cmd": "pytest -q",
        }
    )
    channel = GitStateChannel(temp_repo, single_repo=True)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=cfg.protected_paths,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.02,
    )
    host = LocalGitAdapter(temp_repo, runtime_store)
    runner = MockRunner()
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        handoff_channel=channel,
    )

    for idx, (allow_drift_autofix, reason_code, stage) in enumerate(
        [
            (True, "ERR_SSL_BAD_RECORD_TYPE", HandoffStage.CONVERGE),
            (False, "ECONNRESET", HandoffStage.CONVERGE),
        ],
        start=1,
    ):
        spec = spec_store.create_spec(
            kind=SpecKind.FIX,
            slug=f"tm-transient-{idx}",
            title=f"Trial merge transient {idx}",
            target_branch="feat/drift-target",
            allowed_paths=[f"app/tm_{idx}.py"],
        )
        spec_store.mark_ready(spec.id)

        branch_name = f"fc/{spec.id}-{spec.slug}"
        wt, base_sha = sandbox.prepare_worktree(spec.id, branch_name, "feat/drift-target")
        (wt / "app" / f"tm_{idx}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")
        head_sha = sandbox.commit_all(wt, f"fix: add tm_{idx}")
        pr = host.ensure_pull_request(
            spec=spec,
            branch_name=branch_name,
            target_branch="feat/drift-target",
            head_sha=head_sha,
            body="test PR",
        )
        run = runtime_store.create_run(
            RunRecord(
                id=runtime_store.next_run_id(),
                spec_id=spec.id,
                phase=RunPhase.VERIFYING,
                branch_name=branch_name,
                target_branch="feat/drift-target",
                worktree_path=str(wt),
                base_sha=base_sha,
                head_sha=head_sha,
                pr_number=pr.number,
                pr_url=pr.url,
                pr_approved=True,
                max_autofix_rounds=2,
            )
        )
        runtime_store.record_verification(
            run.id, engine.runtime.verification_fingerprint(spec, head_sha, "converge")
        )

        # Advance feat/drift-target so MergeQueue triggers trial-merge verification
        _commit_on_branch(
            temp_repo,
            "feat/drift-target",
            {f"app/unrelated_{idx}.py": f"DRIFT = {idx}\n"},
            f"chore: advance target branch {idx}",
        )
        _git(temp_repo, "push", "origin", "feat/drift-target")

        counter_file = tmp_path / f"tm_mode_{idx}_count.txt"
        verify_script = tmp_path / f"tm_mode_{idx}_verify.py"
        verify_script.write_text(
            (
                "import pathlib, sys\n"
                f"p = pathlib.Path({str(counter_file)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                f'sys.stderr.write("npm error code {reason_code}\\n")\n'
                'sys.stderr.write("npm error request to https://registry.npmjs.org/a failed\\n")\n'
                "sys.exit(1)\n"
            ),
            encoding="utf-8",
        )
        verify_cmd = f"python3 {verify_script}"

        outcome = engine.merge_queue.land(
            spec,
            run,
            pr,
            worktree_path=wt,
            base_sha=base_sha,
            verify_cmd=verify_cmd,
            allow_drift_autofix=allow_drift_autofix,
            round_num=0,
            handoff_stage=stage,
        )

        assert outcome.merged is False
        assert outcome.drift_verify_failure is None
        assert outcome.run.phase == RunPhase.NEEDS_HUMAN
        assert outcome.run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert int(counter_file.read_text()) == 2
        assert reason_code in outcome.run.status_reason
        assert "attempts=2/2" in outcome.run.status_reason

        detail = runtime_store.get_run_detail(outcome.run.id)
        assert detail is not None
        verify_steps = [s for s in detail.steps if s.kind == StepKind.VERIFY]
        assert len(verify_steps) == 1
        assert reason_code in verify_steps[0].summary
        assert "attempts=2/2" in verify_steps[0].summary
        assert reason_code in verify_steps[0].output_excerpt
        assert "attempts=2/2" in verify_steps[0].output_excerpt

        envelope = channel.get_envelope(cfg.project_name, spec.id)
        assert envelope is not None
        assert envelope.stage == stage
        assert envelope.state == HandoffState.NEEDS_HUMAN
        assert envelope.gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
        assert reason_code in envelope.reason
        assert "attempts=2/2" in envelope.reason
        assert reason_code in envelope.error_excerpt
        assert "attempts=2/2" in envelope.error_excerpt

        sandbox.cleanup_worktree(wt)


def test_promotion_and_promote_prefix_always_skip_auto_conflict_resolution(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Unsupported `add/add` promotion conflict and prefix-only `PROMOTE-*` fail closed."""
    _git(temp_repo, "branch", "feat/promo-conf")
    _commit_on_branch(
        temp_repo, "feat/promo-conf", {"app/promo_shared.py": "V = 'integration'\n"}, "feat: int"
    )
    _commit_on_branch(
        temp_repo, "main", {"app/promo_shared.py": "V = 'main'\n"}, "feat: main conflict"
    )

    cfg = load_config(temp_repo).model_copy(
        update={
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 3,
            "protected_branches": [],
        }
    )
    runner = MockRunner()
    engine, spec_store, _, _ = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)

    # 1. Semantic promotion with add/add conflict (no common ancestor stage 1) fails closed
    # without invoking coding or review LLM.
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-conf",
        title="Promote conflicting integration branch",
        target_branch="main",
        promote_from="feat/promo-conf",
        allowed_paths=["app/promo_shared.py"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick(spec_id=promo.id)
    assert len(runs) == 1
    assert runs[0].phase == RunPhase.NEEDS_HUMAN
    assert runs[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "3-stage" in runs[0].status_reason.lower()
    assert "app/promo_shared.py" in runs[0].status_reason
    assert runner.coding_calls == []
    assert runner.review_calls == []

    # 2. Prefix-only PROMOTE-* without promote_from stays fail-closed even on 3-stage conflicts.
    from forgecruise.engine._conflict_resolve import is_conflict_auto_resolve_eligible

    prefix_only = SpecContract(
        id="PROMOTE-999",
        slug="prefix-only",
        title="Prefix-only spec without promote_from",
        kind=SpecKind.FEAT,
        target_branch="main",
        allowed_paths=["app/service.py"],
    )
    assert is_conflict_auto_resolve_eligible(cfg, prefix_only, eval_spec=prefix_only) is False


def test_regular_spec_conflict_resolution_non_force_push_review_before_push_and_approval_reset(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Regular spec resolves conflict via 2-parent merge, verify+review before non-force push."""
    from forgecruise.models import (
        CodingRequest,
        CodingResult,
        ReviewMode,
        ReviewRequest,
        ReviewResult,
    )

    _commit_on_branch(temp_repo, "main", {"app/conflict_mod.py": "VAL = 0\n"}, "chore: seed")

    timeline: list[str] = []
    push_force_flags: list[bool] = []
    review_requests: list[ReviewRequest] = []
    lesson = Lesson(
        id="LES-009",
        title="Preserve target invariants",
        status=LessonStatus.ACTIVE,
        cue="Resolving merge conflicts",
        guidance="Keep both sides intact.",
    )
    injected_conflict = False

    class _ConflictAndVerifyRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object = None,
        ) -> CodingResult:
            _ = stop_event
            if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                timeline.append("conflict_resolve_llm")
                # Lessons ARE injected into conflict resolution coding runs
                assert any(item.id == "LES-009" for item in lessons)
                (request.worktree_path / "app" / "conflict_mod.py").write_text(
                    "VAL = 3  # combined ours + theirs\n", encoding="utf-8"
                )
                return CodingResult(summary="Resolved merge conflict", duration_ms=15)
            return super().run_coding(request, lessons)

        def run_review(self, request: ReviewRequest, *, stop_event: object = None) -> ReviewResult:
            _ = stop_event
            review_requests.append(request)
            timeline.append(f"review:{request.review_mode.value}")
            return super().run_review(request)

    class _TrackingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("refresh_number") is None:
                push_force_flags.append(bool(kwargs.get("force_push", True)))
                timeline.append(f"push:force={kwargs.get('force_push', True)}")
            return super().ensure_pull_request(**kwargs)

    cfg = load_config(temp_repo).model_copy(
        update={
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "protected_branches": ["main"],
            "default_verify_cmd": "pytest -q",
        }
    )
    runner = _ConflictAndVerifyRunner(
        {
            "FIX-001": MockScenario(
                initial_files={"app/conflict_mod.py": "VAL = 1  # spec\n"},
            )
        }
    )
    host = _TrackingHost(temp_repo, runtime_store)

    class _OrderedSandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str, *, stop_event: object = None):  # type: ignore[no-untyped-def]
            timeline.append("verify")
            return super().run_verify(worktree_path, verify_cmd)

    sandbox = _OrderedSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        lesson_provider=lambda _spec: [lesson],
    )

    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="protected-conflict",
        title="Resolve protected branch conflict safely",
        target_branch="main",
        allowed_paths=["app/conflict_mod.py"],
    )
    spec_store.mark_ready(spec.id)

    # Tick 1: reaches Gate #4 (awaiting approval on protected `main`)
    runs1 = engine.tick(spec_id=spec.id)
    assert len(runs1) == 1
    assert runs1[0].phase == RunPhase.NEEDS_HUMAN
    assert runs1[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    old_head = runs1[0].head_sha
    assert old_head is not None and runs1[0].pr_number is not None
    # Approve old PR, then advance main with a conflicting edit BEFORE landing!
    host.approve_pull_request(pr_number=runs1[0].pr_number, approver="alice")
    target_t = _commit_on_branch(
        temp_repo, "main", {"app/conflict_mod.py": "VAL = 2  # main advance\n"}, "feat: main drift"
    )
    assert not injected_conflict
    timeline.clear()
    push_force_flags.clear()
    review_requests.clear()

    # Tick 2: planner sees conflicted open PR on AWAITING_PR_APPROVAL -> routes to Converge!
    # Converge resolves conflict, runs review (T->candidate FULL + old H->candidate DELTA) AND
    # local verify BEFORE ordinary non-force push (`force_push=False`), clears `pr_approved`,
    # and pauses at Gate #4 awaiting fresh human approval!
    runs2 = engine.tick(spec_id=spec.id)
    assert len(runs2) == 1
    run2 = runs2[0]
    assert run2.phase == RunPhase.NEEDS_HUMAN
    assert run2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert run2.pr_approved is False
    assert run2.head_sha is not None and run2.head_sha != old_head

    # Confirm 2-parent merge commit with exact parents [old_head, target_t]
    parents = _git(temp_repo, "rev-list", "--parents", "-n", "1", run2.head_sha).split()[1:]
    assert parents == [old_head, target_t]

    # Confirm force_push=False and review + verify BOTH ran BEFORE push!
    assert push_force_flags == [False]
    push_idx = timeline.index("push:force=False")
    assert timeline.index("conflict_resolve_llm") < push_idx
    assert timeline.index("verify") < push_idx
    assert any(timeline.index(ev) < push_idx for ev in timeline if ev.startswith("review:"))
    # Full T -> candidate review covered the conflict resolution
    assert any(
        req.review_mode == ReviewMode.DISCOVERY
        and not req.scoped_followup
        and req.base_sha == target_t
        for req in review_requests
    )

    # Fresh human approval now lands cleanly!
    merged = engine.approve_pr(spec.id, approver="bob")
    assert merged.phase == RunPhase.MERGED
    assert "VAL = 3" in _git(temp_repo, "show", "main:app/conflict_mod.py")


def test_host_broken_status_never_triggers_llm_and_unknown_true_resolves_local_conflict(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Clean local probe + host `mergeable=False` skips LLM; host `True` + conflict resolves."""
    from forgecruise.models import CodingRequest, CodingResult

    _git(temp_repo, "branch", "feat/host-bool")
    _commit_on_branch(temp_repo, "feat/host-bool", {"app/hb.py": "HB = 0\n"}, "chore: seed")

    # Part 1: Host reports `mergeable=False` (GitLab broken_status) while local probe is clean.
    class _BrokenStatusHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().ensure_pull_request(**kwargs)
            return pr.model_copy(update={"mergeable": False})

        def get_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().get_pull_request(**kwargs)
            return pr.model_copy(update={"mergeable": False}) if pr is not None else None

    cfg = load_config(temp_repo).model_copy(
        update={"auto_resolve_conflicts": True, "max_conflict_resolve_rounds": 2}
    )
    runner1 = MockRunner({"FIX-001": MockScenario(initial_files={"app/hb.py": "HB = 1\n"})})
    host1 = _BrokenStatusHost(temp_repo, runtime_store)
    engine1, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner1, host=host1
    )
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="broken-status-no-llm",
        title="Clean local probe preserves host mergeability gate",
        target_branch="feat/host-bool",
        allowed_paths=["app/hb.py"],
    )
    spec_store.mark_ready(s1.id)

    runs1 = engine1.tick(spec_id=s1.id)
    assert len(runs1) == 1
    assert runs1[0].phase == RunPhase.NEEDS_HUMAN
    assert runs1[0].needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "preserving host mergeability gate" in runs1[0].status_reason.lower()
    # Only initial coding ran; conflict-resolution LLM was NEVER triggered!
    assert len(runner1.coding_calls) == 1

    # Part 2: Host reports `mergeable=True` (GitHub UNKNOWN) while target has a real conflict.
    class _UnknownTrueHost(LocalGitAdapter):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self._drifted = False

        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().ensure_pull_request(**kwargs)
            if not self._drifted and kwargs.get("refresh_number") is None:
                self._drifted = True
                _commit_on_branch(
                    temp_repo, "feat/host-bool", {"app/hb.py": "HB = 99\n"}, "feat: drift"
                )
            return pr.model_copy(update={"mergeable": True})

        def get_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().get_pull_request(**kwargs)
            return pr.model_copy(update={"mergeable": True}) if pr is not None else None

    call_order: list[str] = []

    class _ResolveRunner(MockRunner):
        def run_coding(
            self, request: CodingRequest, lessons: list[Lesson], **_kw: object
        ) -> CodingResult:
            if request.is_autofix:
                call_order.append("conflict_resolve")
                (request.worktree_path / "app" / "hb.py").write_text(
                    "HB = 101  # resolved\n", encoding="utf-8"
                )
                return CodingResult(summary="Resolved", duration_ms=10)
            call_order.append("initial_coding")
            return super().run_coding(request, lessons)

        def run_review(self, request, **_kw: object):  # type: ignore[no-untyped-def]
            call_order.append("review")
            return super().run_review(request)

    runner2 = _ResolveRunner({"FIX-002": MockScenario(initial_files={"app/hb.py": "HB = 2\n"})})
    host2 = _UnknownTrueHost(temp_repo, runtime_store)
    engine2, _, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner2, host=host2
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unknown-true-resolves",
        title="Local probe detects conflict despite host mergeable=True",
        target_branch="feat/host-bool",
        allowed_paths=["app/hb.py"],
    )
    spec_store.mark_ready(s2.id)

    runs2 = engine2.tick(spec_id=s2.id)
    assert len(runs2) == 1
    assert runs2[0].phase == RunPhase.MERGED
    assert "HB = 101" in _git(temp_repo, "show", "feat/host-bool:app/hb.py")
    # Early local conflict probe resolves BEFORE the first Independent Review!
    assert "conflict_resolve" in call_order and "review" in call_order
    assert call_order.index("conflict_resolve") < call_order.index("review")
    assert call_order.count("review") == 1


def test_promotion_missing_prior_evidence_defers_boundary_resume_and_midflight_loss_pauses_cb(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Missing prior evidence holds boundary resume without consuming grant and pauses via CB."""
    from forgecruise.engine.planner import RESUME_AFTER_BOUNDARY_APPROVAL
    from forgecruise.models import ControlIntentStatus

    class _RecordingHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.pr_spec_ids: list[str] = []

        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            self.pr_spec_ids.append(kwargs["spec"].id)
            return super().ensure_pull_request(**kwargs)

    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/w1.py": "W1 = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/w2.py": "W2 = 2\n"}),
            "FIX-003": MockScenario(initial_files={"app/u3.py": "U3 = 3\n"}),
        }
    )
    cfg = load_config(temp_repo).model_copy(update={"max_concurrent_runs": 2})
    host = _RecordingHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, host=host
    )

    # Wave 1: FIX-001 -> feat/reused-promo -> PROMOTE-001 -> main (merged & archived)
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="reused-w1",
        target_branch="feat/reused-promo",
        base_branch="main",
        allowed_paths=["app/w1.py"],
    )
    spec_store.mark_ready(s1.id)
    assert engine.tick(spec_id=s1.id)[0].phase == RunPhase.MERGED

    p1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="reused-promo-1",
        target_branch="main",
        promote_from="feat/reused-promo",
        integration_review=False,
    )
    spec_store.mark_ready(p1.id)
    assert engine.tick(spec_id=p1.id)[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    p1_merged = engine.approve_pr(p1.id, approver="lead")
    assert p1_merged.phase == RunPhase.MERGED

    # Wave 2: FIX-002 + out-of-band edit so PROMOTE-002 pauses at waivable Gate #2
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="reused-w2",
        target_branch="feat/reused-promo",
        base_branch="main",
        allowed_paths=["app/w2.py"],
    )
    spec_store.mark_ready(s2.id)
    assert engine.tick(spec_id=s2.id)[0].phase == RunPhase.MERGED
    _commit_on_branch(
        temp_repo,
        "feat/reused-promo",
        {"scripts/extra_wave2.sh": "#!/bin/sh\necho wave2\n"},
        "chore: out-of-band wave 2 script",
    )

    p2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="reused-promo-2",
        target_branch="main",
        promote_from="feat/reused-promo",
        integration_review=False,
    )
    spec_store.mark_ready(p2.id)
    host.pr_spec_ids.clear()
    paused_p2 = engine.tick(spec_id=p2.id)[0]
    assert paused_p2.phase == RunPhase.NEEDS_HUMAN
    assert paused_p2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_p2.head_sha is not None
    assert paused_p2.pr_number is None

    # Queue approve-boundary intent for PROMOTE-002 and create an unrelated ready Spec FIX-003.
    intent = engine.request_boundary_approval(
        p2.id, run_id=paused_p2.id, expected_sha=paused_p2.head_sha
    )
    assert intent.status == ControlIntentStatus.PENDING

    _git(temp_repo, "branch", "feat/unrelated", "main")
    unrelated = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="unrelated-ok",
        target_branch="feat/unrelated",
        base_branch="main",
        allowed_paths=["app/u3.py"],
    )
    spec_store.mark_ready(unrelated.id)

    # Simulate missing local RunPhase.MERGED evidence for prior Promotion PROMOTE-001.
    with runtime_store._write_tx():  # noqa: SLF001
        runtime_store._conn.execute(  # noqa: SLF001
            "DELETE FROM runs WHERE id = ?", (p1_merged.id,)
        )

    # 1. Tick dispatches unrelated FIX-003, defers PROMOTE-002 visibly, and NEVER consumes grant!
    tick_runs = engine.tick()
    assert [r.spec_id for r in tick_runs] == [unrelated.id]
    assert tick_runs[0].phase == RunPhase.MERGED
    assert p2.id not in host.pr_spec_ids

    kept_intent = runtime_store.get_intent(intent.id)
    assert kept_intent is not None
    assert kept_intent.status == ControlIntentStatus.PENDING
    still_paused = runtime_store.get_run(paused_p2.id)
    assert still_paused is not None
    assert still_paused.phase == RunPhase.NEEDS_HUMAN
    assert still_paused.boundary_approval is None

    deferred_events = [
        ev
        for ev in runtime_store.list_events()
        if ev.event_type == "scheduler.deferred" and ev.spec_id == p2.id
    ]
    assert len(deferred_events) == 1
    assert p1.id in deferred_events[0].message
    assert "feat/reused-promo -> main" in deferred_events[0].message
    assert "reconcile" in deferred_events[0].message.lower()

    # 2. Loss of local evidence between planning/claim and execution pauses via pause_cb, zero PR.
    runtime_store.create_run(p1_merged)
    plans, deferred = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=p2.id)
    assert deferred == []
    assert len(plans) == 1
    assert plans[0].action == RESUME_AFTER_BOUNDARY_APPROVAL
    claimed = engine.claim_spec_run(plans[0].spec, plan=plans[0])
    assert claimed is not None
    claimed_run, _lessons = claimed

    # Delete PROMOTE-001 merged row during the TOCTOU window after claim and before execution!
    with runtime_store._write_tx():  # noqa: SLF001
        runtime_store._conn.execute(  # noqa: SLF001
            "DELETE FROM runs WHERE id = ?", (p1_merged.id,)
        )
    paused_cb = engine.run_claimed_spec(plans[0].spec, claimed_run, plan=plans[0])
    assert paused_cb.phase == RunPhase.NEEDS_HUMAN
    assert paused_cb.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert p1.id in paused_cb.status_reason
    assert "feat/reused-promo -> main" in paused_cb.status_reason
    assert "reconcile" in paused_cb.status_reason.lower()
    assert paused_cb.pr_number is None
    assert p2.id not in host.pr_spec_ids

    # 3. Also verify ordinary Promotion TOCTOU loss between planning/claim and execution!
    runtime_store.create_run(p1_merged)
    engine.retry_spec(p2.id)
    ord_plans, ord_deferred = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=p2.id)
    assert ord_deferred == []
    assert len(ord_plans) == 1
    assert ord_plans[0].action == "promotion"
    ord_claimed = engine.claim_spec_run(ord_plans[0].spec, plan=ord_plans[0])
    assert ord_claimed is not None
    ord_run, _ = ord_claimed
    with runtime_store._write_tx():  # noqa: SLF001
        runtime_store._conn.execute(  # noqa: SLF001
            "DELETE FROM runs WHERE id = ?", (p1_merged.id,)
        )
    ord_paused_cb = engine.run_claimed_spec(ord_plans[0].spec, ord_run, plan=ord_plans[0])
    assert ord_paused_cb.phase == RunPhase.NEEDS_HUMAN
    assert ord_paused_cb.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert p1.id in ord_paused_cb.status_reason
    assert "feat/reused-promo -> main" in ord_paused_cb.status_reason
    assert "reconcile" in ord_paused_cb.status_reason.lower()
    assert ord_paused_cb.pr_number is None
    assert p2.id not in host.pr_spec_ids

    # 4. Restore PROMOTE-001 local merged evidence -> retry, re-approve boundary, and land cleanly.
    runtime_store.create_run(p1_merged)
    engine.retry_spec(p2.id)
    paused_retry = engine.tick(spec_id=p2.id)[0]
    assert paused_retry.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_retry.head_sha is not None
    engine.request_boundary_approval(
        p2.id, run_id=paused_retry.id, expected_sha=paused_retry.head_sha
    )
    resumed_runs = engine.tick(spec_id=p2.id)
    assert len(resumed_runs) == 1
    assert resumed_runs[0].needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    merged_p2 = engine.approve_pr(p2.id, approver="lead")
    assert merged_p2.phase == RunPhase.MERGED
    assert (temp_repo / "app" / "w2.py").is_file()
    assert (temp_repo / "scripts" / "extra_wave2.sh").is_file()


def _seed_shared_test_file(repo: Path, rel_path: str = "tests/test_shared.py") -> str:
    """Commit a multi-section test file on `main` so top/bottom edits merge cleanly."""
    content = (
        "# top-section\n"
        "def test_top() -> None:\n"
        "    assert 1 + 1 == 2\n"
        "\n"
        "# padding-1\n"
        "# padding-2\n"
        "# padding-3\n"
        "# padding-4\n"
        "# padding-5\n"
        "\n"
        "# bottom-section\n"
        "def test_bottom() -> None:\n"
        "    assert 2 + 2 == 4\n"
    )
    return _commit_on_branch(repo, "main", {rel_path: content}, f"test: seed {rel_path}")


def _edit_shared_test_top(repo: Path, branch: str, rel_path: str, tag: str) -> str:
    prev = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", branch)
    try:
        current = (repo / rel_path).read_text(encoding="utf-8")
        _, sep, rest = current.partition("# padding-1\n")
        assert sep, f"missing padding marker in {rel_path}"
        updated = (
            f"# top-section ({tag})\n"
            "def test_top() -> None:\n"
            f"    assert {len(tag) + 1} > 0\n"
            "\n"
            f"{sep}{rest}"
        )
        (repo / rel_path).write_text(updated, encoding="utf-8")
        _git(repo, "add", rel_path)
        _git(repo, "commit", "-m", f"test: top edit {tag}")
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", prev)


def _edit_shared_test_bottom(repo: Path, branch: str, rel_path: str, tag: str) -> str:
    prev = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", branch)
    try:
        current = (repo / rel_path).read_text(encoding="utf-8")
        head, sep, _ = current.partition("# padding-5\n")
        assert sep, f"missing padding marker in {rel_path}"
        updated = (
            f"{head}{sep}\n"
            f"# bottom-section ({tag})\n"
            "def test_bottom() -> None:\n"
            f"    assert {len(tag) + 2} > 0\n"
        )
        (repo / rel_path).write_text(updated, encoding="utf-8")
        _git(repo, "add", rel_path)
        _git(repo, "commit", "-m", f"test: bottom edit {tag}")
        return _git(repo, "rev-parse", "HEAD")
    finally:
        _git(repo, "checkout", prev)


def test_promotion_trial_merge_target_drift_fails_fast_before_review_and_keeps_worktree_clean(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Test 1: `trial_merge` Promotion fails fast in preflight with 0 review/coding/PR calls."""
    _seed_shared_test_file(temp_repo, "tests/test_shared.py")
    _git(temp_repo, "branch", "feat/enterprise-hooks", "main")
    source_head = _edit_shared_test_bottom(
        temp_repo, "feat/enterprise-hooks", "tests/test_shared.py", "source-v1"
    )
    target_head = _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "target-v1")

    class _CountingHost(LocalGitAdapter):
        def __init__(self, repo_root: Path, store: RuntimeStore) -> None:
            super().__init__(repo_root, store)
            self.pr_calls = 0

        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            self.pr_calls += 1
            return super().ensure_pull_request(**kwargs)

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "pytest -q",
        }
    )
    host = _CountingHost(temp_repo, runtime_store)
    runner = MockRunner()
    engine, spec_store, _, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, host=host
    )

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-hooks-drift",
        title="Promote hooks with target test drift",
        target_branch="main",
        promote_from="feat/enterprise-hooks",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["app/", "tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo.id)

    runs = engine.tick(spec_id=promo.id)
    assert len(runs) == 1
    paused = runs[0]
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert len(runner.review_calls) == 0
    assert len(runner.coding_calls) == 0
    assert host.pr_calls == 0
    assert paused.pr_number is None

    reason = paused.status_reason
    assert "tests/test_shared.py" in reason
    assert "merge 'main' into 'feat/enterprise-hooks'" in reason
    assert "base_sync_strategy: merge_base" in reason
    assert promo.id in reason

    detail = runtime_store.get_run_detail(paused.id)
    assert detail is not None
    pr_sync_steps = [s for s in detail.steps if s.kind == StepKind.PR_SYNC]
    assert len(pr_sync_steps) == 1
    assert pr_sync_steps[0].status == StepStatus.FAILED
    assert pr_sync_steps[0].outcome_code == StepOutcomeCode.PR_MERGE_CONFLICT.value
    assert pr_sync_steps[0].duration_measured is True

    # Branch refs, retained worktree HEAD, and worktree list hygiene (no leaked scratch checkouts)
    assert _git(temp_repo, "rev-parse", "refs/heads/feat/enterprise-hooks") == source_head
    assert _git(temp_repo, "rev-parse", "refs/heads/main") == target_head
    assert paused.worktree_path is not None
    wt_path = Path(paused.worktree_path)
    assert _git(wt_path, "rev-parse", "HEAD") == source_head
    assert _git(wt_path, "status", "--porcelain") == ""
    wt_list = _git(temp_repo, "worktree", "list", "--porcelain")
    assert "trial-merge-scratch" not in wt_list

    # Also verify >5 drifting paths preview truncation (+N more)
    _git(temp_repo, "branch", "feat/many-tests", "main")
    for idx in range(7):
        _seed_shared_test_file(temp_repo, f"tests/test_many_{idx}.py")
    _git(temp_repo, "branch", "-f", "feat/many-tests", "main")
    for idx in range(7):
        _edit_shared_test_bottom(
            temp_repo, "feat/many-tests", f"tests/test_many_{idx}.py", f"src-{idx}"
        )
    for idx in range(7):
        _edit_shared_test_top(temp_repo, "main", f"tests/test_many_{idx}.py", f"tgt-{idx}")

    promo_many = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-many-drift",
        title="Promote many drifting tests",
        target_branch="main",
        promote_from="feat/many-tests",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_many.id)
    paused_many = engine.tick(spec_id=promo_many.id)[0]
    assert paused_many.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "(+2 more)" in paused_many.status_reason
    assert len(runner.review_calls) == 0


def test_promotion_gate2_precedence_and_post_claim_forward_target_drift(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Test 2: Gate #2 beats clean forward drift; post-claim target drift clears approvals."""
    _seed_shared_test_file(temp_repo, "tests/test_shared.py")
    _git(temp_repo, "branch", "feat/gate2-drift", "main")
    _edit_shared_test_bottom(temp_repo, "feat/gate2-drift", "tests/test_shared.py", "src-g2")
    _commit_on_branch(
        temp_repo,
        "feat/gate2-drift",
        {".github/workflows/promo_ci.yml": "name: Promo CI\n"},
        "ci: touch protected path on integration branch",
    )
    # Advance main linearly on shared test file BEFORE initial Promotion run
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "tgt-g2-1")

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "pytest -q",
        }
    )
    runner = MockRunner()
    engine, spec_store, _, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner
    )

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-gate2-precedence",
        title="Promote with Gate #2 violation and target test drift",
        target_branch="main",
        promote_from="feat/gate2-drift",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["app/", "tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo.id)

    # Part A: Initial execute_promotion MUST pause at Gate #2 (never masked by Gate #3 drift!)
    paused_g2 = engine.tick(spec_id=promo.id)[0]
    assert paused_g2.phase == RunPhase.NEEDS_HUMAN
    assert paused_g2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_g2.head_sha is not None
    assert len(runner.review_calls) == 0

    # Approve boundary at that pinned target_sha -> resume fails fast in preflight with 0 reviews!
    engine.request_boundary_approval(promo.id, run_id=paused_g2.id, expected_sha=paused_g2.head_sha)
    resumed_drift = engine.tick(spec_id=promo.id)[0]
    assert resumed_drift.id == paused_g2.id
    assert resumed_drift.phase == RunPhase.NEEDS_HUMAN
    assert resumed_drift.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "tests/test_shared.py" in resumed_drift.status_reason
    assert "merge 'main' into 'feat/gate2-drift'" in resumed_drift.status_reason
    assert len(runner.review_calls) == 0
    resumed_detail = runtime_store.get_run_detail(resumed_drift.id)
    assert resumed_detail is not None
    resumed_pr_sync = [s for s in resumed_detail.steps if s.kind == StepKind.PR_SYNC]
    assert len(resumed_pr_sync) == 1
    assert resumed_pr_sync[0].round_num == paused_g2.autofix_round
    assert resumed_pr_sync[0].status == StepStatus.FAILED
    assert resumed_pr_sync[0].outcome_code == StepOutcomeCode.PR_MERGE_CONFLICT.value
    assert resumed_pr_sync[0].duration_measured is True

    # Part B(i): Post-claim forward target drift when source STILL requires the invalidated grant
    engine.retry_spec(promo.id)
    paused_b1 = engine.tick(spec_id=promo.id)[0]
    assert paused_b1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_b1.head_sha is not None
    engine.request_boundary_approval(promo.id, run_id=paused_b1.id, expected_sha=paused_b1.head_sha)
    plans_b1, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
    assert len(plans_b1) == 1
    claimed_b1 = engine.claim_spec_run(promo, plan=plans_b1[0])
    assert claimed_b1 is not None
    claimed_run_b1, _ = claimed_b1
    # Mark pr_approved=True to prove BOTH boundary_approval and pr_approved are cleared in SQLite
    claimed_run_b1 = runtime_store.update_run(
        claimed_run_b1.model_copy(update={"pr_approved": True})
    )
    prev_rev_b1 = claimed_run_b1.pause_revision
    assert claimed_run_b1.boundary_approval is not None

    # Advance main forward AFTER claim!
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "tgt-g2-post-claim-1")

    resumed_b1 = engine.promotion.resume_promotion_after_boundary_approval(promo, claimed_run_b1)
    assert resumed_b1.id == paused_b1.id
    assert resumed_b1.phase == RunPhase.NEEDS_HUMAN
    assert resumed_b1.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert len(runner.review_calls) == 0
    persisted_b1 = runtime_store.get_run(paused_b1.id)
    assert persisted_b1 is not None
    assert persisted_b1.boundary_approval is None
    assert persisted_b1.pr_approved is False
    assert persisted_b1.pause_revision > prev_rev_b1

    # Part B(ii): Post-claim forward target drift when source PASSES without the invalidated grant
    engine.retry_spec(promo.id)
    paused_b2 = engine.tick(spec_id=promo.id)[0]
    assert paused_b2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_b2.head_sha is not None
    engine.request_boundary_approval(promo.id, run_id=paused_b2.id, expected_sha=paused_b2.head_sha)
    plans_b2, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
    assert len(plans_b2) == 1
    claimed_b2 = engine.claim_spec_run(promo, plan=plans_b2[0])
    assert claimed_b2 is not None
    claimed_run_b2, _ = claimed_b2
    claimed_run_b2 = runtime_store.update_run(
        claimed_run_b2.model_copy(update={"pr_approved": True})
    )
    prev_rev_b2 = claimed_run_b2.pause_revision
    assert claimed_run_b2.boundary_approval is not None

    # Advance main forward on shared test AND authorize the protected path on the spec so
    # `source.passed` holds without the invalidated grant.
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "tgt-g2-post-claim-2")
    promo_authorized = promo.model_copy(
        update={"authorized_protected_paths": [".github/workflows/promo_ci.yml"]}
    )

    resumed_b2 = engine.promotion.resume_promotion_after_boundary_approval(
        promo_authorized, claimed_run_b2
    )
    assert resumed_b2.id == paused_b2.id
    assert resumed_b2.phase == RunPhase.NEEDS_HUMAN
    assert resumed_b2.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "tests/test_shared.py" in resumed_b2.status_reason
    assert "merge 'main' into 'feat/gate2-drift'" in resumed_b2.status_reason
    assert len(runner.review_calls) == 0
    persisted_b2 = runtime_store.get_run(paused_b2.id)
    assert persisted_b2 is not None
    assert persisted_b2.boundary_approval is None
    assert persisted_b2.pr_approved is False
    assert persisted_b2.pause_revision > prev_rev_b2


def test_promotion_target_rollback_lost_prior_squash_and_intact_prior_squash(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Test 3: Rollback/lost-squash beat Gate #2 unconditionally; intact prior squash passes."""
    base_commit_a = _git(temp_repo, "rev-parse", "main")
    _seed_shared_test_file(temp_repo, "tests/test_shared.py")
    _git(temp_repo, "branch", "feat/rollback-branch", "main")
    _edit_shared_test_bottom(temp_repo, "feat/rollback-branch", "tests/test_shared.py", "rb-src")
    _commit_on_branch(
        temp_repo,
        "feat/rollback-branch",
        {".github/workflows/rb_ci.yml": "name: RB CI\n"},
        "ci: add protected file on rollback branch",
    )

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "pytest -q",
        }
    )
    runner = MockRunner()
    engine, spec_store, _, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner
    )

    promo_rb = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-rollback",
        title="Promote rollback precedence",
        target_branch="main",
        promote_from="feat/rollback-branch",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["app/", "tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_rb.id)

    # Part A: Pause at Gate #2 -> approve & claim -> rewind `main` backward to `base_commit_a`.
    # Even though `source` fails Gate #2 without the grant, Gate #3 rollback MUST win!
    paused_rb = engine.tick(spec_id=promo_rb.id)[0]
    assert paused_rb.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_rb.head_sha is not None
    engine.request_boundary_approval(
        promo_rb.id, run_id=paused_rb.id, expected_sha=paused_rb.head_sha
    )
    plans_rb, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo_rb.id)
    claimed_rb = engine.claim_spec_run(promo_rb, plan=plans_rb[0])
    assert claimed_rb is not None
    claimed_run_rb, _ = claimed_rb
    claimed_run_rb = runtime_store.update_run(
        claimed_run_rb.model_copy(update={"pr_approved": True})
    )
    assert claimed_run_rb.boundary_approval is not None

    # Move `main` backward to `base_commit_a` (not a descendant of `run.base_sha`)!
    _git(temp_repo, "reset", "--hard", base_commit_a)

    resumed_rb = engine.promotion.resume_promotion_after_boundary_approval(promo_rb, claimed_run_rb)
    assert resumed_rb.phase == RunPhase.NEEDS_HUMAN
    assert resumed_rb.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "moved backward or diverged" in resumed_rb.status_reason
    assert len(runner.review_calls) == 0
    persisted_rb = runtime_store.get_run(paused_rb.id)
    assert persisted_rb is not None
    assert persisted_rb.boundary_approval is None
    assert persisted_rb.pr_approved is False

    # Part B & C: Prior squashed Promotion head — intact vs post-claim rewound past squash
    pre_squash_main = _git(temp_repo, "rev-parse", "main")
    _git(temp_repo, "branch", "feat/squash-train", "main")
    prior_head = _commit_on_branch(
        temp_repo,
        "feat/squash-train",
        {"app/wave1.py": "W1 = 1\n"},
        "feat: wave 1 on squash train",
    )
    # Simulate squash landing of PROMOTE-001 on `main` (prior_head is NOT an ancestor of main!)
    squash_merge_sha = _commit_on_branch(
        temp_repo,
        "main",
        {"app/wave1.py": "W1 = 1\n"},
        "feat: squash land wave 1 (PROMOTE-001)",
    )
    promo1 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-squash-w1",
        title="Wave 1 squash promotion",
        target_branch="main",
        promote_from="feat/squash-train",
        merge_strategy=MergeStrategy.SQUASH,
        wait_for_branch_specs=False,
    )
    runtime_store.create_run(
        RunRecord(
            id=runtime_store.next_run_id(),
            spec_id=promo1.id,
            phase=RunPhase.MERGED,
            stage=RunStage.CONVERGE,
            branch_name="feat/squash-train",
            target_branch="main",
            head_sha=prior_head,
            merge_sha=squash_merge_sha,
        )
    )
    spec_store.archive_spec(promo1.id)

    # Wave 2 on feat/squash-train adds app/wave2.py + protected CI file
    _commit_on_branch(
        temp_repo,
        "feat/squash-train",
        {
            "app/wave2.py": "W2 = 2\n",
            ".github/workflows/w2_ci.yml": "name: Wave2 CI\n",
        },
        "feat: wave 2 with protected CI edit",
    )
    promo2 = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-squash-w2",
        title="Wave 2 promotion after prior squash",
        target_branch="main",
        promote_from="feat/squash-train",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["app/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo2.id)

    # Initial execute_promotion resolves audit_base_sha = prior_head (intact prior squash!).
    # Preflight MUST honor `_is_prior_squash_base_intact` instead of falsely raising rollback,
    # so Wave 2 pauses cleanly at Gate #2 for `.github/workflows/w2_ci.yml`!
    paused_sq = engine.tick(spec_id=promo2.id)[0]
    assert paused_sq.base_sha == prior_head
    assert paused_sq.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_sq.head_sha is not None
    assert paused_sq.worktree_path is not None

    # Part C: Directly confirm preflight honors intact prior squash when source passes too
    _, env_sq, digest_sq = engine.promotion.compute_promotion_envelope_and_digest(
        promo2.model_copy(update={"authorized_protected_paths": [".github/workflows/w2_ci.yml"]}),
        source_sha=paused_sq.head_sha,
        target_sha=squash_merge_sha,
        audit_base_sha=prior_head,
    )
    preflight_intact = engine.runtime.preflight_promotion_target_drift(
        promo2.model_copy(update={"authorized_protected_paths": [".github/workflows/w2_ci.yml"]}),
        paused_sq,
        Path(paused_sq.worktree_path),
        target_sha=squash_merge_sha,
        digest=digest_sq,
        envelope=env_sq,
    )
    assert preflight_intact is None

    # Part B: Approve & claim Wave 2, then rewind `main` past the prior squash merge commit!
    # `_prior_promoted_source_heads` raises WorkspaceError -> clears BOTH approvals in SQLite!
    engine.request_boundary_approval(
        promo2.id, run_id=paused_sq.id, expected_sha=paused_sq.head_sha
    )
    plans_sq, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo2.id)
    claimed_sq = engine.claim_spec_run(promo2, plan=plans_sq[0])
    assert claimed_sq is not None
    claimed_run_sq, _ = claimed_sq
    claimed_run_sq = runtime_store.update_run(
        claimed_run_sq.model_copy(update={"pr_approved": True})
    )
    assert claimed_run_sq.boundary_approval is not None

    _git(temp_repo, "reset", "--hard", pre_squash_main)

    resumed_lost_sq = engine.promotion.resume_promotion_after_boundary_approval(
        promo2, claimed_run_sq
    )
    assert resumed_lost_sq.phase == RunPhase.NEEDS_HUMAN
    assert resumed_lost_sq.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert promo1.id in resumed_lost_sq.status_reason
    assert len(runner.review_calls) == 0
    persisted_sq = runtime_store.get_run(paused_sq.id)
    assert persisted_sq is not None
    assert persisted_sq.boundary_approval is None
    assert persisted_sq.pr_approved is False


def test_promotion_preflight_non_sensitive_drift_remediation_merge_base_and_no_review(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Test 4: Non-sensitive drift, merge remediation, merge_base, and no-review skip."""
    _seed_shared_test_file(temp_repo, "tests/test_shared.py")
    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "boundary_policy": BoundaryPolicyConfig(
                allowed_paths_mode=AllowedPathsMode.ADVISORY,
                test_integrity_mode=IntegrityMode.AUDIT,
            ),
            "default_verify_cmd": "pytest -q",
        }
    )
    runner = MockRunner()
    engine, spec_store, _, _sandbox = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner
    )

    # 1. Unrelated non-review-sensitive target commit passes preflight and lands cleanly
    _git(temp_repo, "branch", "feat/unrelated-ok", "main")
    _edit_shared_test_bottom(temp_repo, "feat/unrelated-ok", "tests/test_shared.py", "unrel-src")
    _commit_on_branch(
        temp_repo, "main", {"docs/unrelated.md": "# Unrelated docs\n"}, "docs: unrelated change"
    )
    promo_unrel = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-unrelated-ok",
        title="Promote with unrelated target commit",
        target_branch="main",
        promote_from="feat/unrelated-ok",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_unrel.id)
    run_unrel = engine.tick(spec_id=promo_unrel.id)[0]
    assert run_unrel.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert engine.approve_pr(promo_unrel.id, approver="lead").phase == RunPhase.MERGED

    # 2. Shared test drift fails fast -> merging `main` into `promote_from` unblocks cleanly
    _git(temp_repo, "branch", "feat/merge-remediate", "main")
    _edit_shared_test_bottom(temp_repo, "feat/merge-remediate", "tests/test_shared.py", "remed-src")
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "remed-tgt")

    promo_remed = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-remediate",
        title="Promote remediated by merging target into source",
        target_branch="main",
        promote_from="feat/merge-remediate",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        allowed_paths=["tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_remed.id)
    runner.review_calls.clear()
    blocked_remed = engine.tick(spec_id=promo_remed.id)[0]
    assert blocked_remed.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "tests/test_shared.py" in blocked_remed.status_reason
    assert "merge 'main' into 'feat/merge-remediate'" in blocked_remed.status_reason
    assert len(runner.review_calls) == 0

    # Engineer follows remediation: merge `main` into `feat/merge-remediate`, then retry
    assert blocked_remed.worktree_path is not None
    _git(Path(blocked_remed.worktree_path), "merge", "--no-edit", "main")
    engine.retry_spec(promo_remed.id)
    unblocked_remed = engine.tick(spec_id=promo_remed.id)[0]
    assert unblocked_remed.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len(runner.review_calls) >= 1
    assert engine.approve_pr(promo_remed.id, approver="lead").phase == RunPhase.MERGED

    # 3. `base_sync_strategy: merge_base` skips trial_merge preflight and lands cleanly
    _git(temp_repo, "branch", "feat/mb-remediate", "main")
    _edit_shared_test_bottom(temp_repo, "feat/mb-remediate", "tests/test_shared.py", "mb-src")
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "mb-tgt")

    promo_mb = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-mb-ok",
        title="Promote using merge_base strategy",
        target_branch="main",
        promote_from="feat/mb-remediate",
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
        allowed_paths=["tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_mb.id)
    run_mb = engine.tick(spec_id=promo_mb.id)[0]
    assert run_mb.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert engine.approve_pr(promo_mb.id, approver="lead").phase == RunPhase.MERGED

    # 4. `integration_review: false` skips preflight cleanly even with shared test drift
    _git(temp_repo, "branch", "feat/no-review-ok", "main")
    _edit_shared_test_bottom(temp_repo, "feat/no-review-ok", "tests/test_shared.py", "norev-src")
    _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "norev-tgt")

    promo_norev = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-no-review-ok",
        title="Promote with integration_review disabled",
        target_branch="main",
        promote_from="feat/no-review-ok",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        integration_review=False,
        allowed_paths=["tests/"],
        wait_for_branch_specs=False,
    )
    spec_store.mark_ready(promo_norev.id)
    runner.review_calls.clear()
    run_norev = engine.tick(spec_id=promo_norev.id)[0]
    assert run_norev.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert len(runner.review_calls) == 0
    assert engine.approve_pr(promo_norev.id, approver="lead").phase == RunPhase.MERGED

    # 5. Verify `_review_merge_signals` preserves original wording for non-promotion & merge_base
    import pytest
    from forgecruise.engine._runtime import MergeTrial
    from forgecruise.workspace import WorkspaceError

    _git(temp_repo, "branch", "feat/wording-check", "main")
    w_base = _git(temp_repo, "rev-parse", "main")
    w_head = _edit_shared_test_bottom(
        temp_repo, "feat/wording-check", "tests/test_shared.py", "word-src"
    )
    w_target = _edit_shared_test_top(temp_repo, "main", "tests/test_shared.py", "word-tgt")
    probe = engine.sandbox.probe_merge_tree(w_target, w_head)
    assert probe.status == "clean" and probe.tree_oid is not None
    w_merged = _git(
        temp_repo,
        "commit-tree",
        probe.tree_oid,
        "-p",
        w_target,
        "-p",
        w_head,
        "-m",
        "wording check merge",
    )
    w_run = RunRecord(
        id="run-wording",
        spec_id="FIX-999",
        phase=RunPhase.VERIFYING,
        branch_name="feat/wording-check",
        target_branch="main",
        base_sha=w_base,
        head_sha=w_head,
    )
    w_trial = MergeTrial(w_target, w_head, w_merged, "digest")
    with (
        engine.sandbox._verification_checkout(w_head) as src_checkout,  # noqa: SLF001
        engine.sandbox._verification_checkout(w_merged) as checkout,  # noqa: SLF001
    ):
        for non_tm_spec in (
            SpecContract(
                id="FIX-999",
                slug="regular-spec",
                kind=SpecKind.FIX,
                title="Regular spec",
                target_branch="main",
                allowed_paths=["tests/"],
            ),
            SpecContract(
                id="PROMOTE-999",
                slug="mb-promo",
                kind=SpecKind.FEAT,
                title="Merge-base promo",
                target_branch="main",
                promote_from="feat/wording-check",
                base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
                allowed_paths=["tests/"],
            ),
        ):
            src_chk = engine.sandbox.check_path_boundaries(src_checkout, w_base, non_tm_spec)
            mrg_chk = engine.sandbox.check_path_boundaries(checkout, w_target, non_tm_spec)
            with pytest.raises(
                WorkspaceError,
                match=(
                    r"^Target-relative merge changed review-sensitive test, control, "
                    r"or advisory files; retry to re-audit against the updated target branch\.$"
                ),
            ):
                engine.runtime._review_merge_signals(  # noqa: SLF001
                    w_run, non_tm_spec, checkout, w_trial, src_chk, mrg_chk
                )

        # Budget-warning-only drift omits path list cleanly on trial_merge Promotion
        budget_spec = SpecContract(
            id="PROMOTE-998",
            slug="budget-only-promo",
            kind=SpecKind.FEAT,
            title="Budget warning only promo",
            target_branch="main",
            promote_from="feat/wording-check",
            base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
            allowed_paths=["tests/"],
        )
        from forgecruise.models import DiffBudgetStats, PathBoundaryCheck

        src_budget = PathBoundaryCheck(
            passed=True, diff_stats=DiffBudgetStats(exceeds_budget=False)
        )
        mrg_budget = PathBoundaryCheck(passed=True, diff_stats=DiffBudgetStats(exceeds_budget=True))
        with pytest.raises(
            WorkspaceError,
            match=(
                r"^Target-relative merge changed review-sensitive test, control, or advisory "
                r"files; merge 'main' into 'feat/wording-check' \(or set base_sync_strategy: "
                r"merge_base\) and retry Promotion PROMOTE-998\.$"
            ),
        ):
            engine.runtime._review_merge_signals(  # noqa: SLF001
                w_run, budget_spec, checkout, w_trial, src_budget, mrg_budget
            )


def test_rebase_replay_classifies_merge_tree_errors_vs_conflicts_and_preserves_promo_wrapper(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Rebase replay distinguishes conflicts (1) from errors (128/129/malformed 0) cleanly."""
    import pytest
    from forgecruise.workspace import WorkspaceError

    engine, spec_store, _runner, _sandbox = _build_engine(temp_repo, runtime_store)

    _git(temp_repo, "branch", "feat/rebase-err", "main")
    base_sha = _git(temp_repo, "rev-parse", "main")
    head_sha = _commit_on_branch(
        temp_repo,
        "feat/rebase-err",
        {"app/replay_ok.py": "VAL = 42\n"},
        "feat: branch commit for rebase replay",
    )
    target_sha = _commit_on_branch(
        temp_repo,
        "main",
        {"app/main_other.py": "OTHER = 1\n"},
        "chore: advance main independently",
    )

    # Compute genuine expected merged tree via real git merge-tree (baseline on capable Git)
    probe = engine.sandbox.probe_merge_tree(target_sha, head_sha)
    assert probe.status == "clean" and probe.tree_oid is not None
    expected_tree = probe.tree_oid
    engine.runtime._verify_promotion_rebase_replay_tree(  # noqa: SLF001
        target_sha, head_sha, expected_tree
    )
    assert _git(temp_repo, "rev-parse", "refs/heads/main") == target_sha

    real_run_target_git = engine.runtime.run_target_git
    injected: list[subprocess.CompletedProcess[str]] = []

    def _stub_run_target_git(
        args: list[str], *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "merge-tree" and injected:
            return injected.pop(0)
        return real_run_target_git(args, check=check)

    engine.runtime.run_target_git = _stub_run_target_git  # type: ignore[method-assign]

    cases = [
        (
            subprocess.CompletedProcess(
                ["merge-tree"],
                1,
                f"{'e' * 40}\napp/replay_ok.py\n\nCONFLICT (content): Merge conflict\n",
                "",
            ),
            ("Rebase replay conflict", "CONFLICT (content)"),
            ("Promotion rebase replay", "Git 2.40+"),
        ),
        (
            subprocess.CompletedProcess(
                ["merge-tree"],
                129,
                "",
                "error: unknown option `merge-base'\n"
                "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n",
            ),
            ("Rebase replay failed", "exit 129", "Git 2.40+", "'squash'"),
            ("Promotion rebase replay", "conflict"),
        ),
        (
            subprocess.CompletedProcess(
                ["merge-tree"],
                129,
                "",
                "error: unknown option `bogus-opt'\n"
                "usage: git merge-tree [--write-tree] [<options>] <branch1> <branch2>\n"
                "    --[no-]merge-base <commit>\n",
            ),
            ("Rebase replay failed", "exit 129", "bogus-opt"),
            ("Promotion rebase replay", "Git 2.40+", "conflict"),
        ),
        (
            subprocess.CompletedProcess(["merge-tree"], 128, "", "fatal: corrupt object\n"),
            ("Rebase replay failed", "exit 128", "fatal: corrupt object"),
            ("Promotion rebase replay", "conflict", "Git 2.40+"),
        ),
        (
            subprocess.CompletedProcess(["merge-tree"], 0, "malformed-output\n", ""),
            ("Rebase replay failed", "malformed tree OID"),
            ("Promotion rebase replay", "conflict"),
        ),
    ]

    for fake_proc, expected_substrings, forbidden_substrings in cases:
        injected.append(fake_proc)
        with pytest.raises(WorkspaceError) as exc_info:
            engine.runtime._verify_promotion_rebase_replay_tree(  # noqa: SLF001
                target_sha, head_sha, expected_tree
            )
        msg = str(exc_info.value)
        for sub in expected_substrings:
            assert sub in msg, f"Expected {sub!r} in {msg!r}"
        for forbidden in forbidden_substrings:
            assert forbidden.lower() not in msg.lower(), f"Unexpected {forbidden!r} in {msg!r}"
        assert _git(temp_repo, "rev-parse", "refs/heads/main") == target_sha

    # Verify Promotion outer wrapper preserves `"Cannot audit Promotion rebase replay: ..."`
    _git(temp_repo, "branch", "feat/promo-wrap", target_sha)
    wrap_a = _commit_on_branch(
        temp_repo,
        "feat/promo-wrap",
        {"app/wrap_a.py": "A = 1\n"},
        "feat: wrap commit A",
    )
    _git(temp_repo, "branch", "feat/promo-wrap-side", target_sha)
    wrap_side = _commit_on_branch(
        temp_repo,
        "feat/promo-wrap-side",
        {"app/wrap_b.py": "B = 2\n"},
        "feat: wrap commit B",
    )
    _git(temp_repo, "checkout", "feat/promo-wrap")
    _git(temp_repo, "merge", "--no-ff", wrap_side, "-m", "merge side into promo-wrap")
    wrap_head = _git(temp_repo, "rev-parse", "HEAD")
    _git(temp_repo, "checkout", "main")
    assert wrap_a != wrap_head

    promo_spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-wrap-check",
        title="Promotion rebase wrapper check",
        target_branch="main",
        promote_from="feat/promo-wrap",
        merge_strategy=MergeStrategy.REBASE,
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(promo_spec.id)
    promo_run = RunRecord(
        id="run-promo-wrap",
        spec_id=promo_spec.id,
        phase=RunPhase.VERIFYING,
        branch_name="feat/promo-wrap",
        target_branch="main",
        base_sha=target_sha,
        head_sha=wrap_head,
    )
    runtime_store.upsert_spec(spec_store.get_spec(promo_spec.id))
    runtime_store.create_run(promo_run)
    injected.append(
        subprocess.CompletedProcess(
            ["merge-tree"],
            129,
            "",
            "error: unknown option `merge-base'\nusage: git merge-tree\n",
        )
    )
    paused = engine.runtime.audit_promotion(promo_spec, promo_run, target_sha, stop_event=None)
    assert isinstance(paused, RunRecord)
    assert paused.phase == RunPhase.NEEDS_HUMAN
    assert paused.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert paused.status_reason is not None
    assert "Cannot audit Promotion rebase replay:" in paused.status_reason
    assert "Rebase replay failed" in paused.status_reason
    assert "Git 2.40+" in paused.status_reason
    assert "conflict" not in paused.status_reason.lower()
    assert _git(temp_repo, "rev-parse", "refs/heads/main") == target_sha
    assert base_sha != target_sha


def test_promotion_common_ancestor_conflict_resolves_two_parent_clears_grants(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Eligible Promotion pure-text conflict commits [H, T], clears grants, verifies pre-push."""
    from forgecruise.engine._coding import SpecImmutabilityGuard
    from forgecruise.engine._conflict_resolve import resolve_merge_conflict
    from forgecruise.models import (
        BoundaryApprovalGrant,
        CodingRequest,
        CodingResult,
        ReviewMode,
        ReviewRequest,
        ReviewResult,
    )

    timeline: list[str] = []
    push_force_flags: list[tuple[str, bool]] = []
    review_requests: list[ReviewRequest] = []

    class _PromoResolveRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object = None,
        ) -> CodingResult:
            _ = stop_event
            if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                timeline.append("conflict_resolve_llm")
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"hi+hola {name}"\n',
                    encoding="utf-8",
                )
                return CodingResult(summary="Resolved promotion conflict", duration_ms=12)
            return super().run_coding(request, lessons)

        def run_review(self, request: ReviewRequest, *, stop_event: object = None) -> ReviewResult:
            _ = stop_event
            review_requests.append(request)
            timeline.append(f"review:{request.review_mode.value}")
            return super().run_review(request)

    class _TrackingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("refresh_number") is None:
                head_arg = str(kwargs.get("head_sha") or "")
                force_arg = bool(kwargs.get("force_push", True))
                push_force_flags.append((head_arg, force_arg))
                timeline.append(f"push:{head_arg[:8]}:force={force_arg}")
            return super().ensure_pull_request(**kwargs)

    class _OrderedSandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str, **kwargs: object):  # type: ignore[no-untyped-def]
            timeline.append("verify")
            return super().run_verify(worktree_path, verify_cmd, **kwargs)  # type: ignore[arg-type]

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: object
        ):  # type: ignore[no-untyped-def]
            timeline.append("verify")
            return super().run_verify_with_trial_merge(
                worktree_path,
                target_branch,
                verify_cmd,
                **kwargs,  # type: ignore[arg-type]
            )

    cfg = load_config(temp_repo).model_copy(
        update={
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "promotion_autofix": True,
            "protected_branches": ["main"],
            "default_verify_cmd": "true",
        }
    )
    runner = _PromoResolveRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return f"hi {name}"\n'
                }
            )
        }
    )
    host = _TrackingHost(temp_repo, runtime_store)
    sandbox = _OrderedSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="edit-greet-promo",
        target_branch="feat/promo-ok",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick(spec_id=sub.id)[0].phase == RunPhase.MERGED
    old_head = _git(temp_repo, "rev-parse", "refs/heads/feat/promo-ok")

    # Conflicting common-ancestor edit on protected `main`
    target_t = _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"hola {name}"\n'},
        "feat: conflicting greet on main",
    )

    # Promotion Spec has empty allowed_paths -> relies strictly on live aggregated member envelope!
    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-resolve-ok",
        target_branch="main",
        promote_from="feat/promo-ok",
        verify_cmd="true",
    )
    spec_store.mark_ready(promo.id)
    timeline.clear()
    push_force_flags.clear()
    review_requests.clear()

    runs = engine.tick(spec_id=promo.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.phase == RunPhase.NEEDS_HUMAN
    assert run.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert run.pr_approved is False
    assert run.boundary_approval is None
    assert run.head_sha is not None and run.head_sha != old_head

    # Exact 2-parent merge commit [H, T]
    parents = _git(temp_repo, "rev-list", "--parents", "-n", "1", run.head_sha).split()[1:]
    assert parents == [old_head, target_t]

    # Resolved merge commit M was pushed with force_push=False ONLY AFTER review + verify
    resolved_push_tag = f"push:{run.head_sha[:8]}:force=False"
    assert resolved_push_tag in timeline
    push_idx = timeline.index(resolved_push_tag)
    assert timeline.index("conflict_resolve_llm") < push_idx
    assert timeline.index("verify") < push_idx
    assert any(timeline.index(ev) < push_idx for ev in timeline if ev.startswith("review:"))
    assert all(force is False for _sha, force in push_force_flags)
    # Only post-conflict review ran (zero wasted pre-conflict review!)
    assert len(review_requests) == 1
    assert review_requests[0].review_mode == ReviewMode.DISCOVERY
    assert review_requests[0].base_sha == target_t

    # Fresh human approval lands cleanly onto protected main
    merged = engine.approve_pr(promo.id, approver="lead")
    assert merged.phase == RunPhase.MERGED
    assert "hi+hola" in _git(temp_repo, "show", "main:app/service.py")

    # Verify stale BoundaryApprovalGrant + pr_approved are cleared atomically by resolver
    _git(temp_repo, "branch", "feat/promo-grant-clear", "main")
    grant_h = _commit_on_branch(
        temp_repo,
        "feat/promo-grant-clear",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"g-ours {name}"\n'},
        "feat: grant branch edit",
    )
    grant_t = _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"g-theirs {name}"\n'},
        "feat: main edit for grant clear",
    )
    grant_promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promote-grant-clear",
        target_branch="main",
        promote_from="feat/promo-grant-clear",
        allowed_paths=["app/service.py"],
        wait_for_branch_specs=False,
    )
    wt_grant, base_g, head_g = sandbox.prepare_promotion_worktree(
        grant_promo.id, "feat/promo-grant-clear", "main"
    )
    assert head_g == grant_h
    stale_grant = BoundaryApprovalGrant(
        run_id="run-grant-clear",
        base_sha=base_g,
        head_sha=grant_h,
        spec_sha="0" * 64,
        policy_digest="1" * 64,
        approved_at="2026-01-01T00:00:00Z",
    )
    grant_run = runtime_store.create_run(
        RunRecord(
            id="run-grant-clear",
            spec_id=grant_promo.id,
            phase=RunPhase.VERIFYING,
            branch_name="feat/promo-grant-clear",
            target_branch="main",
            base_sha=base_g,
            head_sha=grant_h,
            worktree_path=str(wt_grant),
            pr_approved=True,
            boundary_approval=stale_grant,
        )
    )
    try:
        res = resolve_merge_conflict(
            engine.runtime,
            spec=grant_promo,
            eval_spec=grant_promo,
            run=grant_run,
            worktree_path=wt_grant,
            target_sha=grant_t,
            head_sha=grant_h,
            round_num=0,
            active_lessons=[],
            immutability_guard=SpecImmutabilityGuard(spec_store, grant_promo),
            coding_runner=runner,
            stage="converge",
            handoff_stage=HandoffStage.CONVERGE,
        )
        assert res.resolved is True
        persisted = runtime_store.get_run(grant_run.id)
        assert persisted is not None
        assert persisted.boundary_approval is None
        assert persisted.pr_approved is False
        assert persisted.base_sha == grant_t
        assert persisted.head_sha == res.head_sha
    finally:
        sandbox.cleanup_worktree(wt_grant)


def test_promotion_step5_landing_and_merge_base_conflicts_route_through_bounded_fix_flow(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Step 5 drift, landing drift, and merge_base Promotion conflicts resolve via bounded fix."""
    from forgecruise.models import CodingRequest, CodingResult, ReviewRequest, ReviewResult

    def _make_resolver(
        initial_scenarios: dict[str, MockScenario],
        *,
        on_review: object = None,
        resolved_content: str = 'def greet(name: str) -> str:\n    return f"merged {name}"\n',
    ) -> MockRunner:
        class _Runner(MockRunner):
            def run_coding(
                self, request: CodingRequest, lessons: list[Lesson], **_kw: object
            ) -> CodingResult:
                if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                    (request.worktree_path / "app" / "service.py").write_text(
                        resolved_content, encoding="utf-8"
                    )
                    return CodingResult(summary="Resolved conflict", duration_ms=10)
                return super().run_coding(request, lessons)

            def run_review(self, request: ReviewRequest, **_kw: object) -> ReviewResult:
                if callable(on_review):
                    on_review(request)
                return super().run_review(request)

        return _Runner(initial_scenarios)

    cfg = load_config(temp_repo).model_copy(
        update={
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "promotion_autofix": True,
            "protected_branches": [],
            "default_verify_cmd": "true",
        }
    )

    # Part A: Step 5 target-drift conflict introduced during Holistic Review under trial_merge
    drifted_step5 = False

    def _drift_during_review(_req: ReviewRequest) -> None:
        nonlocal drifted_step5
        if not drifted_step5:
            drifted_step5 = True
            _commit_on_branch(
                temp_repo,
                "main",
                {
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"step5-main {name}"\n'
                    )
                },
                "feat: main drift during review",
            )

    runner_a = _make_resolver(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"step5-src {name}"\n'
                    )
                }
            )
        },
        on_review=_drift_during_review,
        resolved_content='def greet(name: str) -> str:\n    return f"step5-resolved {name}"\n',
    )
    engine_a, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner_a
    )
    sub_a = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="step5-member",
        target_branch="feat/promo-step5",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub_a.id)
    assert engine_a.tick(spec_id=sub_a.id)[0].phase == RunPhase.MERGED

    promo_a = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-step5",
        target_branch="main",
        promote_from="feat/promo-step5",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        verify_cmd="true",
    )
    spec_store.mark_ready(promo_a.id)
    runs_a = engine_a.tick(spec_id=promo_a.id)
    assert len(runs_a) == 1
    assert runs_a[0].phase == RunPhase.MERGED
    assert drifted_step5 is True
    assert "step5-resolved" in _git(temp_repo, "show", "main:app/service.py")

    # Part B: Landing target-drift conflict inside MergeQueue.land() re-enters ConvergenceLoop
    drifted_land = False
    pr_bodies_seen: list[str] = []

    class _LandingDriftHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("body"):
                pr_bodies_seen.append(str(kwargs["body"]))
            return super().ensure_pull_request(**kwargs)

        def get_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal drifted_land
            pr = super().get_pull_request(**kwargs)
            # Trigger conflict right when MergeQueue.land() enters its lock-refresh lookup
            # (pr_number already created, head_sha matches feat/promo-land).
            if (
                not drifted_land
                and pr is not None
                and pr.branch_name == "feat/promo-land"
                and kwargs.get("pr_number") == pr.number
            ):
                # Wait until after Step 5 CI poll (2nd lookup on this PR) so drift hits land().
                self._land_lookups = getattr(self, "_land_lookups", 0) + 1
                if self._land_lookups >= 2:
                    drifted_land = True
                    _commit_on_branch(
                        temp_repo,
                        "main",
                        {
                            "app/service.py": (
                                'def greet(name: str) -> str:\n    return f"land-main {name}"\n'
                            )
                        },
                        "feat: main drift at landing",
                    )
                    pr = super().get_pull_request(**kwargs)
            return pr

    runner_b = _make_resolver(
        {
            "FIX-002": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"land-src {name}"\n'
                    )
                }
            )
        },
        resolved_content='def greet(name: str) -> str:\n    return f"land-resolved {name}"\n',
    )
    host_b = _LandingDriftHost(temp_repo, runtime_store)
    engine_b, _, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner_b, host=host_b
    )
    sub_b = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="land-member",
        target_branch="feat/promo-land",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub_b.id)
    assert engine_b.tick(spec_id=sub_b.id)[0].phase == RunPhase.MERGED

    promo_b = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-land",
        target_branch="main",
        promote_from="feat/promo-land",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        verify_cmd="true",
    )
    spec_store.mark_ready(promo_b.id)
    runs_b = engine_b.tick(spec_id=promo_b.id)
    assert len(runs_b) == 1
    assert runs_b[0].phase == RunPhase.MERGED
    assert drifted_land is True
    assert "land-resolved" in _git(temp_repo, "show", "main:app/service.py")
    assert any(sub_b.id in body for body in pr_bodies_seen)

    # Part C: base_sync_strategy=merge_base conflict routes through bounded conflict fix flow
    runner_c = _make_resolver(
        {
            "FIX-003": MockScenario(
                initial_files={
                    "app/service.py": 'def greet(name: str) -> str:\n    return f"mb-src {name}"\n'
                }
            )
        },
        resolved_content='def greet(name: str) -> str:\n    return f"mb-resolved {name}"\n',
    )
    engine_c, _, _, _ = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner_c)
    sub_c = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="mb-member",
        target_branch="feat/promo-mb-conf",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub_c.id)
    assert engine_c.tick(spec_id=sub_c.id)[0].phase == RunPhase.MERGED
    _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"mb-main {name}"\n'},
        "feat: main conflict for merge_base",
    )

    promo_c = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-mb-conf",
        target_branch="main",
        promote_from="feat/promo-mb-conf",
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
        verify_cmd="true",
    )
    spec_store.mark_ready(promo_c.id)
    runs_c = engine_c.tick(spec_id=promo_c.id)
    assert len(runs_c) == 1
    assert runs_c[0].phase == RunPhase.MERGED
    assert "mb-resolved" in _git(temp_repo, "show", "main:app/service.py")


def _diverge_promotion_target(repo: Path) -> str:
    """Replace the fixture's main with a conflicting sibling of the audited tip."""
    _git(repo, "branch", "-m", "main", "audited-main")
    _git(repo, "checkout", "-b", "main", "audited-main^")
    return _commit_on_branch(
        repo, "main", {"app/service.py": "value = 'diverged'\n"}, "divergent target"
    )


def test_promotion_conflict_rechecks_history_after_boundary_resume_preflight(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    from unittest.mock import patch

    base = _commit_on_branch(temp_repo, "main", {"base.txt": "audit\n"}, "audited target")
    _git(temp_repo, "branch", "feat/resume", base)
    head = _commit_on_branch(
        temp_repo,
        "feat/resume",
        {"app/service.py": "value = 'source'\n", "tests/extra.py": "# protected\n"},
        "promotion source",
    )
    engine, specs, runner, sandbox = _build_engine(temp_repo, runtime_store)
    promo = specs.create_spec(
        kind=SpecKind.FEAT,
        slug="resume-diverged",
        target_branch="main",
        promote_from="feat/resume",
        allowed_paths=["app/", "tests/"],
        wait_for_branch_specs=False,
        base_sync_strategy=BaseSyncStrategy.MERGE_BASE,
        verify_cmd="true",
    )
    specs.mark_ready(promo.id)
    paused = engine.tick(spec_id=promo.id)[0]
    assert paused.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    engine.request_boundary_approval(promo.id, run_id=paused.id, expected_sha=head)
    plans, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
    claim = engine.claim_spec_run(promo, plan=plans[0])
    assert claim is not None
    run = runtime_store.update_run(claim[0].model_copy(update={"pr_approved": True}))
    assert run.boundary_approval is not None
    merge = sandbox.merge_target_into_worktree

    def merge_after_divergence(path: Path, branch: str) -> tuple[bool, str, str]:
        _diverge_promotion_target(temp_repo)
        return merge(path, branch)

    with patch.object(sandbox, "merge_target_into_worktree", merge_after_divergence):
        result = engine.promotion.resume_promotion_after_boundary_approval(
            specs.get_spec(promo.id), run
        )
    assert result.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "moved backward or diverged" in result.status_reason
    assert not runner.coding_calls and not runner.review_calls
    persisted = runtime_store.get_run(run.id)
    assert persisted is not None
    assert (persisted.base_sha, persisted.head_sha) == (base, head)
    assert persisted.boundary_approval is None and not persisted.pr_approved


def test_awaiting_promotion_conflict_on_diverged_target_is_not_dispatched(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    base = _commit_on_branch(temp_repo, "main", {"base.txt": "audit\n"}, "audited target")
    _git(temp_repo, "branch", "feat/await", base)
    head = _commit_on_branch(
        temp_repo, "feat/await", {"app/service.py": "value = 'source'\n"}, "promotion source"
    )
    engine, specs, runner, sandbox = _build_engine(temp_repo, runtime_store)
    promo = specs.create_spec(
        kind=SpecKind.FEAT,
        slug="await-diverged",
        target_branch="main",
        promote_from="feat/await",
        allowed_paths=["app/"],
        wait_for_branch_specs=False,
        verify_cmd="true",
    )
    specs.mark_ready(promo.id)
    paused = engine.tick(spec_id=promo.id)[0]
    assert paused.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert paused.base_sha == base
    target = _diverge_promotion_target(temp_repo)
    assert sandbox.probe_merge_tree(target, head).status == "conflict"
    plans, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
    assert plans == []
    assert not runner.coding_calls


def test_promotion_awaiting_approval_conflict_defers_in_approve_and_poll_to_planner(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`approve_pr` and `poll_approved_prs` defer eligible Promotion conflicts to planner."""
    from forgecruise.models import CodingRequest, CodingResult

    conflict_resolve_calls = 0

    class _PromoResolveRunner(MockRunner):
        def run_coding(
            self, request: CodingRequest, lessons: list[Lesson], **_kw: object
        ) -> CodingResult:
            nonlocal conflict_resolve_calls
            if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                conflict_resolve_calls += 1
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"deferred-ok {name}"\n',
                    encoding="utf-8",
                )
                return CodingResult(summary="Resolved deferred promotion conflict", duration_ms=10)
            return super().run_coding(request, lessons)

    class _UnknownMergeableHost(LocalGitAdapter):
        """Simulate GitHub UNKNOWN (`mergeable=True`) even when branch conflicts locally."""

        def get_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().get_pull_request(**kwargs)
            return pr.model_copy(update={"mergeable": True}) if pr is not None else None

        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            pr = super().ensure_pull_request(**kwargs)
            return pr.model_copy(update={"mergeable": True})

    cfg = load_config(temp_repo).model_copy(
        update={
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "promotion_autofix": True,
            "protected_branches": ["main"],
            "default_verify_cmd": "true",
        }
    )
    runner = _PromoResolveRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"promo-v1 {name}"\n'
                    )
                }
            )
        }
    )
    host = _UnknownMergeableHost(temp_repo, runtime_store)
    engine, spec_store, _, _ = _build_engine(
        temp_repo, runtime_store, config=cfg, runner=runner, host=host
    )

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="await-promo-member",
        target_branch="feat/promo-await",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick(spec_id=sub.id)[0].phase == RunPhase.MERGED

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-await-conflict",
        target_branch="main",
        promote_from="feat/promo-await",
        verify_cmd="true",
    )
    spec_store.mark_ready(promo.id)

    # Tick 1: reaches Gate #4 (AWAITING_PR_APPROVAL) on protected `main`
    runs1 = engine.tick(spec_id=promo.id)
    assert len(runs1) == 1
    run1 = runs1[0]
    assert run1.phase == RunPhase.NEEDS_HUMAN
    assert run1.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    old_head = run1.head_sha
    assert old_head is not None and run1.pr_number is not None

    # Advance `main` with a real conflict while PR is awaiting approval!
    target_t = _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"main-v2 {name}"\n'},
        "feat: conflicting main advance during Gate #4",
    )

    # 1. `approve_pr` must NOT run LLM or pause into CIRCUIT_BREAKER_TRIPPED; it defers!
    deferred_from_approve = engine.approve_pr(promo.id, approver="alice")
    assert deferred_from_approve.phase == RunPhase.NEEDS_HUMAN
    assert deferred_from_approve.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert conflict_resolve_calls == 0

    # 2. Host-side approval with UNKNOWN (`mergeable=True`) + `poll_approved_prs`:
    # `poll_approved_prs` must NOT run LLM or pause into CIRCUIT_BREAKER_TRIPPED!
    host.approve_pull_request(pr_number=run1.pr_number, approver="alice")
    polled = engine.poll_approved_prs(spec_id=promo.id)
    assert polled == []
    still_awaiting = runtime_store.get_latest_run_for_spec(promo.id)
    assert still_awaiting is not None
    assert still_awaiting.phase == RunPhase.NEEDS_HUMAN
    assert still_awaiting.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert conflict_resolve_calls == 0

    # 3. Planner prioritizes verified eligible Promotion conflict over `complete_merge`
    # and routes to workspace-backed `"promotion"`!
    plans, _ = engine.planner.select_dispatchable_plans(max_slots=1, spec_id=promo.id)
    assert len(plans) == 1
    assert plans[0].action == "promotion"
    assert plans[0].allow_resumable_needs_human is True

    # 4. Tick 2: workspace-backed worker resolves conflict, commits [H, T], clears approval,
    # and pauses at Gate #4 awaiting fresh human approval!
    runs2 = engine.tick(spec_id=promo.id)
    assert len(runs2) == 1
    run2 = runs2[0]
    assert conflict_resolve_calls == 1
    assert run2.phase == RunPhase.NEEDS_HUMAN
    assert run2.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert run2.pr_approved is False
    assert run2.head_sha is not None and run2.head_sha != old_head
    parents = _git(temp_repo, "rev-list", "--parents", "-n", "1", run2.head_sha).split()[1:]
    assert parents == [old_head, target_t]

    # 5. Fresh human approval lands cleanly onto `main`!
    merged = engine.approve_pr(promo.id, approver="bob")
    assert merged.phase == RunPhase.MERGED
    assert "deferred-ok" in _git(temp_repo, "show", "main:app/service.py")


def test_promotion_conflict_under_git_state_syncs_local_target_ref_before_audit(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`git_state` + `LocalGitAdapter` syncs local target ref after conflict fetch before Step 5."""
    from forgecruise.models import CodingRequest, CodingResult

    bare_origin = tmp_path / "bare-origin-gs-conflict.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare_origin))
    _git(temp_repo, "remote", "add", "origin", str(bare_origin))
    _git(temp_repo, "push", "-u", "origin", "main")

    # Seed integration branch with a merged member spec
    _git(temp_repo, "branch", "feat/promo-gs", "main")
    _git(temp_repo, "push", "-u", "origin", "feat/promo-gs")

    pushed_remote_drift = False

    def _push_remote_main_conflict() -> str:
        """Simulate an external push to origin/main via an isolated clone (LES-023)."""
        ext_clone = tmp_path / "ext-clone-gs"
        _git(tmp_path, "clone", str(bare_origin), str(ext_clone))
        _git(ext_clone, "config", "user.name", "External")
        _git(ext_clone, "config", "user.email", "ext@example.com")
        _git(ext_clone, "checkout", "main")
        (ext_clone / "app" / "service.py").write_text(
            'def greet(name: str) -> str:\n    return f"remote-main {name}"\n',
            encoding="utf-8",
        )
        _git(ext_clone, "add", "app/service.py")
        _git(ext_clone, "commit", "-m", "feat: external remote main conflict")
        _git(ext_clone, "push", "origin", "main")
        return _git(ext_clone, "rev-parse", "HEAD")

    remote_target_sha_holder: list[str] = []

    class _RemoteDriftHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal pushed_remote_drift
            pr = super().ensure_pull_request(**kwargs)
            if (
                not pushed_remote_drift
                and kwargs.get("branch_name") == "feat/promo-gs"
                and kwargs.get("refresh_number") is None
            ):
                pushed_remote_drift = True
                # External push advances origin/main while local refs/heads/main stays stale!
                remote_sha = _push_remote_main_conflict()
                remote_target_sha_holder.append(remote_sha)
                return pr.model_copy(update={"mergeable": False})
            return pr

    class _ResolveRunner(MockRunner):
        def run_coding(
            self, request: CodingRequest, lessons: list[Lesson], **_kw: object
        ) -> CodingResult:
            if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"gs-resolved {name}"\n',
                    encoding="utf-8",
                )
                return CodingResult(summary="Resolved git_state conflict", duration_ms=10)
            return super().run_coding(request, lessons)

    cfg = load_config(temp_repo).model_copy(
        update={
            "handoff_mode": HandoffMode.GIT_STATE,
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "promotion_autofix": True,
            "protected_branches": [],
            "default_verify_cmd": "true",
        }
    )
    channel = GitStateChannel(temp_repo, single_repo=True)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths)
    host = _RemoteDriftHost(temp_repo, runtime_store)
    runner = _ResolveRunner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"gs-src {name}"\n'
                    )
                }
            )
        }
    )
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
        handoff_channel=channel,
    )

    # First merge member FIX-001 into feat/promo-gs (disable git_state briefly or run directly)
    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="gs-member",
        target_branch="feat/promo-gs",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick(spec_id=sub.id)[0].phase == RunPhase.MERGED
    _git(temp_repo, "push", "origin", "feat/promo-gs")

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-gs-sync",
        target_branch="main",
        promote_from="feat/promo-gs",
        base_sync_strategy=BaseSyncStrategy.TRIAL_MERGE,
        verify_cmd="true",
    )
    spec_store.mark_ready(promo.id)

    # Keep local HEAD on a neutral branch? No, main is checked out cleanly in temp_repo,
    # so sync_local_target_branch_from_origin fast-forwards main cleanly after conflict fetch.
    runs = engine.tick(spec_id=promo.id)
    assert len(runs) == 1
    assert pushed_remote_drift is True
    assert len(remote_target_sha_holder) == 1
    # Step 5 audit_promotion must NOT trip false target-rollback; Promotion lands cleanly!
    assert runs[0].phase == RunPhase.MERGED, runs[0].status_reason
    assert "gs-resolved" in _git(temp_repo, "show", "main:app/service.py")
    assert _git(temp_repo, "merge-base", "--is-ancestor", remote_target_sha_holder[0], "main") == ""


def test_promotion_boundary_resume_after_conflict_delays_push_until_local_checks_pass(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Resuming Gate #2 after an unpushed Promotion conflict merge delays push until checks pass."""
    from forgecruise.models import (
        CodingRequest,
        CodingResult,
        FindingSeverity,
        ReviewFinding,
        ReviewRequest,
        ReviewResult,
    )

    timeline: list[str] = []
    push_events: list[tuple[str, bool]] = []
    review_count = 0

    class _ConflictThenGate2Runner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: object = None,
        ) -> CodingResult:
            _ = stop_event
            if request.is_autofix and "merge conflict" in request.verify_failure_output.lower():
                timeline.append("conflict_resolve")
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"resolved-v1 {name}"\n',
                    encoding="utf-8",
                )
                return CodingResult(summary="Resolved conflict", duration_ms=10)
            if request.is_autofix:
                timeline.append("autofix_gate2")
                # Fix finding AND touch protected path -> triggers waivable Gate #2 pause
                # BEFORE the conflict merge commit M is pushed!
                (request.worktree_path / "app" / "service.py").write_text(
                    'def greet(name: str) -> str:\n    return f"resolved-v2 {name}"\n',
                    encoding="utf-8",
                )
                wf_path = request.worktree_path / ".github" / "workflows" / "promo_check.yml"
                wf_path.parent.mkdir(parents=True, exist_ok=True)
                wf_path.write_text("name: Promo Check\n", encoding="utf-8")
                return CodingResult(summary="Auto-fix with protected workflow", duration_ms=10)
            return super().run_coding(request, lessons)

        def run_review(self, request: ReviewRequest, *, stop_event: object = None) -> ReviewResult:
            nonlocal review_count
            _ = stop_event
            review_count += 1
            timeline.append(f"review:{request.review_mode.value}")
            # First Holistic Review (on unpushed M) emits 1 blocker so Auto-Fix triggers Gate #2
            if review_count == 1 and request.spec.is_promotion:
                return ReviewResult(
                    summary="Needs v2 greeting",
                    findings=[
                        ReviewFinding(
                            id=f"{request.run_id}-r{request.round_num}-f1",
                            run_id=request.run_id,
                            round_num=request.round_num,
                            severity=FindingSeverity.MAJOR,
                            category="correctness",
                            title="Update greeting to v2",
                            detail="Use resolved-v2 greeting string.",
                            file_path="app/service.py",
                            line=2,
                        )
                    ],
                    duration_ms=10,
                )
            return super().run_review(request)

    class _TrackingHost(LocalGitAdapter):
        def ensure_pull_request(self, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs.get("refresh_number") is None:
                head_arg = str(kwargs.get("head_sha") or "")
                force_arg = bool(kwargs.get("force_push", True))
                push_events.append((head_arg, force_arg))
                timeline.append(f"push:{head_arg[:8]}:force={force_arg}")
            return super().ensure_pull_request(**kwargs)

    class _OrderedSandbox(GitWorktreeSandbox):
        def run_verify(self, worktree_path: Path, verify_cmd: str, **kwargs: object):  # type: ignore[no-untyped-def]
            timeline.append("verify")
            return super().run_verify(worktree_path, verify_cmd, **kwargs)  # type: ignore[arg-type]

        def run_verify_with_trial_merge(
            self, worktree_path: Path, target_branch: str, verify_cmd: str, **kwargs: object
        ):  # type: ignore[no-untyped-def]
            timeline.append("verify")
            return super().run_verify_with_trial_merge(
                worktree_path,
                target_branch,
                verify_cmd,
                **kwargs,  # type: ignore[arg-type]
            )

    cfg = load_config(temp_repo).model_copy(
        update={
            "protected_paths": [".github/", ".forgecruise/"],
            "auto_resolve_conflicts": True,
            "max_conflict_resolve_rounds": 2,
            "promotion_autofix": True,
            "protected_branches": ["main"],
            "default_verify_cmd": "true",
        }
    )
    runner = _ConflictThenGate2Runner(
        {
            "FIX-001": MockScenario(
                initial_files={
                    "app/service.py": (
                        'def greet(name: str) -> str:\n    return f"src-v1 {name}"\n'
                    )
                }
            )
        }
    )
    host = _TrackingHost(temp_repo, runtime_store)
    sandbox = _OrderedSandbox(temp_repo, protected_paths=cfg.protected_paths)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=sandbox,
        runner=runner,
        host=host,
    )

    sub = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="bresume-member",
        target_branch="feat/promo-bresume",
        base_branch="main",
        allowed_paths=["app/service.py"],
        verify_cmd="true",
    )
    spec_store.mark_ready(sub.id)
    assert engine.tick(spec_id=sub.id)[0].phase == RunPhase.MERGED
    old_head = _git(temp_repo, "rev-parse", "refs/heads/feat/promo-bresume")

    _commit_on_branch(
        temp_repo,
        "main",
        {"app/service.py": 'def greet(name: str) -> str:\n    return f"main-v1 {name}"\n'},
        "feat: conflicting main edit before promotion",
    )

    promo = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="promo-bresume-conflict",
        target_branch="main",
        promote_from="feat/promo-bresume",
        verify_cmd="true",
    )
    spec_store.mark_ready(promo.id)
    timeline.clear()
    push_events.clear()
    review_count = 0

    # Tick 1: resolves conflict locally -> Review #1 blocks -> Auto-Fix pauses at Gate #2
    # WITHOUT pushing M or M2!
    runs1 = engine.tick(spec_id=promo.id)
    assert len(runs1) == 1
    paused_g2 = runs1[0]
    assert paused_g2.phase == RunPhase.NEEDS_HUMAN
    assert paused_g2.needs_human_gate == NeedsHumanGate.PATH_BOUNDARY_VIOLATION
    assert paused_g2.head_sha is not None and paused_g2.head_sha != old_head
    # Only the pre-conflict PR head H was synced before Gate #2 pause; M/M2 were never pushed!
    assert all(sha == old_head for sha, _force in push_events)

    # Approve Gate #2 and resume Promotion!
    engine.request_boundary_approval(promo.id, run_id=paused_g2.id, expected_sha=paused_g2.head_sha)
    timeline.clear()
    push_events.clear()

    runs2 = engine.tick(spec_id=promo.id)
    assert len(runs2) == 1
    resumed = runs2[0]
    assert resumed.id == paused_g2.id
    assert resumed.phase == RunPhase.NEEDS_HUMAN
    assert resumed.needs_human_gate == NeedsHumanGate.AWAITING_PR_APPROVAL
    assert resumed.head_sha == paused_g2.head_sha

    # On Gate #2 resume, M2 MUST be pushed with force_push=False ONLY AFTER Review AND Verify!
    push_tag = f"push:{paused_g2.head_sha[:8]}:force=False"
    assert push_tag in timeline
    assert push_events == [(paused_g2.head_sha, False)]
    push_idx = timeline.index(push_tag)
    assert "verify" in timeline and timeline.index("verify") < push_idx
    assert any(timeline.index(ev) < push_idx for ev in timeline if ev.startswith("review:"))

    merged = engine.approve_pr(promo.id, approver="lead")
    assert merged.phase == RunPhase.MERGED
    assert "resolved-v2" in _git(temp_repo, "show", "main:app/service.py")
