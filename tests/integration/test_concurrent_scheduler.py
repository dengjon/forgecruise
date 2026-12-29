"""Deterministic integration tests for `ProcessFileLock` and `ConcurrentScheduler`."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from forgecruise.config import PathOverlapPolicy, ProjectConfig, load_config, specs_root_path
from forgecruise.engine import WorkflowEngine
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    Lesson,
    NeedsHumanGate,
    RunPhase,
    SpecKind,
)
from forgecruise.runners.mock import MockRunner, MockScenario
from forgecruise.scheduler import (
    ConcurrentScheduler,
    OrchestratorLockError,
    ProcessFileLock,
    SchedulerSummary,
)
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


def _create_branch(repo: Path, branch: str) -> None:
    _git(repo, "branch", branch)


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    config: ProjectConfig | None = None,
    runner: MockRunner | None = None,
) -> tuple[WorkflowEngine, FilesystemSpecStore]:
    cfg = config or load_config(repo)
    spec_store = FilesystemSpecStore(specs_root_path(repo, cfg), repo_root=repo)
    sandbox = GitWorktreeSandbox(
        repo,
        protected_paths=cfg.protected_paths,
        prepend_worktree_pythonpath=True,
    )
    host = LocalGitAdapter(repo, store)
    engine = WorkflowEngine(
        repo_root=repo,
        config=cfg,
        spec_store=spec_store,
        store=store,
        sandbox=sandbox,
        runner=runner or MockRunner(),
        host=host,
    )
    return engine, spec_store


def test_process_file_lock_enforces_exclusivity_and_preserves_inode(tmp_path: Path) -> None:
    """`ProcessFileLock` blocks concurrent acquisition with holder details and keeps inode."""
    lock_path = tmp_path / "state" / "orchestrator.lock"

    lock1 = ProcessFileLock(lock_path, mode="daemon")
    lock1.acquire()
    try:
        assert lock1.locked is True
        assert lock_path.is_file()
        inode_before = lock_path.stat().st_ino
        meta = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert meta["mode"] == "daemon"
        assert "started_at" in meta

        lock2 = ProcessFileLock(lock_path, mode="run_once")
        with pytest.raises(OrchestratorLockError) as exc_info:
            lock2.acquire()
        err_text = str(exc_info.value)
        assert f"pid={os.getpid()}" in err_text
        assert "mode=daemon" in err_text
        assert lock2.locked is False
    finally:
        lock1.release()

    assert lock1.locked is False
    # Lock file inode must NOT be unlinked on release (prevents POSIX flock unlink race)
    assert lock_path.is_file()
    assert lock_path.stat().st_ino == inode_before

    # Subsequent acquisition succeeds cleanly and updates mode metadata
    with ProcessFileLock(lock_path, mode="run_once") as lock3:
        assert lock3.locked is True
        meta_after = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta_after["mode"] == "run_once"


def test_concurrent_scheduler_eliminates_head_of_line_blocking(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Fast Spec + dependent Spec both merge in <5s while slow sibling is blocked (interval=15s)."""
    _create_branch(temp_repo, "feat/hol")

    slow_entered = threading.Event()
    release_slow = threading.Event()
    dep_merged = threading.Event()
    fetch_calls = 0

    class SlowAndFastRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.spec.id == "FIX-001":
                slow_entered.set()
                assert release_slow.wait(timeout=15.0), "Timed out waiting to release slow Spec"
            return super().run_coding(request, lessons)

    runner = SlowAndFastRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/slow.py": "SLOW = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/fast.py": "FAST = 2\n"}),
            "FIX-003": MockScenario(initial_files={"app/dep.py": "DEP = 3\n"}),
        }
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "default_verify_cmd": "pytest -q",
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)

    slow_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="slow-sibling",
        title="Slow blocked sibling",
        target_branch="feat/hol",
        allowed_paths=["app/slow.py"],
    )
    fast_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="fast-sibling",
        title="Fast sibling",
        target_branch="feat/hol",
        allowed_paths=["app/fast.py"],
    )
    dep_spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="dependent-on-fast",
        title="Dependent on fast sibling",
        target_branch="feat/hol",
        depends_on=[fast_spec.id],
        allowed_paths=["app/dep.py"],
    )
    for spec in (slow_spec, fast_spec, dep_spec):
        spec_store.mark_ready(spec.id)

    def _fetch() -> None:
        nonlocal fetch_calls
        fetch_calls += 1

    def _on_complete(run) -> None:  # type: ignore[no-untyped-def]
        if run.spec_id == dep_spec.id and run.phase == RunPhase.MERGED:
            dep_merged.set()

    scheduler = ConcurrentScheduler(
        engine,
        interval=15.0,
        fetch_fn=_fetch,
        on_run_complete=_on_complete,
    )

    summary_box: list[SchedulerSummary] = []

    def _run_sched() -> None:
        summary_box.append(scheduler.run_forever(drain=True))

    start = time.monotonic()
    sched_thread = threading.Thread(target=_run_sched, daemon=True)
    sched_thread.start()

    try:
        assert slow_entered.wait(timeout=5.0), "Slow Spec never started"
        # Both fast_spec AND dep_spec must finish and merge well under 5s (interval is 15s!)
        assert dep_merged.wait(timeout=5.0), (
            "Dependent Spec was blocked behind slow sibling or 15s poll interval"
        )
        elapsed_fast_chain = time.monotonic() - start
        assert elapsed_fast_chain < 5.0
        # Slow Spec is still running while fast + dep already merged
        assert not release_slow.is_set()
        assert spec_store.get_spec(fast_spec.id).archived is True
        assert spec_store.get_spec(dep_spec.id).archived is True
        # Throttled fetch_fn must only have executed once within the 15s interval window
        assert fetch_calls == 1
    finally:
        release_slow.set()
        sched_thread.join(timeout=10.0)

    assert not sched_thread.is_alive()
    assert len(summary_box) == 1
    assert summary_box[0].executed_runs == 3
    assert summary_box[0].interrupted_in_flight == 0
    assert spec_store.get_spec(slow_spec.id).archived is True


