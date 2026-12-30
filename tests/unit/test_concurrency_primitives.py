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
from forgecruise.workspace import (
    GitRepoLocks,
    GitWorktreeSandbox,
    TransientVerifyFailure,
    extract_transient_verify_failure,
    paths_may_overlap,
)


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
        # Empty / unrestricted lists conservatively conflict with any sibling Spec
        ([], ["forgecruise/config.py"], True),
        (["forgecruise/config.py"], [], True),
        ([], [], True),
        # Dot-directory and dotfile normalization & collision avoidance
        (["docs/v1.0"], ["docs/*/README.md"], True),
        (["pkg.d"], ["pkg.d/init.py"], True),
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
        (["forgecruise/api/app.py"], ["forgecruise/**/*.ts"], True),
        (["forgecruise/api/*.py"], ["forgecruise/api/*.ts"], False),
        (["forgecruise/api/sub/"], ["forgecruise/api/*.py"], False),
        (["forgecruise/api/sub/"], ["forgecruise/api/**"], True),
        (["forgecruise/api/a?.py"], ["forgecruise/api/b?.py"], False),
        (["forgecruise/api/a?.py"], ["forgecruise/api/?b.py"], True),
        (["forgecruise/api"], ["forgecruise/api/*.py"], True),
        (["**"], ["forgecruise/api/app.py"], True),
        (["."], ["forgecruise/api/app.py"], True),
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
    import forgecruise.workspace as workspace_mod

    active_lock = threading.Lock()
    active_count = 0
    peak_count = 0
    real_bounded = workspace_mod.run_subprocess_bounded
    start_barrier = threading.Barrier(2)

    def _instrumented_bounded(*args: Any, **kwargs: Any) -> Any:
        nonlocal active_count, peak_count
        cmd = args[0]
        is_verify = (
            isinstance(cmd, (list, tuple)) and len(cmd) >= 3 and list(cmd[:2]) == ["/bin/sh", "-c"]
        )
        if is_verify:
            with active_lock:
                active_count += 1
                peak_count = max(peak_count, active_count)
            try:
                time.sleep(0.05)
                return real_bounded(*args, **kwargs)
            finally:
                with active_lock:
                    active_count -= 1
        return real_bounded(*args, **kwargs)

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
    monkeypatch.setattr(workspace_mod, "run_subprocess_bounded", _instrumented_bounded)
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


