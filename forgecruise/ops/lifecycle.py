"""Fenced quiesce-backup-upgrade-verify-restart controller with LKG rollback and quarantine."""

from __future__ import annotations

import errno
import json
import math
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from forgecruise.config import WorkspaceContext, WorkspaceMode, state_dir_path
from forgecruise.hosts._common import GitHostError, validate_commit_sha
from forgecruise.models import utc_now_iso, validate_git_branch_name
from forgecruise.ops.harness_brief import EngineDriftStatus, RestartScope, ServeMode
from forgecruise.projections import redact_text
from forgecruise.runners._protocol import RUNNER_PROXY_ENV_KEYS
from forgecruise.scheduler import (
    OrchestratorLockError,
    ProcessFileLock,
    _read_json_nofollow,
    atomic_write_json_checked,
    inspect_daemon_status,
)
from forgecruise.store import backup_runtime_db
from forgecruise.workspace import build_sanitized_env, run_subprocess_bounded

MAX_RESTART_HISTORY = 50
MAX_QUARANTINED_COMMITS = 50
MAX_DIAGNOSTIC_CHARS = 512
MAX_STATE_JSON_BYTES = 60 * 1024  # Safely below legacy 64 KiB single-read cap
DEFAULT_DRAIN_TIMEOUT_SEC = 600.0
DEFAULT_HEALTH_TIMEOUT_SEC = 5.0
DEFAULT_VERIFY_PROBES = 3
DEFAULT_VERIFY_INTERVAL_SEC = 1.0
MIN_DAEMON_INTERVAL_SEC = 0.2

_PIP_SYNC_EXTRA_ENV_KEYS: frozenset[str] = RUNNER_PROXY_ENV_KEYS | frozenset(
    {
        "PIP_CACHE_DIR",
        "PIP_EXTRA_INDEX_URL",
        "PIP_FIND_LINKS",
        "PIP_INDEX_URL",
        "PIP_NO_INDEX",
        "PIP_TRUSTED_HOST",
    }
)


class DaemonReleaseState(BaseModel):
    """Independently tracked release state for the managed ForgeCruise daemon."""

    model_config = ConfigDict(extra="forbid")

    commit: str | None = None
    lkg_commit: str | None = None
    pid: int | None = None
    daemon_nonce: str | None = None
    python_executable: str | None = None
    updated_at: str | None = None


class ServeReleaseState(BaseModel):
    """Independently tracked release state for the controller-owned `serve` process."""

    model_config = ConfigDict(extra="forbid")

    commit: str | None = None
    lkg_commit: str | None = None
    pid: int | None = None
    event_epoch: str | None = None
    python_executable: str | None = None
    updated_at: str | None = None


class QuarantinedCommit(BaseModel):
    """Record of an engine commit SHA quarantined after a failed upgrade or rollback."""

    model_config = ConfigDict(extra="forbid")

    sha: str
    reason: str
    quarantined_at: str = Field(default_factory=utc_now_iso)


class RestartHistoryEntry(BaseModel):
    """Auditable restart/upgrade history entry persisted in `self_evolve/state.json`."""

    model_config = ConfigDict(extra="forbid")

    timestamp: str = Field(default_factory=utc_now_iso)
    scope: RestartScope
    from_commit: str | None = None
    to_commit: str | None = None
    outcome: Literal["succeeded", "rolled_back", "aborted", "escalated", "skipped", "dry_run"]
    detail: str = ""


class ProjectEvaluationState(BaseModel):
    """Per-project Harness evaluation cooldown and merged-run watermark state."""

    model_config = ConfigDict(extra="forbid")

    last_evaluated_run_id: str | None = None
    last_evaluated_at: str | None = None
    last_merged_count: int = Field(default=0, ge=0)


class SelfEvolveState(BaseModel):
    """Symlink-safe controller state under `.forgecruise/state/self_evolve/state.json`."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    daemon_release: DaemonReleaseState = Field(default_factory=DaemonReleaseState)
    serve_release: ServeReleaseState = Field(default_factory=ServeReleaseState)
    quarantined_commits: dict[str, QuarantinedCommit] = Field(default_factory=dict)
    auto_upgrade_halted: bool = False
    auto_upgrade_halt_reason: str | None = None
    last_evaluated_run_id: str | None = None
    last_evaluated_at: str | None = None
    last_merged_count: int = Field(default=0, ge=0)
    project_evaluations: dict[str, ProjectEvaluationState] = Field(default_factory=dict)
    restart_history: list[RestartHistoryEntry] = Field(default_factory=list)


class DrainResult(BaseModel):
    """Outcome of invoking `FEAT-055` graceful daemon drain."""

    model_config = ConfigDict(extra="forbid")

    drained: bool
    timed_out: bool = False
    already_stopped: bool = False
    detail: str = ""


class StartedProcess(BaseModel):
    """Metadata returned when starting a managed daemon or `serve` process."""

    model_config = ConfigDict(extra="forbid")

    pid: int | None = None
    detail: str = ""


class HealthProbeResult(BaseModel):
    """Combined `/api/health` and `/api/projects` verification result."""

    model_config = ConfigDict(extra="forbid")

    healthy: bool
    status: str = ""
    event_epoch: str | None = None
    projects_ok: bool = False
    detail: str = ""


class SmokeCheckResult(BaseModel):
    """Result of a pre-start smoke check or pre-dispatch precheck."""

    model_config = ConfigDict(extra="forbid")

    passed: bool
    detail: str = ""


class ProjectDbBackup(BaseModel):
    """Pre-upgrade WAL-safe backup and `(run_count, latest_run_id)` watermark for one project."""

    model_config = ConfigDict(extra="forbid")

    project_id: str
    db_path: str
    backup_path: str
    lkg_commit: str
    run_count: int = Field(ge=0)
    latest_run_id: str | None = None


class UpgradeResult(BaseModel):
    """Structured outcome returned by `SelfHostUpgradeController.apply_upgrade`."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["succeeded", "rolled_back", "aborted", "escalated", "skipped", "dry_run"]
    scope: RestartScope
    from_commit: str | None = None
    target_commit: str | None = None
    reason: str = ""
    quarantined: bool = False
    db_rewound: bool = False
    escalated: bool = False
    backups: list[ProjectDbBackup] = Field(default_factory=list)


class CommandOutcome(BaseModel):
    """Result of an argv-list command execution (never `shell=True`)."""

    model_config = ConfigDict(extra="forbid")

    returncode: int
    stdout: str = ""
    stderr: str = ""


ProcessRole = Literal["daemon", "serve"]
CommandRunnerFn = Callable[[list[str], Path | None, float | None], CommandOutcome]
DrainFn = Callable[[float], DrainResult]
StartProcessFn = Callable[[], StartedProcess]
StopProcessFn = Callable[[int | None], None]
HealthProbeFn = Callable[[str], HealthProbeResult]
InspectDaemonFn = Callable[[], dict[str, Any]]
SmokeCheckFn = Callable[[Path], SmokeCheckResult]
PrecheckFn = Callable[[], SmokeCheckResult]
BuildHookFn = Callable[[Path, Path], None]
RestoreArtifactFn = Callable[[Path, Path], None]
SleepFn = Callable[[float], None]
PidOwnershipFn = Callable[[int, ProcessRole], bool]
PortOccupiedFn = Callable[[str, int], bool]


def _bound_diagnostic_text(raw: str, *, max_chars: int = MAX_DIAGNOSTIC_CHARS) -> str:
    """Redact secrets first, then bound diagnostic text to `max_chars` characters."""
    cleaned = redact_text(raw).strip()
    if max_chars <= 0:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    suffix = "... [truncated]"
    if max_chars <= len(suffix):
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - len(suffix)].rstrip()}{suffix}"


