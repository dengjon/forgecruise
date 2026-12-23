"""Thin facade creating strictly read-only ForgeCruise FastAPI console applications."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI

from forgecruise import __version__
from forgecruise.api.demo import create_demo_workspace
from forgecruise.api.routes import HealthResponse, mount_static_spa, register_read_only_routes
from forgecruise.api.workspace_loader import MultiProjectProvider, SingleProjectProvider
from forgecruise.config import (
    ConfigError,
    WorkspaceContext,
    WorkspaceMode,
    find_workspace_root,
    load_workspace_config,
    resolve_workspace,
)
from forgecruise.store import RuntimeStore

_APP_TITLE = "ForgeCruise Engineering Console API"
_APP_DESCRIPTION = "Read-only telemetry, Spec board, Run timeline, Harness advisor, and SSE."


def create_workspace_app(
    workspace_root: Path,
    *,
    stores: Mapping[str, RuntimeStore] | None = None,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    """Create a workspace-level strictly read-only FastAPI app across all registered projects."""
    ws_root = workspace_root.expanduser().resolve()
    load_workspace_config(ws_root)
    provider = MultiProjectProvider(ws_root, stores=stores)

    app = FastAPI(title=_APP_TITLE, version=__version__, description=_APP_DESCRIPTION)
    app.state.workspace_root = ws_root
    app.state.workspace_mode = WorkspaceMode.MULTI_PROJECT.value
    register_read_only_routes(app, provider)
    mount_static_spa(app, web_dist_dir)
    return app


def create_app(
    repo_root: Path | WorkspaceContext,
    *,
    store: RuntimeStore | None = None,
    web_dist_dir: Path | None = None,
) -> FastAPI:
    """Create the strictly read-only ForgeCruise FastAPI application."""
    if isinstance(repo_root, WorkspaceContext):
        ctx = repo_root
    else:
        try:
            ctx = resolve_workspace(repo_root, explicit_path=True)
        except ConfigError:
            ws_root = find_workspace_root(repo_root)
            if ws_root is not None and store is None:
                return create_workspace_app(ws_root, web_dist_dir=web_dist_dir)
            raise

    owns_store = store is None
    runtime = store if store is not None else RuntimeStore(ctx.runtime_db)
    provider = SingleProjectProvider(ctx, runtime)

    app = FastAPI(title=_APP_TITLE, version=__version__, description=_APP_DESCRIPTION)
    app.state.repo_root = ctx.target_repo
    app.state.workspace_context = ctx
    app.state.runtime_store = runtime
    app.state.owns_store = owns_store
    register_read_only_routes(app, provider)
    mount_static_spa(app, web_dist_dir)
    return app


__all__ = [
    "HealthResponse",
    "create_app",
    "create_demo_workspace",
    "create_workspace_app",
]
