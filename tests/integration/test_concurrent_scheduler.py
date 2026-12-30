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


def test_undecodable_origin_is_unavailable(
    temp_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forgecruise.scheduler import _read_project_origin_url

    def undecodable(*args: object, **kwargs: object) -> None:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")

    monkeypatch.setattr(subprocess, "run", undecodable)
    assert _read_project_origin_url(temp_repo) is None


def test_scheduler_targeted_webhook_hints_both_binding_paths_independent_clock_and_stall_retention(
    tmp_path: Path,
    git_repo_factory,  # type: ignore[no-untyped-def]
) -> None:
    """Verify hint routing across both bindings, lock-free signals, full-scan clock & stalls."""
    import hashlib
    import hmac
    import http.client

    from forgecruise.config import WebhookTriggerConfig
    from forgecruise.ports import NotificationEvent
    from forgecruise.scheduler import ScheduledProject
    from forgecruise.webhook import WebhookWakeupHint, WebhookWakeupServer

    repo_a = git_repo_factory(tmp_path / "repo-a")
    repo_b = git_repo_factory(tmp_path / "repo-b")
    store_a = RuntimeStore(repo_a / ".forgecruise" / "state" / "runtime.db")
    store_b = RuntimeStore(repo_b / ".forgecruise" / "state" / "runtime.db")
    secret = "sched-wh-secret"

    def _post_github(port: int, payload: bytes) -> int:
        sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request(
                "POST",
                "/webhook",
                body=payload,
                headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"},
            )
            return conn.getresponse().status
        finally:
            conn.close()

    try:
        cfg_a = ProjectConfig(
            project_name="proj-a",
            repo_url="https://github.com/org/alpha.git",
            default_branch="main",
            default_verify_cmd="true",
        )
        cfg_b = ProjectConfig(
            project_name="proj-b",
            repo_url="https://github.com/org/beta.git",
            default_branch="main",
            default_verify_cmd="true",
        )
        engine_a, ss_a = _build_engine(repo_a, store_a, config=cfg_a)
        engine_b, ss_b = _build_engine(repo_b, store_b, config=cfg_b)
        ss_a.ensure_dirs()
        ss_b.ensure_dirs()
        engine_a.project_id = "proj-a"
        engine_b.project_id = "proj-b"

        # 1. Targeted routing works identically across both webhook binding paths
        def _run_binding_case(use_factory: bool) -> None:
            polled: list[str] = []
            fetched_targets: list[frozenset[str] | None] = []
            cycle1_done = threading.Event()
            cycle2_done = threading.Event()

            orig_poll_a = engine_a.poll_approved_prs
            orig_poll_b = engine_b.poll_approved_prs

            def _track_poll(pid: str, orig_fn):  # type: ignore[no-untyped-def]
                def _wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
                    polled.append(pid)
                    if len(polled) == 2:
                        cycle1_done.set()
                    elif len(polled) == 3:
                        cycle2_done.set()
                    return orig_fn(*args, **kwargs)

                return _wrapped

            engine_a.poll_approved_prs = _track_poll("proj-a", orig_poll_a)  # type: ignore[method-assign]
            engine_b.poll_approved_prs = _track_poll("proj-b", orig_poll_b)  # type: ignore[method-assign]

            wh_cfg = WebhookTriggerConfig(
                enabled=True,
                provider="github",
                secret_env="S",
                bind_port=0,
                debounce_sec=0.0,
            )
            server_holder: list[WebhookWakeupServer] = []

            def _make_server(_cb=None) -> WebhookWakeupServer:  # type: ignore[no-untyped-def]
                srv = WebhookWakeupServer(wh_cfg, secret=secret, on_wakeup=_cb)
                server_holder.append(srv)
                return srv

            now = [100.0]
            sched = ConcurrentScheduler(
                projects=[
                    ScheduledProject(project_id="proj-a", engine=engine_a),
                    ScheduledProject(project_id="proj-b", engine=engine_b),
                ],
                interval=10.0,
                fetch_projects_fn=fetched_targets.append,
                webhook_server=None if use_factory else _make_server(),
                webhook_server_factory=_make_server if use_factory else None,
                clock=lambda: now[0],
            )

            def _drive_webhooks() -> None:
                assert cycle1_done.wait(timeout=3.0)
                deadline = time.monotonic() + 3.0
                while (not server_holder or not server_holder[0].is_running) and (
                    time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                port = server_holder[0].bound_port
                # Cycle 2 (t=102 < 110): targeted webhook for proj-a ONLY
                now[0] = 102.0
                assert (
                    _post_github(
                        port,
                        json.dumps({"repository": {"full_name": "org/alpha"}}).encode("utf-8"),
                    )
                    == 202
                )
                assert cycle2_done.wait(timeout=3.0)
                # Cycle 3 (t=110 >= 110): independent full-scan deadline fires under proj-a burst
                now[0] = 110.0
                assert (
                    _post_github(
                        port,
                        json.dumps({"repository": {"full_name": "org/alpha"}}).encode("utf-8"),
                    )
                    == 202
                )

            driver = threading.Thread(target=_drive_webhooks, daemon=True)
            driver.start()
            summary = sched.run_forever(max_cycles=3)
            driver.join(timeout=3.0)

            engine_a.poll_approved_prs = orig_poll_a  # type: ignore[method-assign]
            engine_b.poll_approved_prs = orig_poll_b  # type: ignore[method-assign]

            assert summary.cycles == 3
            # Cycle 1: full scan (None), Cycle 2: targeted (proj-a only), Cycle 3: full scan (None)
            assert fetched_targets == [None, frozenset({"proj-a"}), None]
            # Cycle 1 polled both (2), Cycle 2 polled ONLY proj-a (1), Cycle 3 polled both (2)
            assert len(polled) == 5
            assert set(polled[:2]) == {"proj-a", "proj-b"}
            assert polled[2] == "proj-a"
            assert set(polled[3:]) == {"proj-a", "proj-b"}

        for use_factory in (False, True):
            _run_binding_case(use_factory)

        # A second hint arriving during event polling belongs to the next pipe wakeup.
        sched_race = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
            interval=20.0,
            clock=lambda: 100.0,
        )
        hint = WebhookWakeupHint("github", "push", ("github.com/org/alpha",), ("org/alpha",))
        polls = 0
        original_poll = sched_race._poll_committed_events

        def inject_during_poll() -> None:
            nonlocal polls
            polls += 1
            if polls == 3:
                sched_race.notify_wakeup_hints([hint])
            original_poll()

        targets: list[frozenset[str] | None] = []
        sched_race._poll_committed_events = inject_during_poll  # type: ignore[method-assign]
        sched_race._fetch_projects_fn = targets.append
        sched_race.notify_wakeup_hints([hint])
        original_wait = sched_race._wait_step

        def wake_after_first(*args: object, **kwargs: object) -> None:
            if len(targets) == 1:
                sched_race.notify_wakeup_hints([hint])
            assert sched_race._wakeup_pipe and sched_race._wakeup_pipe.wait(0)
            original_wait(*args, **kwargs)

        sched_race._wait_step = wake_after_first  # type: ignore[method-assign]
        sched_race.run_forever(max_cycles=3)
        assert targets == [None, frozenset({"proj-a"}), frozenset({"proj-a"})]

        # 2. Ambiguity & partial mismatch collapse cleanly to None (full-workspace scan)
        sched_match = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
        )
        # Single valid hint matches proj-a
        assert sched_match._resolve_hint_project_ids(
            frozenset(
                {WebhookWakeupHint("github", "push", ("github.com/org/alpha",), ("org/alpha",))}
            )
        ) == frozenset({"proj-a"})
        # Partial mismatch (one known + one unknown) collapses to None
        assert (
            sched_match._resolve_hint_project_ids(
                frozenset(
                    {
                        WebhookWakeupHint(
                            "github", "push", ("github.com/org/alpha",), ("org/alpha",)
                        ),
                        WebhookWakeupHint(
                            "github", "push", ("github.com/org/unknown",), ("org/unknown",)
                        ),
                    }
                )
            )
            is None
        )
        # Ambiguous slug across two hosts collapses to None, while exact URL disambiguates
        repo_c = git_repo_factory(tmp_path / "repo-c")
        store_c = RuntimeStore(repo_c / ".forgecruise" / "state" / "runtime.db")
        try:
            cfg_c = ProjectConfig(
                project_name="proj-c",
                repo_url="https://gitlab.com/org/alpha.git",
                default_branch="main",
                default_verify_cmd="true",
            )
            engine_c, _ss_c = _build_engine(repo_c, store_c, config=cfg_c)
            engine_c.project_id = "proj-c"
            sched_ambig = ConcurrentScheduler(
                projects=[
                    ScheduledProject(project_id="proj-a", engine=engine_a),
                    ScheduledProject(project_id="proj-c", engine=engine_c),
                ]
            )
            assert (
                sched_ambig._resolve_hint_project_ids(
                    frozenset({WebhookWakeupHint("github", "push", (), ("org/alpha",))})
                )
                is None
            )
            assert sched_ambig._resolve_hint_project_ids(
                frozenset(
                    {WebhookWakeupHint("github", "push", ("github.com/org/alpha",), ("org/alpha",))}
                )
            ) == frozenset({"proj-a"})
            # Manually injected file:// URL fails closed to None
            assert (
                sched_ambig._resolve_hint_project_ids(
                    frozenset({WebhookWakeupHint("github", "push", ("file:///tmp/repo.git",), ())})
                )
                is None
            )
        finally:
            store_c.close()
        # Lock-free signals: request_drain & request_stop succeed while hint lock is held
        with sched_match._wakeup_hints_lock:
            sched_match.request_drain()
            sched_match.request_stop()
        assert sched_match.draining is True
        assert sched_match._is_stop_requested() is True

        # 3. Unsampled quiet project retains stall timer across targeted bursts for another project
        class _CapNotifier:
            def __init__(self) -> None:
                self.events: list[NotificationEvent] = []

            def notify(self, event: NotificationEvent) -> None:
                self.events.append(event)

            def close(self, timeout_sec: float = 5.0) -> None:
                pass

        stall_now = [500.0]
        stall_notif = _CapNotifier()
        sched_stall = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
            global_max_concurrent_runs=2,
            notifier=stall_notif,
            stall_threshold_sec=60.0,
            clock=lambda: stall_now[0],
        )
        # Full scan at t=500 starts stall timer for quiet proj-b
        sched_stall._evaluate_queue_stall({"proj-b": ["FIX-001"]}, sampled_project_ids=None)
        assert sched_stall._stall_since == {"proj-b": 500.0}

        # Targeted ticks for proj-a at t=520 & t=540 MUST retain proj-b's stall timer
        stall_now[0] = 520.0
        sched_stall._evaluate_queue_stall({}, sampled_project_ids=frozenset({"proj-a"}))
        assert sched_stall._stall_since == {"proj-b": 500.0}
        stall_now[0] = 540.0
        sched_stall._evaluate_queue_stall({}, sampled_project_ids=frozenset({"proj-a"}))
        assert sched_stall._stall_since == {"proj-b": 500.0}
        assert stall_notif.events == []

        # Periodic full scan at t=565 samples proj-b and fires queue_stalled using original t=500
        stall_now[0] = 565.0
        sched_stall._evaluate_queue_stall({"proj-b": ["FIX-001"]}, sampled_project_ids=None)
        assert len(stall_notif.events) == 1
        assert stall_notif.events[0].event_type == "scheduler.queue_stalled"
        assert stall_notif.events[0].project_id == "proj-b"
        assert stall_notif.events[0].spec_owner is None
        assert ss_a is not None and ss_b is not None
    finally:
        store_a.close()
        store_b.close()