def _compose_diagnostic_reason(primary: str, secondary: str) -> str:
    """Combine two diagnostic messages so neither crowds out the other under length caps."""
    half = max(32, (MAX_DIAGNOSTIC_CHARS - 2) // 2)
    left = _bound_diagnostic_text(primary, max_chars=half)
    right = _bound_diagnostic_text(secondary, max_chars=MAX_DIAGNOSTIC_CHARS - len(left) - 2)
    if left and right:
        return f"{left}; {right}"
    return left or right


def _serialized_state_size_bytes(payload: dict[str, Any]) -> int:
    return len(
        (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    )


def _compact_state_for_persistence(state: SelfEvolveState) -> dict[str, Any]:
    """Bound persisted diagnostic fields, collections, and total UTF-8 JSON byte size."""
    bounded_history = [
        entry.model_copy(
            update={"detail": _bound_diagnostic_text(entry.detail, max_chars=MAX_DIAGNOSTIC_CHARS)}
        )
        for entry in state.restart_history[-MAX_RESTART_HISTORY:]
    ]

    q_items = list(state.quarantined_commits.items())
    if len(q_items) > MAX_QUARANTINED_COMMITS:
        indexed = sorted(
            enumerate(q_items),
            key=lambda pair: (pair[1][1].quarantined_at, pair[0]),
        )
        q_items = [item for _idx, item in indexed[-MAX_QUARANTINED_COMMITS:]]
    bounded_quarantined = {
        sha: record.model_copy(
            update={
                "reason": _bound_diagnostic_text(record.reason, max_chars=MAX_DIAGNOSTIC_CHARS)
                or "Upgrade verification failed"
            }
        )
        for sha, record in q_items
    }

    bounded_halt_reason = (
        _bound_diagnostic_text(state.auto_upgrade_halt_reason, max_chars=MAX_DIAGNOSTIC_CHARS)
        if state.auto_upgrade_halt_reason is not None
        else None
    )

    compacted = state.model_copy(
        update={
            "restart_history": bounded_history,
            "quarantined_commits": bounded_quarantined,
            "auto_upgrade_halt_reason": bounded_halt_reason,
        }
    )
    payload = compacted.model_dump(mode="json")
    if _serialized_state_size_bytes(payload) <= MAX_STATE_JSON_BYTES:
        return payload

    # Stage 1: Drop oldest audit history entries first while preserving quarantine records.
    history = list(bounded_history)
    while history and _serialized_state_size_bytes(payload) > MAX_STATE_JSON_BYTES:
        history.pop(0)
        compacted = compacted.model_copy(update={"restart_history": history})
        payload = compacted.model_dump(mode="json")
    if _serialized_state_size_bytes(payload) <= MAX_STATE_JSON_BYTES:
        return payload

    # Stage 2: Tighten diagnostic strings before ever dropping quarantine entries.
    for tight_cap in (160, 80, 32):
        tight_q = {
            sha: record.model_copy(
                update={
                    "reason": _bound_diagnostic_text(record.reason, max_chars=tight_cap)
                    or "quarantined"
                }
            )
            for sha, record in compacted.quarantined_commits.items()
        }
        tight_halt = (
            _bound_diagnostic_text(compacted.auto_upgrade_halt_reason, max_chars=tight_cap)
            if compacted.auto_upgrade_halt_reason is not None
            else None
        )
        compacted = compacted.model_copy(
            update={
                "quarantined_commits": tight_q,
                "auto_upgrade_halt_reason": tight_halt,
            }
        )
        payload = compacted.model_dump(mode="json")
        if _serialized_state_size_bytes(payload) <= MAX_STATE_JSON_BYTES:
            return payload

    # Stage 3: Last-resort eviction of oldest quarantine entries, always keeping the newest.
    if len(compacted.quarantined_commits) > 1:
        ordered_q = sorted(
            enumerate(compacted.quarantined_commits.items()),
            key=lambda pair: (pair[1][1].quarantined_at, pair[0]),
        )
        remaining_q = [item for _idx, item in ordered_q]
        while len(remaining_q) > 1 and _serialized_state_size_bytes(payload) > MAX_STATE_JSON_BYTES:
            remaining_q.pop(0)
            compacted = compacted.model_copy(update={"quarantined_commits": dict(remaining_q)})
            payload = compacted.model_dump(mode="json")

    return payload


def load_self_evolve_state(state_path: Path) -> SelfEvolveState:
    """Load `self_evolve/state.json` safely without following symlinks."""
    data, exists, err = _read_json_nofollow(state_path)
    if not exists:
        return SelfEvolveState()
    if err is not None or data is None:
        raise ValueError(
            f"Cannot read self-evolve state file {state_path}: {redact_text(err or 'empty')}"
        )
    return SelfEvolveState.model_validate(data)


def save_self_evolve_state(
    state_path: Path,
    state: SelfEvolveState,
    *,
    state_dir: Path | None = None,
) -> None:
    """Atomically persist `SelfEvolveState` with symlink and directory-escape checks."""
    payload = _compact_state_for_persistence(state)
    resolved_state_dir = state_dir if state_dir is not None else state_path.parent
    atomic_write_json_checked(state_path, payload, state_dir=resolved_state_dir)


def clear_quarantine(
    state_path: Path,
    sha: str,
    *,
    state_dir: Path | None = None,
) -> bool:
    """Remove `sha` from `quarantined_commits` (and clear halt flag if appropriate)."""
    try:
        clean_sha = validate_commit_sha(sha)
    except GitHostError as exc:
        raise ValueError(str(exc)) from exc
    state = load_self_evolve_state(state_path)
    removed = False
    matching_keys = [
        k for k in state.quarantined_commits if k == clean_sha or k.startswith(clean_sha)
    ]
    for key in matching_keys:
        state.quarantined_commits.pop(key, None)
        removed = True
    if removed and state.auto_upgrade_halted and not state.quarantined_commits:
        state.auto_upgrade_halted = False
        state.auto_upgrade_halt_reason = None
    if removed:
        save_self_evolve_state(state_path, state, state_dir=state_dir)
    return removed


class WriterFence:
    """Deadlock-free lock fence across scheduler, orchestrator, spec, and lesson locks."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        project_contexts: Sequence[WorkspaceContext],
        all_projects: bool = False,
        mode: str = "self_evolve_fence",
    ) -> None:
        ordered_paths: list[tuple[str, Path]] = []
        seen: set[Path] = set()

        def _add(scope: str, path: Path) -> None:
            resolved = path.expanduser()
            if resolved not in seen:
                seen.add(resolved)
                ordered_paths.append((scope, resolved))

        if all_projects or any(c.mode == WorkspaceMode.MULTI_PROJECT for c in project_contexts):
            _add("workspace:scheduler", state_dir_path(workspace_root) / "scheduler.lock")

        sorted_contexts = sorted(
            project_contexts,
            key=lambda c: (c.project_id or c.config.project_name, str(c.state_dir)),
        )
        for ctx in sorted_contexts:
            label = ctx.project_id or ctx.config.project_name
            _add(f"project:{label}:orchestrator", ctx.state_dir / "orchestrator.lock")
        for ctx in sorted_contexts:
            label = ctx.project_id or ctx.config.project_name
            _add(f"project:{label}:specs", ctx.state_dir / "specs.lock")
        for ctx in sorted_contexts:
            label = ctx.project_id or ctx.config.project_name
            _add(f"project:{label}:lessons", ctx.state_dir / "lessons.lock")

        self._locks = [
            ProcessFileLock(path, mode=mode, skip_if_locked=False, scope=scope)
            for scope, path in ordered_paths
        ]
        self._acquired: list[ProcessFileLock] = []

    @property
    def active(self) -> bool:
        return bool(self._acquired) and len(self._acquired) == len(self._locks)

    def acquire(self) -> WriterFence:
        if self.active:
            return self
        acquired: list[ProcessFileLock] = []
        try:
            for lock in self._locks:
                lock.acquire()
                acquired.append(lock)
        except BaseException:
            for prev in reversed(acquired):
                prev.release()
            self._acquired = []
            raise
        self._acquired = acquired
        return self

    def release(self) -> None:
        acquired = list(self._acquired)
        self._acquired = []
        for lock in reversed(acquired):
            lock.release()

    def __enter__(self) -> WriterFence:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _default_run_cmd(
    argv: list[str],
    cwd: Path | None,
    timeout_sec: float | None,
) -> CommandOutcome:
    env = build_sanitized_env()
    bounded = run_subprocess_bounded(
        argv,
        cwd=cwd,
        env=env,
        timeout_sec=timeout_sec if timeout_sec is not None else 60.0,
    )
    return CommandOutcome(
        returncode=bounded.returncode,
        stdout=bounded.stdout,
        stderr=bounded.stderr,
    )


def _read_db_watermark_readonly(db_path: Path) -> tuple[int, str | None] | None:
    """Read `(run_count, latest_run_id)` strictly in `mode=ro`; return None if unreadable."""
    if not db_path.is_file() or db_path.is_symlink():
        return None
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.expanduser().resolve(strict=True).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.execute("PRAGMA query_only=ON;")
        count_row = conn.execute("SELECT COUNT(*) FROM runs;").fetchone()
        run_count = int(count_row[0]) if count_row is not None else 0
        latest_row = conn.execute(
            "SELECT id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1;"
        ).fetchone()
        latest_id = str(latest_row[0]) if latest_row is not None and latest_row[0] else None
        return run_count, latest_id
    except (sqlite3.Error, OSError, ValueError):
        return None
    finally:
        if conn is not None:
            with suppress(Exception):
                conn.close()


def _verify_sqlite_integrity_readonly(db_path: Path) -> bool:
    """Confirm `PRAGMA integrity_check == 'ok'` strictly via a `mode=ro` connection."""
    if not db_path.is_file() or db_path.is_symlink():
        return False
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.expanduser().resolve(strict=True).as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only=ON;")
        rows = conn.execute("PRAGMA integrity_check;").fetchall()
        return len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok"
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn is not None:
            with suppress(Exception):
                conn.close()


def restore_runtime_db_from_backup(backup_path: Path, target_db: Path) -> None:
    """Verify backup integrity, remove stale `-wal`/`-shm` sidecars, and atomically replace DB."""
    src = Path(backup_path).expanduser()
    dst = Path(target_db).expanduser()

    if src.is_symlink() or not src.is_file():
        raise ValueError(f"Backup file is missing or unsafe: {src}")
    if dst.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink runtime DB: {dst}")
    if dst.exists() and not stat.S_ISREG(os.lstat(dst).st_mode):
        raise ValueError(f"Target runtime DB is not a regular file: {dst}")
    if not _verify_sqlite_integrity_readonly(src):
        raise sqlite3.DatabaseError(f"Backup PRAGMA integrity_check failed for {src}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dst.name}.",
        suffix=".restore.tmp",
        dir=str(dst.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        with open(tmp_path, "rb") as fh:
            os.fsync(fh.fileno())

        # Remove stale WAL/SHM sidecars strictly under writer fence before atomic replace.
        for sidecar in (Path(f"{dst}-wal"), Path(f"{dst}-shm")):
            if sidecar.is_symlink():
                raise ValueError(f"Refusing to unlink symlink sidecar: {sidecar}")
            sidecar.unlink(missing_ok=True)

        if dst.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink runtime DB: {dst}")
        os.replace(tmp_path, dst)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _default_probe_health(
    serve_url: str, *, timeout_sec: float = DEFAULT_HEALTH_TIMEOUT_SEC
) -> HealthProbeResult:
    """Probe `GET /api/health` and `GET /api/projects` over HTTP."""
    base = serve_url.rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=timeout_sec) as resp:
            if resp.status != 200:
                return HealthProbeResult(
                    healthy=False,
                    detail=f"/api/health returned HTTP {resp.status}",
                )
            health_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        return HealthProbeResult(healthy=False, detail=redact_text(f"/api/health failed: {exc}"))

    if not isinstance(health_data, dict):
        return HealthProbeResult(healthy=False, detail="/api/health payload is not a JSON object")

    status = str(health_data.get("status") or "").strip().lower()
    raw_epoch = health_data.get("event_epoch")
    event_epoch = (
        str(raw_epoch).strip() if isinstance(raw_epoch, str) and raw_epoch.strip() else None
    )
    if status != "ok":
        return HealthProbeResult(
            healthy=False,
            status=status,
            event_epoch=event_epoch,
            detail=f"/api/health status={status!r}",
        )

    try:
        with urllib.request.urlopen(f"{base}/api/projects", timeout=timeout_sec) as resp:
            if resp.status != 200:
                return HealthProbeResult(
                    healthy=False,
                    status=status,
                    event_epoch=event_epoch,
                    detail=f"/api/projects returned HTTP {resp.status}",
                )
            projects_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        return HealthProbeResult(
            healthy=False,
            status=status,
            event_epoch=event_epoch,
            detail=redact_text(f"/api/projects failed: {exc}"),
        )

    if not isinstance(projects_data, list):
        return HealthProbeResult(
            healthy=False,
            status=status,
            event_epoch=event_epoch,
            detail="/api/projects payload is not a JSON array",
        )

    bad_projects: list[str] = []
    for item in projects_data:
        if not isinstance(item, dict):
            bad_projects.append("invalid_entry")
            continue
        rstat = str(item.get("runtime_status") or "").strip().lower()
        if rstat != "ok":
            pid = str(item.get("project_id") or "unknown")
            bad_projects.append(f"{pid}:{rstat}")
    if bad_projects:
        return HealthProbeResult(
            healthy=False,
            status=status,
            event_epoch=event_epoch,
            projects_ok=False,
            detail=f"Unhealthy projects: {', '.join(bad_projects)}",
        )

    return HealthProbeResult(
        healthy=True,
        status=status,
        event_epoch=event_epoch,
        projects_ok=True,
        detail="ok",
    )


def _terminate_pid(pid: int | None, *, grace_sec: float = 5.0) -> None:
    if pid is None or pid <= 0:
        return
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.1)
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def _read_process_argv(pid: int) -> list[str] | None:
    """Return live argv tokens for `pid`, or `None` if dead, zombie, or unreadable."""
    if pid <= 0:
        return None

    proc_dir = Path(f"/proc/{pid}")
    if proc_dir.is_dir():
        try:
            status_text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
            for line in status_text.splitlines():
                if line.startswith("State:"):
                    state_code = line.split(":", 1)[1].strip()[:1]
                    if state_code in {"Z", "X", "x"}:
                        return None
                    break
            raw_cmdline = (proc_dir / "cmdline").read_bytes()
        except OSError:
            return None
        if not raw_cmdline:
            return None
        tokens = [part.decode("utf-8", errors="replace") for part in raw_cmdline.split(b"\x00")]
        return [tok for tok in tokens if tok]

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return None

    ps_bin = shutil.which("ps")
    if not ps_bin:
        return None
    try:
        proc = subprocess.run(
            [ps_bin, "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return shlex.split(proc.stdout.strip())
    except ValueError:
        return proc.stdout.strip().split()


def _is_forgecruise_process_argv(
    argv: Sequence[str],
    *,
    role: ProcessRole,
    workspace_root: Path,
) -> bool:
    """Verify `argv` matches an expected ForgeCruise `daemon` or `serve` command."""
    if not argv:
        return False
    is_fc = any(tok == "forgecruise.cli.main" or Path(tok).name == "forgecruise" for tok in argv)
    if not is_fc:
        return False

    if role == "serve":
        if "serve" not in argv:
            return False
    else:
        if "run" not in argv or "daemon" not in argv:
            return False

    for idx, tok in enumerate(argv):
        path_val: str | None = None
        if tok == "--path" and idx + 1 < len(argv):
            path_val = argv[idx + 1]
        elif tok.startswith("--path="):
            path_val = tok.split("=", 1)[1]
        if path_val is not None:
            with suppress(OSError):
                if Path(path_val).expanduser().resolve() != workspace_root:
                    return False
    return True


def _default_is_port_occupied(host: str, port: int) -> bool:
    """Return True when `(host, port)` is already bound or accepting TCP connections."""
    clean_host = (host or "127.0.0.1").strip() or "127.0.0.1"
    connect_host = (
        "127.0.0.1"
        if clean_host in {"0.0.0.0", "*"}
        else ("::1" if clean_host == "::" else clean_host)
    )
    with suppress(OSError), socket.create_connection((connect_host, port), timeout=0.5):
        return True

    bind_host = "0.0.0.0" if clean_host == "*" else clean_host
    try:
        infos = socket.getaddrinfo(bind_host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False

    for family, socktype, proto, _canon, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.bind(sockaddr)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return True
        finally:
            sock.close()
    return False


def _open_trusted_log_fd(state_dir: Path, filename: str) -> int:
    """Open `<state_dir>/logs/<filename>` symlink-safely via `O_NOFOLLOW` relative to dir FD."""
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise ValueError(f"Invalid log filename: {filename!r}")
    if state_dir.is_symlink():
        raise ValueError(f"Refusing to use symlink self-evolve state directory: {state_dir}")
    state_dir.mkdir(parents=True, exist_ok=True)

    logs_dir = state_dir / "logs"
    if os.path.lexists(logs_dir):
        if logs_dir.is_symlink():
            raise ValueError(f"Refusing to follow symlink log directory: {logs_dir}")
    else:
        try:
            os.mkdir(logs_dir, 0o700)
        except FileExistsError:
            if logs_dir.is_symlink():
                raise ValueError(f"Refusing to follow symlink log directory: {logs_dir}") from None

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        dir_fd = os.open(logs_dir, dir_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing to follow symlink log directory: {logs_dir}") from exc
        raise

    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode):
            raise ValueError(f"Log directory path is not a directory: {logs_dir}")

        file_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            log_fd = os.open(filename, file_flags, 0o600, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(
                    f"Refusing to follow symlink log file: {logs_dir / filename}"
                ) from exc
            raise

        try:
            file_st = os.fstat(log_fd)
            if not stat.S_ISREG(file_st.st_mode):
                raise ValueError(f"Log file target is not a regular file: {logs_dir / filename}")
            return log_fd
        except BaseException:
            os.close(log_fd)
            raise
    finally:
        os.close(dir_fd)


def _build_child_env(python_executable: str | None = None) -> dict[str, str]:
    """Build sanitized child process env aligned with `python_executable`'s venv if applicable."""
    if python_executable:
        py_path = Path(python_executable)
        venv_root = py_path.parent.parent
        if py_path.parent.name in {"bin", "Scripts"} and (venv_root / "pyvenv.cfg").is_file():
            env = build_sanitized_env(include_engine_python=False)
            bin_dir = str(py_path.parent)
            existing_path = env.get("PATH", "/usr/bin:/bin")
            parts = existing_path.split(os.pathsep) if existing_path else []
            if bin_dir not in parts:
                env["PATH"] = f"{bin_dir}{os.pathsep}{existing_path}"
            env["VIRTUAL_ENV"] = str(venv_root)
            return env
    return build_sanitized_env()


def _build_pip_sync_env() -> dict[str, str]:
    """Build sanitized env for candidate-venv pip installs with optional proxy/cache passthrough."""
    return build_sanitized_env(
        extra_allow=set(_PIP_SYNC_EXTRA_ENV_KEYS),
        include_engine_python=False,
    )


def _resolve_valid_python_executable(candidate: str | None) -> str:
    """Return `candidate` if it exists and is executable on disk, otherwise `sys.executable`."""
    if candidate and candidate.strip():
        p = Path(candidate.strip())
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return sys.executable


def _snapshot_directory(src_dir: Path, backup_dir: Path) -> bool:
    """Snapshot `src_dir` into `backup_dir` if it exists as a real directory."""
    if not src_dir.is_dir() or src_dir.is_symlink():
        return False
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_dir, backup_dir, symlinks=False)
    return True


def _restore_directory(backup_dir: Path, target_dir: Path) -> None:
    """Atomically-safe restore of a snapshotted build directory (e.g. `web/dist`)."""
    if not backup_dir.is_dir() or backup_dir.is_symlink():
        return
    if target_dir.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink build dir: {target_dir}")
    staging = target_dir.parent / f".{target_dir.name}.restore.{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(backup_dir, staging, symlinks=False)
    if target_dir.exists():
        shutil.rmtree(target_dir)
    os.replace(staging, target_dir)


class SelfHostUpgradeController:
    """Fenced quiesce-backup-upgrade-verify-restart controller with automatic LKG rollback."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        project_contexts: Sequence[WorkspaceContext],
        engine_repo: Path,
        watch_branch: str,
        serve_url: str = "http://127.0.0.1:8787",
        serve_mode: ServeMode | str = ServeMode.MANAGED,
        serve_host: str | None = None,
        daemon_interval: float | None = None,
        all_projects: bool = False,
        state_dir: Path | None = None,
        drain_timeout_sec: float = DEFAULT_DRAIN_TIMEOUT_SEC,
        verify_probes: int = DEFAULT_VERIFY_PROBES,
        verify_interval_sec: float = DEFAULT_VERIFY_INTERVAL_SEC,
        extra_smoke_cmd: Sequence[str] | None = None,
        run_cmd: CommandRunnerFn | None = None,
        drain_daemon: DrainFn | None = None,
        start_daemon: StartProcessFn | None = None,
        stop_daemon: StopProcessFn | None = None,
        start_serve: StartProcessFn | None = None,
        stop_serve: StopProcessFn | None = None,
        probe_health: HealthProbeFn | None = None,
        inspect_daemon: InspectDaemonFn | None = None,
        run_smoke_check: SmokeCheckFn | None = None,
        run_precheck: PrecheckFn | None = None,
        build_web_assets: BuildHookFn | None = None,
        restore_web_assets: RestoreArtifactFn | None = None,
        sync_python_env: BuildHookFn | None = None,
        restore_python_env: RestoreArtifactFn | None = None,
        verify_pid_owned: PidOwnershipFn | None = None,
        is_port_occupied: PortOccupiedFn | None = None,
        sleep_fn: SleepFn = time.sleep,
    ) -> None:
        if daemon_interval is not None and (
            not math.isfinite(daemon_interval) or daemon_interval < MIN_DAEMON_INTERVAL_SEC
        ):
            raise ValueError(
                f"daemon_interval must be finite and >= {MIN_DAEMON_INTERVAL_SEC}, "
                f"got {daemon_interval!r}"
            )
        self.workspace_root = workspace_root.expanduser().resolve()
        self.project_contexts = list(project_contexts)
        self.engine_repo = engine_repo.expanduser().resolve()
        self.watch_branch = validate_git_branch_name(watch_branch, field_name="watch_branch")
        self.serve_url = serve_url
        self.serve_mode = ServeMode(serve_mode)
        clean_host = (
            serve_host.strip() if isinstance(serve_host, str) and serve_host.strip() else None
        )
        self.serve_host = clean_host
        self.daemon_interval = daemon_interval
        self.all_projects = all_projects
        self.state_dir = (
            state_dir.expanduser().resolve()
            if state_dir is not None
            else state_dir_path(self.workspace_root) / "self_evolve"
        )
        self.state_path = self.state_dir / "state.json"
        self.backups_dir = self.state_dir / "backups"
        self.artifacts_dir = self.state_dir / "lkg_artifacts"
        self.venvs_dir = self.state_dir / "venvs"
        self.drain_timeout_sec = drain_timeout_sec
        self.verify_probes = max(1, verify_probes)
        self.verify_interval_sec = max(0.0, verify_interval_sec)
        self.extra_smoke_cmd = list(extra_smoke_cmd) if extra_smoke_cmd else None

        self._custom_run_cmd = run_cmd is not None
        self._run_cmd: CommandRunnerFn = run_cmd or _default_run_cmd
        self._drain_daemon: DrainFn = drain_daemon or self._default_drain_daemon
        self._start_daemon: StartProcessFn = start_daemon or self._default_start_daemon
        self._stop_daemon: StopProcessFn = stop_daemon or self._default_stop_daemon
        self._start_serve: StartProcessFn = start_serve or self._default_start_serve
        self._stop_serve: StopProcessFn = stop_serve or self._default_stop_serve
        self._probe_health: HealthProbeFn = probe_health or _default_probe_health
        self._inspect_daemon: InspectDaemonFn = inspect_daemon or self._default_inspect_daemon
        self._run_smoke_check: SmokeCheckFn = run_smoke_check or self._default_smoke_check
        self._run_precheck: PrecheckFn | None = run_precheck
        self._build_web_assets: BuildHookFn = build_web_assets or self._default_build_web
        self._restore_web_assets: RestoreArtifactFn = (
            restore_web_assets or self._default_restore_web
        )
        self._sync_python_env: BuildHookFn = sync_python_env or self._default_sync_python_env
        self._restore_python_env: RestoreArtifactFn = (
            restore_python_env or self._default_restore_python_env
        )
        self._verify_pid_owned: PidOwnershipFn = verify_pid_owned or self._default_verify_pid_owned
        self._is_port_occupied: PortOccupiedFn = is_port_occupied or _default_is_port_occupied
        self._sleep: SleepFn = sleep_fn

        self._managed_children: dict[int, tuple[ProcessRole, subprocess.Popen[Any]]] = {}
        self._active_python_executable: str = sys.executable
        self._pending_target_sha: str | None = None
        self._pending_lkg_python: str | None = None
        self._pending_candidate_venv: Path | None = None

    def _git_argv(self, *args: str, no_optional_locks: bool = False) -> list[str]:
        git_bin = shutil.which("git") or "git"
        prefix = [git_bin]
        if no_optional_locks:
            prefix.append("--no-optional-locks")
        return [
            *prefix,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(self.engine_repo),
            *args,
        ]

    def _run_git(self, *args: str, timeout_sec: float = 30.0) -> CommandOutcome:
        return self._run_cmd(self._git_argv(*args), self.engine_repo, timeout_sec)

    def _run_git_readonly(self, *args: str, timeout_sec: float = 30.0) -> CommandOutcome:
        return self._run_cmd(
            self._git_argv(*args, no_optional_locks=True),
            self.engine_repo,
            timeout_sec,
        )

    def _run_pip_cmd(
        self,
        argv: list[str],
        cwd: Path | None,
        timeout_sec: float,
    ) -> CommandOutcome:
        if self._custom_run_cmd:
            return self._run_cmd(argv, cwd, timeout_sec)
        bounded = run_subprocess_bounded(
            argv,
            cwd=cwd,
            env=_build_pip_sync_env(),
            timeout_sec=timeout_sec,
        )
        return CommandOutcome(
            returncode=bounded.returncode,
            stdout=bounded.stdout,
            stderr=bounded.stderr,
        )

    def _forgecruise_argv(
        self,
        *args: str,
        python_executable: str | None = None,
    ) -> list[str]:
        exe = python_executable or self._active_python_executable or sys.executable
        return [exe, "-m", "forgecruise.cli.main", *args]

    def _default_verify_pid_owned(self, pid: int, role: ProcessRole) -> bool:
        if pid <= 0:
            return False
        tracked = self._managed_children.get(pid)
        if tracked is not None:
            tracked_role, proc = tracked
            if tracked_role != role:
                return False
            if hasattr(proc, "poll") and proc.poll() is not None:
                with suppress(Exception):
                    proc.wait(timeout=0)
                self._managed_children.pop(pid, None)
                return False
            return True
        argv = _read_process_argv(pid)
        if argv is None:
            return False
        return _is_forgecruise_process_argv(
            argv,
            role=role,
            workspace_root=self.workspace_root,
        )

    def _reap_child_if_exited(self, pid: int | None) -> tuple[bool, int | None]:
        if pid is None:
            return False, None
        tracked = self._managed_children.get(pid)
        if tracked is None:
            return False, None
        _role, proc = tracked
        if not hasattr(proc, "poll"):
            return False, None
        rc = proc.poll()
        if rc is None:
            return False, None
        with suppress(Exception):
            proc.wait(timeout=0)
        self._managed_children.pop(pid, None)
        return True, rc

    def _check_spawned_child_alive(
        self,
        pid: int | None,
        role: ProcessRole,
    ) -> tuple[bool, str]:
        exited, rc = self._reap_child_if_exited(pid)
        if exited:
            return False, f"Spawned {role} process (pid={pid}) exited immediately (code={rc})"
        return True, "ok"

    def _stop_owned_process(self, pid: int | None, role: ProcessRole) -> None:
        if pid is None or pid <= 0:
            return
        tracked = self._managed_children.get(pid)
        if tracked is not None:
            tracked_role, proc = tracked
            if tracked_role == role:
                self._managed_children.pop(pid, None)
                if hasattr(proc, "poll") and proc.poll() is not None:
                    with suppress(Exception):
                        proc.wait(timeout=0)
                    return
                with suppress(ProcessLookupError, PermissionError, OSError):
                    proc.terminate()
                if hasattr(proc, "wait"):
                    try:
                        proc.wait(timeout=5.0)
                        return
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError, PermissionError, OSError):
                            proc.kill()
                        with suppress(Exception):
                            proc.wait(timeout=2.0)
                        return
                _terminate_pid(pid)
                return

        if not self._verify_pid_owned(pid, role):
            return
        _terminate_pid(pid)

    def _default_stop_daemon(self, pid: int | None) -> None:
        self._stop_owned_process(pid, "daemon")

    def _default_stop_serve(self, pid: int | None) -> None:
        self._stop_owned_process(pid, "serve")

    def _resolve_serve_bind_address(self) -> tuple[str, int]:
        parsed = urllib.parse.urlparse(self.serve_url)
        host = self.serve_host or parsed.hostname or "127.0.0.1"
        if parsed.port is not None:
            port = parsed.port
        elif parsed.scheme == "https":
            port = 443
        else:
            port = 8787
        return host, port

    def _check_managed_serve_ownership(self, state: SelfEvolveState) -> str | None:
        """In `managed` mode, abort before drain/Git mutation if unmanaged process holds target."""
        if self.serve_mode != ServeMode.MANAGED:
            return None
        pid = state.serve_release.pid
        if pid is not None and self._verify_pid_owned(pid, "serve"):
            return None

        bind_host, bind_port = self._resolve_serve_bind_address()
        port_occupied = self._is_port_occupied(bind_host, bind_port)
        probe = self._probe_health(self.serve_url)
        if port_occupied or probe.healthy:
            detail = (
                f"port {bind_host}:{bind_port} is already occupied"
                if port_occupied
                else f"{self.serve_url} responded healthy"
            )
            pid_note = (
                f" (persisted serve pid={pid} is not a verified owned serve process)"
                if pid is not None
                else " (no managed serve PID recorded in state.json)"
            )
            return _bound_diagnostic_text(
                f"Unmanaged process occupies managed serve target: {detail}{pid_note}. "
                "Stop the external serve process or rerun with `--serve-mode external`."
            )
        return None

    def _daemon_lock_and_state_paths(self) -> tuple[Path, Path, Path]:
        if self.all_projects:
            ws_state = state_dir_path(self.workspace_root)
            return (
                ws_state / "scheduler.lock",
                ws_state / "daemon_state.json",
                ws_state / "daemon_receipt.json",
            )
        base_dir = (
            self.project_contexts[0].state_dir
            if self.project_contexts
            else state_dir_path(self.workspace_root)
        )
        return (
            base_dir / "orchestrator.lock",
            base_dir / "daemon_state.json",
            base_dir / "daemon_receipt.json",
        )

    def _default_inspect_daemon(self) -> dict[str, Any]:
        lock_path, state_path, receipt_path = self._daemon_lock_and_state_paths()
        return inspect_daemon_status(lock_path, state_path, receipt_path)

    def _default_drain_daemon(self, timeout_sec: float) -> DrainResult:
        argv = self._forgecruise_argv(
            "run",
            "drain",
            "--wait",
            "--timeout-sec",
            str(timeout_sec),
            "--path",
            str(self.workspace_root),
            "--json",
        )
        if self.all_projects:
            argv.append("--all-projects")
        elif self.project_contexts and self.project_contexts[0].project_id:
            argv.extend(["--project", self.project_contexts[0].project_id])

        outcome = self._run_cmd(argv, self.workspace_root, timeout_sec + 30.0)
        parsed: dict[str, Any] = {}
        with suppress(json.JSONDecodeError, ValueError):
            loaded = json.loads(outcome.stdout.strip() or "{}")
            if isinstance(loaded, dict):
                parsed = loaded

        if outcome.returncode == 124 or parsed.get("timed_out"):
            return DrainResult(
                drained=False,
                timed_out=True,
                detail=_bound_diagnostic_text(
                    str(parsed.get("error") or outcome.stderr or "drain timed out")
                ),
            )
        if outcome.returncode != 0 or not parsed.get("ok"):
            return DrainResult(
                drained=False,
                detail=_bound_diagnostic_text(
                    str(
                        parsed.get("error")
                        or outcome.stderr
                        or outcome.stdout
                        or f"exit {outcome.returncode}"
                    )
                ),
            )
        return DrainResult(
            drained=bool(parsed.get("drained", True)),
            already_stopped=bool(parsed.get("already_stopped", False)),
            detail="drained",
        )

    def _default_start_daemon(self) -> StartedProcess:
        argv = self._forgecruise_argv("run", "daemon", "--path", str(self.workspace_root))
        if self.all_projects:
            argv.append("--all-projects")
        elif self.project_contexts and self.project_contexts[0].project_id:
            argv.extend(["--project", self.project_contexts[0].project_id])
        if self.daemon_interval is not None:
            argv.extend(["--interval", str(self.daemon_interval)])

        log_fd = _open_trusted_log_fd(self.state_dir, "daemon.log")
        try:
            proc = subprocess.Popen(
                argv,
                cwd=self.workspace_root,
                env=_build_child_env(self._active_python_executable),
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            os.close(log_fd)
        self._managed_children[proc.pid] = ("daemon", proc)
        return StartedProcess(pid=proc.pid, detail="spawned daemon")

    def _build_serve_argv(self) -> list[str]:
        argv = self._forgecruise_argv("serve", "--path", str(self.workspace_root))
        parsed = urllib.parse.urlparse(self.serve_url)
        bind_host = self.serve_host or parsed.hostname
        if bind_host:
            argv.extend(["--host", bind_host])
        if parsed.port is not None:
            argv.extend(["--port", str(parsed.port)])
        return argv

    def _default_start_serve(self) -> StartedProcess:
        argv = self._build_serve_argv()
        log_fd = _open_trusted_log_fd(self.state_dir, "serve.log")
        try:
            proc = subprocess.Popen(
                argv,
                cwd=self.workspace_root,
                env=_build_child_env(self._active_python_executable),
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            os.close(log_fd)
        self._managed_children[proc.pid] = ("serve", proc)
        return StartedProcess(pid=proc.pid, detail="spawned serve")

    def _default_smoke_check(self, engine_repo: Path) -> SmokeCheckResult:
        targets: list[str | None]
        if self.project_contexts:
            targets = list(dict.fromkeys(ctx.project_id for ctx in self.project_contexts))
        else:
            targets = [None]

        for project_id in targets:
            doctor_argv = self._forgecruise_argv(
                "doctor", "--path", str(self.workspace_root), "--json"
            )
            if project_id:
                doctor_argv.extend(["--project", project_id])
            doc_res = self._run_cmd(doctor_argv, engine_repo, 60.0)
            if doc_res.returncode != 0:
                detail = _bound_diagnostic_text(
                    doc_res.stderr.strip() or doc_res.stdout.strip() or f"exit {doc_res.returncode}"
                )
                label = f" ({project_id})" if project_id else ""
                return SmokeCheckResult(passed=False, detail=f"doctor failed{label}: {detail}")

        if self.extra_smoke_cmd:
            smoke_res = self._run_cmd(self.extra_smoke_cmd, engine_repo, 120.0)
            if smoke_res.returncode != 0:
                detail = _bound_diagnostic_text(
                    smoke_res.stderr.strip()
                    or smoke_res.stdout.strip()
                    or f"exit {smoke_res.returncode}"
                )
                return SmokeCheckResult(passed=False, detail=f"smoke check failed: {detail}")
        return SmokeCheckResult(passed=True, detail="ok")

    def _default_build_web(self, engine_repo: Path, lkg_backup_dir: Path) -> None:
        web_dir = engine_repo / "web"
        if not web_dir.is_dir():
            return
        _snapshot_directory(web_dir / "dist", lkg_backup_dir / "web_dist")
        npm_bin = shutil.which("npm")
        if not npm_bin:
            raise RuntimeError("`npm` binary not found to build changed web/ assets")
        res = self._run_cmd([npm_bin, "run", "build"], web_dir, 300.0)
        if res.returncode != 0:
            detail = _bound_diagnostic_text(
                res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            )
            raise RuntimeError(f"web build failed: {detail}")

    def _default_restore_web(self, engine_repo: Path, lkg_backup_dir: Path) -> None:
        _restore_directory(lkg_backup_dir / "web_dist", engine_repo / "web" / "dist")

    def _default_sync_python_env(self, engine_repo: Path, lkg_backup_dir: Path) -> None:
        """Stage an isolated reversible candidate venv retaining the LKG venv untouched on disk."""
        _ = lkg_backup_dir
        target_sha = validate_commit_sha(self._pending_target_sha or self._current_head_sha())
        if self.venvs_dir.is_symlink():
            raise ValueError(f"Refusing to stage candidate venv inside symlink: {self.venvs_dir}")
        self.venvs_dir.mkdir(parents=True, exist_ok=True)

        candidate_venv = self.venvs_dir / target_sha
        if os.path.lexists(candidate_venv):
            if candidate_venv.is_symlink():
                raise ValueError(f"Refusing to overwrite symlink candidate venv: {candidate_venv}")
            shutil.rmtree(candidate_venv)

        self._pending_candidate_venv = candidate_venv
        base_python = shutil.which("python3.12") or sys.executable
        venv_res = self._run_pip_cmd(
            [base_python, "-m", "venv", str(candidate_venv)],
            engine_repo,
            120.0,
        )
        if venv_res.returncode != 0:
            detail = _bound_diagnostic_text(
                venv_res.stderr.strip() or venv_res.stdout.strip() or f"exit {venv_res.returncode}"
            )
            raise RuntimeError(f"Candidate venv creation failed: {detail}")

        candidate_python = candidate_venv / "bin" / "python"
        pip_res = self._run_pip_cmd(
            [str(candidate_python), "-m", "pip", "install", "-q", "-e", str(engine_repo)],
            engine_repo,
            300.0,
        )
        if pip_res.returncode != 0:
            detail = _bound_diagnostic_text(
                pip_res.stderr.strip() or pip_res.stdout.strip() or f"exit {pip_res.returncode}"
            )
            raise RuntimeError(f"Candidate venv pip install failed: {detail}")

        import_res = self._run_pip_cmd(
            [str(candidate_python), "-c", "import forgecruise; print(forgecruise.__file__)"],
            engine_repo,
            30.0,
        )
        if import_res.returncode != 0:
            detail = _bound_diagnostic_text(
                import_res.stderr.strip()
                or import_res.stdout.strip()
                or f"exit {import_res.returncode}"
            )
            raise RuntimeError(f"Candidate venv import check failed: {detail}")

        targets: list[str | None]
        if self.project_contexts:
            targets = list(dict.fromkeys(ctx.project_id for ctx in self.project_contexts))
        else:
            targets = [None]
        for project_id in targets:
            doctor_argv = self._forgecruise_argv(
                "doctor",
                "--path",
                str(self.workspace_root),
                "--json",
                python_executable=str(candidate_python),
            )
            if project_id:
                doctor_argv.extend(["--project", project_id])
            doc_res = self._run_pip_cmd(doctor_argv, engine_repo, 60.0)
            if doc_res.returncode != 0:
                detail = _bound_diagnostic_text(
                    doc_res.stderr.strip() or doc_res.stdout.strip() or f"exit {doc_res.returncode}"
                )
                label = f" ({project_id})" if project_id else ""
                raise RuntimeError(f"Candidate venv doctor check failed{label}: {detail}")

        self._active_python_executable = str(candidate_python)

    def _default_restore_python_env(self, engine_repo: Path, lkg_backup_dir: Path) -> None:
        """Switch back to untouched LKG interpreter and clean up failed candidate venv."""
        _ = (engine_repo, lkg_backup_dir)
        self._active_python_executable = _resolve_valid_python_executable(self._pending_lkg_python)
        candidate_venv = self._pending_candidate_venv
        self._pending_candidate_venv = None
        if candidate_venv is None or not os.path.lexists(candidate_venv):
            return
        if candidate_venv.is_symlink():
            return
        with suppress(OSError):
            if candidate_venv.resolve().is_relative_to(self.venvs_dir.resolve()):
                shutil.rmtree(candidate_venv)

    def _detect_build_flags(
        self,
        lkg_commit: str,
        target_sha: str,
        drift: EngineDriftStatus,
    ) -> tuple[bool, bool]:
        """Compute `(web_changed, pyproject_changed)` from full pinned diff with drift fallback."""
        diff_res = self._run_git_readonly("diff", "--name-only", f"{lkg_commit}..{target_sha}")
        if diff_res.returncode == 0:
            diff_files = [
                line.strip().replace("\\", "/").lstrip("/")
                for line in diff_res.stdout.splitlines()
                if line.strip()
            ]
            if diff_files:
                web_changed = drift.web_changed or any(f.startswith("web/") for f in diff_files)
                pyproject_changed = drift.pyproject_changed or any(
                    f == "pyproject.toml" for f in diff_files
                )
                return web_changed, pyproject_changed

        web_changed = drift.web_changed or any(f.startswith("web/") for f in drift.changed_files)
        pyproject_changed = drift.pyproject_changed or any(
            f == "pyproject.toml" for f in drift.changed_files
        )
        return web_changed, pyproject_changed

    def _current_head_sha(self) -> str:
        res = self._run_git_readonly("rev-parse", "--verify", "HEAD^{commit}")
        if res.returncode != 0 or not res.stdout.strip():
            raise RuntimeError(
                f"Unable to resolve HEAD in {self.engine_repo}: {res.stderr.strip()}"
            )
        return res.stdout.strip()

    def _current_branch_name(self) -> str | None:
        res = self._run_git_readonly("symbolic-ref", "--quiet", "--short", "HEAD")
        if res.returncode != 0:
            return None
        name = res.stdout.strip()
        return name or None

    def _verify_clean_and_fast_forward(self, target_sha: str) -> tuple[bool, str]:
        status_res = self._run_git_readonly("status", "--porcelain")
        if status_res.returncode != 0:
            return False, _bound_diagnostic_text(
                f"git status failed: {status_res.stderr.strip() or status_res.stdout.strip()}"
            )
        if status_res.stdout.strip():
            return False, "Refusing upgrade: engine repository has uncommitted changes"

        # Verify target_sha is a valid commit object.
        verify_res = self._run_git_readonly("rev-parse", "--verify", f"{target_sha}^{{commit}}")
        if verify_res.returncode != 0:
            return False, f"Refusing upgrade: target commit {target_sha} not found locally"

        # Verify target_sha is strictly reachable from fetched refs/remotes/origin/<watch_branch>.
        remote_ref = f"refs/remotes/origin/{self.watch_branch}"
        trusted_res = self._run_git_readonly("merge-base", "--is-ancestor", target_sha, remote_ref)
        if trusted_res.returncode != 0:
            return (
                False,
                f"Refusing upgrade: target commit {target_sha} is not on fetched {remote_ref}",
            )

        # Verify fast-forward from current HEAD -> target_sha.
        ff_res = self._run_git_readonly("merge-base", "--is-ancestor", "HEAD", target_sha)
        if ff_res.returncode != 0:
            return (
                False,
                f"Refusing upgrade: {target_sha} is not a fast-forward descendant of HEAD",
            )
        return True, "ok"

    def _checkout_fast_forward(self, target_sha: str) -> None:
        branch = self._current_branch_name()
        if branch is not None:
            res = self._run_git("merge", "--ff-only", target_sha)
        else:
            res = self._run_git("checkout", "--detach", target_sha)
        if res.returncode != 0:
            detail = _bound_diagnostic_text(
                res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            )
            raise RuntimeError(f"Fast-forward checkout to {target_sha} failed: {detail}")

    def _restore_git_commit(self, lkg_commit: str) -> None:
        branch = self._current_branch_name()
        if branch is not None:
            res = self._run_git("reset", "--hard", lkg_commit)
        else:
            res = self._run_git("checkout", "--detach", lkg_commit)
        if res.returncode != 0:
            detail = _bound_diagnostic_text(
                res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
            )
            raise RuntimeError(f"LKG restore to {lkg_commit} failed: {detail}")

    def _acquire_fence_with_retry(self, fence: WriterFence, *, attempts: int = 10) -> None:
        for attempt in range(attempts):
            try:
                fence.acquire()
                return
            except OrchestratorLockError:
                if attempt + 1 >= attempts:
                    raise
                self._sleep(0.1)

    def _quarantine_commit(self, state: SelfEvolveState, sha: str, reason: str) -> None:
        clean_reason = _bound_diagnostic_text(reason) or "Upgrade verification failed"
        state.quarantined_commits[sha] = QuarantinedCommit(
            sha=sha,
            reason=clean_reason,
            quarantined_at=utc_now_iso(),
        )

    def _record_history(
        self,
        state: SelfEvolveState,
        *,
        scope: RestartScope,
        from_commit: str | None,
        to_commit: str | None,
        outcome: Literal["succeeded", "rolled_back", "aborted", "escalated", "skipped", "dry_run"],
        detail: str,
    ) -> None:
        state.restart_history.append(
            RestartHistoryEntry(
                timestamp=utc_now_iso(),
                scope=scope,
                from_commit=from_commit,
                to_commit=to_commit,
                outcome=outcome,
                detail=_bound_diagnostic_text(detail),
            )
        )

    def _escalate_upgrade(
        self,
        state: SelfEvolveState,
        *,
        scope: RestartScope,
        lkg_commit: str,
        target_sha: str,
        reason: str,
        db_rewound: bool = False,
        backups: Sequence[ProjectDbBackup] = (),
    ) -> UpgradeResult:
        """Fail closed: quarantine `target_sha`, halt auto-upgrades, persist state, and escalate."""
        bounded_reason = _bound_diagnostic_text(reason) or "Upgrade rollback failed"
        self._quarantine_commit(state, target_sha, bounded_reason)
        state.auto_upgrade_halted = True
        state.auto_upgrade_halt_reason = bounded_reason
        self._record_history(
            state,
            scope=scope,
            from_commit=lkg_commit,
            to_commit=target_sha,
            outcome="escalated",
            detail=bounded_reason,
        )
        save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
        return UpgradeResult(
            outcome="escalated",
            scope=scope,
            from_commit=lkg_commit,
            target_commit=target_sha,
            reason=bounded_reason,
            quarantined=True,
            db_rewound=db_rewound,
            escalated=True,
            backups=list(backups),
        )

    def _verify_serve_health_window(
        self,
        prev_epoch: str | None,
        *,
        candidate_pid: int | None = None,
    ) -> tuple[bool, HealthProbeResult]:
        last_probe = HealthProbeResult(healthy=False, detail="no health probes run")
        for idx in range(self.verify_probes):
            alive, alive_detail = self._check_spawned_child_alive(candidate_pid, "serve")
            if not alive:
                return False, HealthProbeResult(healthy=False, detail=alive_detail)

            probe = self._probe_health(self.serve_url)
            last_probe = probe
            if not probe.healthy:
                if idx + 1 < self.verify_probes:
                    self._sleep(self.verify_interval_sec)
                    continue
                return False, probe
            if not probe.event_epoch:
                return False, probe.model_copy(
                    update={"healthy": False, "detail": "Missing event_epoch in /api/health"}
                )
            if prev_epoch is not None and probe.event_epoch == prev_epoch:
                if idx + 1 < self.verify_probes:
                    self._sleep(self.verify_interval_sec)
                    continue
                return False, probe.model_copy(
                    update={
                        "healthy": False,
                        "detail": f"event_epoch did not advance (still {prev_epoch!r})",
                    }
                )
            if idx + 1 < self.verify_probes and self.verify_interval_sec > 0:
                self._sleep(self.verify_interval_sec)
        return True, last_probe

    def _verify_full_restart_window(
        self,
        *,
        target_sha: str,
        prev_serve_epoch: str | None,
        candidate_daemon_pid: int | None = None,
        candidate_serve_pid: int | None = None,
    ) -> tuple[bool, dict[str, Any], HealthProbeResult, str]:
        last_daemon: dict[str, Any] = {}
        last_probe = HealthProbeResult(healthy=False, detail="no health probes run")
        manage_serve = self.serve_mode == ServeMode.MANAGED

        for idx in range(self.verify_probes):
            daemon_child_ok, daemon_child_detail = self._check_spawned_child_alive(
                candidate_daemon_pid, "daemon"
            )
            if not daemon_child_ok:
                return False, last_daemon, last_probe, daemon_child_detail
            if manage_serve:
                serve_child_ok, serve_child_detail = self._check_spawned_child_alive(
                    candidate_serve_pid, "serve"
                )
                if not serve_child_ok:
                    return (
                        False,
                        last_daemon,
                        HealthProbeResult(healthy=False, detail=serve_child_detail),
                        serve_child_detail,
                    )

            daemon_info = self._inspect_daemon()
            last_daemon = daemon_info
            daemon_ok = (
                bool(daemon_info.get("alive"))
                and daemon_info.get("error") is None
                and str(daemon_info.get("engine_commit") or "").strip() == target_sha
            )

            if not manage_serve:
                if daemon_ok:
                    if idx + 1 < self.verify_probes and self.verify_interval_sec > 0:
                        self._sleep(self.verify_interval_sec)
                        continue
                    return (
                        True,
                        daemon_info,
                        HealthProbeResult(healthy=True, detail="serve_not_managed"),
                        "ok",
                    )
                if idx + 1 < self.verify_probes:
                    self._sleep(self.verify_interval_sec)
                    continue
                return (
                    False,
                    daemon_info,
                    HealthProbeResult(healthy=False, detail="serve_not_managed"),
                    f"daemon unhealthy (alive={daemon_info.get('alive')}, "
                    f"commit={daemon_info.get('engine_commit')!r}, expected={target_sha!r})",
                )

            probe = self._probe_health(self.serve_url)
            last_probe = probe
            epoch_ok = bool(probe.event_epoch) and (
                prev_serve_epoch is None or probe.event_epoch != prev_serve_epoch
            )
            if daemon_ok and probe.healthy and epoch_ok:
                if idx + 1 < self.verify_probes and self.verify_interval_sec > 0:
                    self._sleep(self.verify_interval_sec)
                    continue
                return True, daemon_info, probe, "ok"

            if idx + 1 < self.verify_probes:
                self._sleep(self.verify_interval_sec)
                continue

            reasons: list[str] = []
            if not daemon_ok:
                reasons.append(
                    f"daemon unhealthy (alive={daemon_info.get('alive')}, "
                    f"commit={daemon_info.get('engine_commit')!r}, expected={target_sha!r})"
                )
            if not probe.healthy:
                reasons.append(f"serve unhealthy ({probe.detail})")
            elif not epoch_ok:
                reasons.append(f"serve event_epoch unchanged or missing ({probe.event_epoch!r})")
            return False, daemon_info, probe, "; ".join(reasons)

        return False, last_daemon, last_probe, "verification window exhausted"

    def _backup_all_project_dbs(self, lkg_commit: str) -> list[ProjectDbBackup]:
        backups: list[ProjectDbBackup] = []
        dest_root = self.backups_dir / lkg_commit
        dest_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        for ctx in sorted(
            self.project_contexts,
            key=lambda c: c.project_id or c.config.project_name,
        ):
            if not ctx.runtime_db.is_file():
                continue
            proj_id = ctx.project_id or ctx.config.project_name
            watermark = _read_db_watermark_readonly(ctx.runtime_db)
            run_count, latest_run_id = watermark if watermark is not None else (0, None)
            backup_file = dest_root / f"{proj_id}-runtime-{stamp}.db"
            suffix = 1
            while backup_file.exists() or backup_file.is_symlink():
                backup_file = dest_root / f"{proj_id}-runtime-{stamp}-{suffix}.db"
                suffix += 1
            backup_runtime_db(ctx.runtime_db, backup_file, overwrite=False)
            backups.append(
                ProjectDbBackup(
                    project_id=proj_id,
                    db_path=str(ctx.runtime_db),
                    backup_path=str(backup_file),
                    lkg_commit=lkg_commit,
                    run_count=run_count,
                    latest_run_id=latest_run_id,
                )
            )
        return backups

    def _detect_post_upgrade_work(self, backups: Sequence[ProjectDbBackup]) -> str | None:
        """Return an escalation reason if any project DB recorded new work after upgrade."""
        for item in backups:
            db_path = Path(item.db_path)
            current = _read_db_watermark_readonly(db_path)
            if current is None:
                # Unreadable/corrupted DB from failed startup/migration has no verified new work.
                continue
            cur_count, cur_latest_id = current
            if cur_count > item.run_count or (
                cur_latest_id is not None and cur_latest_id != item.latest_run_id
            ):
                return (
                    f"Project {item.project_id} recorded new runs after upgrade "
                    f"(before: count={item.run_count}, latest={item.latest_run_id}; "
                    f"after: count={cur_count}, latest={cur_latest_id}); "
                    "refusing automatic DB rewind."
                )
        return None

    def apply_upgrade(
        self,
        drift: EngineDriftStatus,
        *,
        dry_run: bool = False,
    ) -> UpgradeResult:
        """Execute a guarded `serve_only` or `full_restart` upgrade with LKG rollback."""
        state = load_self_evolve_state(self.state_path)
        scope = drift.restart_scope
        target_sha = drift.remote_head_sha

        if state.auto_upgrade_halted:
            return UpgradeResult(
                outcome="skipped",
                scope=scope,
                target_commit=target_sha,
                reason=state.auto_upgrade_halt_reason or "auto_upgrade_halted",
                escalated=True,
            )

        if scope == RestartScope.NONE:
            return UpgradeResult(
                outcome="skipped",
                scope=scope,
                target_commit=target_sha,
                reason="restart_scope_none",
            )

        if scope == RestartScope.SERVE_ONLY and self.serve_mode != ServeMode.MANAGED:
            skip_reason = (
                "external_serve_not_managed"
                if self.serve_mode == ServeMode.EXTERNAL
                else "serve_mode_none"
            )
            return UpgradeResult(
                outcome="skipped",
                scope=scope,
                target_commit=target_sha,
                reason=skip_reason,
            )

        if not target_sha:
            return UpgradeResult(
                outcome="aborted",
                scope=scope,
                reason="Missing remote_head_sha in EngineDriftStatus",
            )

        try:
            target_sha = validate_commit_sha(target_sha)
        except (ValueError, GitHostError) as exc:
            return UpgradeResult(
                outcome="aborted",
                scope=scope,
                target_commit=target_sha,
                reason=redact_text(str(exc)),
            )

        if target_sha in state.quarantined_commits:
            return UpgradeResult(
                outcome="skipped",
                scope=scope,
                target_commit=target_sha,
                reason=f"Target commit {target_sha} is quarantined",
                quarantined=True,
            )

        pre_ok, pre_reason = self._verify_clean_and_fast_forward(target_sha)
        if not pre_ok:
            return UpgradeResult(
                outcome="aborted",
                scope=scope,
                target_commit=target_sha,
                reason=pre_reason,
            )

        current_head = self._current_head_sha()
        if dry_run:
            return UpgradeResult(
                outcome="dry_run",
                scope=scope,
                from_commit=current_head,
                target_commit=target_sha,
                reason=f"Would execute {scope.value} upgrade {current_head} -> {target_sha}",
            )

        if scope == RestartScope.SERVE_ONLY:
            return self._apply_serve_only(
                state, drift, current_head=current_head, target_sha=target_sha
            )
        return self._apply_full_restart(
            state, drift, current_head=current_head, target_sha=target_sha
        )

    def _apply_serve_only(
        self,
        state: SelfEvolveState,
        drift: EngineDriftStatus,
        *,
        current_head: str,
        target_sha: str,
    ) -> UpgradeResult:
        """Upgrade ONLY controller-owned `serve` while leaving `daemon` completely untouched."""
        lkg_commit = state.serve_release.commit or current_head
        prev_epoch = state.serve_release.event_epoch
        lkg_serve_python = _resolve_valid_python_executable(
            state.serve_release.python_executable or state.daemon_release.python_executable
        )

        # Pre-mutation ownership & occupied-port guard in managed mode.
        ownership_err = self._check_managed_serve_ownership(state)
        if ownership_err is not None:
            return UpgradeResult(
                outcome="aborted",
                scope=RestartScope.SERVE_ONLY,
                from_commit=lkg_commit,
                target_commit=target_sha,
                reason=ownership_err,
                quarantined=False,
            )

        web_changed, _pyproject_changed = self._detect_build_flags(lkg_commit, target_sha, drift)
        lkg_artifact_dir = self.artifacts_dir / lkg_commit
        new_serve_pid: int | None = None
        checked_out = False
        web_build_attempted = False
        prev_serve_stopped = False
        prev_owned_pid = (
            state.serve_release.pid
            if state.serve_release.pid is not None
            and self._verify_pid_owned(state.serve_release.pid, "serve")
            else None
        )
        self._active_python_executable = lkg_serve_python

        try:
            self._checkout_fast_forward(target_sha)
            checked_out = True
            if web_changed:
                web_build_attempted = True
                self._build_web_assets(self.engine_repo, lkg_artifact_dir)

            self._stop_serve(prev_owned_pid)
            prev_serve_stopped = True
            started = self._start_serve()
            new_serve_pid = started.pid

            healthy, probe = self._verify_serve_health_window(
                prev_epoch,
                candidate_pid=new_serve_pid,
            )
            if not healthy:
                raise RuntimeError(f"serve health verification failed: {probe.detail}")

            state.serve_release = ServeReleaseState(
                commit=target_sha,
                lkg_commit=lkg_commit,
                pid=new_serve_pid,
                event_epoch=probe.event_epoch,
                python_executable=self._active_python_executable,
                updated_at=utc_now_iso(),
            )
            self._record_history(
                state,
                scope=RestartScope.SERVE_ONLY,
                from_commit=lkg_commit,
                to_commit=target_sha,
                outcome="succeeded",
                detail=f"serve upgraded with event_epoch={probe.event_epoch}",
            )
            save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
            return UpgradeResult(
                outcome="succeeded",
                scope=RestartScope.SERVE_ONLY,
                from_commit=lkg_commit,
                target_commit=target_sha,
                reason="ok",
            )
        except Exception as exc:
            err_msg = _bound_diagnostic_text(str(exc))
            try:
                if new_serve_pid is not None:
                    self._stop_serve(new_serve_pid)
                if checked_out:
                    self._restore_git_commit(lkg_commit)
                if web_build_attempted:
                    self._restore_web_assets(self.engine_repo, lkg_artifact_dir)

                if prev_serve_stopped:
                    self._active_python_executable = lkg_serve_python
                    lkg_started = self._start_serve()
                    lkg_probe = self._probe_health(self.serve_url)
                    restored_pid = lkg_started.pid
                    restored_epoch = lkg_probe.event_epoch or prev_epoch
                else:
                    restored_pid = state.serve_release.pid
                    restored_epoch = prev_epoch
            except Exception as rollback_exc:
                full_reason = _compose_diagnostic_reason(
                    err_msg, f"Serve rollback failed: {rollback_exc}"
                )
                return self._escalate_upgrade(
                    state,
                    scope=RestartScope.SERVE_ONLY,
                    lkg_commit=lkg_commit,
                    target_sha=target_sha,
                    reason=full_reason,
                )

            state.serve_release = ServeReleaseState(
                commit=lkg_commit,
                lkg_commit=state.serve_release.lkg_commit or lkg_commit,
                pid=restored_pid,
                event_epoch=restored_epoch,
                python_executable=lkg_serve_python,
                updated_at=utc_now_iso(),
            )
            self._quarantine_commit(state, target_sha, err_msg)
            self._record_history(
                state,
                scope=RestartScope.SERVE_ONLY,
                from_commit=lkg_commit,
                to_commit=target_sha,
                outcome="rolled_back",
                detail=err_msg,
            )
            save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
            return UpgradeResult(
                outcome="rolled_back",
                scope=RestartScope.SERVE_ONLY,
                from_commit=lkg_commit,
                target_commit=target_sha,
                reason=err_msg,
                quarantined=True,
            )
        finally:
            self._active_python_executable = sys.executable

    def _apply_full_restart(
        self,
        state: SelfEvolveState,
        drift: EngineDriftStatus,
        *,
        current_head: str,
        target_sha: str,
    ) -> UpgradeResult:
        """Execute full fenced drain -> backup -> stage -> smoke -> restart -> verify / rollback."""
        lkg_commit = state.daemon_release.commit or current_head
        prev_serve_epoch = state.serve_release.event_epoch
        manage_serve = self.serve_mode == ServeMode.MANAGED
        lkg_daemon_python = _resolve_valid_python_executable(state.daemon_release.python_executable)
        lkg_serve_python = _resolve_valid_python_executable(
            state.serve_release.python_executable or lkg_daemon_python
        )

        # 0. In managed mode, check serve ownership / port occupancy before drain or Git mutation.
        if manage_serve:
            ownership_err = self._check_managed_serve_ownership(state)
            if ownership_err is not None:
                return UpgradeResult(
                    outcome="aborted",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason=ownership_err,
                    quarantined=False,
                )

        prev_owned_serve_pid = (
            state.serve_release.pid
            if manage_serve
            and state.serve_release.pid is not None
            and self._verify_pid_owned(state.serve_release.pid, "serve")
            else None
        )
        self._active_python_executable = lkg_daemon_python
        self._pending_target_sha = target_sha
        self._pending_lkg_python = lkg_daemon_python
        self._pending_candidate_venv = None

        try:
            # 1. Quiesce via FEAT-055 graceful drain.
            drain_res = self._drain_daemon(self.drain_timeout_sec)
            if not drain_res.drained:
                reason = _bound_diagnostic_text(
                    drain_res.detail or "Graceful daemon drain failed or timed out"
                )
                self._record_history(
                    state,
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    to_commit=target_sha,
                    outcome="aborted",
                    detail=reason,
                )
                save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
                return UpgradeResult(
                    outcome="aborted",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason=reason,
                )

            post_drain_status = self._inspect_daemon()
            if post_drain_status.get("lock_held"):
                reason = "Daemon lock still held after drain reported completion; aborting upgrade"
                self._record_history(
                    state,
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    to_commit=target_sha,
                    outcome="aborted",
                    detail=reason,
                )
                save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
                return UpgradeResult(
                    outcome="aborted",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason=reason,
                )

            # 2. Stop owned serve (managed mode only) & acquire writer fence across all locks.
            if manage_serve:
                self._stop_serve(prev_owned_serve_pid)
            fence = WriterFence(
                workspace_root=self.workspace_root,
                project_contexts=self.project_contexts,
                all_projects=self.all_projects,
            )
            try:
                self._acquire_fence_with_retry(fence)
            except OrchestratorLockError as exc:
                reason = _bound_diagnostic_text(
                    f"Writer fence contended prior to staging/backup; aborting upgrade: {exc}"
                )
                self._active_python_executable = lkg_daemon_python
                lkg_daemon = self._start_daemon()
                lkg_daemon_info = self._inspect_daemon()
                now_iso = utc_now_iso()
                state.daemon_release = DaemonReleaseState(
                    commit=lkg_commit,
                    lkg_commit=state.daemon_release.lkg_commit or lkg_commit,
                    pid=lkg_daemon_info.get("pid") or lkg_daemon.pid,
                    daemon_nonce=lkg_daemon_info.get("daemon_nonce"),
                    python_executable=lkg_daemon_python,
                    updated_at=now_iso,
                )
                if manage_serve:
                    self._active_python_executable = lkg_serve_python
                    lkg_serve = self._start_serve()
                    lkg_probe = self._probe_health(self.serve_url)
                    state.serve_release = ServeReleaseState(
                        commit=state.serve_release.commit or lkg_commit,
                        lkg_commit=state.serve_release.lkg_commit or lkg_commit,
                        pid=lkg_serve.pid,
                        event_epoch=lkg_probe.event_epoch or prev_serve_epoch,
                        python_executable=lkg_serve_python,
                        updated_at=now_iso,
                    )
                self._record_history(
                    state,
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    to_commit=target_sha,
                    outcome="aborted",
                    detail=reason,
                )
                save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
                return UpgradeResult(
                    outcome="aborted",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason=reason,
                    quarantined=False,
                )

            web_changed, pyproject_changed = self._detect_build_flags(lkg_commit, target_sha, drift)
            lkg_artifact_dir = self.artifacts_dir / lkg_commit
            backups: list[ProjectDbBackup] = []
            checked_out = False
            python_env_sync_attempted = False
            web_build_attempted = False
            candidate_daemon_pid: int | None = None
            candidate_serve_pid: int | None = None

            try:
                # 3. Backup all managed project DBs under writer fence.
                backups = self._backup_all_project_dbs(lkg_commit)

                # 4. Isolated stage & pre-start smoke while writers remain fenced.
                self._checkout_fast_forward(target_sha)
                checked_out = True
                if pyproject_changed:
                    python_env_sync_attempted = True
                    self._sync_python_env(self.engine_repo, lkg_artifact_dir)
                if web_changed:
                    web_build_attempted = True
                    self._build_web_assets(self.engine_repo, lkg_artifact_dir)

                smoke = self._run_smoke_check(self.engine_repo)
                if not smoke.passed:
                    raise RuntimeError(f"Pre-start smoke check failed: {smoke.detail}")

                # 5. Release fence, optional pre-dispatch precheck, start candidate daemon (+serve).
                fence.release()

                if self._run_precheck is not None:
                    precheck = self._run_precheck()
                    if not precheck.passed:
                        raise RuntimeError(f"Pre-dispatch precheck failed: {precheck.detail}")

                started_daemon = self._start_daemon()
                candidate_daemon_pid = started_daemon.pid
                if manage_serve:
                    started_serve = self._start_serve()
                    candidate_serve_pid = started_serve.pid

                ok, daemon_info, probe, verify_detail = self._verify_full_restart_window(
                    target_sha=target_sha,
                    prev_serve_epoch=prev_serve_epoch,
                    candidate_daemon_pid=candidate_daemon_pid,
                    candidate_serve_pid=candidate_serve_pid,
                )
                if not ok:
                    raise RuntimeError(f"Post-restart verification failed: {verify_detail}")

                now_iso = utc_now_iso()
                candidate_python = self._active_python_executable
                state.daemon_release = DaemonReleaseState(
                    commit=target_sha,
                    lkg_commit=lkg_commit,
                    pid=daemon_info.get("pid") or candidate_daemon_pid,
                    daemon_nonce=daemon_info.get("daemon_nonce"),
                    python_executable=candidate_python,
                    updated_at=now_iso,
                )
                if manage_serve:
                    state.serve_release = ServeReleaseState(
                        commit=target_sha,
                        lkg_commit=lkg_commit,
                        pid=candidate_serve_pid,
                        event_epoch=probe.event_epoch,
                        python_executable=candidate_python,
                        updated_at=now_iso,
                    )
                self._record_history(
                    state,
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    to_commit=target_sha,
                    outcome="succeeded",
                    detail=(
                        f"daemon+serve upgraded to {target_sha}"
                        if manage_serve
                        else f"daemon upgraded to {target_sha} (serve_mode={self.serve_mode.value})"
                    ),
                )
                save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
                return UpgradeResult(
                    outcome="succeeded",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason="ok",
                    backups=backups,
                )
            except Exception as exc:
                err_msg = _bound_diagnostic_text(str(exc))
                db_rewound = False

                # 6. Strict LKG Rollback & No-Silent-Rewind Guard (fail closed on rollback errors).
                try:
                    stop_errors: list[str] = []
                    if candidate_daemon_pid is not None:
                        try:
                            self._stop_daemon(candidate_daemon_pid)
                        except Exception as stop_exc:
                            stop_errors.append(f"stop_daemon failed: {stop_exc}")
                    if manage_serve and candidate_serve_pid is not None:
                        try:
                            self._stop_serve(candidate_serve_pid)
                        except Exception as stop_exc:
                            stop_errors.append(f"stop_serve failed: {stop_exc}")
                    if stop_errors:
                        raise RuntimeError("; ".join(stop_errors))

                    if not fence.active:
                        self._acquire_fence_with_retry(fence)

                    try:
                        if checked_out:
                            self._restore_git_commit(lkg_commit)
                        if python_env_sync_attempted:
                            self._restore_python_env(self.engine_repo, lkg_artifact_dir)
                        if web_build_attempted:
                            self._restore_web_assets(self.engine_repo, lkg_artifact_dir)

                        # Check No-Silent-Rewind Guard before touching any runtime.db!
                        escalation_reason = self._detect_post_upgrade_work(backups)
                        if escalation_reason is not None:
                            full_reason = _compose_diagnostic_reason(err_msg, escalation_reason)
                            return self._escalate_upgrade(
                                state,
                                scope=RestartScope.FULL_RESTART,
                                lkg_commit=lkg_commit,
                                target_sha=target_sha,
                                reason=full_reason,
                                db_rewound=False,
                                backups=backups,
                            )

                        for item in backups:
                            restore_runtime_db_from_backup(
                                Path(item.backup_path), Path(item.db_path)
                            )
                            db_rewound = True
                    finally:
                        fence.release()

                    self._active_python_executable = lkg_daemon_python
                    lkg_daemon = self._start_daemon()
                    lkg_daemon_info = self._inspect_daemon()
                    rollback_lkg_serve: StartedProcess | None = None
                    rollback_lkg_probe: HealthProbeResult | None = None
                    if manage_serve:
                        self._active_python_executable = lkg_serve_python
                        rollback_lkg_serve = self._start_serve()
                        rollback_lkg_probe = self._probe_health(self.serve_url)
                except Exception as rollback_exc:
                    full_reason = _compose_diagnostic_reason(
                        err_msg, f"Rollback failed: {rollback_exc}"
                    )
                    return self._escalate_upgrade(
                        state,
                        scope=RestartScope.FULL_RESTART,
                        lkg_commit=lkg_commit,
                        target_sha=target_sha,
                        reason=full_reason,
                        db_rewound=db_rewound,
                        backups=backups,
                    )

                now_iso = utc_now_iso()
                state.daemon_release = DaemonReleaseState(
                    commit=lkg_commit,
                    lkg_commit=state.daemon_release.lkg_commit or lkg_commit,
                    pid=lkg_daemon_info.get("pid") or lkg_daemon.pid,
                    daemon_nonce=lkg_daemon_info.get("daemon_nonce"),
                    python_executable=lkg_daemon_python,
                    updated_at=now_iso,
                )
                if (
                    manage_serve
                    and rollback_lkg_serve is not None
                    and rollback_lkg_probe is not None
                ):
                    state.serve_release = ServeReleaseState(
                        commit=lkg_commit,
                        lkg_commit=state.serve_release.lkg_commit or lkg_commit,
                        pid=rollback_lkg_serve.pid,
                        event_epoch=rollback_lkg_probe.event_epoch or prev_serve_epoch,
                        python_executable=lkg_serve_python,
                        updated_at=now_iso,
                    )
                self._quarantine_commit(state, target_sha, err_msg)
                self._record_history(
                    state,
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    to_commit=target_sha,
                    outcome="rolled_back",
                    detail=err_msg,
                )
                save_self_evolve_state(self.state_path, state, state_dir=self.state_dir)
                return UpgradeResult(
                    outcome="rolled_back",
                    scope=RestartScope.FULL_RESTART,
                    from_commit=lkg_commit,
                    target_commit=target_sha,
                    reason=err_msg,
                    quarantined=True,
                    db_rewound=db_rewound,
                    backups=backups,
                )
            finally:
                if fence.active:
                    fence.release()
        finally:
            self._active_python_executable = sys.executable
            self._pending_target_sha = None
            self._pending_lkg_python = None
            self._pending_candidate_venv = None
