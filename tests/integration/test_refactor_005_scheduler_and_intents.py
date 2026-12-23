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
