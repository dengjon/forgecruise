"""REFACTOR-005 tests: unified ConcurrentScheduler, ProcessFileLock, intents, leases & teardown."""

from __future__ import annotations

import errno
import fcntl
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    load_config,
    project_config_path,
    project_dir_path,
    save_workspace_config,
)
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    ControlIntentKind,
    ControlIntentStatus,
    Lesson,
    RunPhase,
    RunRecord,
    SpecKind,
    SpecStatus,
)
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scheduler import (
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    ProcessFileLockSet,
    ScheduledProject,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitWorktreeSandbox, run_subprocess_bounded
from forgecruise.workspace_daemon import WorkspaceDaemon

REPO_ROOT = Path(__file__).resolve().parents[2]


def _create_branch(repo: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "branch", branch, "main"],
        cwd=repo,
        check=True,
    )


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    runner: Any | None = None,
    config: ProjectConfig | None = None,
    worktree_observer: Any | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore]:
    cfg = config or load_config(repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
        }
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    sandbox = GitWorktreeSandbox(repo, protected_paths=cfg.protected_paths)
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner or MockRunner(),
        host=host,
        worktree_observer=worktree_observer,
    )
    return engine, spec_store


def test_process_file_lock_contention_skip_fork_isolation_and_enolck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify sorted lock sets, skip_if_locked, fork child fd isolation, and ENOLCK propagation."""
    ws_lock = tmp_path / "workspace.lock"
    alpha_lock = tmp_path / "alpha" / "orchestrator.lock"
    beta_lock = tmp_path / "beta" / "orchestrator.lock"

    # 1. Single-project lock held -> ProcessFileLockSet skips cleanly and releases ws_lock + alpha!
    with ProcessFileLock(beta_lock, mode="daemon", scope="project:beta") as held_beta:
        assert held_beta.locked is True
        lock_set = ProcessFileLockSet(
            workspace_lock_path=ws_lock,
            project_lock_paths=[("beta", beta_lock), ("alpha", alpha_lock)],
            skip_if_locked=True,
        )
        lock_set.acquire()
        assert lock_set.skipped is True
        assert lock_set.locked is False
        assert lock_set.blocked_scope == "project:beta"
        assert f"pid={os.getpid()}" in lock_set.holder_details

        # Verify workspace and alpha locks were BOTH released cleanly after beta contention
        with ProcessFileLock(ws_lock, mode="probe") as probe_ws:
            assert probe_ws.locked is True
        with ProcessFileLock(alpha_lock, mode="probe") as probe_alpha:
            assert probe_alpha.locked is True

        # Without skip_if_locked, contention raises OrchestratorLockError
        with pytest.raises(OrchestratorLockError, match="project:beta"):
            ProcessFileLockSet(
                workspace_lock_path=ws_lock,
                project_lock_paths=[("alpha", alpha_lock), ("beta", beta_lock)],
                skip_if_locked=False,
            ).acquire()

    # 2. Fork child fd isolation: child closes inherited fd WITHOUT unlocking parent's flock!
    fork_lock_path = tmp_path / "fork.lock"
    with ProcessFileLock(fork_lock_path, mode="parent-daemon") as parent_lock:
        inode_before = os.stat(fork_lock_path).st_ino
        pid = os.fork()
        if pid == 0:
            # Child process: _after_fork_child cleared _fd and closed inherited fd without LOCK_UN
            os._exit(0 if not parent_lock.locked else 99)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert parent_lock.locked is True

        # Independent third-party subprocess MUST STILL see the parent's lock as held!
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from pathlib import Path; "
                    "from forgecruise.scheduler import ProcessFileLock; "
                    "lk = ProcessFileLock(Path(sys.argv[1]), skip_if_locked=True).acquire(); "
                    "sys.exit(0 if lk.skipped else 42)"
                ),
                str(fork_lock_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, probe.stderr
        assert os.stat(fork_lock_path).st_ino == inode_before

    # 3. Non-contention OSError (ENOLCK / EACCES) MUST propagate even when skip_if_locked=True!
    def _raise_enolck(_fd: int, _op: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", _raise_enolck)
    with pytest.raises(OSError) as exc_info:
        ProcessFileLock(tmp_path / "enolck.lock", skip_if_locked=True).acquire()
    assert exc_info.value.errno == errno.ENOLCK


def test_control_intents_fifo_expiry_dedupe_stale_head_single_abort_and_async_approve(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Exercise FIFO, dedupe, expiry, stale head, isolated single-spec abort & async approve_pr."""
    worker_a_started = threading.Event()
    worker_b_started = threading.Event()
    worker_b_release = threading.Event()
    worker_a_cancelled = threading.Event()

    class _AbortIsolationRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            if request.spec.id == "FIX-001":
                worker_a_started.set()
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if stop_event is not None and stop_event.is_set():
                        worker_a_cancelled.set()
                        raise RuntimeError("Worker A cancelled by per-spec abort")
                    time.sleep(0.02)
                raise AssertionError("Worker A was never cancelled by abort intent")
            if request.spec.id == "FIX-002":
                worker_b_started.set()
                assert worker_b_release.wait(timeout=10.0)
                assert stop_event is None or not stop_event.is_set()
                return super().run_coding(request, lessons)
            return super().run_coding(request, lessons)

    runner = _AbortIsolationRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/a.py": "A = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/b.py": "B = 1\n"}),
            "FIX-003": MockScenario(initial_files={"app/c.py": "C = 1\n"}),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=runner)

    _create_branch(temp_repo, "feat/a")
    _create_branch(temp_repo, "feat/b")
    spec_a = spec_store.create_spec(
        kind=SpecKind.FIX, slug="abort-me", target_branch="feat/a", allowed_paths=["app/a.py"]
    )
    spec_b = spec_store.create_spec(
        kind=SpecKind.FIX, slug="keep-running", target_branch="feat/b", allowed_paths=["app/b.py"]
    )
    spec_c = spec_store.create_spec(
        kind=SpecKind.FIX, slug="approve-me", target_branch="main", allowed_paths=["app/c.py"]
    )
    spec_store.mark_ready(spec_c.id)

    # First bring spec_c to awaiting_pr_approval on protected main
    c_runs = engine.tick(spec_id=spec_c.id)
    assert len(c_runs) == 1
    assert c_runs[0].phase == RunPhase.NEEDS_HUMAN
    c_run = c_runs[0]
    assert c_run.head_sha is not None

    # Test complete_intent CAS (`WHERE status='pending'`)
    cas_intent = runtime_store.enqueue_intent(kind=ControlIntentKind.RETRY, spec_id=spec_c.id)
    first_done = runtime_store.complete_intent(cas_intent.id, status=ControlIntentStatus.APPLIED)
    second_done = runtime_store.complete_intent(cas_intent.id, status=ControlIntentStatus.FAILED)
    assert first_done is not None and first_done.status == ControlIntentStatus.APPLIED
    assert second_done is None

    # Enqueue expired, stale-head, and valid dedupe intents for spec_c BEFORE starting scheduler
    past_iso = (datetime.now(UTC) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_iso = (datetime.now(UTC) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR, spec_id=spec_c.id, expires_at=past_iso
    )
    stale_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR,
        spec_id=spec_c.id,
        head_sha="0" * 40,
        expires_at=future_iso,
    )

    # Instrument approve_pr so it runs slowly on a worker slot while scheduler keeps looping!
    approve_entered = threading.Event()
    approve_release = threading.Event()
    orig_approve = engine.approve_pr

    def _slow_approve(
        spec_id: str, *, approver: str = "engineer", stop_event: Any = None
    ) -> RunRecord:
        approve_entered.set()
        assert approve_release.wait(timeout=10.0)
        return orig_approve(spec_id, approver=approver, stop_event=stop_event)

    engine.approve_pr = _slow_approve  # type: ignore[method-assign]

    # Mark spec_a and spec_b ready so both launch concurrently
    spec_store.mark_ready(spec_a.id)
    spec_store.mark_ready(spec_b.id)

    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        lease_ttl_sec=60,
        lease_renew_interval_sec=0.05,
    )

    def _driver() -> None:
        assert worker_a_started.wait(timeout=10.0)
        assert worker_b_started.wait(timeout=10.0)

        # Submit slow approve_pr intent + duplicate dedupe_key while both A and B are running
        valid_approve = runtime_store.enqueue_intent(
            kind=ControlIntentKind.APPROVE_PR,
            spec_id=spec_c.id,
            expected_run_id=c_run.id,
            head_sha=c_run.head_sha,
            requester="alice",
            expires_at=future_iso,
            dedupe_key="approve-c-1",
        )
        assert approve_entered.wait(timeout=10.0)

        # While approve_pr is blocked in its worker slot, enqueue single-spec abort for FIX-001!
        # Scheduler MUST process abort promptly (proving approve_pr did NOT stall the loop!)
        abort_intent = runtime_store.enqueue_intent(
            kind=ControlIntentKind.ABORT,
            spec_id=spec_a.id,
            dedupe_key="abort-a-1",
        )
        assert worker_a_cancelled.wait(timeout=10.0)

        # Wait until abort intent finishes, then release approve_pr and sibling worker B
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur = runtime_store.get_intent(abort_intent.id)
            if cur is not None and cur.status == ControlIntentStatus.APPLIED:
                break
            time.sleep(0.02)

        approve_release.set()
        worker_b_release.set()

        # Enqueue a duplicate approve_pr intent with same dedupe_key once C is merged
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur_ap = runtime_store.get_intent(valid_approve.id)
            if cur_ap is not None and cur_ap.status == ControlIntentStatus.APPLIED:
                break
            time.sleep(0.02)
        dup_approve = runtime_store.enqueue_intent(
            kind=ControlIntentKind.APPROVE_PR,
            spec_id=spec_c.id,
            dedupe_key="approve-c-1",
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cur_dup = runtime_store.get_intent(dup_approve.id)
            if cur_dup is not None and cur_dup.status == ControlIntentStatus.APPLIED:
                break
            time.sleep(0.02)
        scheduler.request_stop()

    driver_thread = threading.Thread(target=_driver, daemon=True)
    driver_thread.start()
    summary = scheduler.run_forever()
    driver_thread.join(timeout=10.0)

    # Expired & stale-head intents failed cleanly; abort, approve, and dedupe applied cleanly
    exp_row = runtime_store.get_intent(exp_intent.id)
    stale_row = runtime_store.get_intent(stale_intent.id)
    assert exp_row is not None and exp_row.status == ControlIntentStatus.FAILED
    assert stale_row is not None and stale_row.status == ControlIntentStatus.FAILED
    assert summary.intents_applied >= 3
    assert summary.intents_failed >= 2

    # FIX-001 was aborted, FIX-002 survived and merged cleanly, FIX-003 merged via approve_pr!
    assert spec_store.get_spec(spec_a.id).status == SpecStatus.CLOSED
    b_latest = runtime_store.get_latest_run_for_spec(spec_b.id)
    c_latest = runtime_store.get_latest_run_for_spec(spec_c.id)
    assert b_latest is not None and b_latest.phase == RunPhase.MERGED
    assert c_latest is not None and c_latest.phase == RunPhase.MERGED


def test_lease_renewal_across_ttl_and_crash_preserves_terminal_state(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Verify lease renewal extends TTL, wrong PID rejected, and crash respects terminal state."""
    entered = threading.Event()
    release = threading.Event()

    class _SlowLeaseRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            _ = stop_event
            entered.set()
            assert release.wait(timeout=10.0)
            return super().run_coding(request, lessons)

    _create_branch(temp_repo, "feat/lease")
    runner = _SlowLeaseRunner({"FIX-001": MockScenario(initial_files={"app/l.py": "L = 1\n"})})
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=runner)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX, slug="lease-spec", target_branch="feat/lease", allowed_paths=["app/l.py"]
    )
    spec_store.mark_ready(spec.id)

    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        lease_ttl_sec=1200,
        lease_renew_interval_sec=0.05,
    )
    observed_leases: list[str] = []

    def _watch_lease() -> None:
        assert entered.wait(timeout=10.0)
        run = runtime_store.get_latest_run_for_spec(spec.id)
        assert run is not None and run.lease_expires_at is not None
        observed_leases.append(run.lease_expires_at)

        # Wrong PID must NOT renew lease
        assert runtime_store.renew_run_lease(run.id, ttl_sec=60, owner_pid=99999999) is None

        # Wait >1.1s so ISO-second granularity advances and scheduler renews the lease
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            cur = runtime_store.get_run(run.id)
            if cur and cur.lease_expires_at and cur.lease_expires_at > observed_leases[0]:
                observed_leases.append(cur.lease_expires_at)
                break
            time.sleep(0.05)
        release.set()

    watcher = threading.Thread(target=_watch_lease, daemon=True)
    watcher.start()
    scheduler.run_forever(drain=True)
    watcher.join(timeout=10.0)

    assert len(observed_leases) == 2, f"Expected renewed lease > initial: {observed_leases}"
    final_run = runtime_store.get_latest_run_for_spec(spec.id)
    assert final_run is not None and final_run.phase == RunPhase.MERGED
    # Terminal phase cannot have its lease renewed
    assert runtime_store.renew_run_lease(final_run.id, ttl_sec=60) is None

    # Crash after MERGED keeps terminal state; transient crash notifies WorktreeObserver
    observed_status: list[tuple[Path, str, bool]] = []

    class _CrashObserver:
        def on_worktree_status(
            self,
            worktree_path: Path,
            *,
            status: str,
            comment: str = "",
            needs_human: bool = False,
        ) -> None:
            _ = comment
            observed_status.append((worktree_path, status, needs_human))

        def on_worktree_reference(
            self, worktree_path: Path, *, url: str, kind: str = "pull_request"
        ) -> None:
            _ = (worktree_path, url, kind)

    engine.runtime.worktree_observer = _CrashObserver()
    from concurrent.futures import Future

    from forgecruise.scheduler import _InFlightEntry

    proj = scheduler._projects[0]
    merged_entry = _InFlightEntry(
        project=proj,
        spec=spec,
        run=final_run,
        future=Future(),
        abort_event=threading.Event(),
    )
    after_merged_crash = scheduler._handle_worker_crash(merged_entry, RuntimeError("late boom"))
    assert after_merged_crash is not None and after_merged_crash.phase == RunPhase.MERGED
    assert observed_status == []

    # Transient crash notifies WorktreeObserver with needs_human=True
    transient_spec = spec_store.create_spec(
        kind=SpecKind.FIX, slug="crash-obs", target_branch="feat/lease", allowed_paths=["app/z.py"]
    )
    t_run = runtime_store.claim_and_create_run(
        spec_id=transient_spec.id,
        phase=RunPhase.CODING,
        branch_name="fc/FIX-002-crash",
        target_branch="feat/lease",
        max_autofix_rounds=1,
    )
    assert t_run is not None
    t_run = runtime_store.update_run(t_run.model_copy(update={"worktree_path": str(temp_repo)}))
    transient_entry = _InFlightEntry(
        project=proj,
        spec=transient_spec,
        run=t_run,
        future=Future(),
        abort_event=threading.Event(),
    )
    crashed = scheduler._handle_worker_crash(transient_entry, RuntimeError("transient boom"))
    assert crashed is not None and crashed.phase == RunPhase.NEEDS_HUMAN
    assert observed_status and observed_status[-1][1] == "needs_human"
    assert observed_status[-1][2] is True


def test_force_stop_kills_descendant_process_group_and_strict_teardown_order(
    temp_repo: Path, tmp_path: Path
) -> None:
    """Prove force-stop sends killpg to real child process group AND join -> close -> unlock."""
    events: list[str] = []
    child_pid_file = tmp_path / "descendant.pid"
    child_started = threading.Event()

    class _TrackedStore(RuntimeStore):
        def close(self) -> None:
            events.append("store.close")
            super().close()

    class _TrackedLock(ProcessFileLock):
        def release(self) -> None:
            events.append("lock.release")
            super().release()

    class _SubprocessRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            _ = lessons
            # Spawn a real child process in its own process group via run_subprocess_bounded
            script = (
                "import os, pathlib, time; "
                f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
                "time.sleep(30)"
            )
            child_started.set()
            try:
                res = run_subprocess_bounded(
                    [sys.executable, "-c", script],
                    cwd=request.worktree_path,
                    timeout_sec=30,
                    stop_event=stop_event,
                )
                assert res.cancelled is True
            finally:
                events.append("worker.exit")
            raise RuntimeError("cancelled by force stop")

    db_path = tmp_path / "tracked.db"
    lock_path = tmp_path / "orchestrator.lock"
    store = _TrackedStore(db_path)
    lock = _TrackedLock(lock_path).acquire()

    _create_branch(temp_repo, "feat/k")
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
            "shutdown_grace_sec": 1,
        }
    )
    engine, spec_store = _build_engine(temp_repo, store, runner=_SubprocessRunner(), config=cfg)
    spec = spec_store.create_spec(
        kind=SpecKind.FIX, slug="killpg-test", target_branch="feat/k", allowed_paths=["app/"]
    )
    spec_store.mark_ready(spec.id)

    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        managed_stores=[store],
        managed_lock=lock,
    )

    def _trigger_double_sigint() -> None:
        assert child_started.wait(timeout=10.0)
        deadline = time.monotonic() + 10.0
        while not child_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert child_pid_file.exists()
        # First stop (graceful), immediately followed by second stop (force -> killpg)
        scheduler.request_stop(force=False)
        time.sleep(0.05)
        scheduler.request_stop(force=True)

    stopper = threading.Thread(target=_trigger_double_sigint, daemon=True)
    stopper.start()
    summary = scheduler.run_forever()
    stopper.join(timeout=10.0)

    assert summary.interrupted_in_flight == 1
    # Descendant process MUST be dead after killpg
    descendant_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(descendant_pid, 0)

    # Strict teardown order: worker.exit MUST precede store.close, which MUST precede lock.release
    assert "worker.exit" in events
    assert "store.close" in events
    assert "lock.release" in events
    assert events.index("worker.exit") < events.index("store.close") < events.index("lock.release")
    assert lock.locked is False


def test_workspace_daemon_inspect_surfaces_project_errors(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path]
) -> None:
    """`inspect_pending_work_with_errors()` surfaces broken project errors instead of swallowing."""
    ws = tmp_path / "ws"
    ws_cfg = WorkspaceConfig(runner=RunnerKind.MOCK)
    save_workspace_config(ws, ws_cfg)

    ok_repo = git_repo_factory(tmp_path / "ok-repo")
    good_dir = project_dir_path(ws, ws_cfg, "good")
    good_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(good_dir).write_text(
        f"project_name: good\nrepo_path: {ok_repo}\ndefault_branch: main\n",
        encoding="utf-8",
    )
    (good_dir / "specs" / "active").mkdir(parents=True, exist_ok=True)

    broken_dir = project_dir_path(ws, ws_cfg, "broken")
    broken_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(broken_dir).write_text(
        "project_name: broken\nrepo_path: /nonexistent\nrunner: invalid_runner_xyz\n",
        encoding="utf-8",
    )

    daemon = WorkspaceDaemon(ws, ensure_repos=False)
    items, errors = daemon.inspect_pending_work_with_errors()
    assert items == []
    assert "broken" in errors
    assert "good" not in errors
    assert daemon.last_inspect_errors == errors
    assert isinstance(ScheduledProject(project_id="good", engine=None), ScheduledProject)  # type: ignore[arg-type]


def test_abort_intent_finalized_when_arriving_during_in_flight_approve_pr(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """ABORT arriving during approve_pr finalizes cleanly (APPLIED on cancel, FAILED on merge)."""
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
        }
    )
    runner = MockRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/a.py": "A = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/b.py": "B = 1\n"}),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=runner, config=cfg)

    spec_cancel = spec_store.create_spec(
        kind=SpecKind.FIX, slug="approve-cancel", target_branch="main", allowed_paths=["app/a.py"]
    )
    spec_merge = spec_store.create_spec(
        kind=SpecKind.FIX, slug="approve-merge", target_branch="main", allowed_paths=["app/b.py"]
    )
    spec_store.mark_ready(spec_cancel.id)
    spec_store.mark_ready(spec_merge.id)

    # Advance both specs to AWAITING_PR_APPROVAL
    runs = engine.tick()
    assert len(runs) == 2
    assert all(r.phase == RunPhase.NEEDS_HUMAN for r in runs)

    # Sub-case A: approve_pr stops on abort_event without merging -> ABORT intent becomes APPLIED
    cancel_entered = threading.Event()
    orig_approve = engine.approve_pr

    def _cancellable_approve(
        spec_id: str,
        *,
        approver: str = "engineer",
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        if spec_id == spec_cancel.id:
            cancel_entered.set()
            assert stop_event is not None
            assert stop_event.wait(timeout=10.0)
            raise RuntimeError("approve_pr cancelled by abort")
        return orig_approve(spec_id, approver=approver, stop_event=stop_event)

    engine.approve_pr = _cancellable_approve  # type: ignore[method-assign]
    ap_intent_a = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR,
        spec_id=spec_cancel.id,
        project_id=cfg.project_name,
        payload={"approver": "alice"},
    )
    abort_intent_a_id: list[str] = []

    def _enqueue_abort_a() -> None:
        assert cancel_entered.wait(timeout=10.0)
        ab = runtime_store.enqueue_intent(
            kind=ControlIntentKind.ABORT,
            spec_id=spec_cancel.id,
            project_id=cfg.project_name,
        )
        abort_intent_a_id.append(ab.id)

    scheduler_a = ConcurrentScheduler(engine, interval=0.05)
    t_a = threading.Thread(target=_enqueue_abort_a, daemon=True)
    t_a.start()
    scheduler_a.run_forever(drain=True)
    t_a.join(timeout=10.0)

    assert len(abort_intent_a_id) == 1
    ap_row_a = runtime_store.get_intent(ap_intent_a.id)
    ab_row_a = runtime_store.get_intent(abort_intent_a_id[0])
    assert ap_row_a is not None and ap_row_a.status == ControlIntentStatus.FAILED
    assert ab_row_a is not None and ab_row_a.status == ControlIntentStatus.APPLIED
    assert spec_store.get_spec(spec_cancel.id).status == SpecStatus.CLOSED
    assert scheduler_a._pending_aborts == {}

    # Sub-case B: approve_pr completes merge while ABORT is queued -> ABORT intent becomes FAILED
    merge_entered = threading.Event()
    merge_proceed = threading.Event()

    def _merging_approve(
        spec_id: str,
        *,
        approver: str = "engineer",
        stop_event: threading.Event | None = None,
    ) -> RunRecord:
        if spec_id == spec_merge.id:
            merge_entered.set()
            assert merge_proceed.wait(timeout=10.0)
            return orig_approve(spec_id, approver=approver, stop_event=None)
        return orig_approve(spec_id, approver=approver, stop_event=stop_event)

    engine.approve_pr = _merging_approve  # type: ignore[method-assign]
    ap_intent_b = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_PR,
        spec_id=spec_merge.id,
        project_id=cfg.project_name,
        payload={"approver": "alice"},
    )
    abort_intent_b_id: list[str] = []

    def _enqueue_abort_b() -> None:
        assert merge_entered.wait(timeout=10.0)
        ab = runtime_store.enqueue_intent(
            kind=ControlIntentKind.ABORT,
            spec_id=spec_merge.id,
            project_id=cfg.project_name,
        )
        abort_intent_b_id.append(ab.id)
        # Wait until scheduler picks up ABORT into _pending_aborts before letting merge finish
        deadline = time.monotonic() + 5.0
        while not scheduler_b._pending_aborts and time.monotonic() < deadline:
            time.sleep(0.02)
        merge_proceed.set()

    scheduler_b = ConcurrentScheduler(engine, interval=0.05)
    t_b = threading.Thread(target=_enqueue_abort_b, daemon=True)
    t_b.start()
    scheduler_b.run_forever(drain=True)
    t_b.join(timeout=10.0)

    assert len(abort_intent_b_id) == 1
    ap_row_b = runtime_store.get_intent(ap_intent_b.id)
    ab_row_b = runtime_store.get_intent(abort_intent_b_id[0])
    assert ap_row_b is not None and ap_row_b.status == ControlIntentStatus.APPLIED
    assert ab_row_b is not None and ab_row_b.status == ControlIntentStatus.FAILED
    assert scheduler_b._pending_aborts == {}


def test_drain_teardown_joins_workers_on_callback_error_and_keyboard_interrupt(
    temp_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teardown must force-stop & join workers before store.close / lock.release on errors."""
    # Sub-case A: on_run_complete raises while sibling worker is still running
    events_a: list[str] = []
    worker2_started = threading.Event()
    worker1_release = threading.Event()

    class _TrackedStore(RuntimeStore):
        def __init__(self, path: Path, sink: list[str]) -> None:
            super().__init__(path)
            self._sink = sink

        def close(self) -> None:
            self._sink.append("store.close")
            super().close()

    class _TrackedLock(ProcessFileLock):
        def __init__(self, path: Path, sink: list[str]) -> None:
            super().__init__(path)
            self._sink = sink

        def release(self) -> None:
            self._sink.append("lock.release")
            super().release()

    class _TwoWorkerRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            if request.spec.id == "FIX-001":
                assert worker1_release.wait(timeout=10.0)
                return super().run_coding(request, lessons)
            worker2_started.set()
            worker1_release.set()
            try:
                assert stop_event is not None
                deadline = time.monotonic() + 10.0
                while not getattr(stop_event, "immediate", False) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert getattr(stop_event, "immediate", False) is True
            finally:
                events_a.append("worker2.exit")
            raise RuntimeError("worker2 force-stopped")

    _create_branch(temp_repo, "feat/td")
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
            "shutdown_grace_sec": 5,
        }
    )
    store_a = _TrackedStore(tmp_path / "td_a.db", events_a)
    lock_a = _TrackedLock(tmp_path / "td_a.lock", events_a).acquire()
    engine_a, spec_store_a = _build_engine(
        temp_repo,
        store_a,
        runner=_TwoWorkerRunner({"FIX-001": MockScenario(initial_files={"app/t1.py": "T = 1\n"})}),
        config=cfg,
    )
    s1 = spec_store_a.create_spec(
        kind=SpecKind.FIX, slug="td-fast", target_branch="feat/td", allowed_paths=["app/t1.py"]
    )
    s2 = spec_store_a.create_spec(
        kind=SpecKind.FIX, slug="td-slow", target_branch="feat/td", allowed_paths=["app/t2.py"]
    )
    spec_store_a.mark_ready(s1.id)
    spec_store_a.mark_ready(s2.id)

    def _boom_on_complete(run: RunRecord) -> None:
        if run.spec_id == s1.id:
            raise RuntimeError("on_run_complete boom")

    sched_a = ConcurrentScheduler(
        engine_a,
        interval=0.05,
        on_run_complete=_boom_on_complete,
        managed_stores=[store_a],
        managed_lock=lock_a,
    )
    with pytest.raises(RuntimeError, match="on_run_complete boom"):
        sched_a.run_forever(max_cycles=1)

    assert "worker2.exit" in events_a
    assert (
        events_a.index("worker2.exit")
        < events_a.index("store.close")
        < events_a.index("lock.release")
    )
    assert lock_a.locked is False

    # Sub-case B: KeyboardInterrupt during teardown wakeup_pipe.wait() still joins worker first
    from forgecruise.scheduler import _WakeupPipe

    events_b: list[str] = []
    w_started = threading.Event()

    class _BlockingRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            _ = (request, lessons)
            w_started.set()
            try:
                assert stop_event is not None
                deadline = time.monotonic() + 10.0
                while not getattr(stop_event, "immediate", False) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert getattr(stop_event, "immediate", False) is True
            finally:
                events_b.append("worker.exit")
            raise RuntimeError("interrupted")

    store_b = _TrackedStore(tmp_path / "td_b.db", events_b)
    lock_b = _TrackedLock(tmp_path / "td_b.lock", events_b).acquire()
    engine_b, spec_store_b = _build_engine(temp_repo, store_b, runner=_BlockingRunner(), config=cfg)
    s3 = spec_store_b.create_spec(
        kind=SpecKind.FIX, slug="td-kb", target_branch="feat/td", allowed_paths=["app/t3.py"]
    )
    spec_store_b.mark_ready(s3.id)

    orig_wait = _WakeupPipe.wait
    raised_kb = False

    def _interrupt_once(self: _WakeupPipe, timeout: float) -> bool:
        nonlocal raised_kb
        if w_started.is_set() and not raised_kb:
            raised_kb = True
            raise KeyboardInterrupt("simulated SIGINT during teardown")
        return orig_wait(self, timeout)

    monkeypatch.setattr(_WakeupPipe, "wait", _interrupt_once)
    sched_b = ConcurrentScheduler(
        engine_b,
        interval=0.05,
        managed_stores=[store_b],
        managed_lock=lock_b,
    )
    with pytest.raises(KeyboardInterrupt, match="simulated SIGINT"):
        sched_b.run_forever(max_cycles=1)

    assert "worker.exit" in events_b
    assert (
        events_b.index("worker.exit")
        < events_b.index("store.close")
        < events_b.index("lock.release")
    )
    assert lock_b.locked is False


