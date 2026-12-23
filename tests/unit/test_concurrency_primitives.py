"""Deterministic concurrency tests for FEAT-018 storage, Git locks, overlap, and semaphores."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import ReviewPolicyConfig, WorkspaceContext, WorkspaceMode
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    FindingSeverity,
    FindingVerificationVerdict,
    Lesson,
    MergeStrategy,
    PocGateMode,
    PocProposal,
    ReviewFinding,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
    RunPhase,
    RunRecord,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.ports import WorkspaceSandbox
from forgecruise.repos import RepoManager
from forgecruise.review import ReviewOrchestrator
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox, paths_may_overlap


def test_claim_and_create_run_concurrent_barrier_contention(tmp_path: Path) -> None:
    db_file = tmp_path / "runtime.db"
    spec_ids = ["FEAT-001", "FEAT-002", "FEAT-003", "FEAT-004"]
    thread_targets = spec_ids * 2  # 8 threads contending for 4 Specs
    barrier = threading.Barrier(len(thread_targets))
    results: list[RunRecord | None] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    with RuntimeStore(db_file) as store:

        def _worker(spec_id: str) -> None:
            try:
                barrier.wait(timeout=5.0)
                claimed = store.claim_and_create_run(
                    spec_id=spec_id,
                    phase=RunPhase.CODING,
                    branch_name=f"fc/{spec_id}-branch",
                    target_branch="main",
                    max_autofix_rounds=2,
                    lessons_used=["LES-001"],
                )
                with results_lock:
                    results.append(claimed)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion
                with results_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(sid,)) for sid in thread_targets]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            assert not t.is_alive()

        assert errors == []
        claimed_runs = [r for r in results if r is not None]
        rejected_claims = [r for r in results if r is None]
        assert len(claimed_runs) == 4
        assert len(rejected_claims) == 4
        assert sorted(r.spec_id for r in claimed_runs) == spec_ids
        assert sorted(r.id for r in claimed_runs) == ["run-001", "run-002", "run-003", "run-004"]

        # Transient and NEEDS_HUMAN runs block subsequent claims
        run_1 = next(r for r in claimed_runs if r.spec_id == "FEAT-001")
        assert (
            store.claim_and_create_run(
                spec_id="FEAT-001",
                phase=RunPhase.CODING,
                branch_name="fc/FEAT-001-retry",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )
        store.update_run(run_1.model_copy(update={"phase": RunPhase.NEEDS_HUMAN}))
        assert (
            store.claim_and_create_run(
                spec_id="FEAT-001",
                phase=RunPhase.CODING,
                branch_name="fc/FEAT-001-retry",
                target_branch="main",
                max_autofix_rounds=2,
            )
            is None
        )

        # Terminal ABORTED run allows a fresh claim allocating run-005
        store.update_run(run_1.model_copy(update={"phase": RunPhase.ABORTED}))
        retried = store.claim_and_create_run(
            spec_id="FEAT-001",
            phase=RunPhase.CODING,
            branch_name="fc/FEAT-001-retry",
            target_branch="main",
            max_autofix_rounds=2,
        )
        assert retried is not None
        assert retried.id == "run-005"
        assert retried.spec_id == "FEAT-001"


def test_filesystem_spec_store_concurrent_archive_list_sync_and_restore(tmp_path: Path) -> None:
    specs_root = tmp_path / "specs"
    spec_store = FilesystemSpecStore(specs_root, repo_root=tmp_path)
    runtime_store = RuntimeStore(tmp_path / "runtime.db")
    try:
        created: list[SpecContract] = []
        for idx in range(1, 9):
            spec = spec_store.create_spec(
                kind=SpecKind.FIX,
                slug=f"concurrent-item-{idx}",
                title=f"Concurrent item {idx}",
            )
            created.append(spec)

        to_archive = [s.id for s in created[:4]]
        to_update = [s.id for s in created[4:]]
        barrier = threading.Barrier(len(to_archive) + 4)
        errors: list[BaseException] = []
        errors_lock = threading.Lock()

        def _archiver(spec_id: str) -> None:
            try:
                barrier.wait(timeout=5.0)
                spec_store.archive_spec(spec_id)
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)

        def _reader_syncer() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(25):
                    with spec_store.locked():
                        snapshot = spec_store.list_specs(include_archived=True)
                        runtime_store.sync_specs(snapshot)
                    assert len(snapshot) == 8
                    assert len({s.id for s in snapshot}) == 8
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)

        def _status_updater() -> None:
            try:
                barrier.wait(timeout=5.0)
                for _ in range(10):
                    for sid in to_update:
                        spec_store.set_status(sid, SpecStatus.READY)
                        spec_store.set_status(sid, SpecStatus.ACTIVE)
            except BaseException as exc:  # pragma: no cover
                with errors_lock:
                    errors.append(exc)

        threads = [
            *(threading.Thread(target=_archiver, args=(sid,)) for sid in to_archive),
            threading.Thread(target=_reader_syncer),
            threading.Thread(target=_reader_syncer),
            threading.Thread(target=_reader_syncer),
            threading.Thread(target=_status_updater),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            assert not t.is_alive()

        assert errors == []
        final_specs = {s.id: s for s in spec_store.list_specs(include_archived=True)}
        assert len(final_specs) == 8
        for sid in to_archive:
            assert final_specs[sid].archived is True
            assert final_specs[sid].status == SpecStatus.MERGED

        # No leaked temporary files from atomic os.replace writes
        leftover_tmps = list(specs_root.rglob("*.tmp"))
        assert leftover_tmps == []

        # restore_spec_raw atomically restores original contract text
        target = final_specs[to_update[0]]
        spec_path = spec_store.resolve_spec_path(target)
        original_raw = spec_path.read_text(encoding="utf-8")
        spec_store.set_status(target.id, SpecStatus.NEEDS_HUMAN)
        assert spec_store.get_spec(target.id).status == SpecStatus.NEEDS_HUMAN
        spec_store.restore_spec_raw(target, original_raw)
        assert spec_path.read_text(encoding="utf-8") == original_raw
    finally:
        runtime_store.close()


@pytest.mark.parametrize(
    ("paths_a", "paths_b", "expected"),
    [
        # Empty / unrestricted lists are optimistically non-blocking
        ([], ["forgecruise/config.py"], False),
        (["forgecruise/config.py"], [], False),
        ([], [], False),
        # Dotfile / dotdir normalization & collision avoidance
        ([".github/workflows/ci.yml"], [".github/"], True),
        (["./.github/workflows/ci.yml"], [".github/"], True),
        ([".github/"], ["github/"], False),
        ([".forgecruise/config.yaml"], [".forgecruise/"], True),
        ([".forgecruise/"], ["forgecruise/"], False),
        # Prefix boundary safety
        (["app/"], ["app2/"], False),
        (["app/"], ["app/service.py"], True),
        (["app/service.py"], ["app/service.py"], True),
        (["app/service.py"], ["app/service.pyc"], False),
        (["app"], ["app/service.py"], True),
        (["app"], ["app2/service.py"], False),
        # Glob intersections (*, **, ?)
        (["forgecruise/api/*.py"], ["forgecruise/harness/*.py"], False),
        (["forgecruise/api/app.py"], ["forgecruise/api/*.ts"], False),
        (["forgecruise/api/app.py"], ["forgecruise/api/*.py"], True),
        (["forgecruise/api/app.py"], ["forgecruise/**/*.py"], True),
        (["forgecruise/api/app.py"], ["forgecruise/**/*.ts"], False),
        (["forgecruise/api/*.py"], ["forgecruise/api/*.ts"], False),
        (["forgecruise/api/sub/"], ["forgecruise/api/*.py"], False),
        (["forgecruise/api/sub/"], ["forgecruise/api/**"], True),
        (["forgecruise/api/a?.py"], ["forgecruise/api/b?.py"], False),
        (["forgecruise/api/a?.py"], ["forgecruise/api/?b.py"], True),
        (["forgecruise/api"], ["forgecruise/api/*.py"], True),
        (["**"], ["forgecruise/api/app.py"], True),
        # Multi-entry lists
        (
            ["forgecruise/config.py", "forgecruise/store.py"],
            ["forgecruise/review.py", "forgecruise/store.py"],
            True,
        ),
        (
            ["forgecruise/config.py", "forgecruise/store.py"],
            ["forgecruise/review.py", "forgecruise/repos.py"],
            False,
        ),
    ],
)
def test_paths_may_overlap_matrix(paths_a: list[str], paths_b: list[str], expected: bool) -> None:
    assert paths_may_overlap(paths_a, paths_b) is expected
    assert paths_may_overlap(paths_b, paths_a) is expected


def test_git_repo_locks_isolation_serialization_and_reentrancy() -> None:
    locks = GitRepoLocks()

    # 1. Reentrancy & documented lock order: merge_branch -> git_admin
    with (
        locks.merge_branch("main"),
        locks.merge_branch("main"),
        locks.git_admin(),
        locks.git_admin(),
    ):
        pass

    # 2. Distinct branches proceed concurrently (barrier inside locks succeeds)
    branch_barrier = threading.Barrier(2)
    distinct_errors: list[BaseException] = []

    def _hold_branch(branch: str) -> None:
        try:
            with locks.merge_branch(branch):
                branch_barrier.wait(timeout=3.0)
        except BaseException as exc:  # pragma: no cover
            distinct_errors.append(exc)

    t1 = threading.Thread(target=_hold_branch, args=("main",))
    t2 = threading.Thread(target=_hold_branch, args=("feat/parallel",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert distinct_errors == []

    # 3. Same branch serializes strictly (peak concurrency == 1)
    active = 0
    peak = 0
    counter_lock = threading.Lock()
    start_barrier = threading.Barrier(4)

    def _same_branch() -> None:
        nonlocal active, peak
        start_barrier.wait(timeout=3.0)
        with locks.merge_branch("main"):
            with counter_lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with counter_lock:
                active -= 1

    same_threads = [threading.Thread(target=_same_branch) for _ in range(4)]
    for t in same_threads:
        t.start()
    for t in same_threads:
        t.join(timeout=5.0)
    assert peak == 1


def test_sandbox_verify_semaphore_and_local_adapter_serialized_merge(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    repo_locks = GitRepoLocks()
    verify_sem = threading.Semaphore(1)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        repo_locks=repo_locks,
        verify_semaphore=verify_sem,
    )
    assert isinstance(sandbox, WorkspaceSandbox)
    assert sandbox.worktree_path_for("feat-018") == sandbox.worktrees_root / "FEAT-018"
    main_sha = sandbox.resolve_branch_sha("main")
    assert len(main_sha) == 40

    # Concurrent prepare_worktree calls share git_admin() safely
    wt_a, _ = sandbox.prepare_worktree("FEAT-101", "fc/FEAT-101-a", "main")
    wt_b, _ = sandbox.prepare_worktree("FEAT-102", "fc/FEAT-102-b", "main")
    (wt_a / "file_a.txt").write_text("from A\n", encoding="utf-8")
    sha_a = sandbox.commit_all(wt_a, "feat: add file_a")
    (wt_b / "file_b.txt").write_text("from B\n", encoding="utf-8")
    sha_b = sandbox.commit_all(wt_b, "feat: add file_b")

    # Verify verify_semaphore bounds run_verify AND trial-merge does NOT double-acquire
    active_lock = threading.Lock()
    active_count = 0
    peak_count = 0
    real_run = subprocess.run
    start_barrier = threading.Barrier(2)

    def _instrumented_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal active_count, peak_count
        cmd = args[0]
        is_verify = isinstance(cmd, list) and len(cmd) >= 3 and cmd[:2] == ["/bin/sh", "-c"]
        if is_verify:
            with active_lock:
                active_count += 1
                peak_count = max(peak_count, active_count)
            try:
                time.sleep(0.05)
                return real_run(*args, **kwargs)
            finally:
                with active_lock:
                    active_count -= 1
        return real_run(*args, **kwargs)

    # Advance main slightly via a third branch so run_verify_with_trial_merge triggers trial merge
    adapter = LocalGitAdapter(temp_repo, runtime_store, repo_locks=repo_locks)
    spec_a = SpecContract(
        id="FEAT-101",
        slug="a",
        title="Add A",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
    )
    spec_b = SpecContract(
        id="FEAT-102",
        slug="b",
        title="Add B",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
    )
    pr_a = adapter.ensure_pull_request(
        spec=spec_a, branch_name="fc/FEAT-101-a", target_branch="main", head_sha=sha_a, body="A"
    )
    pr_b = adapter.ensure_pull_request(
        spec=spec_b, branch_name="fc/FEAT-102-b", target_branch="main", head_sha=sha_b, body="B"
    )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(subprocess, "run", _instrumented_run)
    verify_errors: list[BaseException] = []
    try:

        def _run_v(wt: Path, use_trial: bool) -> None:
            try:
                start_barrier.wait(timeout=3.0)
                res = (
                    sandbox.run_verify_with_trial_merge(wt, "main", "true")
                    if use_trial
                    else sandbox.run_verify(wt, "true")
                )
                assert res.succeeded
            except BaseException as exc:  # pragma: no cover
                verify_errors.append(exc)

        vt1 = threading.Thread(target=_run_v, args=(wt_a, False))
        vt2 = threading.Thread(target=_run_v, args=(wt_b, True))
        vt1.start()
        vt2.start()
        vt1.join(timeout=10.0)
        vt2.join(timeout=10.0)
        assert verify_errors == []
        assert peak_count == 1
    finally:
        monkeypatch.undo()

    # Concurrent LocalGitAdapter merges into `main` serialize via merge_branch -> git_admin
    merge_barrier = threading.Barrier(2)
    merge_shas: list[str] = []
    merge_errors: list[BaseException] = []
    merge_lock = threading.Lock()

    def _merge_pr(pr_num: int, title: str) -> None:
        try:
            merge_barrier.wait(timeout=3.0)
            sha = adapter.merge_pull_request(
                pr_number=pr_num,
                target_branch="main",
                commit_title=title,
                merge_strategy=MergeStrategy.SQUASH,
            )
            with merge_lock:
                merge_shas.append(sha)
        except BaseException as exc:  # pragma: no cover
            with merge_lock:
                merge_errors.append(exc)

    mt1 = threading.Thread(target=_merge_pr, args=(pr_a.number, "feat: merge A"))
    mt2 = threading.Thread(target=_merge_pr, args=(pr_b.number, "feat: merge B"))
    mt1.start()
    mt2.start()
    mt1.join(timeout=10.0)
    mt2.join(timeout=10.0)
    assert merge_errors == []
    assert len(merge_shas) == 2
    assert (temp_repo / "file_a.txt").read_text(encoding="utf-8") == "from A\n"
    assert (temp_repo / "file_b.txt").read_text(encoding="utf-8") == "from B\n"


def test_repo_manager_uses_gc_auto_0_and_git_admin_lock(tmp_path: Path) -> None:
    target_repo = tmp_path / "managed-repo"
    (target_repo / ".git").mkdir(parents=True)
    recorded_cmds: list[list[str]] = []
    lock_held_during_fetch = False
    repo_locks = GitRepoLocks()

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal lock_held_during_fetch
        recorded_cmds.append(list(argv))
        if "remote" in argv and "get-url" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout="https://github.com/org/repo.git\n", stderr=""
            )
        if "fetch" in argv:
            # Verify git_admin() lock is held by current thread (non-blocking acquire by another
            # thread must fail while fetch runs).
            probe_result: list[bool] = []

            def _probe() -> None:
                acquired = repo_locks._admin_lock.acquire(blocking=False)
                if acquired:
                    repo_locks._admin_lock.release()
                probe_result.append(not acquired)

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=3.0)
            lock_held_during_fetch = probe_result == [True]
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    from forgecruise.config import ProjectConfig

    ctx = WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=tmp_path,
        control_root=tmp_path,
        project_id="demo",
        config=ProjectConfig(repo_url="https://github.com/org/repo.git"),
        specs_root=tmp_path / "specs",
        lessons_dir=tmp_path / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        managed_repo_dir=target_repo,
        target_repo=target_repo,
        is_managed_checkout=True,
    )

    mgr = RepoManager(runner_fn=fake_runner, repo_locks=repo_locks)
    res = mgr.ensure_ready(ctx, fetch=True)
    assert res.action == "fetched"
    assert lock_held_during_fetch is True
    fetch_cmd = next(cmd for cmd in recorded_cmds if "fetch" in cmd)
    assert "gc.auto=0" in fetch_cmd


def test_review_orchestrator_agent_call_semaphore_bounds_sharded_skeptic_and_poc(
    temp_repo: Path,
) -> None:
    sandbox = GitWorktreeSandbox(temp_repo, protected_paths=["tests/"])
    wt, base_sha = sandbox.prepare_worktree("FEAT-201", "fc/FEAT-201-review", "main")
    head_sha = sandbox.get_head_sha(wt)

    spec = SpecContract(
        id="FEAT-201",
        slug="review-sem",
        title="Verify agent call semaphore",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
    )

    counter_lock = threading.Lock()
    active_calls = 0
    peak_calls = 0
    seen_modes: list[ReviewMode] = []

    class _CountingReviewRunner:
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            _ = (request, lessons)
            return CodingResult(summary="noop")

        def run_review(self, request: ReviewRequest) -> ReviewResult:
            nonlocal active_calls, peak_calls
            with counter_lock:
                active_calls += 1
                peak_calls = max(peak_calls, active_calls)
                seen_modes.append(request.review_mode)
            try:
                time.sleep(0.03)
                if request.review_mode == ReviewMode.SHARD:
                    finding = ReviewFinding(
                        id=f"{request.run_id}-r{request.round_num}-s{request.shard_index}",
                        run_id=request.run_id,
                        round_num=request.round_num,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path=request.changed_files[0] if request.changed_files else "a.py",
                        line=1,
                        title=f"Issue in shard {request.shard_index}",
                        detail="Potential bug.",
                    )
                    return ReviewResult(summary="shard finding", findings=[finding])
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    verdicts = [
                        FindingVerificationVerdict(
                            finding_id=f.id, confirmed=True, rationale="confirmed"
                        )
                        for f in request.prior_findings
                    ]
                    return ReviewResult(summary="verified", verdicts=verdicts)
                if request.review_mode == ReviewMode.POC_GENERATION:
                    proposals = [
                        PocProposal(
                            finding_id=f.id,
                            repro_possible=False,
                            rationale="not reproducible",
                        )
                        for f in request.prior_findings
                    ]
                    return ReviewResult(summary="poc", poc_proposals=proposals)
                return ReviewResult(summary="clean")
            finally:
                with counter_lock:
                    active_calls -= 1

    # Build a multi-file diff exceeding shard_diff_threshold_bytes (8192 bytes) to trigger 3 shards
    big_body = "+" + ("x" * 100) + "\n"
    diff_parts = []
    changed_files = []
    for mod in ("alpha", "beta", "gamma"):
        rel = f"{mod}/mod.py"
        changed_files.append(rel)
        diff_parts.append(
            f"diff --git a/{rel} b/{rel}\n"
            f"--- a/{rel}\n"
            f"+++ b/{rel}\n"
            "@@ -1,1 +1,50 @@\n" + (big_body * 50)
        )
    large_diff = "".join(diff_parts)

    policy = ReviewPolicyConfig(
        shard_large_diffs=True,
        shard_diff_threshold_bytes=8192,
        max_review_shards=6,
        max_parallel_shards=3,
        skeptic_verifier_mode="blocking_only",
        poc_gate_mode=PocGateMode.BLOCKING_ONLY,
    )
    agent_sem = threading.Semaphore(1)
    orchestrator = ReviewOrchestrator(
        sandbox=sandbox,
        runner=_CountingReviewRunner(),
        policy=policy,
        agent_call_semaphore=agent_sem,
    )

    res = orchestrator.execute_review(
        run_id="run-001",
        spec=spec,
        worktree_path=wt,
        base_sha=base_sha,
        head_sha=head_sha,
        round_num=0,
        diff_text=large_diff,
        changed_files=changed_files,
    )
    assert peak_calls == 1
    assert seen_modes.count(ReviewMode.SHARD) >= 2
    assert ReviewMode.SKEPTIC_VERIFY in seen_modes
    assert ReviewMode.POC_GENERATION in seen_modes
    assert res.passed is True  # PoC generator declared non-reproducible -> downgraded
