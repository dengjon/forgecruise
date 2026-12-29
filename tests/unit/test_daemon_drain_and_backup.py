"""Unit and lifecycle tests for FEAT-055: graceful drain, heartbeat/probe, and WAL backup."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from forgecruise import __version__
from forgecruise.cli.main import app
from forgecruise.config import (
    ProjectConfig,
    RunnerKind,
    WorkspaceConfig,
    load_config,
    project_config_path,
    project_dir_path,
    runtime_db_path,
    save_config,
    save_workspace_config,
    state_dir_path,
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
    DAEMON_CONTROL_SPEC_ID,
    ConcurrentScheduler,
    ProcessFileLock,
    atomic_write_json_checked,
    inspect_daemon_status,
    resolve_engine_commit,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore, backup_runtime_db
from forgecruise.workspace import GitWorktreeSandbox
from forgecruise.workspace_daemon import WorkspaceDaemon
from typer.testing import CliRunner

REPO_ROOT = Path(__file__).resolve().parents[2]
cli_runner = CliRunner()


def _create_branch(repo: Path, branch: str) -> None:
    subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "branch", branch, "main"],
        cwd=repo,
        check=True,
    )


def _build_engine(
    repo: Path,
    store: RuntimeStore,
    *,
    runner: Any | None = None,
    config: ProjectConfig | None = None,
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
    )
    return engine, spec_store


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_request_drain_halts_admission_and_lets_in_flight_finish_cleanly(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """request_drain halts new dispatches, poll_approved_prs, and RETRY without cancelling."""
    worker_started = threading.Event()
    worker_release = threading.Event()
    worker_stop_observed_set = False

    class _BlockingRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            nonlocal worker_stop_observed_set
            if request.spec.id == "FIX-001":
                worker_started.set()
                assert worker_release.wait(timeout=10.0)
                if stop_event is not None and stop_event.is_set():
                    worker_stop_observed_set = True
            return super().run_coding(request, lessons)

    runner = _BlockingRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/a.py": "A = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/b.py": "B = 1\n"}),
            "FIX-003": MockScenario(initial_files={"app/c.py": "C = 1\n"}),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=runner)
    _create_branch(temp_repo, "feat/drain-a")
    _create_branch(temp_repo, "feat/drain-b")
    _create_branch(temp_repo, "feat/drain-c")

    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="in-flight",
        target_branch="feat/drain-a",
        allowed_paths=["app/a.py"],
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="never-dispatch",
        target_branch="feat/drain-b",
        allowed_paths=["app/b.py"],
    )
    s3 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="paused-retry",
        target_branch="feat/drain-c",
        allowed_paths=["app/c.py"],
    )
    spec_store.mark_ready(s1.id)
    spec_store.set_status(s3.id, SpecStatus.NEEDS_HUMAN)

    poll_calls_after_drain = 0
    retry_calls = 0
    orig_poll = engine.poll_approved_prs
    orig_retry = engine.retry_spec
    drain_triggered = threading.Event()

    def _tracked_poll(*args: Any, **kwargs: Any) -> list[RunRecord]:
        nonlocal poll_calls_after_drain
        if drain_triggered.is_set():
            poll_calls_after_drain += 1
        return orig_poll(*args, **kwargs)

    def _tracked_retry(spec_id: str) -> Any:
        nonlocal retry_calls
        retry_calls += 1
        return orig_retry(spec_id)

    engine.poll_approved_prs = _tracked_poll  # type: ignore[method-assign]
    engine.retry_spec = _tracked_retry  # type: ignore[method-assign]

    state_dir = state_dir_path(temp_repo)
    lock_path = state_dir / "orchestrator.lock"
    state_path = state_dir / "daemon_state.json"
    receipt_path = state_dir / "daemon_receipt.json"

    receipt_written_while_locked = False
    state_removed_while_locked = False

    lock = ProcessFileLock(lock_path, mode="daemon", scope="project:demo-app").acquire()
    orig_release = lock.release

    def _checking_release() -> None:
        nonlocal receipt_written_while_locked, state_removed_while_locked
        receipt_written_while_locked = receipt_path.is_file()
        state_removed_while_locked = not state_path.exists()
        orig_release()

    lock.release = _checking_release  # type: ignore[method-assign]

    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        lease_ttl_sec=60,
        lease_renew_interval_sec=0.05,
        managed_lock=lock,
        daemon_nonce=lock.daemon_nonce,
        daemon_mode="daemon",
        state_path=state_path,
        receipt_path=receipt_path,
        state_dir=state_dir,
    )

    retry_intent_id: int | None = None

    def _driver() -> None:
        nonlocal retry_intent_id
        assert worker_started.wait(timeout=10.0)
        assert _wait_until(
            lambda: (
                state_path.is_file()
                and json.loads(state_path.read_text(encoding="utf-8")).get("in_flight_count") == 1
            )
        )
        running_hb = json.loads(state_path.read_text(encoding="utf-8"))
        assert running_hb["state"] == "running"
        assert running_hb["pid"] == os.getpid()
        assert running_hb["daemon_nonce"] == lock.daemon_nonce
        assert running_hb["mode"] == "daemon"
        assert running_hb["engine_version"] == __version__
        assert running_hb["engine_commit"] == resolve_engine_commit()
        assert running_hb["in_flight_specs"] == [s1.id]
        assert running_hb["projects"] == ["demo-app"]

        # Make s2 ready and enqueue a RETRY for s3 right as drain is requested.
        spec_store.mark_ready(s2.id)
        retry_intent = runtime_store.enqueue_intent(
            kind=ControlIntentKind.RETRY,
            spec_id=s3.id,
        )
        retry_intent_id = retry_intent.id
        drain_triggered.set()
        scheduler.request_drain()

        assert _wait_until(
            lambda: (
                state_path.is_file()
                and json.loads(state_path.read_text(encoding="utf-8")).get("state") == "draining"
            )
        )
        probed = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert probed["alive"] is True
        assert probed["state"] == "draining"
        assert probed["stale_state_file"] is False
        assert probed["in_flight_specs"] == [s1.id]

        time.sleep(0.15)
        worker_release.set()

    driver = threading.Thread(target=_driver, daemon=True)
    driver.start()
    summary = scheduler.run_forever()
    driver.join(timeout=10.0)

    assert summary.drained is True
    assert summary.interrupted_in_flight == 0
    assert summary.daemon_nonce == lock.daemon_nonce
    assert worker_stop_observed_set is False
    assert poll_calls_after_drain == 0
    assert retry_calls == 0
    assert receipt_written_while_locked is True
    assert state_removed_while_locked is True
    assert not lock.locked
    assert not state_path.exists()

    # s1 finished cleanly; s2 was never dispatched; s3 retry intent stayed deferred (PENDING)
    assert spec_store.get_spec(s1.id).status == SpecStatus.MERGED
    assert spec_store.get_spec(s2.id).status == SpecStatus.READY
    assert retry_intent_id is not None
    retry_row = runtime_store.get_intent(retry_intent_id)
    assert retry_row is not None and retry_row.status == ControlIntentStatus.PENDING

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["daemon_nonce"] == lock.daemon_nonce
    assert receipt["pid"] == os.getpid()
    assert receipt["mode"] == "daemon"
    assert receipt["exit_reason"] == "drained"
    assert receipt["interrupted_in_flight"] == 0
    assert receipt["finished_at"]


def test_mid_batch_drain_and_max_cycles_combined_teardown(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Drain mid-batch stops remaining candidates; max_cycles + drain waits without cancelling."""
    worker_started = threading.Event()
    worker_release = threading.Event()
    worker_saw_stop = False

    class _SlowOneRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            nonlocal worker_saw_stop
            worker_started.set()
            assert worker_release.wait(timeout=10.0)
            if stop_event is not None and stop_event.is_set():
                worker_saw_stop = True
            return super().run_coding(request, lessons)

    runner = _SlowOneRunner(
        {
            "FIX-001": MockScenario(initial_files={"app/m1.py": "M1 = 1\n"}),
            "FIX-002": MockScenario(initial_files={"app/m2.py": "M2 = 2\n"}),
        }
    )
    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=runner)
    _create_branch(temp_repo, "feat/mb1")
    _create_branch(temp_repo, "feat/mb2")
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="mb-one", target_branch="feat/mb1", allowed_paths=["app/m1.py"]
    )
    s2 = spec_store.create_spec(
        kind=SpecKind.FIX, slug="mb-two", target_branch="feat/mb2", allowed_paths=["app/m2.py"]
    )
    spec_store.mark_ready(s1.id)
    spec_store.mark_ready(s2.id)

    state_dir = state_dir_path(temp_repo)
    scheduler = ConcurrentScheduler(
        engine,
        interval=0.05,
        state_path=state_dir / "daemon_state.json",
        receipt_path=state_dir / "daemon_receipt.json",
        state_dir=state_dir,
    )

    # Flip drain immediately after the first candidate in the batch is claimed!
    orig_claim = engine.claim_spec_run

    def _claim_and_drain(*args: Any, **kwargs: Any) -> Any:
        result = orig_claim(*args, **kwargs)
        scheduler.request_drain()
        return result

    engine.claim_spec_run = _claim_and_drain  # type: ignore[method-assign]

    def _release() -> None:
        assert worker_started.wait(timeout=10.0)
        time.sleep(0.1)
        worker_release.set()

    rel_thread = threading.Thread(target=_release, daemon=True)
    rel_thread.start()
    # Even with wait_in_flight_on_max_cycles=False, active drain must wait cleanly without cancel!
    summary = scheduler.run_forever(max_cycles=1, wait_in_flight_on_max_cycles=False)
    rel_thread.join(timeout=10.0)

    assert summary.drained is True
    assert summary.interrupted_in_flight == 0
    assert summary.executed_runs == 1
    assert worker_saw_stop is False
    assert spec_store.get_spec(s1.id).status == SpecStatus.MERGED
    assert spec_store.get_spec(s2.id).status == SpecStatus.READY