def test_workspace_daemon_run_forever_fetches_managed_target_checkouts_periodically(
    tmp_path: Path, git_repo_factory: Callable[[Path], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`WorkspaceDaemon.run_forever()` must fetch managed target checkouts via RepoManager."""
    from forgecruise.repos import RepoManager

    bare_target = tmp_path / "remote-target.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare_target)], check=True)
    seed_repo = git_repo_factory(tmp_path / "seed-target")
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "remote", "add", "origin", str(bare_target)],
        cwd=seed_repo,
        check=True,
    )
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "push", "-u", "origin", "main"],
        cwd=seed_repo,
        check=True,
    )

    ws = tmp_path / "ws"
    ws_cfg = WorkspaceConfig(runner=RunnerKind.MOCK)
    save_workspace_config(ws, ws_cfg)
    proj_dir = project_dir_path(ws, ws_cfg, "managed")
    proj_dir.mkdir(parents=True, exist_ok=True)
    project_config_path(proj_dir).write_text(
        f"project_name: managed\nrepo_url: {bare_target}\ndefault_branch: main\n",
        encoding="utf-8",
    )
    (proj_dir / "specs" / "active").mkdir(parents=True, exist_ok=True)

    fetch_calls: list[tuple[bool, bool, bool]] = []
    pushed_new_commit = False
    new_commit_sha: list[str] = []
    orig_ensure_ready = RepoManager.ensure_ready

    def _spied_ensure_ready(
        self: RepoManager,
        ctx: Any,
        *,
        fetch: bool = True,
        run_setup: bool = False,
        run_setup_on_clone: bool = True,
    ) -> Any:
        nonlocal pushed_new_commit
        res = orig_ensure_ready(
            self,
            ctx,
            fetch=fetch,
            run_setup=run_setup,
            run_setup_on_clone=run_setup_on_clone,
        )
        fetch_calls.append((fetch, run_setup, self.repo_locks is not None))
        if not pushed_new_commit:
            # After startup clone/fetch completes, push a new commit to bare_target
            pushed_new_commit = True
            (seed_repo / "REMOTE_UPDATE.txt").write_text("fresh\n", encoding="utf-8")
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "add", "REMOTE_UPDATE.txt"],
                cwd=seed_repo,
                check=True,
            )
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "commit", "-m", "feat: remote update"],
                cwd=seed_repo,
                check=True,
            )
            subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "push", "origin", "main"],
                cwd=seed_repo,
                check=True,
            )
            sha = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "HEAD"],
                cwd=seed_repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            new_commit_sha.append(sha)
        return res

    monkeypatch.setattr(RepoManager, "ensure_ready", _spied_ensure_ready)

    daemon = WorkspaceDaemon(ws, ensure_repos=True)
    _summary, skipped, _reason = daemon.run_forever(interval=0.05, max_cycles=3)
    assert skipped is False
    # At least startup + 1 periodic fetch occurred
    assert len(fetch_calls) >= 2
    assert any(
        fetch and (not run_setup) and has_locks for fetch, run_setup, has_locks in fetch_calls[1:]
    )

    # Managed checkout's origin/main MUST have fetched the post-startup commit
    from forgecruise.config import load_workspace_project_context

    managed_checkout = load_workspace_project_context(ws, "managed").target_repo
    origin_main_sha = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "rev-parse", "refs/remotes/origin/main"],
        cwd=managed_checkout,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert new_commit_sha and origin_main_sha == new_commit_sha[0]


def test_scheduler_hold_unhold_intents_control_policy_and_already_merged(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Scheduler enforces ControlPolicyConfig on HOLD/UNHOLD, replays request_id, fails merged."""
    from forgecruise.config import ApprovalPolicyConfig, ControlPolicyConfig

    _create_branch(temp_repo, "feat/hold-daemon")
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 1,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
            "approval_policy": ApprovalPolicyConfig(
                authorized_approvers=["pr-reviewer"],
                bot_accounts=["fc-bot"],
            ),
            "control_policy": ControlPolicyConfig(
                boundary_approvers=["sec-lead"],
                hold_operators=["ops-oncall"],
                require_actor=True,
            ),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg)

    spec_active = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="daemon-hold-target",
        title="Daemon hold target",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_active.id)

    spec_merged = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="daemon-already-merged",
        title="Already merged target",
        target_branch="feat/hold-daemon",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_merged.id)
    merged_runs = engine.tick(spec_id=spec_merged.id)
    assert len(merged_runs) == 1 and merged_runs[0].phase == RunPhase.MERGED

    # 1. Unauthorized actor & bot inserted directly into SQLite MUST fail at daemon execution.
    bad_actor_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_active.id,
        payload={"reason": "unauthorized"},
        actor="pr-reviewer",
        request_id="req-unauth",
    )
    bot_actor_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_active.id,
        payload={"reason": "bot attempt"},
        actor="fc-bot[bot]",
        request_id="req-bot",
    )
    # 2. Valid HOLD intent for active spec.
    hold_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_active.id,
        payload={"reason": "ops maintenance window"},
        actor="ops-oncall",
        request_id="req-hold-ok",
    )
    # 3. Late HOLD intent for already-merged spec MUST fail cleanly with already_merged.
    late_hold_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_merged.id,
        payload={"reason": "too late"},
        actor="ops-oncall",
        request_id="req-late-hold",
    )

    scheduler = ConcurrentScheduler(engine, interval=0.05)
    scheduler.run_forever(max_cycles=1)

    bad_done = runtime_store.get_intent(bad_actor_intent.id)
    assert bad_done is not None and bad_done.status == ControlIntentStatus.FAILED
    assert "not authorized" in (bad_done.error or "")

    bot_done = runtime_store.get_intent(bot_actor_intent.id)
    assert bot_done is not None and bot_done.status == ControlIntentStatus.FAILED
    assert "bot_accounts" in (bot_done.error or "")

    hold_done = runtime_store.get_intent(hold_intent.id)
    assert hold_done is not None and hold_done.status == ControlIntentStatus.APPLIED
    controls = runtime_store.get_spec_controls(spec_active.id)
    assert controls.held is True
    assert controls.hold_reason == "ops maintenance window"
    assert controls.held_by == "ops-oncall"

    late_done = runtime_store.get_intent(late_hold_intent.id)
    assert late_done is not None and late_done.status == ControlIntentStatus.FAILED
    assert "already_merged" in (late_done.error or "")
    assert runtime_store.get_spec_controls(spec_merged.id).held is False

    # Replaying the failed request_id returns the exact FAILED intent without resurrecting it.
    replayed_late = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_merged.id,
        payload={"reason": "too late"},
        actor="ops-oncall",
        request_id="req-late-hold",
    )
    assert replayed_late.id == late_hold_intent.id
    assert replayed_late.status == ControlIntentStatus.FAILED

    # Now drain UNHOLD via daemon and verify hold clears and run.unheld is emitted.
    unhold_intent = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec_active.id,
        payload={},
        actor="ops-oncall",
        request_id="req-unhold-ok",
    )
    scheduler_2 = ConcurrentScheduler(engine, interval=0.05)
    scheduler_2.run_forever(max_cycles=1)
    unhold_done = runtime_store.get_intent(unhold_intent.id)
    assert unhold_done is not None and unhold_done.status == ControlIntentStatus.APPLIED
    assert runtime_store.get_spec_controls(spec_active.id).held is False
    ev_types = [ev.event_type for ev in runtime_store.list_events(limit=200)]
    assert "run.held" in ev_types
    assert "run.unheld" in ev_types