def test_scheduler_concurrent_wildcard_webhook_and_periodic_full_scan_never_skip_fetch(
    tmp_path: Path,
    git_repo_factory,  # type: ignore[no-untyped-def]
) -> None:
    """Verify concurrent wildcard webhooks and periodic full_scan_due never drop full fetches."""
    from forgecruise.scheduler import ScheduledProject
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
        )
        cfg_b = ProjectConfig(
            project_name="proj-b",
            repo_url="https://github.com/org/beta.git",
            default_branch="main",
            default_verify_cmd="true",
        )
        engine_a, ss_a = _build_engine(repo_a, store_a, config=cfg_a)
        engine_b, ss_b = _build_engine(repo_b, store_b, config=cfg_b)
        ss_a.ensure_dirs()
        ss_b.ensure_dirs()
        engine_a.project_id = "proj-a"
        engine_b.project_id = "proj-b"

        # 1. Regression for concurrent wildcard webhook arriving between hint drain & targeted fetch
        now_race = [100.0]
        fetched_race: list[frozenset[str] | None] = []
        cycle0_done = threading.Event()
        injected_wildcard = False

        def _fetch_race(project_ids: frozenset[str] | None) -> None:
            fetched_race.append(project_ids)
            if len(fetched_race) == 1:
                cycle0_done.set()

        sched_race = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
            interval=10.0,
            fetch_projects_fn=_fetch_race,
            clock=lambda: now_race[0],
        )
        orig_resolve = sched_race._resolve_hint_project_ids

        def _resolve_with_concurrent_wildcard(
            hints: frozenset[WebhookWakeupHint],
        ) -> frozenset[str] | None:
            nonlocal injected_wildcard
            resolved = orig_resolve(hints)
            if not injected_wildcard and resolved == frozenset({"proj-a"}):
                injected_wildcard = True
                # Simulate wildcard webhook arriving BEFORE Cycle 1's targeted _maybe_fetch runs
                sched_race.notify_wakeup_hints(None)
            return resolved

        sched_race._resolve_hint_project_ids = _resolve_with_concurrent_wildcard  # type: ignore[method-assign]

        def _send_targeted() -> None:
            assert cycle0_done.wait(timeout=3.0)
            now_race[0] = 102.0
            sched_race.notify_wakeup_hints(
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

        t_race = threading.Thread(target=_send_targeted, daemon=True)
        t_race.start()
        summary_race = sched_race.run_forever(max_cycles=3)
        t_race.join(timeout=3.0)

        assert summary_race.cycles == 3
        assert injected_wildcard is True
        # Cycle 0: full (None), Cycle 1: targeted (proj-a), Cycle 2: concurrent wildcard full (None)
        assert fetched_race == [None, frozenset({"proj-a"}), None]

        # 2. Regression for periodic full_scan_due after mid-interval wildcard fetch & clock jitter
        now_phase = [100.0]
        fetched_phase: list[frozenset[str] | None] = []
        phase_cycle0 = threading.Event()
        phase_cycle1 = threading.Event()

        def _fetch_phase(project_ids: frozenset[str] | None) -> None:
            fetched_phase.append(project_ids)
            if len(fetched_phase) == 1:
                phase_cycle0.set()
            elif len(fetched_phase) == 2:
                phase_cycle1.set()

        sched_phase = ConcurrentScheduler(
            projects=[
                ScheduledProject(project_id="proj-a", engine=engine_a),
                ScheduledProject(project_id="proj-b", engine=engine_b),
            ],
            interval=10.0,
            fetch_projects_fn=_fetch_phase,
            clock=lambda: now_phase[0],
        )

        def _drive_phase() -> None:
            assert phase_cycle0.wait(timeout=3.0)
            # Mid-interval wildcard webhook at t=101 stamps _last_fetch_monotonic=101
            now_phase[0] = 101.0
            sched_phase.notify_wakeup_hints(None)
            assert phase_cycle1.wait(timeout=3.0)
            # Advance to periodic full_scan_deadline t=110 (110 - 101 = 9 < 10): MUST still fetch!
            now_phase[0] = 110.0

        t_phase = threading.Thread(target=_drive_phase, daemon=True)
        t_phase.start()
        summary_phase = sched_phase.run_forever(max_cycles=3)
        t_phase.join(timeout=3.0)

        assert summary_phase.cycles == 3
        assert fetched_phase == [None, None, None]
        assert sched_phase._last_fetch_monotonic == 110.0
    finally:
        store_a.close()
        store_b.close()
