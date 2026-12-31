"""Honest isolation-qualified `ResearchBackend` runners (`trusted_local` & `isolated_container`)."""

from __future__ import annotations

import logging
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from forgecruise._safe_files import (
    atomic_write_json_checked,
    ensure_private_dir,
    read_json_nofollow,
)
from forgecruise.config import (
    SENSITIVE_ENV_KEYS,
    ResearchBackendBinding,
    ResearchIsolationMode,
    ResearchPolicyConfig,
    _posix_paths_overlap,
    _validate_canonical_posix_abs_path,
)
from forgecruise.models import utc_now_iso
from forgecruise.ports import ResearchLookupUncertainError
from forgecruise.research.exchange import (
    DEFAULT_MAX_EVENTS_BYTES,
    SealedArtifactBundle,
    StagedExchangePaths,
    read_events_jsonl,
    seal_artifact_bundle,
)
from forgecruise.research.models import (
    DIGEST_RE,
    KEY_RE,
    MAX_BUNDLE_TRIALS,
    ExperimentTrial,
    ResearchArtifactBundle,
    ResearchJob,
    ResearchProgress,
    ResearchRequest,
    compute_research_request_sha,
)
from forgecruise.verify_executors import (
    _is_confirmed_container_absent,
    _validate_env_file_entry,
    build_docker_cli_env,
    inspect_docker_image_id,
    is_digest_pinned_image,
    resolve_docker_bin,
)
from forgecruise.workspace import (
    WorkspaceError,
    build_sanitized_env,
    resolve_verify_passthrough_env,
    run_subprocess_bounded,
)

if TYPE_CHECKING:
    from forgecruise.store import RuntimeStore

logger = logging.getLogger(__name__)

DEFAULT_MAX_LOG_BYTES = 1024 * 1024  # 1 MiB cap per diagnostic stdout/stderr log
DEFAULT_CANCEL_GRACE_SEC = 1.0
DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC = 15.0
DEFAULT_DOCKER_CLEANUP_TIMEOUT_SEC = 15.0
DEFAULT_CONTAINER_CPUS = "2"
DEFAULT_CONTAINER_MEMORY = "4g"
DEFAULT_CONTAINER_PIDS_LIMIT = 256
DEFAULT_CONTAINER_TMPFS_MB = 256

_TERMINAL_JOB_STATES: frozenset[str] = frozenset({"succeeded", "failed", "cancelled"})
_MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]*[bkmgBKMG]?$")
_CONTAINER_USER_RE = re.compile(r"^[0-9]{1,10}:[0-9]{1,10}$")
_SAFE_NAME_CHAR_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_RESERVED_CONTAINER_RESEARCH_PATHS: tuple[str, ...] = (
    "/research",
    "/research/in",
    "/research/scratch",
    "/research/out",
    "/tmp",
)


class ResearchBackendError(RuntimeError):
    """Base error for research backend execution, lookup, collection, or cancellation."""


class ResearchIsolationViolationError(ResearchBackendError):
    """Raised fail-closed when required isolation cannot be supplied by the configured backend."""


class ResearchLaunchError(ResearchBackendError):
    """Raised when pre-launch validation or process/container launch fails."""


class ResearchCancelError(ResearchBackendError):
    """Raised when backend cancellation cannot confirm terminal cleanup."""


def validate_research_dispatch_isolation(
    *,
    policy: ResearchPolicyConfig,
    binding: ResearchBackendBinding,
    adapter_capability: ResearchIsolationMode,
    executes_untrusted_code: bool = True,
) -> None:
    """Enforce honest `trusted_local` vs `isolated_container` dispatch qualification fail-closed.

    `trusted_local` shares OS UID with the host and provides process-group cleanup and
    sanitized environment hygiene only — NOT filesystem, network, or kernel isolation.
    """
    if binding.isolation_mode != adapter_capability:
        raise ResearchIsolationViolationError(
            f"Backend binding declares isolation_mode={binding.isolation_mode.value!r}, "
            f"but adapter capability is {adapter_capability.value!r}; refusing mismatched dispatch."
        )
    if (
        policy.require_isolated_for_untrusted
        and executes_untrusted_code
        and adapter_capability != ResearchIsolationMode.ISOLATED_CONTAINER
    ):
        raise ResearchIsolationViolationError(
            "Refusing dispatch: research_policy.require_isolated_for_untrusted=True requires "
            "an 'isolated_container' backend for untrusted generated code or restricted offline "
            "readers. 'trusted_local' shares the host OS UID and provides process-group cleanup "
            "and env hygiene only — never silently downgrading isolation."
        )


def _safe_file_stem(identifier: str, *, label: str) -> str:
    cleaned = identifier.strip()
    if not cleaned or not KEY_RE.fullmatch(cleaned) or "/" in cleaned or ".." in cleaned:
        raise ResearchBackendError(f"Invalid {label}: {identifier!r}")
    return _SAFE_NAME_CHAR_RE.sub("_", cleaned)


def _read_linux_proc_stat(pid: int) -> tuple[str, int, str] | None:
    """Return `(state_char, ppid, start_time_ticks)` from `/proc/<pid>/stat`, or None."""
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as exc:
        raise ResearchLookupUncertainError(f"Cannot inspect {stat_path}: {exc}") from exc
    rparen = raw.rfind(")")
    fields = raw[rparen + 1 :].strip().split()
    # After `(comm)`: field[0]=state (3), field[1]=ppid (4), field[19]=starttime (22).
    if rparen == -1 or len(fields) < 20 or not fields[1].isdigit() or not fields[19].isdigit():
        raise ResearchLookupUncertainError(f"Malformed {stat_path}")
    return fields[0], int(fields[1]), fields[19]


def _select_root_handle_pid(matched_pids: Sequence[int]) -> int:
    """Select the root ancestor PID (e.g. `_supervise.py`) from handle-bearing PIDs."""
    pid_set = set(matched_pids)
    candidates: list[tuple[int, int, int]] = []
    for pid in matched_pids:
        info = _read_linux_proc_stat(pid)
        if info is None:
            candidates.append((1, 2**62, pid))
            continue
        _state, ppid, start_ticks = info
        is_non_root = 1 if ppid in pid_set else 0
        try:
            start_int = int(start_ticks)
        except ValueError:
            start_int = 2**62
        candidates.append((is_non_root, start_int, pid))
    candidates.sort()
    return candidates[0][2]


def _is_pid_matching_alive(pid: int, start_marker: str | None) -> bool:
    """Return True iff `pid` is alive (non-zombie) and matches `start_marker` on Linux."""
    if pid <= 1:
        return False
    if sys.platform == "linux":
        info = _read_linux_proc_stat(pid)
        if info is None:
            return False
        state_char, _ppid, observed_start = info
        if state_char == "Z":
            return False
        return observed_start == start_marker
    try:
        # Non-Linux launches use a dedicated process group. A dead leader does
        # not prove its children have stopped writing.
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _has_host_handle(pid: int, job_handle: str) -> bool:
    env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\x00")
    # A container visible in host procfs also receives the public job handle.
    return (
        f"FORGECRUISE_RESEARCH_HANDLE={job_handle}".encode() in env
        and b"FORGECRUISE_RESEARCH_IN_DIR=/research/in" not in env
    )