def test_scheduler_hold_defers_during_merging_and_duplicate_dedupe_enforces_policy_and_digest(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """HOLD defers while MERGING; duplicate dedupe_key still enforces actor policy and digest."""
    from forgecruise.config import ApprovalPolicyConfig, ControlPolicyConfig
    from forgecruise.models import BoundaryApprovalGrant, NeedsHumanGate, PathBoundaryCheck

    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 1,
            "default_verify_cmd": "true",
            "protected_branches": ["main"],
            "approval_policy": ApprovalPolicyConfig(
                authorized_approvers=["pr-reviewer"],
                bot_accounts=["fc-bot"],
            ),
            "control_policy": ControlPolicyConfig(
                boundary_approvers=["sec-lead"],
                hold_operators=["ops-oncall"],
                require_actor=True,
            ),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg)

    spec_merging = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="hold-during-merging",
        title="Hold during merging",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_merging.id)
    merging_run = runtime_store.create_run(
        RunRecord(
            id="run-010",
            spec_id=spec_merging.id,
            phase=RunPhase.MERGING,
            branch_name=f"fc/{spec_merging.id}-hold-during-merging",
            target_branch="main",
            head_sha="a" * 40,
            lease_expires_at="2099-01-01T00:00:00Z",
        )
    )

    # 1. HOLD arriving while run is in RunPhase.MERGING stays PENDING (never falsely APPLIED).
    merging_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_merging.id,
        payload={"reason": "late freeze"},
        actor="ops-oncall",
        request_id="req-during-merging",
    )
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    still_pending = runtime_store.get_intent(merging_hold.id)
    assert still_pending is not None and still_pending.status == ControlIntentStatus.PENDING
    assert runtime_store.get_spec_controls(spec_merging.id).held is False

    # Once the in-flight merge lands (MERGED), the deferred HOLD fails cleanly as already_merged.
    runtime_store.update_run(
        merging_run.model_copy(update={"phase": RunPhase.MERGED, "merge_sha": "b" * 40})
    )
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    settled_hold = runtime_store.get_intent(merging_hold.id)
    assert settled_hold is not None and settled_hold.status == ControlIntentStatus.FAILED
    assert "already_merged" in (settled_hold.error or "")
    assert runtime_store.get_spec_controls(spec_merging.id).held is False

    # 2. Duplicate dedupe_key MUST still enforce authorize_control_actor and expected_pause_digest!
    spec_dup = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dedupe-auth-and-digest",
        title="Dedupe auth and digest",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_dup.id)
    resumed_run = runtime_store.create_run(
        RunRecord(
            id="run-011",
            spec_id=spec_dup.id,
            phase=RunPhase.IN_REVIEW,
            branch_name=f"fc/{spec_dup.id}-dedupe-auth-and-digest",
            target_branch="main",
            base_sha="1" * 40,
            head_sha="2" * 40,
            pause_revision=1,
            boundary_check=PathBoundaryCheck(
                passed=False,
                changed_files=["other/a.py"],
                outside_allowed=["other/a.py"],
            ),
            boundary_approval=BoundaryApprovalGrant(
                run_id="run-011",
                base_sha="1" * 40,
                head_sha="2" * 40,
                spec_sha="c" * 64,
                policy_digest="d" * 64,
                approved_entries=[],
            ),
            lease_expires_at="2099-01-01T00:00:00Z",
        )
    )
    assert resumed_run.id == "run-011"

    scheduler = ConcurrentScheduler(engine, interval=0.05)
    proj_id = scheduler._projects[0].project_id  # noqa: SLF001

    # Seed applied HOLD dedupe_key + active hold, then enqueue unauthorized duplicate HOLD.
    applied_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_dup.id,
        payload={"reason": "first hold"},
        dedupe_key="dup-hold-key",
        actor="ops-oncall",
    )
    runtime_store.apply_spec_hold(
        spec_id=spec_dup.id,
        held=True,
        reason="first hold",
        actor="ops-oncall",
        intent_id=applied_hold.id,
    )
    scheduler._remember_dedupe(proj_id, applied_hold)  # noqa: SLF001

    unauth_dup_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_dup.id,
        payload={"reason": "first hold"},
        dedupe_key="dup-hold-key",
        actor="pr-reviewer",
    )
    bot_dup_hold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_dup.id,
        payload={"reason": "first hold"},
        dedupe_key="dup-hold-key",
        actor="fc-bot",
    )

    # Seed applied APPROVE_BOUNDARY dedupe_key with pause_digest, then test bad actor & bad digest.
    good_digest = f"sha256:{'a' * 64}"
    bad_digest = f"sha256:{'0' * 64}"
    applied_ab = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec_dup.id,
        payload={"run_id": "run-011", "pause_digest": good_digest},
        dedupe_key="dup-ab-key",
        head_sha="2" * 40,
        actor="sec-lead",
    )
    runtime_store.complete_intent(applied_ab.id, status=ControlIntentStatus.APPLIED)
    scheduler._remember_dedupe(proj_id, applied_ab)  # noqa: SLF001

    unauth_dup_ab = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec_dup.id,
        payload={"run_id": "run-011", "expected_pause_digest": good_digest},
        dedupe_key="dup-ab-key",
        head_sha="2" * 40,
        actor="ops-oncall",
    )
    bad_digest_dup_ab = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec_dup.id,
        payload={"run_id": "run-011", "expected_pause_digest": bad_digest},
        dedupe_key="dup-ab-key",
        head_sha="2" * 40,
        actor="sec-lead",
    )
    ok_dup_ab = runtime_store.enqueue_intent(
        kind=ControlIntentKind.APPROVE_BOUNDARY,
        spec_id=spec_dup.id,
        payload={"run_id": "run-011", "expected_pause_digest": good_digest},
        dedupe_key="dup-ab-key",
        head_sha="2" * 40,
        actor="sec-lead",
    )

    scheduler.run_forever(max_cycles=1)

    for failed_id, expected_msg in (
        (unauth_dup_hold.id, "not authorized"),
        (bot_dup_hold.id, "bot_accounts"),
        (unauth_dup_ab.id, "not authorized"),
        (bad_digest_dup_ab.id, "Pause digest mismatch"),
    ):
        row = runtime_store.get_intent(failed_id)
        assert row is not None and row.status == ControlIntentStatus.FAILED
        assert expected_msg in (row.error or "")

    ok_row = runtime_store.get_intent(ok_dup_ab.id)
    assert ok_row is not None and ok_row.status == ControlIntentStatus.APPLIED

    # 3. HOLD #1 + UNHOLD #2 (plus duplicate-dedupe UNHOLD #3) queued while MERGING must ALL
    #    defer together so UNHOLD never overtakes HOLD and inverts FIFO order if merge fails.
    spec_fifo = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="merging-fifo-order",
        title="Merging FIFO hold/unhold order",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec_fifo.id)
    fifo_run = runtime_store.create_run(
        RunRecord(
            id="run-012",
            spec_id=spec_fifo.id,
            phase=RunPhase.MERGING,
            branch_name=f"fc/{spec_fifo.id}-merging-fifo-order",
            target_branch="main",
            head_sha="e" * 40,
            lease_expires_at="2099-01-01T00:00:00Z",
        )
    )
    fifo_sched = ConcurrentScheduler(engine, interval=0.05)
    fifo_proj_id = fifo_sched._projects[0].project_id  # noqa: SLF001
    # Seed a previously applied UNHOLD dedupe key so duplicate convergence is also tested!
    prev_unhold = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec_fifo.id,
        payload={},
        dedupe_key="dup-unhold-merging",
        actor="ops-oncall",
    )
    runtime_store.complete_intent(prev_unhold.id, status=ControlIntentStatus.APPLIED)
    fifo_sched._remember_dedupe(fifo_proj_id, prev_unhold)  # noqa: SLF001

    hold_1 = runtime_store.enqueue_intent(
        kind=ControlIntentKind.HOLD,
        spec_id=spec_fifo.id,
        payload={"reason": "freeze during merge"},
        actor="ops-oncall",
        request_id="req-fifo-hold-1",
    )
    unhold_2 = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec_fifo.id,
        payload={},
        actor="ops-oncall",
        request_id="req-fifo-unhold-2",
    )
    dup_unhold_3 = runtime_store.enqueue_intent(
        kind=ControlIntentKind.UNHOLD,
        spec_id=spec_fifo.id,
        payload={},
        dedupe_key="dup-unhold-merging",
        actor="ops-oncall",
        request_id="req-fifo-unhold-3",
    )

    fifo_sched.run_forever(max_cycles=1)
    for deferred_id in (hold_1.id, unhold_2.id, dup_unhold_3.id):
        deferred_row = runtime_store.get_intent(deferred_id)
        assert deferred_row is not None
        assert deferred_row.status == ControlIntentStatus.PENDING
    assert runtime_store.get_spec_controls(spec_fifo.id).held is False

    # Now the in-flight merge fails back to NEEDS_HUMAN: next cycle drains strictly in FIFO
    # order (HOLD #1 -> UNHOLD #2 -> UNHOLD #3), leaving held=False (never inverted to True!).
    runtime_store.update_run(
        fifo_run.model_copy(
            update={
                "phase": RunPhase.NEEDS_HUMAN,
                "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                "status_reason": "Simulated merge failure",
            }
        )
    )
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    for applied_id in (hold_1.id, unhold_2.id, dup_unhold_3.id):
        applied_row = runtime_store.get_intent(applied_id)
        assert applied_row is not None
        assert applied_row.status == ControlIntentStatus.APPLIED
    assert runtime_store.get_spec_controls(spec_fifo.id).held is False
    assert (
        runtime_store.has_pending_control_intent(spec_fifo.id, (ControlIntentKind.HOLD,)) is False
    )


