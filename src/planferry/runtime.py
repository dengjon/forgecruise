"""Local runtime bootstrap for PlanFerry state directory, token, SQLite, and object store."""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from planferry.engine import PlanFerryEngine
from planferry.ports import AgentRunner, Clock, VCSProvider, Verifier
from planferry.sim.sim_agent import SimAgent, SimVerifier
from planferry.sim.sim_vcs import SimVCSProvider
from planferry.storage.object_store import LocalObjectStore
from planferry.storage.sqlite_repo import SQLiteRepository

DEFAULT_STATE_DIR_NAME = ".planferry/state"


def resolve_state_dir(state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).resolve()
    env_dir = os.environ.get("PLANFERRY_STATE_DIR")
    if env_dir:
        return Path(env_dir).resolve()
    return (Path.cwd() / DEFAULT_STATE_DIR_NAME).resolve()


def ensure_daemon_token(state_dir: Path) -> str:
    """Create or load the local 0600 daemon bearer token."""
    state_dir.mkdir(parents=True, exist_ok=True)
    token_path = state_dir / "daemon.token"
    if token_path.exists():
        token = token_path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, f"{token}\n".encode())
    finally:
        os.close(fd)
    os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)
    return token


def save_local_config(state_dir: Path, config: dict[str, Any]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "config.json"
    cfg_path.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return cfg_path


def load_local_config(state_dir: Path) -> dict[str, Any]:
    cfg_path = state_dir / "config.json"
    if not cfg_path.exists():
        return {}
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def build_local_engine(
    state_dir: str | Path | None = None,
    *,
    vcs: VCSProvider | None = None,
    agent: AgentRunner | None = None,
    verifier: Verifier | None = None,
    clock: Clock | None = None,
) -> tuple[PlanFerryEngine, Path, str]:
    """Build a PlanFerryEngine backed by local SQLite WAL and LocalObjectStore."""
    resolved = resolve_state_dir(state_dir)
    resolved.mkdir(parents=True, exist_ok=True)
    token = ensure_daemon_token(resolved)
    repo = SQLiteRepository(resolved / "planferry.db")
    store = LocalObjectStore(resolved / "objects")
    engine = PlanFerryEngine(
        repo=repo,
        object_store=store,
        vcs=vcs or SimVCSProvider(),
        agent=agent or SimAgent(),
        verifier=verifier or SimVerifier(),
        clock=clock,
    )
    return engine, resolved, token
