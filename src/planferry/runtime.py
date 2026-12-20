"""Linux, single-instance bootstrap and dispatch loop."""

import fcntl
import json
import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from planferry.engine import PlanFerryEngine
from planferry.errors import InfraError, PlanFerryError
from planferry.models import ExceptionRootCause, RunState
from planferry.storage.object_store import LocalObjectStore
from planferry.storage.sqlite_repo import SQLiteRepository


def resolve_state_dir(state_dir=None):
    return (
        Path(
            state_dir or os.getenv("PLANFERRY_STATE_DIR") or Path.home() / ".local/state/planferry"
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
        raise InfraError("Run planferry init first")
    key = state / "evidence.key"
    if not key.exists():
        save_secret(key, secrets.token_hex(32))
    repo = SQLiteRepository(state / "planferry.db")
    from planferry.sim.sim_agent import SimAgent, SimVerifier
    from planferry.sim.sim_vcs import SimVCSProvider

    if initialize or cfg.get("adapter") == "simulation":
        agent, verifier, vcs = SimAgent(), SimVerifier(), SimVCSProvider()
    else:
        from planferry.execution import build_execution
        from planferry.vcs import build_vcs

        project = repo.get_project(cfg["project_id"])
        if len(repo.list_projects()) != 1 or not project:
            raise InfraError("Expected one configured project")
        if cfg.get("provider", "offline") == "offline" and project.vcs_adapter != "local-bare":
            raise InfraError("Refusing to publish an offline fixture to an external repository")
        agent, verifier = build_execution(project, state, cfg.get("provider", "offline"))
        vcs = build_vcs(project, state)
    return PlanFerryEngine(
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
    for row in repo.execute("SELECT DISTINCT run_id FROM reservations"):
        with repo.transaction():
            run = repo.get_run(row[0])
            if run.state == RunState.RUNNING:
                engine._block_run_with_exception(
                    run,
                    root_cause=ExceptionRootCause.INFRA_FAILURE,
                    scope_key="restart:" + run.run_id,
                    summary="Interrupted attempt with reserved usage",
                    details={},
                    recovery_condition="Reconcile usage before restarting",
                    actor="daemon",
                )
    while not stop.is_set():
        for run in sorted(repo.list_runs(), key=lambda r: (not r.remote_pending, r.updated_at)):
            if stop.is_set():
                return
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
            except (PlanFerryError, OSError, ValueError) as exc:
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
        from planferry.harness import change
        from planferry.models import Actor, ExperimentState

        for experiment in repo.list_experiments():
            if experiment.state == ExperimentState.L2_OBSERVING:
                try:
                    change(engine, experiment.experiment_id, "evaluate", Actor(actor_id="observer"))
                except PlanFerryError:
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