def test_scheduler_drains_set_verify_profile_intents_with_policy_rank_and_merging_deferral(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Scheduler drains SET_VERIFY_PROFILE FIFO with policy, rank checks, and MERGING deferral."""
    from forgecruise.config import (
        ApprovalPolicyConfig,
        ControlPolicyConfig,
        VerifyProfileRule,
        save_config,
        specs_root_path,
    )
    from forgecruise.models import NeedsHumanGate

    cfg = ProjectConfig(
        project_name="sched-esc",
        default_branch="main",
        default_verify_cmd="true",
        protected_branches=[],
        approval_policy=ApprovalPolicyConfig(bot_accounts=["fc-bot"]),
        control_policy=ControlPolicyConfig(profile_escalators=["sec-lead"]),
        verify_profiles=[
            VerifyProfileRule(name="dev", branches=["dev/*"], rank=10, default_verify_cmd="true"),
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=50, default_verify_cmd="true"
            ),
        ],
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="sched-esc",
        title="Scheduler verify profile escalation",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )

    # 1. Unauthorized actor & bot actor fail closed.
    bad_actor = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "strict"},
        actor="random-user",
    )
    bot_actor = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "strict"},
        actor="fc-bot[bot]",
    )
    # 2. Authorized escalation to rank 50 succeeds, then downgrade to rank 10 fails closed!
    good_esc = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "strict"},
        actor="sec-lead",
        request_id="req-sched-esc-1",
    )
    same_noop = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "strict"},
        actor="sec-lead",
        request_id="req-sched-esc-2",
    )
    bad_down = runtime_store.enqueue_intent(
        kind=ControlIntentKind.SET_VERIFY_PROFILE,
        spec_id=spec.id,
        payload={"profile": "dev"},
        actor="sec-lead",
    )

    # Put run in MERGING first -> intents defer without applying!
    merging_run = runtime_store.create_run(
        RunRecord(
            id="run-merging-esc",
            spec_id=spec.id,
            phase=RunPhase.MERGING,
            branch_name=f"fc/{spec.id}-{spec.slug}",
            target_branch="main",
            max_autofix_rounds=1,
        )
    )
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    assert runtime_store.get_intent(bad_actor.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    assert runtime_store.get_intent(bot_actor.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    assert runtime_store.get_intent(good_esc.id).status == ControlIntentStatus.PENDING  # type: ignore[union-attr]
    assert runtime_store.get_spec_controls(spec.id).forced_verify_profile is None

    # Merge fails back to NEEDS_HUMAN -> next cycle drains FIFO cleanly!
    runtime_store.update_run(
        merging_run.model_copy(
            update={
                "phase": RunPhase.NEEDS_HUMAN,
                "needs_human_gate": NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED,
                "status_reason": "Simulated merge failure",
            }
        )
    )
    ConcurrentScheduler(engine, interval=0.05).run_forever(max_cycles=1)
    assert runtime_store.get_intent(good_esc.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    assert runtime_store.get_intent(same_noop.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    down_row = runtime_store.get_intent(bad_down.id)
    assert down_row is not None and down_row.status == ControlIntentStatus.FAILED
    assert "downgrade" in (down_row.error or "").lower()
    assert runtime_store.get_spec_controls(spec.id).forced_verify_profile == "strict"
    esc_events = runtime_store.list_events_by_types(["run.verify_profile_escalated"])
    assert len(esc_events) == 1
    assert esc_events[0].payload["profile"] == "strict"


def test_scheduler_duplicate_set_verify_profile_fails_closed_after_merge_or_invalid_inputs(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Duplicate dedupe_key SET_VERIFY_PROFILE intents still enforce CAS, terminal & ctrl checks."""
    from concurrent.futures import ThreadPoolExecutor

    from forgecruise.config import VerifyProfileRule, save_config, specs_root_path

    cfg = ProjectConfig(
        project_name="sched-dup-esc",
        default_branch="main",
        default_verify_cmd="true",
        protected_branches=[],
        verify_profiles=[
            VerifyProfileRule(
                name="strict", branches=["release/*"], rank=50, default_verify_cmd="true"
            )
        ],
    )
    save_config(temp_repo, cfg)
    spec_store = FilesystemSpecStore(specs_root_path(temp_repo, cfg), repo_root=temp_repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FEAT,
        slug="sched-dup-esc",
        title="Scheduler duplicate fail-closed",
        target_branch="main",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)
    engine = WorkflowEngine(
        repo_root=temp_repo,
        config=cfg,
        spec_store=spec_store,
        store=runtime_store,
        sandbox=GitWorktreeSandbox(temp_repo, protected_paths=cfg.protected_paths),
        runner=MockRunner(),
        host=LocalGitAdapter(temp_repo, runtime_store),
    )
    scheduler = ConcurrentScheduler(engine, interval=0.05)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = runtime_store.enqueue_intent(
            kind=ControlIntentKind.SET_VERIFY_PROFILE,
            spec_id=spec.id,
            payload={"profile": "strict"},
            dedupe_key="dup-strict",
        )
        scheduler._drain_control_intents(pool, lambda _f: None)
        assert runtime_store.get_intent(first.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]

        # Duplicate with control char or stale expected_run_id must FAIL (never converge APPLIED!).
        dup_ctrl = runtime_store.enqueue_intent(
            kind=ControlIntentKind.SET_VERIFY_PROFILE,
            spec_id=spec.id,
            payload={"profile": "strict\n"},
            dedupe_key="dup-strict",
        )
        dup_cas = runtime_store.enqueue_intent(
            kind=ControlIntentKind.SET_VERIFY_PROFILE,
            spec_id=spec.id,
            payload={"profile": "strict"},
            expected_run_id="run-does-not-exist",
            dedupe_key="dup-strict",
        )
        scheduler._drain_control_intents(pool, lambda _f: None)
        assert runtime_store.get_intent(dup_ctrl.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
        assert runtime_store.get_intent(dup_cas.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]

        # After Spec reaches MERGED, duplicate dedupe_key must FAIL with already_merged!
        runtime_store.create_run(
            RunRecord(
                id="run-merged-dup",
                spec_id=spec.id,
                phase=RunPhase.MERGED,
                branch_name=f"fc/{spec.id}-{spec.slug}",
                target_branch="main",
                max_autofix_rounds=1,
            )
        )
        dup_merged = runtime_store.enqueue_intent(
            kind=ControlIntentKind.SET_VERIFY_PROFILE,
            spec_id=spec.id,
            payload={"profile": "strict"},
            dedupe_key="dup-strict",
        )
        scheduler._drain_control_intents(pool, lambda _f: None)
        merged_row = runtime_store.get_intent(dup_merged.id)
        assert merged_row is not None and merged_row.status == ControlIntentStatus.FAILED
        assert "already_merged" in (merged_row.error or "")


def test_targeted_webhook_tick_still_drains_global_control_intents_for_quiet_projects(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Control intents queued on quiet projects still drain on targeted webhook ticks."""
    from forgecruise.webhook import WebhookWakeupHint

    repo_a = git_repo_factory(tmp_path / "repo-a")
    repo_b = git_repo_factory(tmp_path / "repo-b")
    store_a = RuntimeStore(repo_a / ".forgecruise" / "state" / "runtime.db")
    store_b = RuntimeStore(repo_b / ".forgecruise" / "state" / "runtime.db")
    try:
        cfg_a = ProjectConfig(
            project_name="proj-a",
            repo_url="https://github.com/org/alpha.git",
            default_branch="main",
            default_verify_cmd="true",
            runner=RunnerKind.MOCK,
        )
        cfg_b = ProjectConfig(
            project_name="proj-b",
            repo_url="https://github.com/org/beta.git",
            default_branch="main",
            default_verify_cmd="true",
            runner=RunnerKind.MOCK,
        )
        engine_a, _ss_a = _build_engine(repo_a, store_a, config=cfg_a)
        engine_b, ss_b = _build_engine(repo_b, store_b, config=cfg_b)
        engine_a.project_id = "proj-a"
        engine_b.project_id = "proj-b"

        spec_b = ss_b.create_spec(
            kind=SpecKind.FIX,
            slug="quiet-held",
            title="Quiet project spec",
            target_branch="main",
            allowed_paths=["app/"],
        )

        polled: list[str] = []
        orig_poll_a = engine_a.poll_approved_prs
        orig_poll_b = engine_b.poll_approved_prs

        def _wrap(pid: str, fn: Any) -> Any:
            def _inner(*args: Any, **kwargs: Any) -> Any:
                polled.append(pid)
                return fn(*args, **kwargs)

            return _inner

        engine_a.poll_approved_prs = _wrap("proj-a", orig_poll_a)  # type: ignore[method-assign]
        engine_b.poll_approved_prs = _wrap("proj-b", orig_poll_b)  # type: ignore[method-assign]

        now = [200.0]
        sched = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
            interval=20.0,
            clock=lambda: now[0],
        )

        intent_id_box: list[int] = []

        wait_step = sched._wait_step

        def _trigger_targeted_with_quiet_intent(*args: Any, **kwargs: Any) -> None:
            ss_b.mark_ready(spec_b.id)
            intent = store_b.enqueue_intent(
                kind=ControlIntentKind.HOLD,
                spec_id=spec_b.id,
                payload={"reason": "operator freeze during targeted tick"},
            )
            intent_id_box.append(intent.id)
            now[0] = 202.0
            sched.notify_wakeup_hints(
                frozenset(
                    {
                        WebhookWakeupHint(
                            provider="github",
                            event_name="push",
                            repo_urls=("github.com/org/alpha",),
                            repo_slugs=("org/alpha",),
                        )
                    }
                )
            )

            wait_step(*args, **kwargs)

        sched._wait_step = _trigger_targeted_with_quiet_intent  # type: ignore[method-assign]
        summary = sched.run_forever(max_cycles=2)

        assert summary.cycles == 2
        # Cycle 2 was strictly targeted to proj-a (proj-b was NOT polled)
        assert len(polled) == 3
        assert polled[2] == "proj-a"
        # Yet proj-b's HOLD control intent was drained and applied globally on Cycle 2!
        applied = store_b.get_intent(intent_id_box[0])
        assert applied is not None and applied.status == ControlIntentStatus.APPLIED
        assert store_b.get_spec_controls(spec_b.id).held is True
    finally:
        store_a.close()
        store_b.close()


def test_feat_085_scheduler_drains_research_cancel_before_decide_with_actor_and_epoch_fencing(
    tmp_path: Path, temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Scheduler prioritizes RESEARCH_CANCEL ahead of RESEARCH_DECIDE and fences stale epochs."""
    from concurrent.futures import ThreadPoolExecutor

    from forgecruise.config import (
        ApprovalPolicyConfig,
        ControlPolicyConfig,
        ResearchPolicyConfig,
    )
    from forgecruise.engine.research_lane import ResearchPathsContext
    from forgecruise.models import SpecContract, compute_spec_sha
    from forgecruise.research.models import (
        FeasibilityTask,
        ResearchBudget,
        ResearchContract,
        compute_research_policy_sha,
    )

    exp_dir = tmp_path / "ext" / "docs" / "experiments"
    adr_dir = tmp_path / "ext" / "docs" / "adr"
    exp_dir.mkdir(parents=True)
    adr_dir.mkdir(parents=True)

    policy = ResearchPolicyConfig(
        enabled=True,
        allowed_backends=["local-sim"],
        max_budget=ResearchBudget(wall_seconds=120, trials=10, parallelism=1),
        require_isolated_for_untrusted=False,
    )
    cfg = ProjectConfig(
        project_name="demo",
        default_branch="main",
        default_verify_cmd="true",
        approval_policy=ApprovalPolicyConfig(bot_accounts=["fc-bot"]),
        control_policy=ControlPolicyConfig(
            research_deciders=["alice"],
            research_operators=["bob"],
            require_actor=True,
        ),
        research_policy=policy,
    )
    policy_sha = compute_research_policy_sha(backend="local-sim", policy=policy)
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg)
    engine.project_id = "demo"
    engine.runtime.project_id = "demo"
    engine.research_lane.paths = ResearchPathsContext(
        specs_root=spec_store.specs_root,
        state_dir=temp_repo / ".forgecruise" / "state",
        experiments_docs_dir=exp_dir,
        adr_docs_dir=adr_dir,
    )

    spike = SpecContract(
        id="SPIKE-088",
        slug="sched-research",
        title="Scheduler research intent priority",
        kind=SpecKind.SPIKE,
        status=SpecStatus.READY,
        target_branch="main",
        spec_review=True,
        spec_approved=True,
        allowed_paths=["app/service.py"],
        research=ResearchContract(
            version=1,
            question="Test cancel vs decide ordering",
            backend="local-sim",
            policy_sha=policy_sha,
            budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
            task=FeasibilityTask(
                mode="C",
                baseline_h0="H0",
                intervention_h1="H1",
                falsifier="None",
                evaluation_plan_sha="a" * 64,
            ),
        ),
        body_markdown="## Goal\nScheduler research intents.\n",
    )
    spec_store.save_spec(spike)
    claimed = runtime_store.claim_research_attempt(
        project_id="demo",
        spec_id=spike.id,
        spec_sha=compute_spec_sha(spec_store.get_spec(spike.id)),
        base_oid="1" * 40,
        policy_sha=policy_sha,
        backend="local-sim",
        budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
        branch_name="fc/research-SPIKE-088",
        target_branch="main",
    )
    assert claimed is not None
    run, att = claimed
    runtime_store.record_research_audit_and_pause(
        attempt_id=att.attempt_id,
        epoch=att.epoch,
        run_id=run.id,
        project_id="demo",
        spec_id=spike.id,
        owner=None,
        bundle_sha="b" * 64,
        audit_sha="c" * 64,
        auditor_report_sha="d" * 64,
        verdict_payload={
            "finding": "supported",
            "rationale": "Good",
            "admissible_actions": ["REWRITE", "DROP", "DEFER"],
        },
        reason="Good",
        suggested_cli="forgecruise research preview SPIKE-088 --action drop",
        finding="supported",
        admissible_actions=["REWRITE", "DROP", "DEFER"],
    )
    prev = engine.research_lane.preview(spike.id, action="drop", reason="drop it")

    # Enqueue DECIDE first, then CANCEL second (plus unauthorized bot + stale epoch cancel)
    i_bot = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_DECIDE,
        spec_id=spike.id,
        actor="fc-bot[bot]",
        payload={
            "action": "DROP",
            "revision": prev.active_revision,
            "decision_sha": prev.decision_sha,
            "reason": "drop it",
        },
    )
    i_decide = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_DECIDE,
        spec_id=spike.id,
        actor="alice",
        payload={
            "action": "DROP",
            "revision": prev.active_revision,
            "decision_sha": prev.decision_sha,
            "reason": "drop it",
        },
    )
    i_unbound_cancel = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_CANCEL,
        spec_id=spike.id,
        actor="bob",
        payload={"reason": "missing attempt_id and epoch"},
    )
    i_stale_cancel = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_CANCEL,
        spec_id=spike.id,
        actor="bob",
        payload={"attempt_id": att.attempt_id, "epoch": 99},
    )
    i_cancel = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_CANCEL,
        spec_id=spike.id,
        actor="bob",
        payload={"attempt_id": att.attempt_id, "epoch": att.epoch, "reason": "cancel wins"},
    )

    scheduler = ConcurrentScheduler(engine, interval=0.05)
    with ThreadPoolExecutor(max_workers=1) as pool:
        scheduler._drain_control_intents(pool, lambda _f: None)

    assert runtime_store.get_intent(i_bot.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    assert runtime_store.get_intent(i_unbound_cancel.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    assert runtime_store.get_intent(i_stale_cancel.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    # CANCEL ran FIRST ahead of DECIDE, so CANCEL succeeded and DECIDE then failed cleanly!
    assert runtime_store.get_intent(i_cancel.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    assert runtime_store.get_intent(i_decide.id).status == ControlIntentStatus.FAILED  # type: ignore[union-attr]
    final_att = runtime_store.get_research_attempt(att.attempt_id)
    assert final_att is not None and final_att.substate == "cancelled"

    # Round 2 (r1-f3): Daemon-queued RESEARCH_CANCEL succeeds even when spec.md is deleted!
    spike_missing = spec_store.save_spec(
        spec_store.create_spec(
            kind=SpecKind.SPIKE,
            slug="missing-spec-cancel",
            title="Missing Spec Cancel",
            target_branch="main",
            allowed_paths=["app/service.py"],
        ).model_copy(update={"research": spike.research, "spec_review": True})
    )
    claimed_m = runtime_store.claim_research_attempt(
        project_id="demo",
        spec_id=spike_missing.id,
        spec_sha="1" * 64,
        base_oid="1" * 40,
        policy_sha=policy_sha,
        backend="local-sim",
        budget=ResearchBudget(wall_seconds=60, trials=6, parallelism=1),
        branch_name=f"fc/research-{spike_missing.id}",
        target_branch="main",
    )
    assert claimed_m is not None
    _run_m, att_m = claimed_m
    assert spike_missing.file_path is not None
    (temp_repo / spike_missing.file_path).unlink()
    i_cancel_missing = runtime_store.enqueue_intent(
        kind=ControlIntentKind.RESEARCH_CANCEL,
        spec_id=spike_missing.id,
        actor="bob",
        payload={
            "attempt_id": att_m.attempt_id,
            "epoch": att_m.epoch,
            "reason": "cancel with missing spec.md",
        },
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        scheduler._drain_control_intents(pool, lambda _f: None)
    assert runtime_store.get_intent(i_cancel_missing.id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    final_att_m = runtime_store.get_research_attempt(att_m.attempt_id)
    assert final_att_m is not None and final_att_m.substate == "cancelled"