def test_review_orchestrator_agent_call_semaphore_bounds_sharded_and_skeptic(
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
                if request.review_mode == ReviewMode.DISCOVERY:
                    finding = ReviewFinding(
                        id=f"{request.run_id}-r{request.round_num}-f1",
                        run_id=request.run_id,
                        round_num=request.round_num,
                        severity=FindingSeverity.MAJOR,
                        category="correctness",
                        file_path=request.changed_files[0] if request.changed_files else "a.py",
                        line=1,
                        title="Issue in pinned-ref review",
                        detail="Potential bug.",
                    )
                    return ReviewResult(summary="full finding", findings=[finding])
                if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
                    verdicts = [
                        FindingVerificationVerdict(
                            finding_id=f.id, confirmed=False, rationale="refuted"
                        )
                        for f in request.prior_findings
                    ]
                    return ReviewResult(summary="verified", verdicts=verdicts)
                return ReviewResult(summary="clean")
            finally:
                with counter_lock:
                    active_calls -= 1

    # Multi-file diff inspected via pinned refs (single FULL call + Skeptic Verifier)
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
        skeptic_verifier_mode="blocking_only",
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
    assert seen_modes == [ReviewMode.DISCOVERY, ReviewMode.SKEPTIC_VERIFY]
    assert res.passed is True  # Skeptic verifier refuted -> downgraded


def _write_verify_script(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    return f"python3 {script}"


def test_run_verify_single_layer_transient_retry_classification_and_duration(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Single-layer retry in `run_verify()` retries transient failures and never non-transient."""
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.02,
    )
    wt, _base = sandbox.prepare_worktree("FIX-301", "fc/FIX-301-retry", "main")

    # 1. Transient failure on attempt 1 -> passes on attempt 2, accumulating duration_ms
    counter = tmp_path / "attempt_counter.txt"
    retry_to_pass_cmd = _write_verify_script(
        tmp_path,
        "retry_to_pass.py",
        (
            "import pathlib, sys, time\n"
            f"p = pathlib.Path({str(counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "time.sleep(0.03)\n"
            "if n == 1:\n"
            '    sys.stderr.write("npm error code ERR_SSL_BAD_RECORD_TYPE\\n"\n'
            '                     "npm error request to https://registry.npmjs.org/a failed\\n")\n'
            "    sys.exit(1)\n"
            "sys.exit(0)\n"
        ),
    )
    res_pass = sandbox.run_verify(wt, retry_to_pass_cmd)
    assert res_pass.succeeded is True
    assert int(counter.read_text()) == 2
    assert res_pass.duration_ms >= 50
    assert extract_transient_verify_failure(res_pass) is None

    # 2. Single-layer guarantee through run_verify_with_trial_merge: 1 retry -> 2 attempts, NEVER 4
    # Advance main so trial-merge creates a scratch worktree
    (temp_repo / "README.md").write_text("main advanced\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "add", "README.md"],
        cwd=temp_repo,
        check=True,
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@test.local",
            "commit",
            "-m",
            "advance main",
        ],
        cwd=temp_repo,
        check=True,
    )
    tm_counter = tmp_path / "tm_counter.txt"
    always_transient_cmd = _write_verify_script(
        tmp_path,
        "always_transient.py",
        (
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(tm_counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            'sys.stderr.write("npm error code ECONNRESET\\nnpm error network socket hang up\\n")\n'
            "sys.exit(1)\n"
        ),
    )
    res_tm = sandbox.run_verify_with_trial_merge(wt, "main", always_transient_cmd)
    assert res_tm.succeeded is False
    assert int(tm_counter.read_text()) == 2
    assert extract_transient_verify_failure(res_tm) == TransientVerifyFailure(
        reason_code="ECONNRESET",
        attempts=2,
        max_attempts=2,
    )

    # 3. Non-transient, mixed, TLS cert error, and standalone exit 124 NEVER retry
    non_retry_cases = [
        (
            "assertion_mentioning_econnreset",
            "FAILED tests/test_net.py::test_x - AssertionError: got ECONNRESET",
            1,
        ),
        (
            "mixed_failure",
            "npm error code ECONNRESET\nFAILED tests/test_app.py::test_y\n1 failed",
            1,
        ),
        (
            "cert_verify_error_leaf",
            "npm error code UNABLE_TO_VERIFY_LEAF_SIGNATURE\nnpm error fetch failed",
            1,
        ),
        (
            "cert_verify_error_expired",
            (
                "npm error code CERT_HAS_EXPIRED\n"
                "npm error request to https://registry.npmjs.org/x failed"
            ),
            1,
        ),
        (
            "standalone_exit_124",
            "npm error code ETIMEDOUT\nnpm error request to https://registry.npmjs.org/x failed",
            124,
        ),
    ]
    for label, stderr_text, code in non_retry_cases:
        cfile = tmp_path / f"no_retry_{label}.txt"
        cmd = _write_verify_script(
            tmp_path,
            f"no_retry_{label}.py",
            (
                "import pathlib, sys\n"
                f"p = pathlib.Path({str(cfile)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                f"sys.stderr.write({stderr_text!r})\n"
                f"sys.exit({code})\n"
            ),
        )
        res_nr = sandbox.run_verify(wt, cmd)
        assert res_nr.exit_code == code
        assert int(cfile.read_text()) == 1, f"Case {label} must not retry"
        assert extract_transient_verify_failure(res_nr) is None

    # 4. Real timeout never retries and preserves distinct timed_out vs cancelled outcome
    timeout_sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_timeout_sec=1,
        verify_transient_retries=2,
        verify_retry_backoff_sec=0.02,
    )
    to_counter = tmp_path / "timeout_counter.txt"
    to_cmd = _write_verify_script(
        tmp_path,
        "real_timeout.py",
        (
            "import pathlib, time\n"
            f"p = pathlib.Path({str(to_counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "time.sleep(5)\n"
        ),
    )
    res_to = timeout_sandbox.run_verify(wt, to_cmd)
    assert res_to.exit_code == 124
    assert "timed out" in res_to.stderr.lower()
    assert int(to_counter.read_text()) == 1
    assert getattr(res_to, "timed_out", False) is True
    assert getattr(res_to, "cancelled", False) is False
    assert extract_transient_verify_failure(res_to) is None


def test_run_verify_backoff_releases_semaphore_honors_stop_event_and_budget(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Backoff releases verify_semaphore, stop_event cancels cleanly, and budget caps retries."""
    sem = threading.Semaphore(1)
    sandbox_a = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=sem,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.35,
    )
    sandbox_b = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=sem,
        verify_transient_retries=0,
    )
    wt_a, _ = sandbox_a.prepare_worktree("FIX-302", "fc/FIX-302-sem-a", "main")
    wt_b, _ = sandbox_b.prepare_worktree("FIX-303", "fc/FIX-303-sem-b", "main")

    # 1. Semaphore released during Run A's backoff so Run B finishes before Run A's attempt 2
    attempt_log = tmp_path / "sem_order.log"
    a_first_done = threading.Event()
    a_counter = tmp_path / "a_count.txt"
    cmd_a = _write_verify_script(
        tmp_path,
        "sem_a.py",
        (
            "import pathlib, sys\n"
            f"c = pathlib.Path({str(a_counter)!r})\n"
            f"log = pathlib.Path({str(attempt_log)!r})\n"
            "n = int(c.read_text()) + 1 if c.exists() else 1\n"
            "c.write_text(str(n))\n"
            'with log.open("a", encoding="utf-8") as fh:\n'
            '    fh.write(f"A-{n}\\n")\n'
            "if n == 1:\n"
            '    sys.stderr.write("npm error code ERR_SSL_BAD_RECORD_TYPE\\n")\n'
            "    sys.exit(1)\n"
            "sys.exit(0)\n"
        ),
    )
    cmd_b = _write_verify_script(
        tmp_path,
        "sem_b.py",
        (
            "import pathlib\n"
            f"log = pathlib.Path({str(attempt_log)!r})\n"
            'with log.open("a", encoding="utf-8") as fh:\n'
            '    fh.write("B-1\\n")\n'
        ),
    )

    res_holder: dict[str, Any] = {}

    def _run_a() -> None:
        res_holder["a"] = sandbox_a.run_verify(wt_a, cmd_a)

    t_a = threading.Thread(target=_run_a)
    t_a.start()
    # Wait until A-1 has written to attempt_log (A is now entering backoff and releasing sem)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if attempt_log.exists() and "A-1" in attempt_log.read_text():
            a_first_done.set()
            break
        time.sleep(0.01)
    assert a_first_done.is_set()

    res_b = sandbox_b.run_verify(wt_b, cmd_b)
    t_a.join(timeout=10.0)
    assert not t_a.is_alive()
    assert res_b.succeeded is True
    assert res_holder["a"].succeeded is True
    lines = attempt_log.read_text().splitlines()
    assert lines == ["A-1", "B-1", "A-2"]

    # 2. stop_event cancels backoff immediately with zero extra attempts
    stop_ev = threading.Event()
    cancel_counter = tmp_path / "cancel_count.txt"
    sandbox_cancel = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_transient_retries=2,
        verify_retry_backoff_sec=5.0,
    )
    cancel_cmd = _write_verify_script(
        tmp_path,
        "cancel_backoff.py",
        (
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(cancel_counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            'sys.stderr.write("npm error code EAI_AGAIN\\n")\n'
            "sys.exit(1)\n"
        ),
    )
    cancel_res_holder: list[Any] = []

    def _run_cancel() -> None:
        cancel_res_holder.append(sandbox_cancel.run_verify(wt_a, cancel_cmd, stop_event=stop_ev))

    t_cancel = threading.Thread(target=_run_cancel)
    t_cancel.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not cancel_counter.exists():
        time.sleep(0.01)
    time.sleep(0.05)
    t0 = time.monotonic()
    stop_ev.set()
    t_cancel.join(timeout=3.0)
    assert not t_cancel.is_alive()
    assert time.monotonic() - t0 < 1.5
    assert int(cancel_counter.read_text()) == 1
    assert cancel_res_holder[0].exit_code == 143
    assert getattr(cancel_res_holder[0], "cancelled", False) is True
    assert getattr(cancel_res_holder[0], "timed_out", False) is False
    assert extract_transient_verify_failure(cancel_res_holder[0]) is None

    # 3. Monotonic total budget cutoff prevents starting attempt 2 when remaining budget <= backoff
    budget_counter = tmp_path / "budget_count.txt"
    sandbox_budget = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_transient_retries=3,
        verify_total_budget_sec=1,
        verify_retry_backoff_sec=0.6,
    )
    budget_cmd = _write_verify_script(
        tmp_path,
        "budget_cutoff.py",
        (
            "import pathlib, sys, time\n"
            f"p = pathlib.Path({str(budget_counter)!r})\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "time.sleep(0.5)\n"
            'sys.stderr.write("npm error code ENOTFOUND\\n")\n'
            "sys.exit(1)\n"
        ),
    )
    t_start = time.monotonic()
    res_budget = sandbox_budget.run_verify(wt_a, budget_cmd)
    elapsed = time.monotonic() - t_start
    assert elapsed < 2.0
    assert int(budget_counter.read_text()) == 1
    assert extract_transient_verify_failure(res_budget) == TransientVerifyFailure(
        reason_code="ENOTFOUND",
        attempts=1,
        max_attempts=4,
    )


