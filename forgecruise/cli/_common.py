"""Shared CLI options, output helpers, workspace resolvers, and lock/owner utilities."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import (
    Callable,
    Iterator,
)
from contextlib import contextmanager
from pathlib import Path
from typing import (
    Annotated,
    Any,
)

import typer
from rich.console import Console
from rich.markup import escape as rich_escape

from forgecruise._safe_files import read_json_nofollow
from forgecruise.config import (
    ENV_OWNER,
    ConfigError,
    RunnerKind,
    WorkspaceContext,
    find_workspace_root,
    load_local_overrides,
    load_workspace_config,
    read_default_workspace_hint,
    resolve_workspace,
    workspace_config_path,
)
from forgecruise.engine._helpers import resolve_stage_runner_config
from forgecruise.factory import build_runner
from forgecruise.harness.lessons import FilesystemLessonStore
from forgecruise.models import (
    ControlIntent,
    ControlIntentKind,
    ControlIntentStatus,
    ReasoningEffort,
    SpecContract,
)
from forgecruise.ports import AgentRunner
from forgecruise.projections import redact_text
from forgecruise.scheduler import (
    OrchestratorLockError,
    ProcessFileLock,
)
from forgecruise.specs import FilesystemSpecStore
from forgecruise.store import RuntimeStore

PANEL_SPEC_QUALITY = "Spec & Quality Workflow (L1–L2)"

PANEL_MULTI_TEAM = "Multi-Project & Team (L3–L4)"

console = Console()

err_console = Console(stderr=True)

_DAEMON_LOCK_MODES: frozenset[str] = frozenset({"daemon", "workspace_daemon"})

RepoPathOpt = Annotated[
    Path | None,
    typer.Option("--path", help="Target repository or multi-project workspace directory."),
]

ProjectOpt = Annotated[
    str | None,
    typer.Option("--project", "-p", help="Project ID inside a multi-project workspace."),
]

TargetRepoOpt = Annotated[
    Path | None,
    typer.Option("--repo", help="Override target Git repository path for this invocation."),
]

JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Emit deterministic machine-readable JSON output."),
]


def _emit_json(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _fail(message: str, *, json_mode: bool, exit_code: int = 1) -> None:
    clean = redact_text(message)
    if json_mode:
        _emit_json({"ok": False, "error": clean, "exit_code": exit_code})
    else:
        err_console.print(f"[bold red]Error:[/bold red] {rich_escape(clean)}")
    raise typer.Exit(code=exit_code)


def _resolve_workspace_root_for_hub(path: Path | None, *, json_mode: bool) -> Path:
    explicit = path is not None
    start = (path or Path(".")).expanduser().resolve()
    ws_root = find_workspace_root(start)
    if ws_root is None and not explicit:
        hint = read_default_workspace_hint()
        if hint is not None and workspace_config_path(hint).is_file():
            ws_root = hint
    if ws_root is None:
        _fail(
            f"No multi-project workspace found at {start}. Run `forgecruise workspace init` first.",
            json_mode=json_mode,
            exit_code=2,
        )
        raise AssertionError("unreachable")
    return ws_root


def _load_workspace(
    repo_path: Path | None,
    *,
    project: str | None = None,
    repo_override: Path | None = None,
    json_mode: bool,
) -> tuple[WorkspaceContext, FilesystemSpecStore, FilesystemLessonStore]:
    try:
        ctx = resolve_workspace(
            repo_path or Path("."),
            project=project,
            repo_override=repo_override,
            explicit_path=(repo_path is not None),
        )
    except ConfigError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=2)
        raise AssertionError("unreachable") from exc

    spec_store = FilesystemSpecStore(ctx.specs_root, repo_root=ctx.control_root)

    def research_managed_ids() -> set[str]:
        with RuntimeStore.for_inspection(ctx.runtime_db) as store:
            return store.list_research_managed_spec_ids(
                project_id=ctx.project_id or ctx.config.project_name
            )

    spec_store.research_managed_ids = research_managed_ids
    lesson_store = FilesystemLessonStore(ctx.lessons_dir, tx_dir=ctx.state_dir)
    return ctx, spec_store, lesson_store


@contextmanager
def _resource_lock(
    lock_path: Path,
    *,
    mode: str,
    scope: str,
    json_mode: bool,
) -> Iterator[ProcessFileLock]:
    """Acquire a resource-scoped single-writer OS flock, translating contention cleanly."""
    try:
        with ProcessFileLock(lock_path, mode=mode, scope=scope) as lock:
            yield lock
    except OrchestratorLockError as exc:
        _fail(str(exc), json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc
    except OSError as exc:
        _fail(f"Failed acquiring lock {lock_path}: {exc}", json_mode=json_mode, exit_code=1)
        raise AssertionError("unreachable") from exc


def _read_lock_holder_mode(lock_path: Path) -> str | None:
    """Inspect the JSON `mode` field written by the current lock holder, or None."""
    parsed, _exists, _err = read_json_nofollow(lock_path)
    if isinstance(parsed, dict) and isinstance(parsed.get("mode"), str):
        return parsed["mode"].strip().lower() or None
    return None


def _poll_intent_until_settled(
    store: RuntimeStore, intent: ControlIntent, wait_sec: float
) -> tuple[ControlIntent, bool]:
    if wait_sec <= 0:
        return intent, True
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        current = store.get_intent(intent.id)
        if current is not None and current.status != ControlIntentStatus.PENDING:
            return current, False
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    final = store.get_intent(intent.id) or intent
    return final, final.status == ControlIntentStatus.PENDING


def _enqueue_and_maybe_wait_intent(
    ctx: WorkspaceContext,
    *,
    kind: ControlIntentKind,
    spec_id: str,
    payload: dict[str, Any] | None = None,
    wait_sec: float = 0.0,
    json_mode: bool,
) -> tuple[ControlIntent, bool]:
    """Persist a `ControlIntent` for a live daemon and optionally poll up to `wait_sec`."""
    with (
        _resource_lock(
            ctx.state_dir / "intents.lock", mode="control", scope="intents", json_mode=json_mode
        ),
        RuntimeStore(ctx.runtime_db) as store,
    ):
        intent = store.enqueue_intent(
            kind=kind,
            spec_id=spec_id,
            project_id=ctx.project_id or ctx.config.project_name,
            payload=payload,
        )
    if wait_sec <= 0:
        return intent, intent.status == ControlIntentStatus.PENDING
    with RuntimeStore(ctx.runtime_db, read_only=True) as reader:
        return _poll_intent_until_settled(reader, intent, wait_sec)


def _require_daemon_lock_holder(
    lock_path: Path, lock: ProcessFileLock, *, action_label: str, scope: str, json_mode: bool
) -> bool:
    if _read_lock_holder_mode(lock_path) in _DAEMON_LOCK_MODES:
        return True
    detail = f" ({lock.holder_details})" if lock.holder_details else ""
    _fail(
        f"Cannot {action_label}: {scope} is currently busy with a "
        f"non-daemon command{detail}. Wait for it to finish and retry.",
        json_mode=json_mode,
        exit_code=1,
    )
    return False


def _git_config_user_name(search_dirs: list[Path]) -> str | None:
    """Read `git config --get user.name` without running Git hooks."""
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    cwd: Path | None = None
    for candidate in search_dirs:
        if candidate.is_dir():
            cwd = candidate
            break
    proc = subprocess.run(
        [git_bin, "-c", "core.hooksPath=/dev/null", "config", "--get", "user.name"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _resolve_current_owner(ctx: WorkspaceContext) -> str | None:
    """Resolve current engineer handle from `FORGECRUISE_OWNER`, config, or `git user.name`."""
    env_owner = os.environ.get(ENV_OWNER, "").strip()
    if env_owner:
        return env_owner
    if ctx.config.owner_filter:
        return ctx.config.owner_filter
    return _git_config_user_name([ctx.target_repo, ctx.workspace_root, Path.cwd()])


def _build_optional_skeptic_runner(
    cfg: Any,
    *,
    eff_kind: RunnerKind,
    eff_model: str | None,
    eff_effort: ReasoningEffort | None,
    spec: SpecContract | None = None,
    runner_override: RunnerKind | None = None,
    sandbox: Any | None = None,
    check_explicit_override_only: bool = False,
    runner_builder: Callable[..., AgentRunner] = build_runner,
) -> AgentRunner | None:
    rp = cfg.review_policy
    ver_kind, ver_model, ver_effort, _ = resolve_stage_runner_config(
        cfg,
        "skeptic_verifier",
        spec=spec,
        execution_stage="dispatch",
        runner_override=runner_override,
    )
    if ver_kind == RunnerKind.ORCA:
        raise ConfigError(
            "`orca` cannot be used as `skeptic_verifier_runner`; configure a headless "
            "runner (antigravity, codex, mock)."
        )
    if check_explicit_override_only:
        needs_distinct = (
            rp.skeptic_verifier_runner is not None
            or ver_kind != eff_kind
            or (rp.skeptic_verifier_model is not None and ver_model != eff_model)
            or (rp.skeptic_verifier_effort is not None and ver_effort != eff_effort)
        )
    else:
        needs_distinct = (
            rp.skeptic_verifier_runner is not None
            or ver_kind != eff_kind
            or ver_model != eff_model
            or ver_effort != eff_effort
        )
    if not needs_distinct:
        return None
    extra_kwargs: dict[str, Any] = {
        "review_timeout_sec": cfg.review_timeout_sec,
        "agent_idle_timeout_sec": cfg.agent_idle_timeout_sec,
    }
    if sandbox is not None:
        extra_kwargs.update(
            coding_timeout_sec=cfg.coding_timeout_sec, orca_config=cfg.orca, sandbox=sandbox
        )
    return runner_builder(ver_kind, model=ver_model, effort=ver_effort, **extra_kwargs)


def _resolve_owner_option(
    ctx: WorkspaceContext,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            resolved = _resolve_current_owner(ctx)
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return ctx.config.owner_filter


def _resolve_workspace_owner_option(
    ws_root: Path,
    owner: str | None,
    *,
    json_mode: bool,
) -> str | None:
    if owner is not None and owner.strip():
        raw_owner = owner.strip()
        if raw_owner.lower() == "me":
            env_owner = os.environ.get(ENV_OWNER, "").strip()
            if env_owner:
                return env_owner
            try:
                ws_cfg = load_workspace_config(ws_root)
                local_cfg = load_local_overrides(ws_root)
            except ConfigError as exc:
                _fail(str(exc), json_mode=json_mode, exit_code=2)
                raise AssertionError("unreachable") from exc
            configured = local_cfg.owner_filter or ws_cfg.owner_filter
            if configured:
                return configured
            resolved = _git_config_user_name([ws_root, Path.cwd()])
            if not resolved:
                _fail(
                    f"Cannot resolve `--owner me`: set `{ENV_OWNER}` or `git config user.name`.",
                    json_mode=json_mode,
                    exit_code=1,
                )
                raise AssertionError("unreachable")
            return resolved
        return raw_owner
    return None
