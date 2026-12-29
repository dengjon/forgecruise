"""Focused unit & scheduler regression tests for FIX-017 pre-destructive retry PR guards."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from forgecruise.config import (
    HandoffMode,
    ProjectConfig,
    runtime_db_path,
    save_config,
    specs_root_path,
)
from forgecruise.engine._controls import run_retry_spec
from forgecruise.engine.workflow import WorkflowEngine
from forgecruise.handoff import GitStateChannel
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    ApprovedPathBlob,
    BoundaryApprovalGrant,
    CheckStatus,
    ControlIntentKind,
    ControlIntentStatus,
    HandoffEnvelope,
    HandoffStage,
    HandoffState,
    NeedsHumanGate,
    PathBoundaryCheck,
    PullRequestInfo,
    PullRequestState,
    RunPhase,
    RunRecord,
    RunStage,
    SpecContract,
    SpecKind,
    SpecStatus,
    compute_spec_sha,
)
from forgecruise.runners.mock import MockRunner
from forgecruise.scheduler import ConcurrentScheduler, ScheduledProject
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox

_GIT_BIN = "/usr/bin/git"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [_GIT_BIN, "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


class _ControlledHost(LocalGitAdapter):
    """`LocalGitAdapter` subclass with programmable `get_pull_request` behavior & call tracking."""

    def __init__(
        self,
        repo_root: Path,
        store: RuntimeStore,
        *,
        pr_fn: Callable[[str, int | None], PullRequestInfo | None] | None = None,
    ) -> None:
        super().__init__(repo_root, store)
        self.pr_fn = pr_fn
        self.get_pr_calls: list[tuple[str, int | None]] = []

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        self.get_pr_calls.append((branch_name, pr_number))
        if self.pr_fn is not None:
            return self.pr_fn(branch_name, pr_number)
        return super().get_pull_request(branch_name=branch_name, pr_number=pr_number)


@dataclass
class _RetryFixture:
    repo: Path
    bare: Path | None
    store: RuntimeStore
    spec_store: FilesystemSpecStore
    sandbox: GitWorktreeSandbox
    host: _ControlledHost
    channel: GitStateChannel | None
    engine: WorkflowEngine
    spec: SpecContract
    run: RunRecord | None
    worktree_path: Path | None
    envelope: HandoffEnvelope | None
    verified_fingerprint: str | None


@dataclass
class _Snapshot:
    run: RunRecord | None
    spec_status: SpecStatus
    spec_archived: bool
    worktree_exists: bool
    envelope: HandoffEnvelope | None
    verified_before: bool
    event_ids: set[int]


def _take_snapshot(fx: _RetryFixture) -> _Snapshot:
    spec_now = fx.spec_store.get_spec(fx.spec.id)
    run_now = fx.store.get_run(fx.run.id) if fx.run is not None else None
    env_now = (
        fx.channel.get_envelope(None, fx.spec.id, pull_first=False)
        if fx.channel is not None
        else None
    )
    verified_before = (
        fx.store.verification_matches(fx.run.id, fx.verified_fingerprint)
        if fx.run is not None and fx.verified_fingerprint is not None
        else False
    )
    return _Snapshot(
        run=run_now,
        spec_status=spec_now.status,
        spec_archived=spec_now.archived,
        worktree_exists=fx.worktree_path.exists() if fx.worktree_path is not None else False,
        envelope=env_now,
        verified_before=verified_before,
        event_ids={ev.id for ev in fx.store.list_events()},
    )


def _assert_zero_destructive_side_effects(
    fx: _RetryFixture,
    snap: _Snapshot,
    *,
    allow_host_warning: bool = False,
) -> None:
    if fx.run is not None:
        after_run = fx.store.get_run(fx.run.id)
        assert after_run == snap.run
        if snap.run is not None:
            assert after_run is not None
            assert after_run.phase == snap.run.phase
            assert after_run.boundary_approval == snap.run.boundary_approval
            assert after_run.pause_revision == snap.run.pause_revision
    if fx.worktree_path is not None:
        assert fx.worktree_path.exists() == snap.worktree_exists
    if fx.channel is not None:
        after_env = fx.channel.get_envelope(None, fx.spec.id, pull_first=False)
        assert after_env == snap.envelope
    spec_after = fx.spec_store.get_spec(fx.spec.id)
    assert spec_after.status == snap.spec_status
    assert spec_after.archived == snap.spec_archived
    if fx.run is not None and fx.verified_fingerprint is not None:
        assert (
            fx.store.verification_matches(fx.run.id, fx.verified_fingerprint)
            is snap.verified_before
        )
    new_events = [ev for ev in fx.store.list_events() if ev.id not in snap.event_ids]
    assert not any(ev.event_type == "spec.retried" for ev in new_events)
    if allow_host_warning:
        assert all(ev.event_type == "host.warning" for ev in new_events)
    else:
        assert new_events == []


def _run_queued_retry(
    engine: WorkflowEngine, spec_id: str
) -> tuple[ControlIntentStatus, str | None, int, int]:
    """Enqueue `ControlIntentKind.RETRY` and drain one isolated scheduler cycle."""
    intent = engine.store.enqueue_intent(kind=ControlIntentKind.RETRY, spec_id=spec_id)
    proj = ScheduledProject(project_id=engine.project_id, engine=engine)
    scheduler = ConcurrentScheduler(projects=[proj], interval=0.05)
    # Isolate intent processing from same-cycle poll_approved_prs and new dispatches so tests can
    # assert exact host calls and post-refusal state before running reconciliation explicitly.
    with (
        patch.object(engine.planner, "select_dispatchable_plans", return_value=([], [])),
        patch.object(engine, "poll_approved_prs", return_value=[]),
    ):
        summary = scheduler.run_forever(max_cycles=1)
    done = engine.store.get_intent(intent.id)
    assert done is not None
    return done.status, done.error, summary.intents_applied, summary.intents_failed


@contextmanager
def _build_fixture(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    *,
    with_handoff: bool = True,
    spec_status: SpecStatus = SpecStatus.NEEDS_HUMAN,
    spec_target_branch: str = "main",
    promote_from: str | None = None,
    archive_spec: bool = False,
    create_run: bool = True,
    run_phase: RunPhase = RunPhase.NEEDS_HUMAN,
    run_gate: NeedsHumanGate | None = NeedsHumanGate.AWAITING_PR_APPROVAL,
    run_target_branch: str | None = None,
    pr_number: int | None = 104,
    pr_url: str | None = "https://github.com/org/repo/pull/104",
    with_worktree: bool = True,
    with_boundary_grant: bool = True,
    pause_revision: int = 2,
    handoff_state: HandoffState = HandoffState.NEEDS_HUMAN,
    pr_fn: Callable[[str, int | None], PullRequestInfo | None] | None = None,
) -> Iterator[_RetryFixture]:
    repo = git_repo_factory(tmp_path / "repo")
    bare: Path | None = None
    if with_handoff:
        bare = tmp_path / "origin.git"
        _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "-u", "origin", "main")

    extra_branches = {spec_target_branch}
    if run_target_branch:
        extra_branches.add(run_target_branch)
    if promote_from:
        extra_branches.add(promote_from)
    for branch in sorted(extra_branches):
        if branch != "main":
            _git(repo, "branch", branch, "main")
            if bare is not None:
                _git(repo, "push", "-u", "origin", branch)

    cfg = ProjectConfig(
        project_name="demo-app",
        default_branch="main",
        default_verify_cmd="pytest -q",
        handoff_mode=HandoffMode.GIT_STATE if with_handoff else HandoffMode.NONE,
    )
    save_config(repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="retry-guard",
        title="Guard destructive retry",
        target_branch=spec_target_branch,
        promote_from=promote_from,
        allowed_paths=["app/"],
    )
    if spec_status != SpecStatus.DRAFT:
        spec = spec_store.set_status(spec.id, spec_status)
    if archive_spec:
        spec = spec_store.archive_spec(spec.id)

    channel = GitStateChannel(repo, single_repo=True) if with_handoff else None
    sandbox = GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths)
    with RuntimeStore(runtime_db_path(repo)) as store:
        host = _ControlledHost(repo, store, pr_fn=pr_fn)
        engine = WorkflowEngine(
            repo_root=repo,
            config=cfg,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=MockRunner(),
            host=host,
            handoff_channel=channel,
        )
        engine.sync_specs()

        run: RunRecord | None = None
        wt_path: Path | None = None
        envelope: HandoffEnvelope | None = None
        verified_fp: str | None = None

        if create_run:
            effective_run_target = run_target_branch or spec_target_branch
            branch_name = promote_from or f"fc/{spec.id}-{spec.slug}"
            base_sha = _git(repo, "rev-parse", f"refs/heads/{effective_run_target}")
            head_sha = base_sha
            if with_worktree:
                wt_path, base_sha = sandbox.prepare_worktree(
                    spec.id, branch_name, effective_run_target
                )
                (wt_path / "app" / "guard.py").write_text("GUARDED = True\n", encoding="utf-8")
                head_sha = sandbox.commit_all(wt_path, "fix: guarded worktree commit")
                if bare is not None:
                    _git(wt_path, "push", "-u", "origin", branch_name)

            grant: BoundaryApprovalGrant | None = None
            boundary_check: PathBoundaryCheck | None = None
            if with_boundary_grant:
                grant = BoundaryApprovalGrant(
                    run_id="run-001",
                    base_sha=base_sha,
                    head_sha=head_sha,
                    spec_sha=compute_spec_sha(spec),
                    policy_digest=engine.runtime.boundary_policy_digest(),
                    approved_entries=[ApprovedPathBlob(path="app/guard.py")],
                )
                boundary_check = PathBoundaryCheck(
                    passed=False,
                    changed_files=["app/guard.py"],
                    outside_allowed=["app/guard.py"],
                    reason="Paused at Gate #2",
                )

            run_id = store.next_run_id()
            if grant is not None:
                grant = grant.model_copy(update={"run_id": run_id})
            run = store.create_run(
                RunRecord(
                    id=run_id,
                    spec_id=spec.id,
                    phase=run_phase,
                    stage=RunStage.CONVERGE,
                    branch_name=branch_name,
                    target_branch=effective_run_target,
                    worktree_path=str(wt_path) if wt_path is not None else None,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    pr_number=pr_number,
                    pr_url=pr_url,
                    needs_human_gate=run_gate if run_phase == RunPhase.NEEDS_HUMAN else None,
                    status_reason="Paused with recorded PR.",
                    executor_host=cfg.resolved_host_id(),
                    boundary_check=boundary_check,
                    boundary_approval=grant,
                    pause_revision=pause_revision,
                )
            )
            verified_fp = "fp-verified-123"
            store.record_verification(run.id, verified_fp)

            if channel is not None:
                env_stage = (
                    HandoffStage.HANDOFF
                    if handoff_state == HandoffState.READY_FOR_CONVERGE
                    else HandoffStage.CONVERGE
                )
                envelope = channel.publish_envelope(
                    HandoffEnvelope(
                        project_id=engine.project_id,
                        spec_id=spec.id,
                        spec_sha=compute_spec_sha(spec),
                        executor_host=cfg.resolved_host_id(),
                        stage=env_stage,
                        state=handoff_state,
                        gate=run_gate if handoff_state == HandoffState.NEEDS_HUMAN else None,
                        reason="Preserved pause envelope",
                        branch_name=branch_name,
                        pr_number=pr_number,
                        pr_url=pr_url,
                        head_sha=head_sha,
                    )
                )

        try:
            yield _RetryFixture(
                repo=repo,
                bare=bare,
                store=store,
                spec_store=spec_store,
                sandbox=sandbox,
                host=host,
                channel=channel,
                engine=engine,
                spec=spec,
                run=run,
                worktree_path=wt_path,
                envelope=envelope,
                verified_fingerprint=verified_fp,
            )
        finally:
            host.close()


def _make_pr(
    fx: _RetryFixture,
    *,
    number: int = 104,
    branch_name: str | None = None,
    target_branch: str | None = None,
    head_sha: str | None = None,
    merge_sha: str | None = None,
    state: PullRequestState = PullRequestState.OPEN,
) -> PullRequestInfo:
    assert fx.run is not None
    return PullRequestInfo(
        number=number,
        url=f"https://github.com/org/repo/pull/{number}",
        branch_name=fx.run.branch_name if branch_name is None else branch_name,
        target_branch=fx.run.target_branch if target_branch is None else target_branch,
        head_sha=(fx.run.head_sha or "a" * 40) if head_sha is None else head_sha,
        merge_sha=merge_sha,
        state=state,
        approved=state == PullRequestState.MERGED,
        checks_status=CheckStatus.PASSED,
        mergeable=state == PullRequestState.OPEN,
    )


# ---------------------------------------------------------------------------
# 1. Merged squash PR (head SHA != merge SHA) — direct, queued, & reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize("head_sha_differs", [False, True])
def test_retry_refuses_merged_squash_pr_and_preserves_reconciliation_eligibility(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    head_sha_differs: bool,
) -> None:
    with _build_fixture(tmp_path, git_repo_factory) as fx:
        assert fx.run is not None and fx.run.head_sha is not None
        squash_merge_sha = "f" * 40
        assert squash_merge_sha != fx.run.head_sha
        reported_head = ("e" * 40) if head_sha_differs else fx.run.head_sha
        merged_pr = _make_pr(
            fx,
            number=104,
            head_sha=reported_head,
            merge_sha=squash_merge_sha,
            state=PullRequestState.MERGED,
        )
        fx.host.pr_fn = lambda _branch, _num: merged_pr
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "#104" in msg
        assert "merged" in msg.lower()
        assert "reconciliation" in msg.lower()
        assert fx.host.get_pr_calls == [(fx.run.branch_name, 104)]
        _assert_zero_destructive_side_effects(fx, snap)

        # When PR identity & head match, the paused merged run stays eligible for ordinary
        # external-merge reconciliation (never mutated/archived by run_retry_spec itself).
        if not head_sha_differs:
            pending = fx.engine.inspect_pending_work()
            assert len(pending) == 1
            assert pending[0]["action"] == "record_external_merge"
            # Publish matching merge commit onto origin/main so LocalGitAdapter external-merge
            # verification confirms ancestry, then reconcile via poll_approved_prs().
            merged_commit = _git(fx.repo, "rev-parse", "refs/heads/main")
            reconcilable_pr = merged_pr.model_copy(update={"merge_sha": merged_commit})
            fx.host.pr_fn = lambda _branch, _num: reconcilable_pr
            reconciled = fx.engine.poll_approved_prs(spec_id=fx.spec.id)
            assert len(reconciled) == 1
            assert reconciled[0].id == fx.run.id
            assert reconciled[0].phase == RunPhase.MERGED
            assert fx.spec_store.get_spec(fx.spec.id).archived is True


def test_scheduler_cycle_fails_retry_intent_and_reconciles_external_merge(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """In a real unpatched scheduler cycle, RETRY fails closed and poll reconciles the merge."""
    with _build_fixture(tmp_path, git_repo_factory, with_handoff=False) as fx:
        assert fx.run is not None and fx.run.head_sha is not None
        merge_commit = _git(fx.repo, "rev-parse", "refs/heads/main")
        assert merge_commit != fx.run.head_sha
        merged_pr = _make_pr(
            fx,
            number=104,
            head_sha=fx.run.head_sha,
            merge_sha=merge_commit,
            state=PullRequestState.MERGED,
        )
        fx.host.pr_fn = lambda _branch, _num: merged_pr

        intent = fx.store.enqueue_intent(kind=ControlIntentKind.RETRY, spec_id=fx.spec.id)
        proj = ScheduledProject(project_id=fx.engine.project_id, engine=fx.engine)
        scheduler = ConcurrentScheduler(projects=[proj], interval=0.05)
        summary = scheduler.run_forever(max_cycles=1)

        done = fx.store.get_intent(intent.id)
        assert done is not None
        assert done.status == ControlIntentStatus.FAILED
        assert summary.intents_failed == 1
        assert summary.intents_applied == 0
        assert done.error is not None and "#104" in done.error

        final_run = fx.store.get_run(fx.run.id)
        assert final_run is not None
        assert final_run.phase == RunPhase.MERGED
        assert final_run.merge_sha == merge_commit
        assert fx.spec_store.get_spec(fx.spec.id).archived is True
        assert not any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 2. Missing PR (None) & host exception (host.warning) — direct & queued
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
def test_retry_refuses_missing_pr_lookup_none(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
) -> None:
    with _build_fixture(tmp_path, git_repo_factory) as fx:
        assert fx.run is not None
        fx.host.pr_fn = lambda _branch, _num: None
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "#104" in msg
        assert "verified" in msg.lower()
        assert fx.host.get_pr_calls == [(fx.run.branch_name, 104)]
        _assert_zero_destructive_side_effects(fx, snap)


@pytest.mark.parametrize("via_scheduler", [False, True])
def test_retry_refuses_host_exception_and_allows_host_warning_only(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
) -> None:
    with _build_fixture(tmp_path, git_repo_factory) as fx:
        assert fx.run is not None

        def _boom(_branch: str, _num: int | None) -> PullRequestInfo | None:
            raise RuntimeError("503 upstream failed Authorization: Bearer ghp_SecretToken99999999")

        fx.host.pr_fn = _boom
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "#104" in msg
        assert "SecretToken" not in msg
        new_events = [ev for ev in fx.store.list_events() if ev.id not in snap.event_ids]
        assert any(ev.event_type == "host.warning" for ev in new_events)
        _assert_zero_destructive_side_effects(fx, snap, allow_host_warning=True)


# ---------------------------------------------------------------------------
# 3. PR identity mismatches (number, empty/mismatched source, target vs run/Spec)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_name", "spec_target", "run_target", "pr_overrides"),
    [
        ("mismatched_pr_number", "main", "main", {"number": 999}),
        ("empty_source_branch", "main", "main", {"branch_name": ""}),
        ("whitespace_source_branch", "main", "main", {"branch_name": "   "}),
        ("mismatched_source_branch", "main", "main", {"branch_name": "fc/OTHER-999-wrong"}),
        ("target_disagrees_with_run", "main", "feat/old-target", {"target_branch": "main"}),
        (
            "target_disagrees_with_spec",
            "main",
            "feat/old-target",
            {"target_branch": "feat/old-target"},
        ),
        ("target_disagrees_with_both", "main", "main", {"target_branch": "release/v2"}),
    ],
)
def test_retry_refuses_pr_identity_mismatches_direct(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    case_name: str,
    spec_target: str,
    run_target: str,
    pr_overrides: dict[str, Any],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        spec_target_branch=spec_target,
        run_target_branch=run_target,
    ) as fx:
        assert fx.run is not None
        bad_pr = _make_pr(fx, **pr_overrides)
        fx.host.pr_fn = lambda _branch, _num: bad_pr
        snap = _take_snapshot(fx)

        with pytest.raises(ValueError) as exc_info:
            run_retry_spec(fx.engine.runtime, fx.spec.id)
        msg = str(exc_info.value)

        assert fx.spec.id in msg, case_name
        assert fx.run.id in msg, case_name
        assert "#104" in msg, case_name
        _assert_zero_destructive_side_effects(fx, snap)


def test_retry_refuses_pr_identity_mismatch_via_scheduler_intent(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        spec_target_branch="main",
        run_target_branch="feat/old-target",
    ) as fx:
        assert fx.run is not None
        bad_pr = _make_pr(fx, target_branch="main")
        fx.host.pr_fn = lambda _branch, _num: bad_pr
        snap = _take_snapshot(fx)

        status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
        assert status == ControlIntentStatus.FAILED
        assert applied == 0 and failed == 1
        assert error is not None
        assert fx.spec.id in error
        assert fx.run.id in error
        assert "#104" in error
        _assert_zero_destructive_side_effects(fx, snap)


# ---------------------------------------------------------------------------
# 4. Ambiguous pr_url without pr_number (with credential redaction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
def test_retry_refuses_pr_url_without_pr_number_and_redacts_credentials(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
) -> None:
    secret_url = "https://bot:ghp_TopSecretToken1234567890@github.com/org/repo/pull/104"
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        pr_number=None,
        pr_url=secret_url,
    ) as fx:
        assert fx.run is not None
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "TopSecretToken" not in msg
        assert "[REDACTED]" in msg
        assert fx.host.get_pr_calls == []
        _assert_zero_destructive_side_effects(fx, snap)


# ---------------------------------------------------------------------------
# 5. Verified OPEN (including manual push) & confirmed CLOSED unmerged PRs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize(
    ("pr_state", "manual_push"),
    [
        (PullRequestState.OPEN, False),
        (PullRequestState.OPEN, True),
        (PullRequestState.CLOSED, False),
    ],
)
def test_retry_allows_verified_open_and_closed_unmerged_prs(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    pr_state: PullRequestState,
    manual_push: bool,
) -> None:
    with _build_fixture(tmp_path, git_repo_factory) as fx:
        assert fx.run is not None and fx.worktree_path is not None and fx.channel is not None
        live_head = ("d" * 40) if manual_push else fx.run.head_sha
        pr = _make_pr(fx, number=104, head_sha=live_head, state=pr_state)
        fx.host.pr_fn = lambda _branch, _num: pr

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.APPLIED
            assert error is None
            assert applied == 1 and failed == 0
        else:
            updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
            assert updated.status == SpecStatus.READY

        assert fx.host.get_pr_calls == [(fx.run.branch_name, 104)]
        after_run = fx.store.get_run(fx.run.id)
        assert after_run is not None
        assert after_run.phase == RunPhase.ABORTED
        assert not fx.worktree_path.exists()
        assert fx.channel.get_envelope(None, fx.spec.id, pull_first=False) is None
        assert fx.spec_store.get_spec(fx.spec.id).status == SpecStatus.READY
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 6. Local-only numbered PR (LocalGitAdapter, no remote fetch)
# ---------------------------------------------------------------------------


def test_retry_local_git_adapter_numbered_pr_merged_refused_and_reconcilable(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        with_handoff=False,
        pr_number=None,
        pr_url=None,
    ) as fx:
        assert fx.run is not None and fx.run.head_sha is not None and fx.worktree_path is not None
        local_pr = fx.host.ensure_pull_request(
            spec=fx.spec,
            branch_name=fx.run.branch_name,
            target_branch=fx.spec.target_branch,
            head_sha=fx.run.head_sha,
            body="Local PR body",
        )
        fx.run = fx.store.update_run(
            fx.run.model_copy(update={"pr_number": local_pr.number, "pr_url": local_pr.url})
        )
        # Merge locally via LocalGitAdapter (no origin remote configured)
        merge_sha = fx.host.merge_pull_request(
            pr_number=local_pr.number,
            target_branch=fx.spec.target_branch,
            commit_title="fix: local squash merge",
            delete_source_branch=False,
            expected_head_sha=fx.run.head_sha,
        )
        assert merge_sha != fx.run.head_sha
        snap = _take_snapshot(fx)

        with pytest.raises(ValueError) as exc_info:
            run_retry_spec(fx.engine.runtime, fx.spec.id)
        msg = str(exc_info.value)
        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert f"#{local_pr.number}" in msg
        _assert_zero_destructive_side_effects(fx, snap)

        # Ordinary reconciliation still lands and archives cleanly with zero remote configured.
        reconciled = fx.engine.poll_approved_prs(spec_id=fx.spec.id)
        assert len(reconciled) == 1
        assert reconciled[0].phase == RunPhase.MERGED
        assert fx.spec_store.get_spec(fx.spec.id).archived is True


@pytest.mark.parametrize("close_local_pr", [False, True])
def test_retry_local_git_adapter_numbered_pr_open_and_closed_allowed(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    close_local_pr: bool,
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        with_handoff=False,
        pr_number=None,
        pr_url=None,
    ) as fx:
        assert fx.run is not None and fx.run.head_sha is not None and fx.worktree_path is not None
        local_pr = fx.host.ensure_pull_request(
            spec=fx.spec,
            branch_name=fx.run.branch_name,
            target_branch=fx.spec.target_branch,
            head_sha=fx.run.head_sha,
            body="Local PR body",
        )
        if close_local_pr:
            fx.host.pr_store.set_local_pr_closed(pr_number=local_pr.number)
        fx.run = fx.store.update_run(
            fx.run.model_copy(update={"pr_number": local_pr.number, "pr_url": local_pr.url})
        )

        updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
        assert updated.status == SpecStatus.READY
        after_run = fx.store.get_run(fx.run.id)
        assert after_run is not None and after_run.phase == RunPhase.ABORTED
        assert not fx.worktree_path.exists()
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 7. No-run Spec
# ---------------------------------------------------------------------------


def test_retry_no_run_spec_succeeds_without_host_lookup(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        spec_status=SpecStatus.NEEDS_HUMAN,
        create_run=False,
    ) as fx:
        assert fx.run is None
        updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
        assert updated.status == SpecStatus.READY
        assert fx.host.get_pr_calls == []
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 8. ABORTED latest run with merged / unverifiable PR
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize("pr_mode", ["merged", "missing"])
def test_retry_refuses_aborted_latest_run_with_merged_or_unverifiable_pr(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    pr_mode: str,
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=RunPhase.ABORTED,
        run_gate=None,
        handoff_state=HandoffState.NEEDS_HUMAN,
    ) as fx:
        assert fx.run is not None
        if pr_mode == "merged":
            merged_pr = _make_pr(fx, merge_sha="c" * 40, state=PullRequestState.MERGED)
            fx.host.pr_fn = lambda _branch, _num: merged_pr
        else:
            fx.host.pr_fn = lambda _branch, _num: None
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "#104" in msg
        _assert_zero_destructive_side_effects(fx, snap)


def test_external_merge_error_pauses_only_once(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path]
) -> None:
    with _build_fixture(tmp_path, git_repo_factory) as fx:
        pr = _make_pr(fx, state=PullRequestState.MERGED, head_sha="f" * 40)
        fx.host.pr_fn = lambda _branch, _num: pr
        first = fx.engine.poll_approved_prs(spec_id=fx.spec.id)
        assert len(first) == 1 and first[0].phase == RunPhase.NEEDS_HUMAN
        before = _take_snapshot(fx)
        assert fx.engine.poll_approved_prs(spec_id=fx.spec.id) == []
        _assert_zero_destructive_side_effects(fx, before)


def test_retry_allows_aborted_latest_run_with_verified_open_pr(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=RunPhase.ABORTED,
        run_gate=None,
        handoff_state=HandoffState.NEEDS_HUMAN,
    ) as fx:
        assert fx.run is not None and fx.channel is not None
        open_pr = _make_pr(fx, state=PullRequestState.OPEN)
        fx.host.pr_fn = lambda _branch, _num: open_pr

        updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
        assert updated.status == SpecStatus.READY
        assert fx.channel.get_envelope(None, fx.spec.id, pull_first=False) is None
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 9. HANDED_OFF latest run (merged/unverifiable refused, verified OPEN allowed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
def test_retry_refuses_handed_off_latest_run_when_pr_merged(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=RunPhase.HANDED_OFF,
        run_gate=None,
        handoff_state=HandoffState.READY_FOR_CONVERGE,
    ) as fx:
        assert fx.run is not None
        merged_pr = _make_pr(fx, merge_sha="b" * 40, state=PullRequestState.MERGED)
        fx.host.pr_fn = lambda _branch, _num: merged_pr
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert "#104" in msg
        _assert_zero_destructive_side_effects(fx, snap)


@pytest.mark.parametrize("phase", [RunPhase.HANDED_OFF, RunPhase.ABORTED])
def test_retry_preserves_active_convergence_claim(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path], phase: RunPhase
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=phase,
        run_gate=None,
        handoff_state=HandoffState.CONVERGING,
    ) as fx:
        fx.host.pr_fn = lambda _branch, _num: _make_pr(fx, state=PullRequestState.OPEN)
        before = _take_snapshot(fx)
        with pytest.raises(ValueError, match="conflicting handoff"):
            run_retry_spec(fx.engine.runtime, fx.spec.id)
        _assert_zero_destructive_side_effects(fx, before)


@pytest.mark.parametrize("phase", [RunPhase.HANDED_OFF, RunPhase.NEEDS_HUMAN, RunPhase.ABORTED])
def test_retry_remote_pause_supersedes_local_history(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path], phase: RunPhase
) -> None:
    with _build_fixture(tmp_path, git_repo_factory, run_phase=phase) as fx:
        assert fx.channel and fx.envelope
        fx.host.pr_fn = lambda _branch, _num: _make_pr(fx, state=PullRequestState.OPEN)
        fx.channel.clear_envelope(None, fx.spec.id)
        fx.channel.publish_envelope(
            fx.envelope.model_copy(update={"executor_host": "remote-b", "head_sha": "a" * 40}),
            execution_id="run-b",
        )
        assert run_retry_spec(fx.engine.runtime, fx.spec.id).status == SpecStatus.READY
        assert fx.channel.get_envelope(None, fx.spec.id) is None


def test_retry_allows_handed_off_latest_run_when_pr_open(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=RunPhase.HANDED_OFF,
        run_gate=None,
        handoff_state=HandoffState.READY_FOR_CONVERGE,
    ) as fx:
        assert fx.run is not None and fx.worktree_path is not None and fx.channel is not None
        open_pr = _make_pr(fx, state=PullRequestState.OPEN)
        fx.host.pr_fn = lambda _branch, _num: open_pr

        updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
        assert updated.status == SpecStatus.READY
        after_run = fx.store.get_run(fx.run.id)
        assert after_run is not None and after_run.phase == RunPhase.ABORTED
        assert not fx.worktree_path.exists()
        assert fx.channel.get_envelope(None, fx.spec.id, pull_first=False) is None
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 10. Transient active run refusal (direct & queued)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize(
    "active_phase",
    [
        RunPhase.CODING,
        RunPhase.IN_REVIEW,
        RunPhase.AUTO_FIXING,
        RunPhase.VERIFYING,
        RunPhase.MERGING,
    ],
)
def test_retry_refuses_transient_active_runs_before_host_or_destructive_ops(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    active_phase: RunPhase,
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        spec_status=SpecStatus.ACTIVE,
        run_phase=active_phase,
        run_gate=None,
        handoff_state=HandoffState.RUNNING,
    ) as fx:
        assert fx.run is not None
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            msg = error or ""
        else:
            with pytest.raises(ValueError) as exc_info:
                run_retry_spec(fx.engine.runtime, fx.spec.id)
            msg = str(exc_info.value)

        assert fx.spec.id in msg
        assert fx.run.id in msg
        assert active_phase.value in msg
        assert fx.host.get_pr_calls == []
        _assert_zero_destructive_side_effects(fx, snap)


# ---------------------------------------------------------------------------
# 11. Terminal / draft / archived Spec & RunPhase.MERGED refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize(
    ("spec_status", "archive_spec", "run_phase"),
    [
        (SpecStatus.DRAFT, False, RunPhase.NEEDS_HUMAN),
        (SpecStatus.MERGED, False, RunPhase.NEEDS_HUMAN),
        (SpecStatus.CLOSED, False, RunPhase.NEEDS_HUMAN),
        (SpecStatus.NEEDS_HUMAN, True, RunPhase.NEEDS_HUMAN),
        (SpecStatus.NEEDS_HUMAN, False, RunPhase.MERGED),
    ],
)
def test_retry_refuses_terminal_draft_archived_and_already_merged_run(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    spec_status: SpecStatus,
    archive_spec: bool,
    run_phase: RunPhase,
) -> None:
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        spec_status=spec_status,
        archive_spec=archive_spec,
        run_phase=run_phase,
        run_gate=NeedsHumanGate.AWAITING_PR_APPROVAL if run_phase == RunPhase.NEEDS_HUMAN else None,
    ) as fx:
        assert fx.run is not None
        snap = _take_snapshot(fx)

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.FAILED
            assert applied == 0 and failed == 1
            assert error
        else:
            with pytest.raises(ValueError):
                run_retry_spec(fx.engine.runtime, fx.spec.id)

        assert fx.host.get_pr_calls == []
        _assert_zero_destructive_side_effects(fx, snap)


# ---------------------------------------------------------------------------
# 12. Offline no-PR retry (Gate #2 pause & pre-PR promotion)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("via_scheduler", [False, True])
@pytest.mark.parametrize("promote_from", [None, "feat/offline-stack"])
def test_retry_preserves_offline_no_pr_retry_for_gate2_and_pre_pr_promotion(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    via_scheduler: bool,
    promote_from: str | None,
) -> None:
    def _forbid_host_query(_branch: str, _num: int | None) -> PullRequestInfo | None:
        raise AssertionError("Offline no-PR retry must never query host.get_pull_request")

    with _build_fixture(
        tmp_path,
        git_repo_factory,
        with_handoff=True,
        promote_from=promote_from,
        run_phase=RunPhase.NEEDS_HUMAN,
        run_gate=NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
        pr_number=None,
        pr_url=None,
        with_boundary_grant=True,
        pr_fn=_forbid_host_query,
    ) as fx:
        assert fx.run is not None and fx.worktree_path is not None and fx.channel is not None

        if via_scheduler:
            status, error, applied, failed = _run_queued_retry(fx.engine, fx.spec.id)
            assert status == ControlIntentStatus.APPLIED
            assert error is None
            assert applied == 1 and failed == 0
        else:
            updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
            assert updated.status == SpecStatus.READY

        assert fx.host.get_pr_calls == []
        after_run = fx.store.get_run(fx.run.id)
        assert after_run is not None and after_run.phase == RunPhase.ABORTED
        assert not fx.worktree_path.exists()
        assert fx.channel.get_envelope(None, fx.spec.id, pull_first=False) is None
        assert fx.spec_store.get_spec(fx.spec.id).status == SpecStatus.READY
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())


# ---------------------------------------------------------------------------
# 13. FIX-031: Preserve original status_reason on NEEDS_HUMAN & HANDED_OFF retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("run_phase", "run_gate", "initial_reason", "expected_reason"),
    [
        (
            RunPhase.NEEDS_HUMAN,
            NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            "Verification failed after 2 autofix rounds.",
            "Verification failed after 2 autofix rounds. (superseded by human retry)",
        ),
        (
            RunPhase.NEEDS_HUMAN,
            NeedsHumanGate.PATH_BOUNDARY_VIOLATION,
            "Touched protected_paths without authorization: .github/workflows/ci.yml "
            "(superseded by human retry)",
            "Touched protected_paths without authorization: .github/workflows/ci.yml "
            "(superseded by human retry)",
        ),
        (
            RunPhase.NEEDS_HUMAN,
            NeedsHumanGate.AWAITING_PR_APPROVAL,
            "   \n\t  ",
            "Superseded by human retry.",
        ),
        (
            RunPhase.NEEDS_HUMAN,
            NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
            "Superseded by human retry.",
            "Superseded by human retry.",
        ),
        (
            RunPhase.HANDED_OFF,
            None,
            "Handed off to remote converge worker.",
            "Handed off to remote converge worker. (superseded by human retry)",
        ),
        (
            RunPhase.HANDED_OFF,
            None,
            "Handed off to remote converge worker. (superseded by human retry)",
            "Handed off to remote converge worker. (superseded by human retry)",
        ),
        (
            RunPhase.HANDED_OFF,
            None,
            "Superseded by human retry.",
            "Superseded by human retry.",
        ),
    ],
)
def test_retry_preserves_original_reason_idempotently_without_fabricating_gates(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
    run_phase: RunPhase,
    run_gate: NeedsHumanGate | None,
    initial_reason: str,
    expected_reason: str,
) -> None:
    handoff_state = (
        HandoffState.READY_FOR_CONVERGE
        if run_phase == RunPhase.HANDED_OFF
        else HandoffState.NEEDS_HUMAN
    )
    with _build_fixture(
        tmp_path,
        git_repo_factory,
        run_phase=run_phase,
        run_gate=run_gate,
        handoff_state=handoff_state,
    ) as fx:
        assert fx.run is not None and fx.worktree_path is not None and fx.channel is not None
        fx.run = fx.store.update_run(fx.run.model_copy(update={"status_reason": initial_reason}))
        open_pr = _make_pr(fx, state=PullRequestState.OPEN)
        fx.host.pr_fn = lambda _branch, _num: open_pr

        updated = run_retry_spec(fx.engine.runtime, fx.spec.id)
        assert updated.status == SpecStatus.READY

        after_run = fx.store.get_run(fx.run.id)
        assert after_run is not None
        assert after_run.phase == RunPhase.ABORTED
        assert after_run.status_reason == expected_reason
        assert after_run.needs_human_gate == run_gate
        assert not fx.worktree_path.exists()
        assert fx.channel.get_envelope(None, fx.spec.id, pull_first=False) is None
        assert any(ev.event_type == "spec.retried" for ev in fx.store.list_events())