def test_drain_control_intent_validation_and_in_flight_abort_during_drain(
    temp_repo: Path,
    runtime_store: RuntimeStore,
) -> None:
    """Stale/mismatched DRAIN intents fail; exact identity drains; in-flight ABORT still applies."""
    worker_started = threading.Event()
    worker_aborted = threading.Event()

    class _AbortableRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            worker_started.set()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    worker_aborted.set()
                    raise RuntimeError("aborted during drain")
                time.sleep(0.02)
            raise AssertionError("in-flight worker was never aborted")

    engine, spec_store = _build_engine(temp_repo, runtime_store, runner=_AbortableRunner())
    _create_branch(temp_repo, "feat/abort-drain")
    s1 = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="abort-in-drain",
        target_branch="feat/abort-drain",
        allowed_paths=["app/z.py"],
    )
    spec_store.mark_ready(s1.id)

    scheduler = ConcurrentScheduler(engine, interval=0.05, daemon_mode="daemon")
    past_iso = (datetime.now(UTC) - timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Enqueue stale/invalid drain intents BEFORE starting (including wrong nonce in same second)
    wrong_nonce = runtime_store.enqueue_intent(
        kind=ControlIntentKind.DRAIN,
        spec_id=DAEMON_CONTROL_SPEC_ID,
        payload={
            "target_pid": os.getpid(),
            "daemon_nonce": "0" * 32,
            "target_mode": "daemon",
        },
    )
    wrong_pid = runtime_store.enqueue_intent(
        kind=ControlIntentKind.DRAIN,
        spec_id=DAEMON_CONTROL_SPEC_ID,
        payload={
            "target_pid": os.getpid() + 99999,
            "daemon_nonce": scheduler.daemon_nonce,
            "target_mode": "daemon",
        },
    )
    wrong_mode = runtime_store.enqueue_intent(
        kind=ControlIntentKind.DRAIN,
        spec_id=DAEMON_CONTROL_SPEC_ID,
        payload={
            "target_pid": os.getpid(),
            "daemon_nonce": scheduler.daemon_nonce,
            "target_mode": "workspace_daemon",
        },
    )
    expired_drain = runtime_store.enqueue_intent(
        kind=ControlIntentKind.DRAIN,
        spec_id=DAEMON_CONTROL_SPEC_ID,
        expires_at=past_iso,
        payload={
            "target_pid": os.getpid(),
            "daemon_nonce": scheduler.daemon_nonce,
            "target_mode": "daemon",
        },
    )

    valid_drain_id: int | None = None
    abort_intent_id: int | None = None

    def _driver() -> None:
        nonlocal valid_drain_id, abort_intent_id
        assert worker_started.wait(timeout=10.0)
        # All stale drain intents should be marked FAILED while daemon stays running.
        assert _wait_until(
            lambda: all(
                (runtime_store.get_intent(i.id) or i).status == ControlIntentStatus.FAILED
                for i in (wrong_nonce, wrong_pid, wrong_mode, expired_drain)
            )
        )
        assert scheduler.draining is False

        # Enqueue exact matching DRAIN intent
        valid = runtime_store.enqueue_intent(
            kind=ControlIntentKind.DRAIN,
            spec_id=DAEMON_CONTROL_SPEC_ID,
            payload={
                "target_pid": os.getpid(),
                "daemon_nonce": scheduler.daemon_nonce,
                "target_mode": "daemon",
            },
        )
        valid_drain_id = valid.id
        assert _wait_until(lambda: scheduler.draining is True)
        assert not worker_aborted.is_set()

        # Enqueue ABORT targeting the in-flight spec while draining -> must still apply!
        ab = runtime_store.enqueue_intent(kind=ControlIntentKind.ABORT, spec_id=s1.id)
        abort_intent_id = ab.id
        assert worker_aborted.wait(timeout=10.0)

    driver = threading.Thread(target=_driver, daemon=True)
    driver.start()
    summary = scheduler.run_forever()
    driver.join(timeout=10.0)

    assert summary.drained is True
    assert summary.interrupted_in_flight == 0
    for stale in (wrong_nonce, wrong_pid, wrong_mode, expired_drain):
        row = runtime_store.get_intent(stale.id)
        assert row is not None and row.status == ControlIntentStatus.FAILED
        assert row.error is not None
    assert valid_drain_id is not None
    assert runtime_store.get_intent(valid_drain_id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    assert abort_intent_id is not None
    assert runtime_store.get_intent(abort_intent_id).status == ControlIntentStatus.APPLIED  # type: ignore[union-attr]
    assert spec_store.get_spec(s1.id).status == SpecStatus.CLOSED


def test_workspace_all_projects_drain_heartbeat_and_scope_isolation(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Workspace daemon binds state to scheduler.lock, isolates scope, and drains via one intent."""
    ws_root = tmp_path / "ws-drain"
    ws_root.mkdir()
    save_workspace_config(ws_root, WorkspaceConfig(runner=RunnerKind.MOCK, max_concurrent_runs=2))

    repo_alpha = git_repo_factory(tmp_path / "alpha")
    repo_beta = git_repo_factory(tmp_path / "beta")
    _create_branch(repo_alpha, "feat/ws-drain")

    ws_cfg = WorkspaceConfig(runner=RunnerKind.MOCK, max_concurrent_runs=2)
    for proj_id, repo_path in (("alpha", repo_alpha), ("beta", repo_beta)):
        pdir = project_dir_path(ws_root, ws_cfg, proj_id)
        pdir.mkdir(parents=True, exist_ok=True)
        project_config_path(pdir).write_text(
            f"project_name: {proj_id}\nrepo_path: {repo_path}\ndefault_verify_cmd: 'true'\n",
            encoding="utf-8",
        )
        FilesystemSpecStore(pdir / "specs", repo_root=ws_root).ensure_dirs()

    alpha_specs = FilesystemSpecStore(
        project_dir_path(ws_root, ws_cfg, "alpha") / "specs", repo_root=ws_root
    )
    spec_a = alpha_specs.create_spec(
        kind=SpecKind.FIX,
        slug="ws-worker",
        target_branch="feat/ws-drain",
        allowed_paths=["app/ws.py"],
    )
    alpha_specs.mark_ready(spec_a.id)

    worker_started = threading.Event()
    worker_release = threading.Event()

    class _WsBlockingRunner(MockRunner):
        def run_coding(
            self,
            request: CodingRequest,
            lessons: list[Lesson],
            *,
            stop_event: threading.Event | None = None,
        ) -> CodingResult:
            worker_started.set()
            assert worker_release.wait(timeout=10.0)
            assert stop_event is None or not stop_event.is_set()
            return super().run_coding(request, lessons)

    def _factory(ctx: Any, spec_store: Any, lesson_store: Any, store: RuntimeStore) -> Any:
        sandbox = GitWorktreeSandbox(ctx.target_repo, protected_paths=ctx.config.protected_paths)
        host = LocalGitAdapter(ctx.target_repo, store)
        return WorkflowEngine(
            repo_root=ctx.target_repo,
            config=ctx.config,
            spec_store=spec_store,
            store=store,
            sandbox=sandbox,
            runner=_WsBlockingRunner(
                {spec_a.id: MockScenario(initial_files={"app/ws.py": "WS = 1\n"})}
            ),
            host=host,
            project_id=ctx.project_id,
        )

    daemon = WorkspaceDaemon(ws_root, engine_factory=_factory, ensure_repos=False)
    ws_state_dir = state_dir_path(ws_root)
    ws_lock_path = ws_state_dir / "scheduler.lock"
    ws_state_path = ws_state_dir / "daemon_state.json"
    ws_receipt_path = ws_state_dir / "daemon_receipt.json"
    alpha_db = ws_state_dir / "projects" / "alpha" / "runtime.db"
    alpha_state_path = ws_state_dir / "projects" / "alpha" / "daemon_state.json"

    result_box: list[Any] = []

    def _run_ws() -> None:
        result_box.append(daemon.run_forever(interval=0.05, reconcile=False))

    ws_thread = threading.Thread(target=_run_ws, daemon=True)
    ws_thread.start()
    try:
        assert worker_started.wait(timeout=10.0)
        assert _wait_until(
            lambda: (
                ws_state_path.is_file()
                and json.loads(ws_state_path.read_text(encoding="utf-8")).get("in_flight_count")
                == 1
            )
        )
        # Heartbeat is bound to workspace scheduler.lock, NOT project state dir.
        assert not alpha_state_path.exists()
        status = inspect_daemon_status(ws_lock_path, ws_state_path, ws_receipt_path)
        assert status["alive"] is True
        assert status["holder_mode"] == "workspace_daemon"
        assert status["projects"] == ["alpha", "beta"]
        assert status["in_flight_specs"] == [f"alpha:{spec_a.id}"]
        ws_nonce = str(status["daemon_nonce"])

        # 1. Project-scoped CLI drain refuses implicit workspace shutdown!
        proj_drain = cli_runner.invoke(
            app, ["run", "drain", "--path", str(ws_root), "--project", "alpha", "--json"]
        )
        assert proj_drain.exit_code == 1
        assert "--all-projects" in json.loads(proj_drain.stdout)["error"]

        # 2. Single-project DRAIN intent (`target_mode="daemon"`) fails and NEVER drains workspace!
        with RuntimeStore(alpha_db) as store:
            bad_scope = store.enqueue_intent(
                kind=ControlIntentKind.DRAIN,
                spec_id=DAEMON_CONTROL_SPEC_ID,
                project_id="alpha",
                payload={
                    "target_pid": os.getpid(),
                    "daemon_nonce": ws_nonce,
                    "target_mode": "daemon",
                },
            )
            assert _wait_until(
                lambda: (
                    (store.get_intent(bad_scope.id) or bad_scope).status
                    == ControlIntentStatus.FAILED
                )
            )
            assert inspect_daemon_status(ws_lock_path, ws_state_path)["state"] == "running"

            # 3. Single workspace DRAIN intent routed through alpha drains the entire workspace!
            ws_drain = store.enqueue_intent(
                kind=ControlIntentKind.DRAIN,
                spec_id=DAEMON_CONTROL_SPEC_ID,
                project_id="alpha",
                payload={
                    "target_pid": os.getpid(),
                    "daemon_nonce": ws_nonce,
                    "target_mode": "workspace_daemon",
                },
            )
            assert _wait_until(
                lambda: (
                    (store.get_intent(ws_drain.id) or ws_drain).status
                    == ControlIntentStatus.APPLIED
                )
            )

        assert _wait_until(
            lambda: inspect_daemon_status(ws_lock_path, ws_state_path)["state"] == "draining"
        )
        worker_release.set()
        ws_thread.join(timeout=15.0)
        assert not ws_thread.is_alive()
    finally:
        worker_release.set()
        ws_thread.join(timeout=5.0)

    summary, skipped, _reason = result_box[0]
    assert skipped is False
    assert summary.drained is True
    assert summary.interrupted_in_flight == 0
    assert not ws_state_path.exists()
    after = inspect_daemon_status(ws_lock_path, ws_state_path, ws_receipt_path)
    assert after["alive"] is False
    assert after["lock_held"] is False
    assert after["last_receipt"]["exit_reason"] == "drained"
    assert after["last_receipt"]["mode"] == "workspace_daemon"
    assert after["last_receipt"]["interrupted_in_flight"] == 0


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable on host OS")
def test_sigusr1_drains_cmd_run_daemon_without_cancelling_in_flight_worker(
    tmp_path: Path,
    git_repo_factory: Callable[[Path], Path],
) -> None:
    """Real subprocess cmd_run_daemon handles SIGUSR1 by draining without cancelling workers."""
    repo = git_repo_factory(tmp_path / "sigusr1-repo")
    _create_branch(repo, "feat/sigusr1")
    started_flag = tmp_path / "verify_started.flag"
    release_flag = tmp_path / "verify_release.flag"
    verify_script = tmp_path / "wait_verify.py"
    verify_script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "started, release = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "started.write_text('started', encoding='utf-8')\n"
        "deadline = time.monotonic() + 20.0\n"
        "while time.monotonic() < deadline:\n"
        "    if release.exists():\n"
        "        sys.exit(0)\n"
        "    time.sleep(0.05)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    save_config(
        repo,
        ProjectConfig(
            project_name="sigusr1-demo",
            default_branch="main",
            default_verify_cmd=f"{sys.executable} {verify_script} {started_flag} {release_flag}",
            protected_branches=["main"],
        ),
    )
    spec_store = FilesystemSpecStore(repo / "specs", repo_root=repo)
    spec_store.ensure_dirs()
    spec = spec_store.create_spec(
        kind=SpecKind.FIX,
        slug="slow-verify",
        target_branch="feat/sigusr1",
        allowed_paths=["app/"],
    )
    spec_store.mark_ready(spec.id)

    state_dir = state_dir_path(repo)
    lock_path = state_dir / "orchestrator.lock"
    state_path = state_dir / "daemon_state.json"
    receipt_path = state_dir / "daemon_receipt.json"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "forgecruise.cli.main",
            "run",
            "daemon",
            "--path",
            str(repo),
            "--interval",
            "0.2",
            "--json",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert _wait_until(lambda: started_flag.exists(), timeout=20.0), "worker never started"
        live = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert live["alive"] is True
        assert live["pid"] == proc.pid
        assert live["in_flight_specs"] == [spec.id]

        # Send SIGUSR1 to request non-cancelling graceful drain
        os.kill(proc.pid, signal.SIGUSR1)
        assert _wait_until(
            lambda: (
                inspect_daemon_status(lock_path, state_path, receipt_path)["state"] == "draining"
            ),
            timeout=10.0,
        )
        # Daemon must stay alive while in-flight verify is still running
        assert proc.poll() is None

        # Release in-flight verification -> finishes cleanly -> daemon writes receipt & exits 0
        release_flag.write_text("go", encoding="utf-8")
        stdout, stderr = proc.communicate(timeout=20.0)
        assert proc.returncode == 0, f"stderr={stderr}\nstdout={stdout}"
        payload = json.loads(stdout)
        assert payload["ok"] is True
        assert payload["drained"] is True
        assert payload["interrupted_in_flight"] == 0
        assert payload["executed_runs"] == 1
        assert not state_path.exists()

        after = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert after["alive"] is False
        assert after["last_receipt"]["daemon_nonce"] == payload["daemon_nonce"]
        assert after["last_receipt"]["exit_reason"] == "drained"
        assert after["last_receipt"]["interrupted_in_flight"] == 0
        assert spec_store.get_spec(spec.id).status == SpecStatus.MERGED
    finally:
        release_flag.write_text("go", encoding="utf-8")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_inspect_daemon_status_guards_stale_state_and_wait_receipt_checks(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """Verify no-create/no-follow probe, stale state detection, symlink guards, and wait errors."""
    state_dir = state_dir_path(temp_repo)
    lock_path = state_dir / "orchestrator.lock"
    state_path = state_dir / "daemon_state.json"
    receipt_path = state_dir / "daemon_receipt.json"

    # 1. Missing lock & state files -> probe creates NOTHING
    missing = inspect_daemon_status(lock_path, state_path, receipt_path)
    assert missing["alive"] is False
    assert missing["lock_held"] is False
    assert missing["state"] == "stopped"
    assert missing["stale_state_file"] is False
    assert not lock_path.exists()
    assert not state_path.exists()

    # 2. Stale daemon_state.json while lock is free -> stale_state_file=True
    state_dir.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"pid": 999999, "daemon_nonce": "old"}), encoding="utf-8")
    stale_free = inspect_daemon_status(lock_path, state_path, receipt_path)
    assert stale_free["alive"] is False
    assert stale_free["stale_state_file"] is True

    # 3. Live lock + mismatched daemon_state.json -> alive=True, stale_state_file=True, lock intact
    with ProcessFileLock(lock_path, mode="daemon", scope="project:demo-app") as owner_lock:
        probed = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert probed["alive"] is True
        assert probed["lock_held"] is True
        assert probed["state"] == "running"
        assert probed["stale_state_file"] is True
        assert owner_lock.locked is True

        # Matching state file clears stale_state_file
        atomic_write_json_checked(
            state_path,
            {
                "pid": os.getpid(),
                "daemon_nonce": owner_lock.daemon_nonce,
                "mode": "daemon",
                "state": "running",
                "engine_version": __version__,
                "engine_commit": resolve_engine_commit(),
                "started_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:01Z",
                "in_flight_count": 0,
                "in_flight_specs": [],
                "projects": ["demo-app"],
            },
            state_dir=state_dir,
        )
        matched = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert matched["alive"] is True
        assert matched["stale_state_file"] is False
        assert matched["engine_version"] == __version__
    state_path.unlink(missing_ok=True)

    # 4. Non-daemon holder (`tick`) -> alive=False, holder_mode="tick", run drain rejects it
    with ProcessFileLock(lock_path, mode="tick", scope="project:demo-app"):
        tick_status = inspect_daemon_status(lock_path, state_path, receipt_path)
        assert tick_status["lock_held"] is True
        assert tick_status["alive"] is False
        assert tick_status["holder_mode"] == "tick"
        drain_tick = cli_runner.invoke(app, ["run", "drain", "--path", str(temp_repo), "--json"])
        assert drain_tick.exit_code == 1
        assert "tick" in json.loads(drain_tick.stdout)["error"]

    # 5. Symlink & parent-traversal guards on atomic_write_json_checked and inspect_daemon_status
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    sym_state = state_dir / "sym_state.json"
    sym_state.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        atomic_write_json_checked(sym_state, {"a": 1}, state_dir=state_dir)
    with pytest.raises(ValueError, match="outside state directory"):
        atomic_write_json_checked(state_dir / ".." / "escape.json", {"a": 1}, state_dir=state_dir)

    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(outside)
    sym_probe = inspect_daemon_status(sym_lock, state_path, receipt_path)
    assert sym_probe["alive"] is False
    assert sym_probe["holder_mode"] == "ambiguous"
    assert sym_probe["error"] is not None

    # 6. `run drain --wait` fails honestly when lock unlocks WITHOUT a matching clean receipt
    #    (simulating crash / SIGTERM exit) and exits 124 on timeout without killing holder.
    sigusr1 = getattr(signal, "SIGUSR1", None)
    drain_signaled: list[bool] = []
    stop_releaser: list[bool] = []

    def _hold_then_crash(lock_obj: ProcessFileLock) -> None:
        if sigusr1 is not None:
            deadline = time.monotonic() + 10.0
            while not drain_signaled and not stop_releaser and time.monotonic() < deadline:
                time.sleep(0.01)
            if not stop_releaser:
                time.sleep(0.05)
        else:
            time.sleep(0.15)
        lock_obj.release()

    crash_lock = ProcessFileLock(lock_path, mode="daemon", scope="project:demo-app").acquire()
    # Pre-seed an old receipt with a DIFFERENT nonce to prove nonce verification catches it!
    atomic_write_json_checked(
        receipt_path,
        {
            "daemon_nonce": "old-nonce",
            "pid": os.getpid(),
            "mode": "daemon",
            "exit_reason": "drained",
            "interrupted_in_flight": 0,
            "finished_at": "2026-01-01T00:00:00Z",
        },
        state_dir=state_dir,
    )
    # Install a no-op SIGUSR1 handler in this test process while holding the simulated lock
    prev_handler = signal.signal(sigusr1, lambda _s, _f: None) if sigusr1 is not None else None
    releaser: threading.Thread | None = None
    try:
        # 6a. Timeout -> exit 124, lock STILL held
        timeout_res = cli_runner.invoke(
            app,
            [
                "run",
                "drain",
                "--path",
                str(temp_repo),
                "--wait",
                "--timeout-sec",
                "0.15",
                "--poll-interval",
                "0.05",
                "--json",
            ],
        )
        assert timeout_res.exit_code == 124
        timeout_data = json.loads(timeout_res.stdout)
        assert timeout_data["drained"] is False
        assert timeout_data["timed_out"] is True
        assert crash_lock.locked is True

        # 6b. Holder releases without writing a matching clean drain receipt -> exit 1
        # Wait for SIGUSR1 from `run drain` before releasing the lock so slow CLI/workspace
        # startup under heavy parallel load cannot release the lock before drain inspects it.
        if sigusr1 is not None:
            signal.signal(sigusr1, lambda _s, _f: drain_signaled.append(True))
        releaser = threading.Thread(target=_hold_then_crash, args=(crash_lock,), daemon=True)
        releaser.start()
        crash_res = cli_runner.invoke(
            app,
            [
                "run",
                "drain",
                "--path",
                str(temp_repo),
                "--wait",
                "--timeout-sec",
                "5.0",
                "--poll-interval",
                "0.05",
                "--json",
            ],
        )
        stop_releaser.append(True)
        releaser.join(timeout=5.0)
        assert crash_res.exit_code == 1
        crash_data = json.loads(crash_res.stdout)
        assert crash_data["ok"] is False
        assert crash_data["drained"] is False
    finally:
        stop_releaser.append(True)
        if releaser is not None:
            releaser.join(timeout=5.0)
        crash_lock.release()
        if sigusr1 is not None:
            signal.signal(sigusr1, prev_handler)


def test_backup_runtime_db_wal_safe_and_all_guards(
    tmp_path: Path,
    temp_repo: Path,
) -> None:
    """backup_runtime_db snapshots live WAL DB via mode=ro, verifies integrity, enforces guards."""
    db_path = runtime_db_path(temp_repo)
    backup_dir = tmp_path / "backups"

    with RuntimeStore(db_path) as store:
        assert store.journal_mode() == "wal"
        run = store.claim_and_create_run(
            spec_id="FEAT-055",
            phase=RunPhase.CODING,
            branch_name="fc/FEAT-055-test",
            target_branch="main",
            max_autofix_rounds=2,
        )
        assert run is not None
        store.append_event("test.wal", "uncheckpointed wal event", spec_id="FEAT-055")

        # Backup while WAL writer is actively open (no manual checkpoint)
        dest = backup_dir / "snapshot.db"
        meta = backup_runtime_db(db_path, dest)
        assert meta["integrity_ok"] is True
        assert meta["size_bytes"] > 0
        assert Path(meta["backup_path"]) == dest.resolve()
        assert Path(meta["source_path"]) == db_path.resolve()
        assert meta["created_at"]

        # Copy standalone backup into an isolated dir (no -wal/-shm) and verify rows & integrity
        isolated_copy = tmp_path / "isolated" / "standalone.db"
        isolated_copy.parent.mkdir(parents=True, exist_ok=True)
        isolated_copy.write_bytes(dest.read_bytes())
        conn = sqlite3.connect(str(isolated_copy))
        try:
            assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
            runs = conn.execute("SELECT spec_id FROM runs").fetchall()
            events = conn.execute("SELECT message FROM events").fetchall()
            assert runs == [("FEAT-055",)]
            assert ("uncheckpointed wal event",) in events
        finally:
            conn.close()

        # Guard: occupied destination without overwrite=True
        with pytest.raises(FileExistsError):
            backup_runtime_db(db_path, dest, overwrite=False)

        # Overwrite=True replaces atomically without leaving temp files
        meta2 = backup_runtime_db(db_path, dest, overwrite=True)
        assert meta2["integrity_ok"] is True
        assert list(backup_dir.glob("*.backup.tmp")) == []

        # Guard: symlinked source_db
        sym_src = tmp_path / "sym-source.db"
        sym_src.symlink_to(db_path)
        with pytest.raises(ValueError, match="symlink"):
            backup_runtime_db(sym_src, backup_dir / "from-sym.db")

        # Guard: non-regular source_db (directory)
        with pytest.raises(ValueError, match="regular file"):
            backup_runtime_db(tmp_path, backup_dir / "from-dir.db")

        # Guard: missing source_db
        with pytest.raises(FileNotFoundError):
            backup_runtime_db(tmp_path / "missing.db", backup_dir / "from-missing.db")

        # Guard: symlinked destination (existing & dangling, even with overwrite=True)
        sym_dest = backup_dir / "sym-dest.db"
        sym_dest.symlink_to(tmp_path / "nonexistent-target.db")
        with pytest.raises(ValueError, match="symlink"):
            backup_runtime_db(db_path, sym_dest, overwrite=True)

        # Guard: -wal / -shm sidecar targets
        with pytest.raises(ValueError, match="sidecar"):
            backup_runtime_db(db_path, backup_dir / "evil.db-wal")
        with pytest.raises(ValueError, match="sidecar"):
            backup_runtime_db(db_path, backup_dir / "evil.db-shm")

        # Guard: source-aliasing destination (exact, resolved, and hardlink samefile)
        with pytest.raises(ValueError, match="alias"):
            backup_runtime_db(db_path, db_path, overwrite=True)
        hardlink_dest = db_path.parent / "hardlink-alias.db"
        os.link(db_path, hardlink_dest)
        try:
            with pytest.raises(ValueError, match="alias"):
                backup_runtime_db(db_path, hardlink_dest, overwrite=True)
        finally:
            hardlink_dest.unlink(missing_ok=True)


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="SIGUSR1 unavailable on host OS")
def test_single_project_daemon_keeps_sigusr1_installed_across_entire_lock_lifetime(
    monkeypatch: pytest.MonkeyPatch,
    temp_repo: Path,
) -> None:
    """SIGUSR1 handler must wrap ProcessFileLock acquire & release so no SIG_DFL race exists."""
    sigusr1 = signal.SIGUSR1
    prev_handler = signal.getsignal(sigusr1)
    handler_at_acquire: list[Any] = []
    handler_at_release: list[Any] = []

    orig_acquire = ProcessFileLock.acquire
    orig_release = ProcessFileLock.release

    def _spied_acquire(self: ProcessFileLock) -> ProcessFileLock:
        lock = orig_acquire(self)
        if self.mode == "daemon":
            handler_at_acquire.append(signal.getsignal(sigusr1))
            # Simulate a concurrent `run drain` signaling SIGUSR1 immediately after lock acquisition
            os.kill(os.getpid(), sigusr1)
        return lock

    def _spied_release(self: ProcessFileLock) -> None:
        if self.mode == "daemon":
            handler_at_release.append(signal.getsignal(sigusr1))
        orig_release(self)

    monkeypatch.setattr(ProcessFileLock, "acquire", _spied_acquire)
    monkeypatch.setattr(ProcessFileLock, "release", _spied_release)

    result = cli_runner.invoke(
        app,
        ["run", "daemon", "--path", str(temp_repo), "--interval", "0.2", "--json"],
    )
    assert result.exit_code == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["drained"] is True
    assert payload["interrupted_in_flight"] == 0

    # Both acquire and release observed the installed custom handler (not SIG_DFL / prev_handler)
    assert len(handler_at_acquire) == 1
    assert len(handler_at_release) == 1
    assert callable(handler_at_acquire[0])
    assert handler_at_acquire[0] is handler_at_release[0]
    assert handler_at_acquire[0] is not signal.SIG_DFL
    # And the previous handler was restored cleanly after lock release
    assert signal.getsignal(sigusr1) == prev_handler

    # Clean drain receipt was written before lock release
    state_dir = state_dir_path(temp_repo)
    receipt = json.loads((state_dir / "daemon_receipt.json").read_text(encoding="utf-8"))
    assert receipt["daemon_nonce"] == payload["daemon_nonce"]
    assert receipt["exit_reason"] == "drained"
    assert receipt["interrupted_in_flight"] == 0