def _scan_proc_for_handle(record: Mapping[str, Any]) -> tuple[list[int], bool]:
    """Scan `/proc/[0-9]*/environ` on Linux for `FORGECRUISE_RESEARCH_HANDLE=<job_handle>`.

    Returns `(matching_live_pids, proc_available)`.
    """
    if sys.platform != "linux":
        return [], False
    job_handle = record["job_handle"]
    not_before = record.get("launch_ticks", 0)
    if type(not_before) is not int or not_before < 0:
        return [], False
    proc_root = Path("/proc")
    if not (proc_root / "self/stat").is_file():
        return [], False
    self_pid = os.getpid()
    found: list[int] = []
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return [], False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid == self_pid:
            continue
        try:
            if entry.stat().st_uid != os.geteuid():
                continue
            info = _read_linux_proc_stat(pid)
            # Processes predating intent cannot be our worker. Avoid reading
            # unrelated environments, including non-dumpable desktop services.
            if info is None or info[0] == "Z" or int(info[2]) < not_before:
                continue
            if _has_host_handle(pid, job_handle):
                found.append(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # A same-UID peer can deny environ reads (e.g. a non-dumpable agent).
            # The recorded PID is checked separately by start time, without environ.
            continue
        except (OSError, ResearchLookupUncertainError) as exc:
            logger.debug("Unable to inspect process %d: %s", pid, exc)
            return [], False
    return found, True


def _recover_process(record: dict[str, Any]) -> bool:
    """Resolve the host supervisor or Docker CLI after losing its Popen object."""
    pid = record.get("pid")
    marker = record.get("start_marker")
    if isinstance(pid, int) and pid > 1:
        alive = _is_pid_matching_alive(pid, marker)
        if alive or sys.platform != "linux":
            return alive

    handle = record["job_handle"]
    matches, proc_ok = _scan_proc_for_handle(record)
    if not proc_ok:
        raise ResearchLookupUncertainError(f"Unable to inspect /proc for {handle!r}")
    if not matches:
        return False
    root = _select_root_handle_pid(matches)
    info = _read_linux_proc_stat(root)
    if info is None or info[0] == "Z":
        raise ResearchLookupUncertainError(f"Process disappeared during recovery of {handle!r}")
    # Bind the sampled start time to a live handle-bearing process even if the
    # original PID was recycled between enumeration and selection.
    confirmed, proc_ok = _scan_proc_for_handle(record)
    if not proc_ok or root not in confirmed or not _is_pid_matching_alive(root, info[2]):
        raise ResearchLookupUncertainError(
            f"Process identity changed during recovery of {handle!r}"
        )
    record.update(pid=root, start_marker=info[2])
    return True


def _record_spawned_process(record: dict[str, Any], pid: int) -> None:
    """Keep launch intent recoverable by handle until a live PID can be pinned."""
    marker = None
    if sys.platform == "linux":
        try:
            info = _read_linux_proc_stat(pid)
        except ResearchLookupUncertainError:
            # The Popen watcher still owns the child and must capture its exit.
            return
        if info is None or info[0] == "Z":
            return
        marker = info[2]
    record.update(pid=pid, start_marker=marker, state="running", substate="executing")


def _stop_host_processes(
    record: Mapping[str, Any], grace: float, proc: subprocess.Popen[bytes] | None = None
) -> None:
    """Stop pinned host processes and handle-bearing survivors before confirming cleanup."""
    pid = record.get("pid")
    marker = record.get("start_marker")
    handle = record["job_handle"]

    def live_targets() -> set[int]:
        if sys.platform != "linux":
            # Every worker starts a session. The group can outlive its leader.
            if proc is not None:
                proc.poll()  # Reap our child before testing group existence.
                pgid = proc.pid
            else:
                pgid = pid
            if not isinstance(pgid, int) or pgid <= 1:
                raise ResearchCancelError(f"Cannot confirm process group for {handle!r}")
            return {pgid} if _is_pid_matching_alive(pgid, None) else set()
        matches, ok = _scan_proc_for_handle(record)
        targets = set(matches)
        if isinstance(pid, int) and pid > 1 and _is_pid_matching_alive(pid, marker):
            targets.add(pid)
        elif not ok:
            # Still signal a pinned live worker, but never confirm cleanup without a scan.
            raise ResearchCancelError(f"Cannot cancel {handle!r}: /proc handle scan unavailable")
        return targets

    try:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            targets = live_targets()
            if not targets:
                return
            supervised = (
                sys.platform == "linux"
                and record.get("isolation_mode") == ResearchIsolationMode.TRUSTED_LOCAL.value
            )
            if supervised:
                # _supervise.py owns detached children, including those with a clean
                # environment. Never SIGKILL it before it has reaped every child.
                if sig == signal.SIGKILL:
                    break
                targets = {pid if pid in targets else _select_root_handle_pid(tuple(targets))}
            for target in targets:
                with suppress(ProcessLookupError, FileNotFoundError):
                    if sys.platform != "linux":
                        os.killpg(target, sig)
                        continue
                    # Pin before rechecking identity so PID recycling cannot redirect the signal.
                    fd = os.pidfd_open(target)
                    try:
                        if (
                            target == pid and _is_pid_matching_alive(target, marker)
                        ) or _has_host_handle(target, handle):
                            signal.pidfd_send_signal(fd, sig)
                    finally:
                        os.close(fd)
            deadline = time.monotonic() + (
                max(grace, DEFAULT_CANCEL_GRACE_SEC) if supervised else grace
            )
            while time.monotonic() < deadline:
                # A dying process can briefly deny environ reads before becoming a zombie.
                time.sleep(0.02)
                with suppress(ResearchCancelError):
                    if not live_targets():
                        return
        if live_targets():
            raise ResearchCancelError(f"Failed to confirm termination of {handle!r}")
    except (OSError, ResearchLookupUncertainError) as exc:
        raise ResearchCancelError(f"Cannot confirm cancellation of {handle!r}: {exc}") from exc


def _parse_job_record(raw: Mapping[str, Any], *, attempt_id: str) -> dict[str, Any]:
    required_str = ("attempt_id", "backend", "job_handle", "request_sha", "state")
    for field_name in required_str:
        val = raw.get(field_name)
        if not isinstance(val, str) or not val.strip():
            raise ResearchLookupUncertainError(
                f"Corrupt research job metadata for {attempt_id!r}: missing {field_name!r}"
            )
    if raw["attempt_id"] != attempt_id:
        raise ResearchLookupUncertainError(
            f"Corrupt research job metadata for {attempt_id!r}: "
            f"mismatched attempt_id {raw['attempt_id']!r}"
        )
    if not DIGEST_RE.fullmatch(raw["request_sha"]):
        raise ResearchLookupUncertainError(
            f"Corrupt research job metadata for {attempt_id!r}: invalid request_sha"
        )
    if raw["state"] not in {"launching", "running", "succeeded", "failed", "cancelled"}:
        raise ResearchLookupUncertainError(
            f"Corrupt research job metadata for {attempt_id!r}: invalid state {raw['state']!r}"
        )
    if "cli_exit_code" in raw and type(raw["cli_exit_code"]) is not int:
        raise ResearchLookupUncertainError(
            f"Corrupt research job metadata for {attempt_id!r}: invalid cli_exit_code"
        )
    epoch = raw.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise ResearchLookupUncertainError(
            f"Corrupt research job metadata for {attempt_id!r}: invalid epoch {epoch!r}"
        )
    return dict(raw)


def _record_to_research_job(record: Mapping[str, Any]) -> ResearchJob:
    return ResearchJob(
        attempt_id=str(record["attempt_id"]),
        backend=str(record["backend"]),
        job_handle=str(record["job_handle"]),
        request_sha=str(record["request_sha"]),
        state=record["state"],
        started_at=record.get("started_at"),
        finished_at=record.get("finished_at"),
        exit_code=record.get("exit_code"),
        detail=record.get("detail"),
    )


class _BaseFileExchangeResearchAdapter:
    """Shared durable job-record, handle indexing, events, and sealing logic for adapters."""

    isolation_capability: ResearchIsolationMode

    def __init__(
        self,
        *,
        backend_name: str,
        binding: ResearchBackendBinding,
        policy: ResearchPolicyConfig,
        state_root: Path,
        store: RuntimeStore | None = None,
        exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
        exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
        executes_untrusted_code: bool = True,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
        on_launch_intent_persisted: Callable[[ResearchJob], None] | None = None,
    ) -> None:
        if not KEY_RE.fullmatch(backend_name):
            raise ValueError(f"Invalid backend_name: {backend_name!r}")
        if max_log_bytes < 1024:
            raise ValueError("max_log_bytes must be at least 1024 bytes")
        self._backend_name = backend_name
        self._binding = binding
        self._policy = policy
        self._state_root = Path(state_root)
        self._jobs_dir = self._state_root / "jobs"
        self._handles_dir = self._state_root / "handles"
        self._logs_dir = self._state_root / "logs"
        self._store_blobs_root = self._state_root / "sealed"
        self._store = store
        self._exchange_paths: dict[str, StagedExchangePaths] = dict(exchange_paths or {})
        self._exchange_resolver = exchange_resolver
        self._executes_untrusted_code = bool(executes_untrusted_code)
        self._max_log_bytes = int(max_log_bytes)
        self._cancel_grace_sec = max(0.05, float(cancel_grace_sec))
        self._on_launch_intent_persisted = on_launch_intent_persisted
        self._lock = threading.RLock()
        self._ensure_state_dirs()

    def _ensure_state_dirs(self) -> None:
        ensure_private_dir(self._state_root, mode=0o700)
        ensure_private_dir(self._jobs_dir, mode=0o700)
        ensure_private_dir(self._handles_dir, mode=0o700)
        ensure_private_dir(self._logs_dir, mode=0o700)
        ensure_private_dir(self._store_blobs_root, mode=0o700)

    def register_exchange(self, attempt_id: str, staged: StagedExchangePaths) -> None:
        """Register pre-staged exchange paths for `attempt_id`."""
        with self._lock:
            self._exchange_paths[attempt_id] = staged

    def _resolve_exchange(self, request: ResearchRequest) -> StagedExchangePaths:
        staged = self._exchange_paths.get(request.attempt_id)
        if staged is not None:
            return staged
        if self._exchange_resolver is not None:
            resolved = self._exchange_resolver(request)
            self._exchange_paths[request.attempt_id] = resolved
            return resolved
        raise ResearchLaunchError(
            f"No staged exchange registered for attempt_id={request.attempt_id!r}"
        )

    def _job_record_path(self, attempt_id: str) -> Path:
        stem = _safe_file_stem(attempt_id, label="attempt_id")
        return self._jobs_dir / f"{stem}.json"

    def _handle_index_path(self, job_handle: str) -> Path:
        stem = _safe_file_stem(job_handle, label="job_handle")
        return self._handles_dir / f"{stem}.json"

    def _write_record(self, record: dict[str, Any]) -> None:
        attempt_id = str(record["attempt_id"])
        job_handle = str(record["job_handle"])
        atomic_write_json_checked(
            self._handle_index_path(job_handle),
            {"attempt_id": attempt_id, "job_handle": job_handle},
            state_dir=self._state_root,
        )
        atomic_write_json_checked(
            self._job_record_path(attempt_id),
            record,
            state_dir=self._state_root,
        )

    def _read_record_by_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        if (
            not self._jobs_dir.exists()
            or self._jobs_dir.is_symlink()
            or not self._jobs_dir.is_dir()
        ):
            raise ResearchLookupUncertainError(
                f"Research jobs directory is missing, unsafe, or unavailable: {self._jobs_dir}"
            )
        try:
            path = self._job_record_path(attempt_id)
        except ResearchBackendError as exc:
            raise ResearchLookupUncertainError(str(exc)) from exc
        parsed, exists, err = read_json_nofollow(path)
        if err is not None:
            raise ResearchLookupUncertainError(
                f"Unable to read research job metadata for {attempt_id!r}: {err}"
            )
        if not exists or parsed is None:
            if self._store is not None:
                attempt_rec = self._store.get_research_attempt(attempt_id)
                if attempt_rec is not None and (
                    attempt_rec.substate != "staging"
                    or attempt_rec.request_sha is not None
                    or attempt_rec.job_handle is not None
                ):
                    raise ResearchLookupUncertainError(
                        f"SQLite records attempt {attempt_id!r} in substate="
                        f"{attempt_rec.substate!r} (request_sha={attempt_rec.request_sha!r}), "
                        f"but local job metadata {path} is missing; absence unconfirmed."
                    )
            return None
        record = _parse_job_record(parsed, attempt_id=attempt_id)
        if (
            record.get("isolation_mode") != self.isolation_capability.value
            or record["backend"] != self._backend_name
        ):
            raise ResearchLookupUncertainError(
                f"Persisted backend or isolation_mode mismatch for {attempt_id!r}"
            )
        # Older timeout watchers reported terminal failure before cleanup was confirmed.
        if record.get("cancel_unconfirmed") and not record.get("cancellation_confirmed"):
            record.update(state="running", substate="executing", finished_at=None)
        return record

    def _resolve_attempt_id_for_handle(self, job_handle: str) -> str:
        path = self._handle_index_path(job_handle)
        parsed, exists, err = read_json_nofollow(path)
        if not exists and err is None and not self._jobs_dir.is_symlink():
            # Older writers could crash after publishing the job but before its index.
            for candidate in self._jobs_dir.glob("*.json"):
                job, _, error = read_json_nofollow(candidate)
                if not error and job and job.get("job_handle") == job_handle:
                    rec = _parse_job_record(job, attempt_id=str(job.get("attempt_id")))
                    if self._job_record_path(rec["attempt_id"]) == candidate:
                        return str(rec["attempt_id"])
        if err is not None or parsed is None or parsed.get("job_handle") != job_handle:
            raise ResearchBackendError(f"Unknown or unreadable research job_handle: {job_handle!r}")
        attempt_id = parsed.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ResearchBackendError(f"Corrupt job_handle index for {job_handle!r}")
        return attempt_id

    def _read_record_by_handle(self, job_handle: str) -> dict[str, Any]:
        attempt_id = self._resolve_attempt_id_for_handle(job_handle)
        rec = self._read_record_by_attempt(attempt_id)
        if rec is None or rec["job_handle"] != job_handle:
            raise ResearchBackendError(f"Research job record missing for {job_handle!r}")
        return rec

    def _persist_launch_intent(
        self,
        *,
        request: ResearchRequest,
        request_sha: str,
        job_handle: str,
        staged: StagedExchangePaths,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Durably persist launch intent (`substate='launching'`) strictly before spawn."""
        now = utc_now_iso()
        deadline_epoch_s = time.time() + float(request.effective_budget.wall_seconds)
        store_dir = self._store_blobs_root / _safe_file_stem(request.attempt_id, label="attempt_id")
        policy_trials = self._policy.max_budget.trials if self._policy.max_budget else 0
        record: dict[str, Any] = {
            "attempt_id": request.attempt_id,
            "epoch": request.epoch,
            "backend": self._backend_name,
            "job_handle": job_handle,
            "request_sha": request_sha,
            "isolation_mode": self.isolation_capability.value,
            "state": "launching",
            "substate": "launching",
            "started_at": now,
            "finished_at": None,
            "exit_code": None,
            "detail": None,
            "cancellation_confirmed": False,
            "deadline_epoch_s": deadline_epoch_s,
            "max_output_bytes": request.effective_budget.output_bytes,
            "max_trials": min(
                request.effective_budget.trials or MAX_BUNDLE_TRIALS,
                policy_trials or MAX_BUNDLE_TRIALS,
                MAX_BUNDLE_TRIALS,
            ),
            "task_mode": request.contract.task.mode,
            "exchange_root": str(staged.root),
            "in_dir": str(staged.in_dir),
            "scratch_dir": str(staged.scratch_dir),
            "out_dir": str(staged.out_dir),
            "events_path": str(staged.events_path),
            "controller_store_dir": str(store_dir),
            "prior_seq_hashes": {},
            **(dict(extra) if extra else {}),
        }
        if sys.platform == "linux":
            # Same boot-relative clock and units as /proc/<pid>/stat field 22.
            record["launch_ticks"] = (
                time.clock_gettime_ns(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK") // 10**9
            )
        if self._store is not None:
            updated = self._store.finalize_research_prelaunch(
                request.attempt_id,
                request.epoch,
                request_sha=request_sha,
                job_handle=job_handle,
            )
            if updated is None:
                raise ResearchLaunchError(
                    f"Store CAS finalize_research_prelaunch rejected {request.attempt_id!r} "
                    f"(epoch={request.epoch}); refusing to spawn duplicate or stale attempt."
                )
            if updated.deadline_at:
                record["deadline_epoch_s"] = min(
                    deadline_epoch_s,
                    datetime.fromisoformat(updated.deadline_at).timestamp(),
                    datetime.fromisoformat(updated.created_at).timestamp()
                    + request.effective_budget.wall_seconds,
                )
        self._write_record(record)
        if self._on_launch_intent_persisted is not None:
            self._on_launch_intent_persisted(_record_to_research_job(record))
        return record

    def events(
        self,
        job_handle: str,
        *,
        after_seq: int = 0,
    ) -> Sequence[ResearchProgress | ExperimentTrial]:
        """Read ordered, hash-verified progress/trial events strictly after `after_seq`."""
        with self._lock:
            record = self._read_record_by_handle(job_handle)
            events_path = Path(str(record["events_path"]))
            raw_priors = record.get("prior_seq_hashes") or {}
            priors = {int(k): str(v) for k, v in raw_priors.items()}
            res = read_events_jsonl(
                events_path,
                after_seq=after_seq,
                max_trials=record.get("max_trials", MAX_BUNDLE_TRIALS),
                max_bytes=min(DEFAULT_MAX_EVENTS_BYTES, int(record["max_output_bytes"])),
                prior_seq_hashes=priors,
                require_complete=False,
                require_no_gaps=False,
            )
            if res.seq_hashes != priors:
                record["prior_seq_hashes"] = {str(k): v for k, v in sorted(res.seq_hashes.items())}
                self._write_record(record)
            return res.events

    def collect_sealed(self, job_handle: str) -> SealedArtifactBundle:
        """Seal `out/` into immutable controller storage strictly after writer termination."""
        current = self.status(job_handle)
        with self._lock:
            record = self._read_record_by_handle(job_handle)
            if record.get("cancel_unconfirmed"):
                raise ResearchBackendError(
                    f"Cannot collect artifacts for {job_handle!r}: wall-clock cancellation "
                    "was unconfirmed and the writer may still be mutating out/."
                )
            if current.state not in _TERMINAL_JOB_STATES:
                raise ResearchBackendError(
                    f"Cannot collect artifacts for {job_handle!r} while job is still "
                    f"{current.state!r}; wait for writer termination or cancel first."
                )
            out_dir = Path(str(record["out_dir"]))
            store_dir = Path(str(record["controller_store_dir"]))
            raw_priors = record.get("prior_seq_hashes") or {}
            priors = {int(k): str(v) for k, v in raw_priors.items()}
            task_mode: Literal["A", "B", "C"] | None = record.get("task_mode")
            sealed = seal_artifact_bundle(
                out_dir,
                store_dir,
                expected_request_sha=str(record["request_sha"]),
                max_output_bytes=int(record["max_output_bytes"]),
                max_trials=record.get("max_trials", MAX_BUNDLE_TRIALS),
                prior_seq_hashes=priors,
                task_mode=task_mode,
            )
            record["prior_seq_hashes"] = {
                str(k): v for k, v in sorted(sealed.events_result.seq_hashes.items())
            }
            self._write_record(record)
            return sealed

    def collect(self, job_handle: str) -> ResearchArtifactBundle:
        """Collect and return the immutable `ResearchArtifactBundle` for `job_handle`."""
        return self.collect_sealed(job_handle).bundle

    def _cancel_on_timeout(self, job_handle: str) -> None:
        # Publish the uncertainty before stopping the client. Concurrent polls must
        # not interpret its exit as confirmation that all writers are gone.
        with self._lock:
            record = self._read_record_by_handle(job_handle)
            if record["state"] in _TERMINAL_JOB_STATES:
                return
            record.update(
                cancel_unconfirmed=True,
                cancellation_confirmed=False,
                detail="wall_seconds budget exceeded; cancel unconfirmed",
            )
            self._write_record(record)
        for attempt in range(3):
            try:
                self.cancel(job_handle, reason="wall_seconds budget exceeded")
                return
            except (ResearchBackendError, ResearchLookupUncertainError, OSError) as exc:
                logger.warning(
                    "Timeout cancel attempt %d/3 failed for %s: %s", attempt + 1, job_handle, exc
                )
                if attempt < 2:
                    time.sleep(0.1)
        # Keep the Popen handle and nonterminal record for explicit cancellation.

    def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:  # pragma: no cover
        raise NotImplementedError

    def status(self, job_handle: str) -> ResearchJob:  # pragma: no cover - overridden
        raise NotImplementedError


def _drain_pipe_capped(pipe: Any, dest_path: Path, *, max_bytes: int) -> None:
    """Drain a subprocess pipe without deadlocking while capping log bytes written to disk."""
    written = 0
    truncated = False
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(dest_path, flags, 0o600)
    try:
        while True:
            chunk = pipe.read(16384)
            if not chunk:
                break
            if written < max_bytes:
                remaining = max_bytes - written
                piece = chunk[:remaining]
                os.write(fd, piece)
                written += len(piece)
                if len(chunk) > remaining and not truncated:
                    truncated = True
                    with suppress(OSError):
                        os.write(fd, b"\n[forgecruise: diagnostic log truncated at byte cap]\n")
            elif not truncated:
                truncated = True
                with suppress(OSError):
                    os.write(fd, b"\n[forgecruise: diagnostic log truncated at byte cap]\n")
    finally:
        with suppress(OSError):
            os.close(fd)
        with suppress(OSError):
            pipe.close()


class LocalProcessResearchAdapter(_BaseFileExchangeResearchAdapter):
    """Honest `trusted_local` research runner using `_supervise.py` and sanitized env.

    Security contract: `trusted_local` executes under the host OS UID and provides
    process-group cleanup (`PR_SET_CHILD_SUBREAPER`) and environment hygiene ONLY —
    it makes ZERO claims of filesystem, network, or kernel/resource isolation.
    Refuses dispatch fail-closed whenever `require_isolated_for_untrusted` applies.
    """

    isolation_capability: ResearchIsolationMode = ResearchIsolationMode.TRUSTED_LOCAL

    def __init__(
        self,
        *,
        backend_name: str,
        binding: ResearchBackendBinding,
        policy: ResearchPolicyConfig,
        state_root: Path,
        store: RuntimeStore | None = None,
        exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
        exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
        executes_untrusted_code: bool = True,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
        on_launch_intent_persisted: Callable[[ResearchJob], None] | None = None,
    ) -> None:
        super().__init__(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            executes_untrusted_code=executes_untrusted_code,
            max_log_bytes=max_log_bytes,
            cancel_grace_sec=cancel_grace_sec,
            on_launch_intent_persisted=on_launch_intent_persisted,
        )
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._watchers: dict[str, threading.Thread] = {}

    def _validate_executable(self) -> str:
        if not self._binding.executable:
            raise ResearchLaunchError(
                f"LocalProcessResearchAdapter binding for {self._backend_name!r} "
                "requires an absolute 'executable' in local.yaml backend_bindings."
            )
        exe_path = Path(self._binding.executable)
        if not exe_path.is_absolute() or ".." in exe_path.parts:
            raise ResearchLaunchError(f"Invalid backend executable path: {exe_path}")
        if not exe_path.is_file() or not os.access(exe_path, os.X_OK):
            raise ResearchLaunchError(
                f"Configured backend executable is missing or not executable: {exe_path}"
            )
        return str(exe_path)

    def _build_env(
        self,
        *,
        request: ResearchRequest,
        request_sha: str,
        job_handle: str,
        staged: StagedExchangePaths,
    ) -> dict[str, str]:
        scratch_home = staged.scratch_dir / ".fc-home"
        scratch_tmp = staged.scratch_dir / ".fc-tmp"
        ensure_private_dir(scratch_home, mode=0o700)
        ensure_private_dir(scratch_tmp, mode=0o700)

        extra_env: dict[str, str] = {
            "TMPDIR": str(scratch_tmp),
            "TEMP": str(scratch_tmp),
            "TMP": str(scratch_tmp),
            "FORGECRUISE_RESEARCH_IN_DIR": str(staged.in_dir),
            "FORGECRUISE_RESEARCH_OUT_DIR": str(staged.out_dir),
            "FORGECRUISE_RESEARCH_SCRATCH_DIR": str(staged.scratch_dir),
            "FORGECRUISE_RESEARCH_REQUEST_PATH": str(staged.request_path),
            "FORGECRUISE_RESEARCH_ATTEMPT_ID": request.attempt_id,
            "FORGECRUISE_RESEARCH_REQUEST_SHA": request_sha,
            "FORGECRUISE_RESEARCH_HANDLE": job_handle,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if self._binding.env_allowlist:
            try:
                passthrough = resolve_verify_passthrough_env(
                    os.environ,
                    verify_env_passthrough=self._binding.env_allowlist,
                )
            except WorkspaceError as exc:
                raise ResearchLaunchError(str(exc)) from exc
            extra_env.update(passthrough)

        return build_sanitized_env(
            include_engine_python=False,
            isolated_home=scratch_home,
            extra_env=extra_env,
        )

    def _watch_process(
        self,
        *,
        attempt_id: str,
        job_handle: str,
        proc: subprocess.Popen[bytes],
        deadline_monotonic: float,
    ) -> None:
        stem = _safe_file_stem(attempt_id, label="attempt_id")
        out_t = threading.Thread(
            target=_drain_pipe_capped,
            args=(proc.stdout, self._logs_dir / f"{stem}.stdout.log"),
            kwargs={"max_bytes": self._max_log_bytes},
            daemon=True,
        )
        err_t = threading.Thread(
            target=_drain_pipe_capped,
            args=(proc.stderr, self._logs_dir / f"{stem}.stderr.log"),
            kwargs={"max_bytes": self._max_log_bytes},
            daemon=True,
        )
        out_t.start()
        err_t.start()

        timed_out = False
        while True:
            rc = proc.poll()
            if rc is not None and (
                sys.platform == "linux" or not _is_pid_matching_alive(proc.pid, None)
            ):
                break
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                timed_out = True
                self._cancel_on_timeout(job_handle)
                break
            time.sleep(min(0.05, remaining))

        out_t.join(timeout=2.0)
        err_t.join(timeout=2.0)

        if timed_out:
            return

        exit_code = proc.returncode if proc.returncode is not None else 1
        with self._lock:
            self._procs.pop(attempt_id, None)
            rec = self._read_record_by_attempt(attempt_id)
            if rec is None or rec["state"] in _TERMINAL_JOB_STATES:
                return
            rec["exit_code"] = int(exit_code)
            rec["finished_at"] = utc_now_iso()
            if exit_code == 0:
                rec["state"] = "succeeded"
                rec["substate"] = "collecting"
            else:
                rec["state"] = "failed"
                rec["substate"] = "failed"
                rec["detail"] = f"Local research process exited with status {exit_code}"
            self._write_record(rec)

    def ensure_started(self, request: ResearchRequest) -> ResearchJob:
        """Idempotently start or attach to the supervised `trusted_local` process."""
        validate_research_dispatch_isolation(
            policy=self._policy,
            binding=self._binding,
            adapter_capability=self.isolation_capability,
            executes_untrusted_code=self._executes_untrusted_code,
        )
        request_sha = compute_research_request_sha(request)

        with self._lock:
            existing = self.lookup(request.attempt_id, request_sha=request_sha)
            if existing is not None:
                if existing.state in {"running", "succeeded", "failed", "cancelled"}:
                    return existing
                # Launch intent was persisted before a prior crash; never double-spawn blindly.
                raise ResearchLaunchError(
                    f"Existing launching intent found for {request.attempt_id!r} "
                    f"(job_handle={existing.job_handle!r}); reconcile or cancel before relaunch."
                )

            staged = self._resolve_exchange(request)
            executable = self._validate_executable()
            job_handle = f"local:{request.attempt_id[:64]}:e{request.epoch}:{request_sha[:32]}"

            argv: list[str] = [executable, *self._binding.fixed_argv]
            if sys.platform == "linux":
                supervise_script = str(Path(__file__).resolve().parent.parent / "_supervise.py")
                argv = [sys.executable, "-I", "-S", supervise_script, *argv]

            env = self._build_env(
                request=request,
                request_sha=request_sha,
                job_handle=job_handle,
                staged=staged,
            )
            record = self._persist_launch_intent(
                request=request,
                request_sha=request_sha,
                job_handle=job_handle,
                staged=staged,
                extra={"pid": None, "start_marker": None},
            )

            try:
                remaining = record["deadline_epoch_s"] - time.time()
                if remaining <= 0:
                    raise TimeoutError("Research deadline expired before spawn")
                deadline_mono = time.monotonic() + remaining
                proc = subprocess.Popen(
                    argv,
                    cwd=staged.scratch_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError as exc:
                record["state"] = "failed"
                record["substate"] = "failed"
                record["finished_at"] = utc_now_iso()
                record["detail"] = f"Failed to spawn local research backend: {exc}"
                self._write_record(record)
                raise ResearchLaunchError(record["detail"]) from exc

            _record_spawned_process(record, proc.pid)
            self._write_record(record)

            self._procs[request.attempt_id] = proc
            watcher = threading.Thread(
                target=self._watch_process,
                kwargs={
                    "attempt_id": request.attempt_id,
                    "job_handle": job_handle,
                    "proc": proc,
                    "deadline_monotonic": deadline_mono,
                },
                daemon=True,
            )
            self._watchers[request.attempt_id] = watcher
            watcher.start()
            return _record_to_research_job(record)

    def lookup(
        self,
        attempt_id: str,
        *,
        request_sha: str | None = None,
        epoch: int | None = None,
    ) -> ResearchJob | None:
        """Return known job, `None` ONLY on confirmed absence, or raise UncertainError."""
        with self._lock:
            record = self._read_record_by_attempt(attempt_id)
            if record is None:
                return None
            if request_sha is not None and record["request_sha"] != request_sha:
                raise ResearchLookupUncertainError(
                    f"Research attempt {attempt_id!r} persisted request_sha "
                    f"{record['request_sha']!r} != requested {request_sha!r}"
                )
            if epoch is not None and record["epoch"] != epoch:
                raise ResearchLookupUncertainError(
                    f"Research attempt {attempt_id!r} persisted epoch "
                    f"{record['epoch']} != requested {epoch}"
                )

            if record.get("cancel_unconfirmed") or record["state"] in _TERMINAL_JOB_STATES:
                return _record_to_research_job(record)

            # Check in-process Popen handle first to avoid racing with _watch_process.
            proc = self._procs.get(attempt_id)
            if proc is not None:
                rc = proc.poll()
                if rc is None or (
                    sys.platform != "linux" and _is_pid_matching_alive(proc.pid, None)
                ):
                    return _record_to_research_job(record)
                self._procs.pop(attempt_id, None)
                record["exit_code"] = int(rc)
                record["finished_at"] = utc_now_iso()
                if rc == 0:
                    record["state"] = "succeeded"
                    record["substate"] = "collecting"
                else:
                    record["state"] = "failed"
                    record["substate"] = "failed"
                    record["detail"] = f"Local research process exited with status {rc}"
                self._write_record(record)
                return _record_to_research_job(record)

            if _recover_process(record):
                record.update(state="running", substate="executing")
                self._write_record(record)
            elif record["state"] != "launching":
                refreshed = self._read_record_by_attempt(attempt_id)
                if refreshed is not None and refreshed["state"] in _TERMINAL_JOB_STATES:
                    return _record_to_research_job(refreshed)
                record.update(
                    state="failed",
                    substate="failed",
                    finished_at=utc_now_iso(),
                    detail="Supervised local process terminated without controller exit capture",
                )
                self._write_record(record)
            return _record_to_research_job(record)

    def status(self, job_handle: str) -> ResearchJob:
        """Return live or terminal status snapshot for `job_handle`."""
        with self._lock:
            attempt_id = self._resolve_attempt_id_for_handle(job_handle)
            job = self.lookup(attempt_id)
            if job is None:
                raise ResearchBackendError(f"Research job disappeared: {job_handle!r}")
            return job

    def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
        """Wait for the Linux subreaper or confirm the entire process group exited."""
        with self._lock:
            record = self._read_record_by_handle(job_handle)
            if record["state"] == "cancelled" and record.get("cancellation_confirmed"):
                return _record_to_research_job(record)

            attempt_id = str(record["attempt_id"])
            proc = self._procs.get(attempt_id)
            _stop_host_processes(record, self._cancel_grace_sec, proc)
            if proc is not None:
                try:
                    proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    raise ResearchCancelError(
                        f"Cannot confirm local exit for {job_handle!r}"
                    ) from exc
                self._procs.pop(attempt_id, None)

            record["state"] = "cancelled"
            record["substate"] = "cancelled"
            record["finished_at"] = record.get("finished_at") or utc_now_iso()
            record["cancellation_confirmed"] = True
            record["cancel_unconfirmed"] = False
            record["detail"] = reason.strip() or "Cancelled by controller"
            self._write_record(record)
            return _record_to_research_job(record)


class ContainerResearchAdapter(_BaseFileExchangeResearchAdapter):
    """Qualified `isolated_container` research adapter using hardened `docker run` primitives.

    Enforces:
    - `@sha256:` digest-pinned image with `--pull=never`
    - `--rm --init --cap-drop=ALL --security-opt=no-new-privileges:true`
    - `--network none` (default-denied egress) & `--read-only` rootfs + bounded `/tmp` tmpfs
    - Read-only `in/` mount, disposable `scratch/`, quota-bounded `out/`
    - Explicit CPU/memory/PIDs caps (`--cpus`, `--memory`, `--pids-limit`)
    - Zero host control root, `.git`, Docker socket, or host credentials
    - Fail-closed refusal on capability/runtime failure (never downgrading to `trusted_local`)
    """

    isolation_capability: ResearchIsolationMode = ResearchIsolationMode.ISOLATED_CONTAINER

    def __init__(
        self,
        *,
        backend_name: str,
        binding: ResearchBackendBinding,
        policy: ResearchPolicyConfig,
        state_root: Path,
        store: RuntimeStore | None = None,
        exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
        exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
        docker_bin: str | None = None,
        container_user: str | None = None,
        forbidden_host_roots: Sequence[Path] = (),
        executes_untrusted_code: bool = True,
        max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
        inspect_timeout_sec: float = DEFAULT_DOCKER_INSPECT_TIMEOUT_SEC,
        cleanup_timeout_sec: float = DEFAULT_DOCKER_CLEANUP_TIMEOUT_SEC,
        on_launch_intent_persisted: Callable[[ResearchJob], None] | None = None,
    ) -> None:
        super().__init__(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            executes_untrusted_code=executes_untrusted_code,
            max_log_bytes=max_log_bytes,
            on_launch_intent_persisted=on_launch_intent_persisted,
        )
        self._docker_bin_override = docker_bin
        self._container_user = container_user
        self._forbidden_host_roots = tuple(
            Path(p).resolve(strict=False) for p in forbidden_host_roots
        )
        self._inspect_timeout_sec = max(1.0, float(inspect_timeout_sec))
        self._cleanup_timeout_sec = max(1.0, float(cleanup_timeout_sec))
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._watchers: dict[str, threading.Thread] = {}

    def _validate_resource_limits(self) -> tuple[str, str, int, int]:
        limits = self._binding.resource_limits
        raw_cpus = limits.get("cpus", DEFAULT_CONTAINER_CPUS)
        if isinstance(raw_cpus, bool):
            raise ResearchIsolationViolationError("Invalid resource_limits.cpus: boolean rejected")
        try:
            cpus_val = float(raw_cpus)
        except (TypeError, ValueError) as exc:
            raise ResearchIsolationViolationError(
                f"Invalid resource_limits.cpus: {raw_cpus!r}"
            ) from exc
        if not math.isfinite(cpus_val) or cpus_val <= 0.0 or cpus_val > 1024.0:
            raise ResearchIsolationViolationError(
                f"resource_limits.cpus must be finite and in (0, 1024]: {raw_cpus!r}"
            )

        raw_mem = str(limits.get("memory", DEFAULT_CONTAINER_MEMORY)).strip()
        if not _MEMORY_LIMIT_RE.fullmatch(raw_mem):
            raise ResearchIsolationViolationError(f"Invalid resource_limits.memory: {raw_mem!r}")

        raw_pids = limits.get("pids_limit", DEFAULT_CONTAINER_PIDS_LIMIT)
        if isinstance(raw_pids, bool):
            raise ResearchIsolationViolationError("Invalid resource_limits.pids_limit")
        try:
            pids_val = int(raw_pids)
        except (TypeError, ValueError) as exc:
            raise ResearchIsolationViolationError(
                f"Invalid resource_limits.pids_limit: {raw_pids!r}"
            ) from exc
        if pids_val < 16 or pids_val > 65536:
            raise ResearchIsolationViolationError(
                f"resource_limits.pids_limit must be in [16, 65536]: {raw_pids!r}"
            )

        raw_tmpfs = limits.get("tmpfs_size_mb", DEFAULT_CONTAINER_TMPFS_MB)
        if isinstance(raw_tmpfs, bool):
            raise ResearchIsolationViolationError("Invalid resource_limits.tmpfs_size_mb")
        try:
            tmpfs_mb = int(raw_tmpfs)
        except (TypeError, ValueError) as exc:
            raise ResearchIsolationViolationError(
                f"Invalid resource_limits.tmpfs_size_mb: {raw_tmpfs!r}"
            ) from exc
        if tmpfs_mb < 16 or tmpfs_mb > 16384:
            raise ResearchIsolationViolationError(
                f"resource_limits.tmpfs_size_mb must be in [16, 16384]: {raw_tmpfs!r}"
            )
        return str(cpus_val), raw_mem, pids_val, tmpfs_mb

    def _validate_ro_mounts(self) -> list[tuple[Path, str]]:
        validated: list[tuple[Path, str]] = []
        for entry in self._binding.read_only_mounts:
            parts = entry.split(":")
            if len(parts) == 1:
                host_str = parts[0]
                dest_str = parts[0]
            else:
                host_str = parts[0]
                dest_str = parts[1]
            try:
                canonical_host = _validate_canonical_posix_abs_path(
                    host_str,
                    key_name="read_only_mounts.host_path",
                    forbid_system_roots=True,
                    forbid_work_prefix=False,
                    forbid_docker_sock=True,
                    err_cls=ResearchIsolationViolationError,
                )
                canonical_dest = _validate_canonical_posix_abs_path(
                    dest_str,
                    key_name="read_only_mounts.container_path",
                    forbid_system_roots=True,
                    forbid_work_prefix=True,
                    forbid_docker_sock=True,
                    err_cls=ResearchIsolationViolationError,
                )
            except ResearchIsolationViolationError:
                raise
            if ":" in canonical_host or ":" in canonical_dest:
                raise ResearchIsolationViolationError(
                    f"Invalid read_only_mounts entry containing ':': {entry!r}"
                )
            for reserved in _RESERVED_CONTAINER_RESEARCH_PATHS:
                if _posix_paths_overlap(canonical_dest, reserved):
                    raise ResearchIsolationViolationError(
                        f"read_only_mounts destination {canonical_dest!r} overlaps reserved "
                        f"path {reserved!r}"
                    )
            host_path = Path(canonical_host)
            if host_path.is_symlink() or not host_path.exists():
                raise ResearchIsolationViolationError(
                    f"read_only_mounts host path missing or symlinked: {canonical_host}"
                )
            real_host = host_path.resolve(strict=True)
            if str(real_host) != canonical_host:
                raise ResearchIsolationViolationError(
                    f"read_only_mounts host path traverses symlink: {canonical_host}"
                )
            if any(part.casefold() == ".git" for part in real_host.parts):
                raise ResearchIsolationViolationError(
                    f"read_only_mounts cannot expose .git directory: {canonical_host}"
                )
            for forbidden in (self._state_root.resolve(strict=False), *self._forbidden_host_roots):
                if (
                    real_host == forbidden
                    or real_host.is_relative_to(forbidden)
                    or forbidden.is_relative_to(real_host)
                ):
                    raise ResearchIsolationViolationError(
                        f"read_only_mounts host path {real_host} overlaps forbidden host "
                        f"control root {forbidden}"
                    )
            if real_host.is_dir():

                def reject_unreadable(exc: OSError) -> None:
                    raise ResearchIsolationViolationError(
                        f"Cannot inspect read_only_mounts host directory: {exc}"
                    ) from exc

                # Both repositories and linked worktrees expose Git metadata.
                for _, dirs, files in os.walk(real_host, onerror=reject_unreadable):
                    if any(name.casefold() == ".git" for name in (*dirs, *files)):
                        raise ResearchIsolationViolationError(
                            f"read_only_mounts cannot expose nested .git: {canonical_host}"
                        )
            validated.append((real_host, canonical_dest))
        return validated

    def validate_container_capabilities(self) -> tuple[str, str, tuple[str, str, int, int]]:
        """Explicitly validate `@sha256:` image, local Docker availability, and caps fail-closed."""
        validate_research_dispatch_isolation(
            policy=self._policy,
            binding=self._binding,
            adapter_capability=self.isolation_capability,
            executes_untrusted_code=self._executes_untrusted_code,
        )
        image = self._binding.image_digest
        if not image or not is_digest_pinned_image(image):
            raise ResearchIsolationViolationError(
                f"ContainerResearchAdapter requires an '@sha256:<64-hex>' digest-pinned "
                f"image_digest, got {image!r}."
            )
        limits = self._validate_resource_limits()
        self._validate_ro_mounts()
        docker_bin = resolve_docker_bin(self._docker_bin_override)
        if docker_bin is None:
            raise ResearchIsolationViolationError(
                "Docker executable unavailable; refusing fail-closed without downgrading to "
                "trusted_local."
            )
        image_id, err, _cancelled = inspect_docker_image_id(
            docker_bin,
            image,
            timeout_sec=self._inspect_timeout_sec,
        )
        if image_id is None:
            raise ResearchIsolationViolationError(
                f"Pinned research image {image!r} unavailable locally (--pull=never): {err}"
            )
        return docker_bin, image_id, limits

    def _build_container_env(
        self,
        *,
        request: ResearchRequest,
        request_sha: str,
        job_handle: str,
    ) -> dict[str, str]:
        env: dict[str, str] = {
            "HOME": "/research/scratch/.fc-home",
            "XDG_CONFIG_HOME": "/research/scratch/.fc-home/.config",
            "XDG_CACHE_HOME": "/research/scratch/.fc-home/.cache",
            "XDG_DATA_HOME": "/research/scratch/.fc-home/.local/share",
            "TMPDIR": "/tmp",
            "LANG": "C.UTF-8",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "FORGECRUISE_RESEARCH_IN_DIR": "/research/in",
            "FORGECRUISE_RESEARCH_OUT_DIR": "/research/out",
            "FORGECRUISE_RESEARCH_SCRATCH_DIR": "/research/scratch",
            "FORGECRUISE_RESEARCH_REQUEST_PATH": "/research/in/request.json",
            "FORGECRUISE_RESEARCH_ATTEMPT_ID": request.attempt_id,
            "FORGECRUISE_RESEARCH_REQUEST_SHA": request_sha,
            "FORGECRUISE_RESEARCH_HANDLE": job_handle,
        }
        if self._binding.env_allowlist:
            try:
                passthrough = resolve_verify_passthrough_env(
                    os.environ,
                    verify_env_passthrough=self._binding.env_allowlist,
                )
            except WorkspaceError as exc:
                raise ResearchLaunchError(str(exc)) from exc
            for k, v in passthrough.items():
                if k in SENSITIVE_ENV_KEYS:
                    continue
                env[k] = v
        for k, v in env.items():
            try:
                _validate_env_file_entry(k, v)
            except WorkspaceError as exc:
                raise ResearchLaunchError(str(exc)) from exc
        return env

    def build_docker_run_argv(
        self,
        *,
        docker_bin: str,
        image_id: str,
        container_name: str,
        request: ResearchRequest,
        request_sha: str,
        staged: StagedExchangePaths,
        env_file: Path,
        limits: tuple[str, str, int, int],
    ) -> list[str]:
        """Build hardened `--network none --read-only` `docker run` argv with resource caps."""
        cpus, memory, pids_limit, tmpfs_mb = limits
        for label, p in (
            ("in_dir", staged.in_dir),
            ("scratch_dir", staged.scratch_dir),
            ("out_dir", staged.out_dir),
        ):
            if p.is_symlink() or not p.is_dir():
                raise ResearchIsolationViolationError(f"Exchange {label} missing or symlinked: {p}")
            if ":" in str(p.resolve(strict=True)):
                raise ResearchIsolationViolationError(
                    f"Exchange {label} path cannot contain ':': {p}"
                )
        if (staged.snapshot_dir / ".git").exists() or (staged.snapshot_dir / ".git").is_symlink():
            raise ResearchIsolationViolationError(
                "Refusing container launch: staged snapshot contains .git"
            )

        effective_user = self._container_user or f"{os.getuid()}:{os.getgid()}"
        if not _CONTAINER_USER_RE.fullmatch(effective_user):
            raise ResearchIsolationViolationError(
                f"Invalid container user UID:GID specification: {effective_user!r}"
            )

        ro_mounts = self._validate_ro_mounts()
        cmd: list[str] = [
            docker_bin,
            "run",
            "--rm",
            "--init",
            "--pull=never",
            "--name",
            container_name,
            "--label",
            "forgecruise.managed=1",
            "--label",
            "forgecruise.research=1",
            "--label",
            f"forgecruise.attempt_id={request.attempt_id}",
            "--label",
            f"forgecruise.request_sha={request_sha}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,nosuid,nodev,size={tmpfs_mb}m",
            "--cpus",
            cpus,
            "--memory",
            memory,
            "--pids-limit",
            str(pids_limit),
            "--user",
            effective_user,
            "--workdir",
            "/research/scratch",
            "--env-file",
            str(env_file),
            "-v",
            f"{staged.in_dir.resolve(strict=True)}:/research/in:ro",
            "-v",
            f"{staged.scratch_dir.resolve(strict=True)}:/research/scratch:rw",
            "-v",
            f"{staged.out_dir.resolve(strict=True)}:/research/out:rw",
        ]
        for host_ro, container_ro in ro_mounts:
            cmd.extend(["-v", f"{host_ro}:{container_ro}:ro"])
        cmd.append(image_id)
        cmd.extend(self._binding.fixed_argv)
        return cmd

    def _watch_container(
        self,
        *,
        attempt_id: str,
        job_handle: str,
        proc: subprocess.Popen[bytes],
        env_file: Path,
        deadline_monotonic: float,
    ) -> None:
        stem = _safe_file_stem(attempt_id, label="attempt_id")
        out_t = threading.Thread(
            target=_drain_pipe_capped,
            args=(proc.stdout, self._logs_dir / f"{stem}.stdout.log"),
            kwargs={"max_bytes": self._max_log_bytes},
            daemon=True,
        )
        err_t = threading.Thread(
            target=_drain_pipe_capped,
            args=(proc.stderr, self._logs_dir / f"{stem}.stderr.log"),
            kwargs={"max_bytes": self._max_log_bytes},
            daemon=True,
        )
        out_t.start()
        err_t.start()

        timed_out = False
        try:
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                remaining = deadline_monotonic - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    self._cancel_on_timeout(job_handle)
                    break
                time.sleep(min(0.05, remaining))
        finally:
            out_t.join(timeout=2.0)
            err_t.join(timeout=2.0)
            with suppress(OSError):
                if env_file.exists():
                    env_file.unlink()

        if timed_out:
            return

        # Use the same CLI and daemon checks as a concurrent status poll.
        with self._lock:
            if self._procs.get(attempt_id) is proc:
                try:
                    self.lookup(attempt_id)
                except ResearchLookupUncertainError as exc:
                    logger.warning("Container exit unconfirmed for %s: %s", job_handle, exc)

    def ensure_started(self, request: ResearchRequest) -> ResearchJob:
        """Validate container isolation capabilities, persist launch intent, and spawn container."""
        docker_bin, image_id, limits = self.validate_container_capabilities()
        request_sha = compute_research_request_sha(request)

        with self._lock:
            existing = self.lookup(request.attempt_id, request_sha=request_sha)
            if existing is not None:
                if existing.state in {"running", "succeeded", "failed", "cancelled"}:
                    return existing
                raise ResearchLaunchError(
                    f"Existing launching intent found for {request.attempt_id!r} "
                    f"(job_handle={existing.job_handle!r}); reconcile or cancel before relaunch."
                )

            staged = self._resolve_exchange(request)
            ensure_private_dir(staged.scratch_dir / ".fc-home", mode=0o700)
            safe_attempt = _safe_file_stem(request.attempt_id, label="attempt_id")[:32]
            container_name = f"fc-res-{safe_attempt}-e{request.epoch}-{request_sha[:12]}"
            job_handle = f"docker:{request.attempt_id[:64]}:e{request.epoch}:{request_sha[:32]}"

            env_map = self._build_container_env(
                request=request,
                request_sha=request_sha,
                job_handle=job_handle,
            )
            env_file = self._state_root / f".env-{safe_attempt}-{secrets.token_hex(6)}"
            env_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            env_fd = os.open(env_file, env_flags, 0o600)
            try:
                lines = "".join(f"{k}={v}\n" for k, v in sorted(env_map.items()))
                os.write(env_fd, lines.encode("utf-8"))
                os.fsync(env_fd)
            finally:
                os.close(env_fd)

            argv = self.build_docker_run_argv(
                docker_bin=docker_bin,
                image_id=image_id,
                container_name=container_name,
                request=request,
                request_sha=request_sha,
                staged=staged,
                env_file=env_file,
                limits=limits,
            )

            cli_env = build_docker_cli_env()
            cli_env["FORGECRUISE_RESEARCH_HANDLE"] = job_handle
            try:
                record = self._persist_launch_intent(
                    request=request,
                    request_sha=request_sha,
                    job_handle=job_handle,
                    staged=staged,
                    extra={
                        "pid": None,
                        "start_marker": None,
                        "container_name": container_name,
                        "image_id": image_id,
                        "docker_bin": docker_bin,
                    },
                )
            except BaseException:
                with suppress(OSError):
                    env_file.unlink()
                raise

            try:
                remaining = record["deadline_epoch_s"] - time.time()
                if remaining <= 0:
                    raise TimeoutError("Research deadline expired before spawn")
                deadline_mono = time.monotonic() + remaining
                proc = subprocess.Popen(
                    argv,
                    cwd=staged.scratch_dir,
                    env=cli_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError as exc:
                with suppress(OSError):
                    env_file.unlink()
                record["state"] = "failed"
                record["substate"] = "failed"
                record["finished_at"] = utc_now_iso()
                record["detail"] = f"Failed to spawn docker run: {exc}"
                self._write_record(record)
                raise ResearchLaunchError(record["detail"]) from exc

            _record_spawned_process(record, proc.pid)
            self._write_record(record)

            self._procs[request.attempt_id] = proc
            watcher = threading.Thread(
                target=self._watch_container,
                kwargs={
                    "attempt_id": request.attempt_id,
                    "job_handle": job_handle,
                    "proc": proc,
                    "env_file": env_file,
                    "deadline_monotonic": deadline_mono,
                },
                daemon=True,
            )
            self._watchers[request.attempt_id] = watcher
            watcher.start()
            return _record_to_research_job(record)

    def _inspect_container_raw(
        self, docker_bin: str, container_name: str
    ) -> tuple[str, dict[str, Any] | None, str]:
        """Inspect `container_name`; return `('present'|'absent'|'uncertain', json_obj, detail)`."""
        try:
            res = run_subprocess_bounded(
                [docker_bin, "inspect", "--format", "{{json .}}", "--", container_name],
                env=build_docker_cli_env(),
                timeout_sec=self._inspect_timeout_sec,
                supervise=False,
            )
        except OSError as exc:
            return "uncertain", None, f"Failed to invoke docker inspect: {exc}"
        if res.timed_out or res.cancelled:
            return "uncertain", None, "docker inspect timed out or cancelled"
        if res.returncode == 0:
            import json

            try:
                payload = json.loads(res.stdout.strip())
            except json.JSONDecodeError as exc:
                return "uncertain", None, f"Invalid JSON from docker inspect: {exc}"
            if not isinstance(payload, dict):
                return "uncertain", None, "Unexpected docker inspect JSON root"
            return "present", payload, ""
        if _is_confirmed_container_absent(res):
            return "absent", None, ""
        detail = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        return "uncertain", None, detail

    def lookup(
        self,
        attempt_id: str,
        *,
        request_sha: str | None = None,
        epoch: int | None = None,
    ) -> ResearchJob | None:
        """Return known container job, `None` ONLY on confirmed absence, or raise UncertainError."""
        with self._lock:
            record = self._read_record_by_attempt(attempt_id)
            if record is None:
                return None
            if request_sha is not None and record["request_sha"] != request_sha:
                raise ResearchLookupUncertainError(
                    f"Research attempt {attempt_id!r} persisted request_sha "
                    f"{record['request_sha']!r} != requested {request_sha!r}"
                )
            if epoch is not None and record["epoch"] != epoch:
                raise ResearchLookupUncertainError(
                    f"Research attempt {attempt_id!r} persisted epoch "
                    f"{record['epoch']} != requested {epoch}"
                )
            if record.get("cancel_unconfirmed") or record["state"] in _TERMINAL_JOB_STATES:
                return _record_to_research_job(record)

            # Check in-process `docker run --rm` handle first to avoid startup and --rm races.
            proc = self._procs.get(attempt_id)
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    return _record_to_research_job(record)
                self._procs.pop(attempt_id, None)
                if rc == 0:
                    record.update(
                        exit_code=0,
                        finished_at=utc_now_iso(),
                        state="succeeded",
                        substate="collecting",
                    )
                    self._write_record(record)
                    return _record_to_research_job(record)
                # A failed client may have disconnected from a still-writing container.
                record["cli_exit_code"] = rc
                self._write_record(record)

            container_name = record.get("container_name")
            if not isinstance(container_name, str) or not container_name:
                raise ResearchLookupUncertainError(
                    f"Missing container_name in metadata for {attempt_id!r}"
                )
            docker_bin = resolve_docker_bin(record.get("docker_bin") or self._docker_bin_override)
            if docker_bin is None:
                raise ResearchLookupUncertainError(
                    "Docker executable unavailable during lookup; absence unconfirmed."
                )

            # Check the host before the daemon: an orphaned CLI can still create the container.
            cli_alive = "cli_exit_code" not in record and _recover_process(record)
            kind, payload, detail = self._inspect_container_raw(docker_bin, container_name)
            if kind == "present" and payload is not None:
                state = payload.get("State")
                if not isinstance(state, dict):
                    raise ResearchLookupUncertainError(
                        f"Invalid Docker State for {container_name!r}"
                    )
                status = state.get("Status")
                running = state.get("Running")
                if status == "created" and running is False:
                    record.update(state="launching", substate="launching")
                elif status == "running" and running is True:
                    record.update(state="running", substate="executing")
                elif status == "exited" and running is False:
                    rc = state.get("ExitCode")
                    oom = state.get("OOMKilled", False)
                    if (
                        type(rc) is not int
                        or not 0 <= rc <= 255
                        or not isinstance(oom, bool)
                        or state.get("Restarting")
                        or state.get("Dead")
                        or state.get("Paused")
                    ):
                        raise ResearchLookupUncertainError(
                            f"Invalid Docker exit state for {container_name!r}"
                        )
                    success = rc == 0 and not oom and not state.get("Error")
                    record.update(
                        exit_code=rc,
                        finished_at=utc_now_iso(),
                        state="succeeded" if success else "failed",
                        substate="collecting" if success else "failed",
                    )
                    if oom:
                        record["detail"] = "Research container was OOM-killed"
                else:
                    raise ResearchLookupUncertainError(
                        f"Unconfirmed Docker status {status!r} for {container_name!r}"
                    )
                self._write_record(record)
                return _record_to_research_job(record)
            if kind != "absent":
                raise ResearchLookupUncertainError(
                    f"Unable to confirm container state for {container_name!r}: {detail}"
                )
            if cli_alive:
                record.update(state="launching", substate="launching")
                self._write_record(record)
                return _record_to_research_job(record)

            # Confirmed absent by Docker daemon; re-read record in case watcher finished & --rm ran.
            refreshed = self._read_record_by_attempt(attempt_id)
            if refreshed is not None and refreshed["state"] in _TERMINAL_JOB_STATES:
                return _record_to_research_job(refreshed)
            if (
                record["state"] == "launching"
                and record.get("pid") is None
                and "cli_exit_code" not in record
            ):
                return _record_to_research_job(record)
            record["exit_code"] = record.get("cli_exit_code")
            record["state"] = "failed"
            record["substate"] = "failed"
            record["finished_at"] = utc_now_iso()
            record["detail"] = f"Container {container_name!r} confirmed absent without exit capture"
            self._write_record(record)
            return _record_to_research_job(record)

    def status(self, job_handle: str) -> ResearchJob:
        """Return live or terminal status snapshot for `job_handle`."""
        with self._lock:
            attempt_id = self._resolve_attempt_id_for_handle(job_handle)
            job = self.lookup(attempt_id)
            if job is None:
                raise ResearchBackendError(f"Research container job disappeared: {job_handle!r}")
            return job

    def cancel(self, job_handle: str, *, reason: str = "") -> ResearchJob:
        """Repeatable `docker rm -f` + `docker inspect` confirmed terminal cancellation."""
        with self._lock:
            record = self._read_record_by_handle(job_handle)
            if record["state"] == "cancelled" and record.get("cancellation_confirmed"):
                return _record_to_research_job(record)

            attempt_id = str(record["attempt_id"])
            container_name = record.get("container_name")
            if not isinstance(container_name, str) or not container_name:
                raise ResearchCancelError(
                    f"Cannot cancel {job_handle!r}: missing container_name in metadata"
                )
            docker_bin = resolve_docker_bin(record.get("docker_bin") or self._docker_bin_override)
            if docker_bin is None:
                raise ResearchCancelError(
                    f"Cannot cancel container {container_name!r}: docker executable unavailable"
                )

            # Stop the local `docker run` CLI subprocess FIRST so it cannot create/start
            # `container_name` in dockerd after `docker inspect` confirms absence.
            proc = self._procs.get(attempt_id)
            if proc is not None:
                if proc.poll() is None:
                    with suppress(OSError):
                        proc.terminate()
                    with suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=1.0)
                    if proc.poll() is None:
                        with suppress(OSError):
                            proc.kill()
                        with suppress(subprocess.TimeoutExpired, OSError):
                            proc.wait(timeout=1.0)
                if proc.poll() is None:
                    raise ResearchCancelError(
                        f"Cannot confirm cancellation of {container_name!r}: local docker run "
                        "client process refused to terminate."
                    )
                self._procs.pop(attempt_id, None)
            elif "cli_exit_code" not in record:
                _stop_host_processes(record, self._cancel_grace_sec)

            docker_env = build_docker_cli_env()
            rm_detail = ""
            try:
                rm_res = run_subprocess_bounded(
                    [docker_bin, "rm", "-f", container_name],
                    env=docker_env,
                    timeout_sec=self._cleanup_timeout_sec,
                    supervise=False,
                )
                if rm_res.returncode != 0:
                    rm_detail = rm_res.stderr.strip() or rm_res.stdout.strip()
            except OSError as exc:
                rm_detail = str(exc)

            kind, _payload, inspect_detail = self._inspect_container_raw(docker_bin, container_name)
            if kind != "absent":
                raise ResearchCancelError(
                    f"Container cancellation unconfirmed for {container_name!r}: "
                    f"inspect={kind} ({inspect_detail or 'still present'}); rm={rm_detail!r}"
                )

            record["state"] = "cancelled"
            record["substate"] = "cancelled"
            record["finished_at"] = record.get("finished_at") or utc_now_iso()
            record["cancellation_confirmed"] = True
            record["cancel_unconfirmed"] = False
            record["detail"] = reason.strip() or "Cancelled by controller"
            self._write_record(record)
            return _record_to_research_job(record)


def create_research_adapter(
    *,
    backend_name: str,
    policy: ResearchPolicyConfig,
    state_root: Path,
    store: RuntimeStore | None = None,
    exchange_paths: Mapping[str, StagedExchangePaths] | None = None,
    exchange_resolver: Callable[[ResearchRequest], StagedExchangePaths] | None = None,
    forbidden_host_roots: Sequence[Path] = (),
    docker_bin: str | None = None,
    executes_untrusted_code: bool = True,
) -> LocalProcessResearchAdapter | ContainerResearchAdapter:
    """Resolve `backend_name` strictly from `local.yaml` `backend_bindings` fail-closed."""
    if backend_name not in policy.allowed_backends:
        raise ResearchIsolationViolationError(
            f"Research backend {backend_name!r} is not listed in research_policy.allowed_backends"
        )
    binding = policy.backend_bindings.get(backend_name)
    if binding is None:
        raise ResearchLaunchError(
            f"Research backend {backend_name!r} has no machine-local binding in "
            "research_policy.backend_bindings (local.yaml)"
        )
    if binding.isolation_mode == ResearchIsolationMode.ISOLATED_CONTAINER:
        return ContainerResearchAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            forbidden_host_roots=forbidden_host_roots,
            docker_bin=docker_bin,
            executes_untrusted_code=executes_untrusted_code,
        )
    if binding.isolation_mode == ResearchIsolationMode.TRUSTED_LOCAL:
        validate_research_dispatch_isolation(
            policy=policy,
            binding=binding,
            adapter_capability=ResearchIsolationMode.TRUSTED_LOCAL,
            executes_untrusted_code=executes_untrusted_code,
        )
        return LocalProcessResearchAdapter(
            backend_name=backend_name,
            binding=binding,
            policy=policy,
            state_root=state_root,
            store=store,
            exchange_paths=exchange_paths,
            exchange_resolver=exchange_resolver,
            executes_untrusted_code=executes_untrusted_code,
        )
    raise ResearchIsolationViolationError(f"Unsupported isolation_mode: {binding.isolation_mode!r}")