def test_concurrent_scheduler_graceful_shutdown_finishes_in_flight_and_skips_queued(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """`request_stop(force=False)` finishes in-flight Spec cleanly and never dispatches queued."""
    _create_branch(temp_repo, "feat/shutdown")

    first_started = threading.Event()
    release_first = threading.Event()
    started_specs: list[str] = []

    class ControlledRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            started_specs.append(request.spec.id)
            if request.spec.id == "FIX-001":
                first_started.set()
                assert release_first.wait(timeout=10.0)
            return super().run_coding(request, lessons)

    runner = ControlledRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/first.py": "FIRST = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/second.py": "SECOND = 2\n"}),
        }
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 1,
            "shutdown_grace_sec": 10,
            "default_verify_cmd": "pytest -q",
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="in-flight",
        title="In-flight spec",
        target_branch="feat/shutdown",
        allowed_paths=["app/first.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="queued-next",
        title="Queued spec",
        target_branch="feat/shutdown",
        allowed_paths=["app/second.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)

    scheduler = ConcurrentScheduler(engine, interval=5.0)
    summary_box: list[SchedulerSummary] = []

    sched_thread = threading.Thread(
        target=lambda: summary_box.append(scheduler.run_forever(drain=False)),
        daemon=True,
    )
    sched_thread.start()

    try:
        assert first_started.wait(timeout=5.0)
        # Request graceful shutdown while s1 is in-flight and s2 is still queued
        scheduler.request_stop(force=False)
        time.sleep(0.1)
        release_first.set()
        sched_thread.join(timeout=10.0)
    finally:
        release_first.set()
        if sched_thread.is_alive():
            scheduler.request_stop(force=True)
            sched_thread.join(timeout=5.0)

    assert not sched_thread.is_alive()
    assert len(summary_box) == 1
    assert summary_box[0].executed_runs == 1
    assert summary_box[0].interrupted_in_flight == 0
    assert started_specs == [s1.id]
    assert spec_store.get_spec(s1.id).archived is True
    assert spec_store.get_spec(s2.id).archived is False
    assert runtime_store.get_latest_run_for_spec(s2.id) is None


def test_concurrent_scheduler_worker_crash_fails_safe_and_frees_slot(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Unexpected worker crash marks transient RunRecord NEEDS_HUMAN and frees the slot."""
    _create_branch(temp_repo, "feat/crash")

    runner = MockRunner(
        {
            "FIX-002": MockScenario(initial_files={"app/healthy.py": "HEALTHY = True\n"}),
        }
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 1,
            "default_verify_cmd": "pytest -q",
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)

    s_crash = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="crashes-hard",
        title="Worker crashes unexpectedly",
        target_branch="feat/crash",
        allowed_paths=["app/crash.py"],
    )
    s_healthy = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="healthy-next",
        title="Healthy spec runs after crash frees slot",
        target_branch="feat/crash",
        allowed_paths=["app/healthy.py"],
    )
    spec_store.mark_ready(s_crash.id)
    spec_store.mark_ready(s_healthy.id)

    orig_run_claimed = engine.run_claimed_spec

    def _exploding_run_claimed(spec, run, active_lessons=None, **kwargs):  # type: ignore[no-untyped-def]
        if spec.id == s_crash.id:
            raise RuntimeError("simulated unrecovered worker crash")
        return orig_run_claimed(spec, run, active_lessons, **kwargs)

    engine.run_claimed_spec = _exploding_run_claimed  # type: ignore[method-assign]

    errors: list[str] = []
    scheduler = ConcurrentScheduler(engine, interval=0.2, on_error=errors.append)
    summary = scheduler.run_forever(drain=True)

    assert summary.interrupted_in_flight == 0
    assert any("simulated unrecovered worker crash" in msg for msg in errors)

    crashed_run = runtime_store.get_latest_run_for_spec(s_crash.id)
    assert crashed_run is not None
    assert crashed_run.phase == RunPhase.NEEDS_HUMAN
    assert crashed_run.needs_human_gate == NeedsHumanGate.CIRCUIT_BREAKER_TRIPPED
    assert "simulated unrecovered worker crash" in crashed_run.status_reason

    # Slot was freed so s_healthy ran and merged cleanly
    healthy_run = runtime_store.get_latest_run_for_spec(s_healthy.id)
    assert healthy_run is not None
    assert healthy_run.phase == RunPhase.MERGED
    assert spec_store.get_spec(s_healthy.id).archived is True

    # `daemon.error` event persisted to SQLite
    events = runtime_store.list_events(limit=100)
    assert any(ev.event_type == "daemon.error" and ev.spec_id == s_crash.id for ev in events)


def test_concurrent_scheduler_deduplicates_deferred_events(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    """Unchanged `scheduler.deferred` reasons are emitted only once across repeated cycles."""
    _create_branch(temp_repo, "feat/defer-dedup")

    s1_started = threading.Event()
    release_s1 = threading.Event()

    class HoldingRunner(MockRunner):
        def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
            if request.spec.id == "FIX-001":
                s1_started.set()
                assert release_s1.wait(timeout=10.0)
            return super().run_coding(request, lessons)

    runner = HoldingRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/shared.py": "V = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/shared.py": "V = 2\n"}),
        }
    )
    cfg = load_config(temp_repo).model_copy(
        update={
            "max_concurrent_runs": 2,
            "path_overlap_policy": PathOverlapPolicy.DEFER,
            "default_verify_cmd": "pytest -q",
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, config=cfg, runner=runner)

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="overlap-a",
        title="Overlap A",
        target_branch="feat/defer-dedup",
        allowed_paths=["app/shared.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="overlap-b",
        title="Overlap B",
        target_branch="feat/defer-dedup",
        allowed_paths=["app/shared.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)

    scheduler = ConcurrentScheduler(engine, interval=0.05)
    sched_thread = threading.Thread(
        target=lambda: scheduler.run_forever(drain=True),
        daemon=True,
    )
    sched_thread.start()

    try:
        assert s1_started.wait(timeout=5.0)
        # Let multiple 0.05s scheduler cycles elapse while s2 remains deferred behind s1
        time.sleep(0.3)
    finally:
        release_s1.set()
        sched_thread.join(timeout=10.0)

    assert not sched_thread.is_alive()
    assert spec_store.get_spec(s1.id).archived is True
    assert spec_store.get_spec(s2.id).archived is True

    deferred_events = [
        ev
        for ev in runtime_store.list_events(limit=200)
        if ev.event_type == "scheduler.deferred" and ev.spec_id == s2.id
    ]
    assert len(deferred_events) == 1


def test_process_file_lock_rejects_symlinks_and_non_regular_files_without_truncation(
    tmp_path: Path,
) -> None:
    """`ProcessFileLock` refuses symlink parents, symlink files, FIFOs, and dirs safely."""
    victim = tmp_path / "victim.txt"
    victim.write_text("DO-NOT-TRUNCATE\n", encoding="utf-8")

    # 1. Symlinked leaf lock file -> rejected without truncating or altering target
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    symlink_lock = state_dir / "orchestrator.lock"
    symlink_lock.symlink_to(victim)
    with pytest.raises(OrchestratorLockError, match="unsafe lock file"):
        ProcessFileLock(symlink_lock, mode="daemon").acquire()
    assert victim.read_text(encoding="utf-8") == "DO-NOT-TRUNCATE\n"

    # 2. Symlinked parent directory -> rejected without creating or altering target files
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_victim = outside_dir / "orchestrator.lock"
    outside_victim.write_text("OUTSIDE-UNTOUCHED\n", encoding="utf-8")
    symlink_parent = tmp_path / "linked_state"
    symlink_parent.symlink_to(outside_dir)
    with pytest.raises(OrchestratorLockError, match="unsafe parent directory"):
        ProcessFileLock(symlink_parent / "orchestrator.lock", mode="daemon").acquire()
    assert outside_victim.read_text(encoding="utf-8") == "OUTSIDE-UNTOUCHED\n"

    # 3. Non-regular FIFO lock path -> rejected without blocking or mutating
    fifo_lock = state_dir / "fifo.lock"
    os.mkfifo(fifo_lock)
    with pytest.raises(OrchestratorLockError, match="not a regular file"):
        ProcessFileLock(fifo_lock, mode="daemon").acquire()

    # 4. Existing directory at lock path -> rejected cleanly
    dir_lock = state_dir / "dir.lock"
    dir_lock.mkdir()
    with pytest.raises(OrchestratorLockError, match="unsafe lock file"):
        ProcessFileLock(dir_lock, mode="daemon").acquire()