def test_verify_slot_allocator_assigns_disjoint_slots_and_reuses_zero(
    temp_repo: Path, tmp_path: Path
) -> None:
    """FEAT-089: Concurrent verifications get disjoint bounded slots and reuse slot 0."""
    verify_sem = threading.Semaphore(2)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=verify_sem,
    )
    wt_a, _ = sandbox.prepare_worktree("FEAT-891", "fc/FEAT-891-slot-a", "main")
    wt_b, _ = sandbox.prepare_worktree("FEAT-892", "fc/FEAT-892-slot-b", "main")
    wt_c, _ = sandbox.prepare_worktree("FEAT-893", "fc/FEAT-893-slot-c", "main")

    # 1. verify_env_equivalence_snapshot is invariant to FORGECRUISE_VERIFY_SLOT_ID
    snap_base = sandbox.verify_env_equivalence_snapshot(wt_a, base_env={"PATH": "/usr/bin"})
    snap_s0 = sandbox.verify_env_equivalence_snapshot(
        wt_a, base_env={"PATH": "/usr/bin", "FORGECRUISE_VERIFY_SLOT_ID": "0"}
    )
    snap_s1 = sandbox.verify_env_equivalence_snapshot(
        wt_a, base_env={"PATH": "/usr/bin", "FORGECRUISE_VERIFY_SLOT_ID": "1"}
    )
    assert snap_base == snap_s0 == snap_s1

    # 2. Concurrent runs under Semaphore(2) receive strictly disjoint slots in {0, 1}
    import forgecruise.workspace as workspace_mod

    real_exec = sandbox.verify_executor.execute
    active_slots: set[int] = set()
    active_lock = threading.Lock()
    observed_concurrent_pairs: list[tuple[int, int]] = []
    seen_slots: list[int] = []
    both_inside = threading.Barrier(2)
    pair_synced = {"done": False}

    def _spy_exec(request: Any) -> Any:
        assert request.verify_slot_id is not None
        sid = request.verify_slot_id
        with active_lock:
            assert sid not in active_slots, f"Duplicate concurrent slot_id {sid}"
            active_slots.add(sid)
            seen_slots.append(sid)
            should_sync = not pair_synced["done"] and len(seen_slots) <= 2
        try:
            if should_sync:
                both_inside.wait(timeout=5.0)
                with active_lock:
                    observed_concurrent_pairs.append((len(active_slots), max(active_slots)))
                    pair_synced["done"] = True
            return real_exec(request)
        finally:
            with active_lock:
                active_slots.discard(sid)

    print_slot_cmd = "python3 -c 'import os; print(os.environ[\"FORGECRUISE_VERIFY_SLOT_ID\"])'"
    mp = pytest.MonkeyPatch()
    mp.setattr(sandbox.verify_executor, "execute", _spy_exec)
    errors: list[BaseException] = []
    outputs: list[int] = []
    out_lock = threading.Lock()
    try:

        def _worker(wt: Path) -> None:
            try:
                res = sandbox.run_verify(wt, print_slot_cmd)
                assert res.succeeded, res.stderr
                with out_lock:
                    outputs.append(int(res.stdout.strip()))
            except BaseException as exc:  # pragma: no cover
                with out_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(wt_a,)),
            threading.Thread(target=_worker, args=(wt_b,)),
            threading.Thread(target=_worker, args=(wt_c,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            assert not t.is_alive()
    finally:
        mp.undo()

    assert errors == []
    assert len(outputs) == 3
    assert set(outputs).issubset({0, 1})
    assert observed_concurrent_pairs == [(2, 1), (2, 1)]

    # 3. Sequential runs reuse slot 0 deterministically
    for _ in range(3):
        seq_res = sandbox.run_verify(wt_a, print_slot_cmd)
        assert seq_res.succeeded
        assert seq_res.stdout.strip() == "0"

    # 4. Slot is released BEFORE verify_semaphore on both command failure and executor exception
    fail_res = sandbox.run_verify(wt_a, "exit 1")
    assert not fail_res.succeeded
    assert sandbox.run_verify(wt_a, print_slot_cmd).stdout.strip() == "0"

    orig_release = verify_sem.release
    release_order: list[str] = []

    def _spy_sem_release(n: int = 1) -> None:
        # When semaphore is released, slot 0 MUST already be free in allocator!
        with sandbox._verify_slot_allocator._lock:
            assert 0 not in sandbox._verify_slot_allocator._in_use
        release_order.append("sem_released_after_slot_free")
        orig_release(n)

    def _boom_exec(_req: Any) -> Any:
        raise RuntimeError("executor-boom")

    mp2 = pytest.MonkeyPatch()
    mp2.setattr(verify_sem, "release", _spy_sem_release)
    mp2.setattr(sandbox.verify_executor, "execute", _boom_exec)
    try:
        with pytest.raises(RuntimeError, match="executor-boom"):
            sandbox.run_verify(wt_a, "true")
    finally:
        mp2.undo()
    assert release_order == ["sem_released_after_slot_free"]
    assert sandbox.run_verify(wt_a, print_slot_cmd).stdout.strip() == "0"

    # 5. Distinct slots are still assigned concurrently when verify_semaphore is None
    unbounded_sb = GitWorktreeSandbox(temp_repo, protected_paths=["tests/"], verify_semaphore=None)
    unbounded_barrier = threading.Barrier(2)
    unbounded_slots: list[int] = []
    unbounded_lock = threading.Lock()
    unbounded_real = unbounded_sb.verify_executor.execute

    def _unbounded_spy(req: Any) -> Any:
        assert req.verify_slot_id is not None
        unbounded_barrier.wait(timeout=5.0)
        with unbounded_lock:
            unbounded_slots.append(req.verify_slot_id)
        return unbounded_real(req)

    mp3 = pytest.MonkeyPatch()
    mp3.setattr(unbounded_sb.verify_executor, "execute", _unbounded_spy)
    try:
        t1 = threading.Thread(target=unbounded_sb.run_verify, args=(wt_a, "true"))
        t2 = threading.Thread(target=unbounded_sb.run_verify, args=(wt_b, "true"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
    finally:
        mp3.undo()
    assert sorted(unbounded_slots) == [0, 1]
    assert workspace_mod is not None


def test_verify_slot_released_during_retry_backoff_cancel_and_budget_expiry(
    temp_repo: Path, tmp_path: Path
) -> None:
    """FEAT-089: Slot is released during retry backoff, reacquired on retry, and never leaked."""
    sem = threading.Semaphore(1)
    sandbox = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=sem,
        verify_transient_retries=1,
        verify_retry_backoff_sec=0.35,
    )
    wt_a, _ = sandbox.prepare_worktree("FIX-894", "fc/FIX-894-slot-backoff-a", "main")
    wt_b, _ = sandbox.prepare_worktree("FIX-895", "fc/FIX-895-slot-backoff-b", "main")

    # 1. During Run A's retry backoff, Run B acquires slot 0; Run A reacquires slot 0 on retry
    slot_log = tmp_path / "slot_order.log"
    a_counter = tmp_path / "slot_a_count.txt"
    cmd_a = _write_verify_script(
        tmp_path,
        "slot_backoff_a.py",
        (
            "import os, pathlib, sys\n"
            f"c = pathlib.Path({str(a_counter)!r})\n"
            f"log = pathlib.Path({str(slot_log)!r})\n"
            "n = int(c.read_text()) + 1 if c.exists() else 1\n"
            "c.write_text(str(n))\n"
            'slot = os.environ["FORGECRUISE_VERIFY_SLOT_ID"]\n'
            'with log.open("a", encoding="utf-8") as fh:\n'
            '    fh.write(f"A-{n}:slot={slot}\\n")\n'
            "if n == 1:\n"
            '    sys.stderr.write("npm error code ERR_SSL_BAD_RECORD_TYPE\\n")\n'
            "    sys.exit(1)\n"
            "sys.exit(0)\n"
        ),
    )
    cmd_b = _write_verify_script(
        tmp_path,
        "slot_backoff_b.py",
        (
            "import os, pathlib\n"
            f"log = pathlib.Path({str(slot_log)!r})\n"
            'slot = os.environ["FORGECRUISE_VERIFY_SLOT_ID"]\n'
            'with log.open("a", encoding="utf-8") as fh:\n'
            '    fh.write(f"B-1:slot={slot}\\n")\n'
        ),
    )
    holder: dict[str, Any] = {}
    t_a = threading.Thread(target=lambda: holder.__setitem__("a", sandbox.run_verify(wt_a, cmd_a)))
    t_a.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if slot_log.exists() and "A-1:slot=0" in slot_log.read_text():
            break
        time.sleep(0.01)
    res_b = sandbox.run_verify(wt_b, cmd_b)
    t_a.join(timeout=10.0)
    assert not t_a.is_alive()
    assert res_b.succeeded and holder["a"].succeeded
    assert slot_log.read_text().splitlines() == ["A-1:slot=0", "B-1:slot=0", "A-2:slot=0"]

    # 2. Cancellation during backoff never leaks slot
    stop_ev = threading.Event()
    sb_cancel = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=threading.Semaphore(1),
        verify_transient_retries=2,
        verify_retry_backoff_sec=5.0,
    )
    c_file = tmp_path / "slot_cancel.txt"
    cancel_cmd = _write_verify_script(
        tmp_path,
        "slot_cancel.py",
        (
            "import pathlib, sys\n"
            f"pathlib.Path({str(c_file)!r}).write_text('1')\n"
            'sys.stderr.write("npm error code EAI_AGAIN\\n")\n'
            "sys.exit(1)\n"
        ),
    )
    c_res: list[Any] = []
    tc = threading.Thread(
        target=lambda: c_res.append(sb_cancel.run_verify(wt_a, cancel_cmd, stop_event=stop_ev))
    )
    tc.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not c_file.exists():
        time.sleep(0.01)
    time.sleep(0.05)
    stop_ev.set()
    tc.join(timeout=3.0)
    assert not tc.is_alive()
    assert getattr(c_res[0], "cancelled", False) is True
    assert sb_cancel._verify_slot_allocator._in_use == set()

    # 3. Budget expiry before attempt execution never leaks slot
    sb_budget = GitWorktreeSandbox(
        temp_repo,
        protected_paths=["tests/"],
        verify_semaphore=threading.Semaphore(1),
        verify_transient_retries=2,
        verify_total_budget_sec=1,
        verify_retry_backoff_sec=0.6,
    )
    budget_cmd = _write_verify_script(
        tmp_path,
        "slot_budget.py",
        (
            "import sys, time\n"
            "time.sleep(0.5)\n"
            'sys.stderr.write("npm error code ENOTFOUND\\n")\n'
            "sys.exit(1)\n"
        ),
    )
    res_bgt = sb_budget.run_verify(wt_a, budget_cmd)
    assert not res_bgt.succeeded
    assert sb_budget._verify_slot_allocator._in_use == set()
