"""Linux, single-instance bootstrap and dispatch loop."""

import fcntl
import json
import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from forgecruise.engine import ForgeCruiseEngine
from forgecruise.errors import ForgeCruiseError, InfraError
from forgecruise.models import ExceptionRootCause, ExceptionState, RunState
from forgecruise.storage.object_store import LocalObjectStore
from forgecruise.storage.sqlite_repo import SQLiteRepository

DATABASE = "forgecruise.db"
LEGACY_DATABASE = "planferry.db"


def database_path(state: Path) -> Path:
    """Use existing SQLite files in place, keeping their WAL and shared memory together."""
    current = state / DATABASE
    legacy = state / LEGACY_DATABASE
    if legacy.exists():
        if current.exists():
            raise InfraError("Both database names exist in this state directory")
        return legacy
    return current


def resolve_state_dir(state_dir=None):
    return (
        Path(
            state_dir
            or os.getenv("FORGECRUISE_STATE_DIR")
            or Path.home() / ".local/state/forgecruise"
        )
        .expanduser()
        .resolve()
    )


def save_local_config(state_dir, config):
    target = state_dir / "config.json"
    target.write_text(json.dumps(config, indent=2) + "\n", encoding="utf8")
    return target


def load_local_config(state_dir):
    cfg = state_dir / "config.json"
    return json.loads(cfg.read_text(encoding="utf8")) if cfg.exists() else {}


def save_secret(target, value):
    with os.fdopen(
        os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w"
    ) as f:
        f.write(value + "\n")
        f.flush()
        os.fsync(f.fileno())


@contextmanager
def exclusive(state):
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state.stat().st_uid != os.getuid():
        raise InfraError("Wrong state directory owner")
    if state.stat().st_mode & 0o077:
        raise InfraError("State directory must be private (0700)")
    with (state / "daemon.lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise InfraError("Another writer is active") from exc
        yield


def build_local_engine(state_dir, *, initialize=False):
    state = resolve_state_dir(state_dir)
    cfg = load_local_config(state)
    if not initialize and not cfg:
        raise InfraError("Run forgecruise init first")
    key = state / "evidence.key"
    if not key.exists():
        save_secret(key, secrets.token_hex(32))
    repo = SQLiteRepository(database_path(state))
    from forgecruise.sim.sim_agent import SimAgent, SimVerifier
    from forgecruise.sim.sim_vcs import SimVCSProvider

    if initialize or cfg.get("adapter") == "simulation":
        agent, verifier, vcs = SimAgent(), SimVerifier(), SimVCSProvider()
    else:
        from forgecruise.execution import build_execution
        from forgecruise.vcs import build_vcs

        project = repo.get_project(cfg["project_id"])
        if len(repo.list_projects()) != 1 or not project:
            raise InfraError("Expected one configured project")
        if cfg.get("provider", "offline") == "offline" and project.vcs_adapter != "local-bare":
            raise InfraError("Refusing to publish an offline fixture to an external repository")
        agent, verifier = build_execution(project, state, cfg.get("provider", "offline"))
        vcs = build_vcs(project, state)
    return ForgeCruiseEngine(
        repo=repo,
        object_store=LocalObjectStore(state / "objects"),
        agent=agent,
        verifier=verifier,
        vcs=vcs,
        signing_key=bytes.fromhex(key.read_text().strip()),
    )


def dispatch(engine, stop):
    """Reconcile incomplete effects first. Never replay interrupted attempts implicitly."""
    repo = engine.repo
    for row in repo.execute("SELECT DISTINCT run_id FROM outstanding_usage"):
        with repo.transaction():
            run = repo.get_run(row[0])
            if run.state in (RunState.RUNNING, RunState.QUEUED, RunState.REPAIR, RunState.CHECKING):
                engine._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.INFRA_FAILURE,
                    scope_key="restart:" + run.run_id,
                    summary="Interrupted attempt with reserved usage",
                    details={},
                    recovery_condition="Reconcile usage before restarting",
                    actor="daemon",
                )
    # Older versions could resolve only the first member of a shared exception.
    for run in repo.list_runs():
        if run.state != RunState.BLOCKED or run.remote_pending:
            continue
        with repo.transaction():
            current = repo.get_run(run.run_id)
            if current.state == RunState.BLOCKED and not any(
                exc.state == ExceptionState.OPEN for exc in repo.list_exceptions(run_id=run.run_id)
            ):
                cause = next(
                    (c for c in ExceptionRootCause if c.value == current.substate),
                    ExceptionRootCause.INFRA_FAILURE,
                )
                engine._block_run_with_exception(
                    current,
                    root_cause=cause,
                    scope_key="orphan:" + run.run_id,
                    summary="Blocked run has no open exception",
                    details={},
                    recovery_condition="Review prior decision before resuming",
                    actor="daemon",
                )
    while not stop.is_set():
        engine.heartbeat = engine.clock.now()
        for run in sorted(repo.list_runs(), key=lambda r: (not r.remote_pending, r.updated_at)):
            if stop.is_set():
                return
            engine.heartbeat = engine.clock.now()
            try:
                if run.remote_pending or run.state == RunState.ACCEPTED:
                    engine.reconcile_run(run.run_id)
                elif run.state == RunState.READY:
                    engine.poll_ready(run.run_id)
                elif run.state in (
                    RunState.QUEUED,
                    RunState.RUNNING,
                    RunState.REPAIR,
                    RunState.CHECKING,
                ):
                    engine.drive_run(run.run_id, max_cycles=1)
            except (ForgeCruiseError, OSError, ValueError) as exc:
                logging.warning("run %s blocked (%s)", run.run_id, type(exc).__name__)
                with repo.transaction():
                    current = repo.get_run(run.run_id)
                    if (
                        current.state == run.state
                        and not current.remote_pending
                        and current.state not in (RunState.ACCEPTED, RunState.READY)
                    ):
                        engine._block_run_with_exception(
                            current,
                            root_cause=ExceptionRootCause.INFRA_FAILURE,
                            scope_key="dispatch:" + run.run_id,
                            summary=type(exc).__name__,
                            details={},
                            recovery_condition="Check runtime and inputs",
                            actor="daemon",
                        )
        from forgecruise.harness import change
        from forgecruise.models import Actor, ExperimentState

        for experiment in repo.list_experiments():
            if experiment.state == ExperimentState.L2_OBSERVING:
                try:
                    change(engine, experiment.experiment_id, "evaluate", Actor(actor_id="observer"))
                except ForgeCruiseError:
                    logging.warning("Observation delayed")
        stop.wait(2)


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    thread = threading.Thread(target=dispatch, args=(app.state.engine, stop), daemon=True)
    if not app.state.paused:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        if thread.is_alive():
            thread.join()
