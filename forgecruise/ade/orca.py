"""Lightweight Coding-only Orca ADE CLI client, worktree sandbox, observer, and agent runner."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from forgecruise.config import (
    DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
    DEFAULT_VERIFY_TIMEOUT_SEC,
    BoundaryPolicyConfig,
    ConfigError,
    OrcaConfig,
    SubmoduleMode,
)
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    Lesson,
    ReasoningEffort,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners._protocol import (
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    RunnerTimeoutError,
    build_coding_prompt,
)
from forgecruise.verify_executors import VerifyExecutor
from forgecruise.workspace import (
    GitWorktreeSandbox,
    WorkspaceError,
    _make_scratch_tree_writable,
    _PlannedSubmodule,
    build_sanitized_env,
)

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]
WhichFn = Callable[[str], str | None]

ORCA_EXTRA_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ORCA_CLI_COMMAND",
        "ORCA_TERMINAL_HANDLE",
        "ORCA_ENVIRONMENT",
        "ORCA_DEV_REPO_ROOT",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "HOME",
        "PATH",
    }
)

_ORCA_WORKSPACE_STATUS_MAP: dict[str, str] = {
    "todo": "todo",
    "in_progress": "in-progress",
    "in-progress": "in-progress",
    "in_review": "in-review",
    "in-review": "in-review",
    "needs_human": "in-review",
    "needs-human": "in-review",
    "completed": "completed",
    "done": "completed",
    "merged": "completed",
}

_LINUX_GNOME_ORCA_PATHS: frozenset[str] = frozenset({"/usr/bin/orca", "/bin/orca"})
_MAX_ORCA_WAIT_CHUNK_SEC = 600
_DEFAULT_WORKTREE_LIST_LIMIT = 100
_ORCA_AGENT_READ_LIMIT = 100
_READONLY_ORCA_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("status",),
        ("repo", "list"),
        ("worktree", "list"),
        ("worktree", "show"),
        ("agent", "list"),
        ("agent", "show"),
        ("agent", "read"),
        ("agent", "installed"),
        ("agent", "wait"),
    }
)
_PRE_ACCEPTANCE_SEND_REJECTION_CODES: frozenset[str] = frozenset(
    {"session_not_found", "session_gone", "session_closed", "session_refused", "refused"}
)
_BAD_LAUNCH_PROMPT_STATUSES: frozenset[str] = frozenset(
    {
        "error",
        "failed",
        "refused",
        "fenced",
        "rejected",
        "denied",
        "timed_out",
        "unproven",
        "cancelled",
        "canceled",
    }
)
_LOCAL_HOST_SCOPES: frozenset[str] = frozenset(
    {"local", "all", "local-and-remote", "local_and_remote", "both", "every"}
)
_LOCAL_HOST_NAMES: frozenset[str] = frozenset({"local", "localhost"})
_UNSUPPORTED_FLAG_PHRASES = (
    "unknown option",
    "unknown flag",
    "unrecognized option",
    "unrecognized argument",
    "unexpected argument",
    "invalid option",
    "no such option",
)
_FC_BRANCH_SPEC_RE = re.compile(r"^fc/([A-Za-z]+-\d+)(?:[-_/]|$)")
_ACTIVE_AGENT_STATES: frozenset[str] = frozenset(
    {"starting", "queued", "working", "running", "pending", "in_progress"}
)
_IDLE_AGENT_STATES: frozenset[str] = frozenset(
    {"idle", "done", "completed", "complete", "finished"}
)
_FAILED_AGENT_STATES: frozenset[str] = frozenset({"failed", "error"})
_UNCERTAIN_LAUNCH_ERROR_CODES: frozenset[str] = frozenset(
    {
        "cli_timeout",
        "invalid_json",
        "timeout",
        "timed_out",
        "unproven",
        "fenced",
        "broken_pipe",
        "ipc_timeout",
        "connection_reset",
    }
)
_ASSISTANT_ROLES: frozenset[str] = frozenset({"assistant", "agent", "model", "reply"})
_USER_ROLES: frozenset[str] = frozenset({"user", "human", "prompt"})


class OrcaCLIError(RuntimeError):
    """Raised when an Orca CLI subprocess invocation fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.payload = payload


class OrcaCancellationUnconfirmedError(RunnerExecutionError):
    """Raised when an Orca turn cancel cannot be confirmed; caller must preserve worktree."""

    preserve_worktree: bool = True


class _OrcaSessionUnavailableError(OrcaCLIError):
    """Internal signal that an existing Orca chat session rejected a turn before execution."""


def _is_linux(platform: str | None = None) -> bool:
    return (platform or sys.platform).lower().startswith("linux")


def _guard_linux_gnome_orca(resolved: str, *, platform: str | None = None) -> str:
    """Refuse invoking the Linux GNOME screen reader `/usr/bin/orca`."""
    if _is_linux(platform) and Path(resolved).as_posix() in _LINUX_GNOME_ORCA_PATHS:
        raise OrcaCLIError(
            f"Refusing to invoke Linux GNOME screen reader at {resolved}; "
            "use `orca-ide` or set `orca.cli_bin` / `ORCA_CLI_COMMAND`."
        )
    return resolved


def resolve_orca_cli_bin(
    cli_bin: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which_fn: WhichFn | None = None,
) -> str:
    """Resolve the Orca CLI binary safely without ever invoking GNOME `/usr/bin/orca` on Linux."""
    source_env = os.environ if env is None else env
    lookup: WhichFn = which_fn or shutil.which

    for raw in (cli_bin, source_env.get("ORCA_CLI_COMMAND")):
        if raw and raw.strip():
            explicit = raw.strip()
            return _guard_linux_gnome_orca(lookup(explicit) or explicit, platform=platform)

    if source_env.get("ORCA_DEV_REPO_ROOT", "").strip():
        return lookup("orca-dev") or "orca-dev"

    in_orca_terminal = bool(source_env.get("ORCA_TERMINAL_HANDLE", "").strip())
    if _is_linux(platform) and not in_orca_terminal:
        return lookup("orca-ide") or "orca-ide"

    candidate = lookup("orca") or "orca"
    if _is_linux(platform) and Path(candidate).as_posix() in _LINUX_GNOME_ORCA_PATHS:
        return lookup("orca-ide") or "orca-ide"
    return _guard_linux_gnome_orca(candidate, platform=platform)


def _as_dict(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _first_str(*values: Any) -> str | None:
    for val in values:
        if isinstance(val, str) and (cleaned := val.strip()):
            return cleaned
    return None


def _parse_json_object(raw_stdout: str) -> dict[str, Any] | None:
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    for candidate in (stripped, *(ln.strip() for ln in reversed(stripped.splitlines()))):
        if not candidate.startswith("{"):
            continue
        with contextlib.suppress(json.JSONDecodeError):
            parsed: Any = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
    return None


def _unwrap_result(payload: dict[str, Any]) -> dict[str, Any]:
    return inner if isinstance(inner := payload.get("result"), dict) else payload


def _extract_error_code_and_message(
    payload: dict[str, Any] | None, stdout: str, stderr: str, returncode: int
) -> tuple[str | None, str]:
    if returncode == 0 and not (payload is not None and payload.get("ok") is False):
        return None, ""
    code: str | None = None
    message = ""
    if payload is not None:
        err = payload.get("error")
        if isinstance(err, dict):
            code = _first_str(str(err["code"])) if err.get("code") else None
            message = str(err.get("message") or err.get("detail") or "").strip()
        elif isinstance(err, str) and err.strip():
            message = err.strip()
        code = code or _first_str(payload.get("code"))
        message = message or (_first_str(payload.get("message")) or "")
    message = message or stderr.strip() or stdout.strip() or f"exit {returncode}"
    if code is None and "runtime_unavailable" in f"{stdout}\n{stderr}\n{message}".lower():
        code = "runtime_unavailable"
    return code, message


def _extract_list_items(payload: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    containers: list[Any] = [payload["result"], payload] if "result" in payload else [payload]
    for container in containers:
        if isinstance(container, list):
            return [item for item in container if isinstance(item, dict)]
        if isinstance(container, dict):
            for key in keys:
                if isinstance(val := container.get(key), list):
                    return [item for item in val if isinstance(item, dict)]
    return []


def _is_readonly_orca_command(args: Sequence[str]) -> bool:
    """Return True strictly for read-only Orca CLI subcommands safe to retry automatically."""
    if not args:
        return False
    first = args[0].strip().lower()
    return (first,) in _READONLY_ORCA_COMMANDS or (
        len(args) >= 2 and (first, args[1].strip().lower()) in _READONLY_ORCA_COMMANDS
    )


def _is_selector_not_found(exc: OrcaCLIError) -> bool:
    return (exc.code or "").strip().lower() in {
        "selector_not_found",
        "worktree_not_found",
        "not_found",
    } or "selector_not_found" in str(exc).lower()


def _is_unsupported_subcommand(exc: OrcaCLIError, *words: str) -> bool:
    code = (exc.code or "").strip().lower()
    msg = str(exc).lower()
    return code in {"unknown_command", "unsupported", "not_implemented", "command_not_found"} or (
        ("unknown command" in msg or "unrecognized subcommand" in msg)
        and (not words or all(w.lower() in msg for w in words))
    )


def _is_unsupported_flag_error(exc: OrcaCLIError, flag: str) -> bool:
    code = (exc.code or "").strip().lower()
    msg = str(exc).lower()
    flag_lower = flag.lower()
    flag_name = flag_lower.lstrip("-")
    has_ref = (
        flag_lower in msg or f"'{flag_name}'" in msg or f"`{flag_name}`" in msg or flag_name in msg
    )
    if not has_ref:
        return False
    return code in {"unknown_option", "unknown_flag", "unsupported_flag", "invalid_option"} or any(
        phrase in msg for phrase in _UNSUPPORTED_FLAG_PHRASES
    )


def _is_terminal_handle(value: str) -> bool:
    cleaned = value.strip().lower()
    return cleaned.startswith(("term_", "term:"))


def _guard_session_ref(session_ref: str) -> str:
    cleaned = session_ref.strip()
    if not cleaned:
        raise OrcaCLIError("Orca session reference cannot be empty.", code="invalid_session_ref")
    if _is_terminal_handle(cleaned):
        raise OrcaCLIError(
            f"Refusing to pass terminal handle {cleaned!r} to an Orca chat session command; "
            "expected an Orca session ID.",
            code="invalid_session_ref",
        )
    return cleaned


def _validate_model_and_effort(
    model: str | None, effort: str | None
) -> tuple[str | None, str | None]:
    """Enforce Orca CLI's `--effort requires --model` contract (fail closed, never drop effort)."""
    clean_model = _first_str(model)
    clean_effort = _first_str(effort)
    if clean_effort and not clean_model:
        raise RunnerExecutionError(
            "Orca CLI requires `--model` whenever `--effort` is set (`--effort requires --model`). "
            "Set `coding_model` (or `converge_model`) or explicitly clear `coding_effort: null` "
            "in `.forgecruise/local.yaml`."
        )
    return clean_model, clean_effort


def _normalize_branch_name(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().removeprefix("refs/heads/")


def _extract_item_branch(item: Mapping[str, Any]) -> str:
    git_meta = item.get("git")
    for candidate in (
        item.get("branch"),
        item.get("gitBranch"),
        git_meta.get("branch") if isinstance(git_meta, Mapping) else None,
    ):
        if normalized := _normalize_branch_name(candidate):
            return normalized
    return ""


def _extract_item_repo_id(item: Mapping[str, Any], clean_id: str) -> str:
    repo_obj = item.get("repo")
    explicit = [
        val.strip().removeprefix("id:")
        for val in (
            item.get("repoId"),
            item.get("repo_id"),
            repo_obj.get("id") if isinstance(repo_obj, Mapping) else None,
        )
        if isinstance(val, str) and val.strip()
    ]
    id_prefix = clean_id.split("::", 1)[0].strip().removeprefix("id:") if "::" in clean_id else ""
    if not explicit:
        return id_prefix
    primary = explicit[0]
    if any(other != primary for other in explicit[1:]) or (id_prefix and id_prefix != primary):
        return ""
    return primary


def _is_local_execution_host(item: Mapping[str, Any], *, targeting_local: bool) -> bool:
    if not targeting_local:
        return True
    if item.get("isRemote") is True or item.get("remote") is True:
        return False
    host_field = item.get("host")
    identity = item.get("identity")
    candidates = [
        val
        for val in (
            item.get("hostId"),
            item.get("host_id"),
            (host_field.get("id") or host_field.get("kind"))
            if isinstance(host_field, Mapping)
            else host_field,
            (identity.get("executionHostId") or identity.get("hostId"))
            if isinstance(identity, Mapping)
            else None,
        )
        if val is not None
    ]
    return all(
        isinstance(raw, str) and (not raw.strip() or raw.strip().lower() in _LOCAL_HOST_NAMES)
        for raw in candidates
    )


def _is_main_worktree_item(item: Mapping[str, Any]) -> bool:
    git_meta = item.get("git")
    return item.get("isMainWorktree") is True or (
        isinstance(git_meta, Mapping) and git_meta.get("isMainWorktree") is True
    )


def _check_host_scope(host_scope: Any, *, targeting_local: bool) -> str | None:
    if isinstance(host_scope, str):
        norm = host_scope.strip().lower()
        if targeting_local and norm and norm not in _LOCAL_HOST_SCOPES:
            return f"Orca `worktree list` hostScope={host_scope!r} omits local execution host"
        return None
    if not isinstance(host_scope, Mapping):
        return None
    if host_scope.get("complete") is False or host_scope.get("truncated") is True:
        return f"Orca `worktree list` hostScope is incomplete: {dict(host_scope)!r}"
    if not targeting_local:
        return None
    for key in ("local", "includesLocal", "includeLocal", "localIncluded"):
        if host_scope.get(key) is False:
            return f"Orca `worktree list` hostScope omits local host ({key}=false)"
    mode = host_scope.get("mode") or host_scope.get("scope")
    if isinstance(mode, str) and mode.strip() and mode.strip().lower() not in _LOCAL_HOST_SCOPES:
        return f"Orca `worktree list` hostScope mode={mode!r} omits local execution host"
    for key in ("omitted", "omittedHosts", "omittedHostIds", "excludedHosts", "missingHosts"):
        omitted = host_scope.get(key)
        if isinstance(omitted, list) and any(
            isinstance(h, str) and h.strip().lower() in _LOCAL_HOST_NAMES for h in omitted
        ):
            return f"Orca `worktree list` hostScope omits local host ({key}={omitted!r})"
    omitted_sel = host_scope.get("omittedHostSelectors")
    if isinstance(omitted_sel, list) and any(
        isinstance(e, Mapping)
        and isinstance(e.get("hostId"), str)
        and e["hostId"].strip().lower() in _LOCAL_HOST_NAMES
        for e in omitted_sel
    ):
        return (
            "Orca `worktree list` hostScope omits local host "
            f"(omittedHostSelectors={omitted_sel!r})"
        )
    for key in ("included", "includedHosts", "hosts", "hostIds"):
        included = host_scope.get(key)
        if isinstance(included, list) and included:
            inc_norm = {h.strip().lower() for h in included if isinstance(h, str) and h.strip()}
            if inc_norm and not (inc_norm & (_LOCAL_HOST_NAMES | {"all"})):
                return (
                    f"Orca `worktree list` hostScope {key}={included!r} omits local execution host"
                )
    return None


def _check_worktree_list_coverage(
    payload: dict[str, Any], items: list[dict[str, Any]], *, targeting_local: bool
) -> str | None:
    """Return a failure reason if `worktree list` coverage is truncated or omits target host."""
    result = _unwrap_result(payload)
    containers: list[Mapping[str, Any]] = [result]
    if payload is not result:
        containers.append(payload)
    containers.extend(
        sub
        for key in ("meta", "page", "pagination", "coverage")
        if isinstance(sub := result.get(key), Mapping)
    )
    for container in containers:
        for trunc_key in ("truncated", "limited", "hasMore", "has_more"):
            if container.get(trunc_key) is True:
                return f"Orca `worktree list` coverage is incomplete ({trunc_key}=true)"
        total = container.get("total")
        if total is None:
            total = container.get("totalCount")
        if isinstance(total, int) and not isinstance(total, bool) and total > len(items):
            return (
                f"Orca `worktree list` coverage is incomplete "
                f"(returned {len(items)} of {total} worktrees)"
            )
    for container in containers:
        hs = container.get("hostScope")
        if hs is None:
            hs = container.get("host_scope")
        if hs is not None and (err := _check_host_scope(hs, targeting_local=targeting_local)):
            return err
    return None


def _expected_spec_tokens(spec_id: str | None, branch_name: str | None) -> set[str]:
    tokens: set[str] = set()
    if spec_id and spec_id.strip():
        tokens.add(spec_id.strip().upper())
    if branch_name and (match := _FC_BRANCH_SPEC_RE.match(_normalize_branch_name(branch_name))):
        tokens.add(match.group(1).upper())
    return tokens


def _label_matches_spec_tokens(label: str, tokens: set[str]) -> bool:
    cleaned = label.strip().upper()
    return bool(cleaned and tokens) and any(
        cleaned == tok or cleaned.startswith((f"{tok}-", f"{tok}_")) for tok in tokens
    )


def _extract_worktree_item(payload: dict[str, Any]) -> dict[str, Any]:
    result = _unwrap_result(payload)
    return _as_dict(result.get("worktree")) or result


def _extract_worktree_ref_and_path(payload: dict[str, Any]) -> tuple[str, Path]:
    result = _unwrap_result(payload)
    wt = _extract_worktree_item(payload)
    raw_id = str(wt.get("id") or result.get("id") or "").strip()
    raw_path = str(wt.get("path") or wt.get("worktreePath") or result.get("path") or "").strip()
    if not raw_path and "::" in raw_id:
        raw_path = raw_id.split("::", 1)[1].strip()
    if (
        not raw_id
        and raw_path
        and (repo_id := str(wt.get("repoId") or result.get("repoId") or "").strip())
    ):
        raw_id = f"{repo_id}::{raw_path}"
    if not raw_id or not raw_path:
        raise WorkspaceError(
            f"Orca `worktree create` returned incomplete worktree metadata: {payload!r}"
        )
    return raw_id.removeprefix("id:"), Path(raw_path)


def _extract_launch_outcome(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract launch `outcome` from `result.launch.outcome` or top-level `result.outcome`."""
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    if launch and (nested := _as_dict(launch.get("outcome"))) is not None:
        return nested
    if (top := _as_dict(result.get("outcome"))) is not None:
        return top
    if payload is not result and (outer := _as_dict(payload.get("outcome"))) is not None:
        return outer
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            for src in (
                err,
                *(d for k in ("details", "data") if (d := _as_dict(err.get(k))) is not None),
            ):
                if (err_outcome := _as_dict(src.get("outcome"))) is not None:
                    return err_outcome
    return None


def _extract_launch_receipt(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract launch `receipt` from `result.launch.receipt` or top-level `result.receipt`."""
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    if launch and (nested := _as_dict(launch.get("receipt"))) is not None:
        return nested
    if (top := _as_dict(result.get("receipt"))) is not None:
        return top
    if payload is not result and (outer := _as_dict(payload.get("receipt"))) is not None:
        return outer
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            for src in (
                err,
                *(d for k in ("details", "data") if (d := _as_dict(err.get(k))) is not None),
            ):
                if (err_receipt := _as_dict(src.get("receipt"))) is not None:
                    return err_receipt
    return None


def _extract_launch_outcome_kind(payload: dict[str, Any]) -> str | None:
    outcome = _extract_launch_outcome(payload)
    if outcome and (kind := _first_str(outcome.get("kind"))):
        return kind.lower()
    receipt = _extract_launch_receipt(payload)
    if receipt and (mode := _first_str(receipt.get("mode"))):
        norm_mode = mode.lower()
        if norm_mode in {"terminal", "structured"}:
            return norm_mode
    return None


def _extract_terminal_handle(payload: dict[str, Any]) -> str | None:
    """Extract a spawned Orca terminal handle (`term_...`) from launch outcome or result."""
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    outcome = _extract_launch_outcome(payload)
    candidates: list[Any] = []
    if outcome:
        candidates.extend((outcome.get("handle"), outcome.get("terminalHandle")))
    if launch:
        candidates.extend((launch.get("agentTerminalHandle"), launch.get("terminalHandle")))
    for src in (result, payload):
        candidates.extend(
            (src.get("agentTerminalHandle"), src.get("terminalHandle"), src.get("handle"))
        )
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            for src in (
                err,
                *(d for k in ("details", "data") if (d := _as_dict(err.get(k))) is not None),
            ):
                candidates.extend(
                    (
                        src.get("agentTerminalHandle"),
                        src.get("terminalHandle"),
                        src.get("handle"),
                    )
                )
    for item in candidates:
        if isinstance(item, str) and (cleaned := item.strip()) and _is_terminal_handle(cleaned):
            return cleaned
    return None


def _extract_operation_id(payload: dict[str, Any]) -> str | None:
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    receipt = _extract_launch_receipt(payload)
    sources: list[dict[str, Any]] = [d for d in (receipt, launch, result, payload) if d is not None]
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            sources.append(err)
            sources.extend(
                d for k in ("details", "data", "receipt") if (d := _as_dict(err.get(k))) is not None
            )
    return _first_str(*(src.get(k) for src in sources for k in ("operationId", "operation_id")))


def _validate_launch_prompt(payload: dict[str, Any]) -> None:
    """Fail closed if `agent launch` reported a prompt delivery error or refusal."""
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    if launch and (launch.get("ok") is False or launch.get("error")):
        raise RunnerExecutionError(
            f"Orca `agent launch` reported launch error: {launch.get('error') or launch!r}"
        )
    for info in (
        p
        for p in (launch.get("prompt") if launch else None, result.get("prompt"))
        if isinstance(p, dict)
    ):
        if info.get("ok") is False:
            detail = (
                info.get("error")
                or info.get("message")
                or info.get("reason")
                or info.get("status")
                or info
            )
            raise RunnerExecutionError(f"Orca `agent launch` prompt delivery failed: {detail}")
        if info.get("delivered") is False or info.get("sent") is False:
            raise RunnerExecutionError(
                f"Orca `agent launch` initial prompt was not delivered: {info!r}"
            )
        if err := info.get("error"):
            raise RunnerExecutionError(f"Orca `agent launch` prompt error: {err}")
        for key in ("status", "outcome"):
            raw = info.get(key)
            if isinstance(raw, str) and raw.strip().lower() in _BAD_LAUNCH_PROMPT_STATUSES:
                detail = info.get("detail") or info.get("reason") or info.get("message") or raw
                raise RunnerExecutionError(f"Orca `agent launch` prompt {key}={raw!r}: {detail}")


def _extract_session_ref(payload: dict[str, Any]) -> str | None:
    """Extract an Orca chat session ID, strictly excluding terminal handles (`term_...`)."""
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    outcome = _extract_launch_outcome(payload)
    candidates: list[Any] = []
    if outcome:
        candidates.extend((outcome.get("orcaSessionId"), outcome.get("sessionId")))
        if _extract_launch_outcome_kind(payload) != "terminal":
            candidates.append(outcome.get("handle"))
    if launch:
        candidates.extend((launch.get("orcaSessionId"), launch.get("sessionId")))
    for src in (result, payload):
        candidates.extend((src.get("orcaSessionId"), src.get("sessionId"), src.get("session_ref")))
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            for src in (
                err,
                *(d for k in ("details", "data") if (d := _as_dict(err.get(k))) is not None),
            ):
                candidates.extend(
                    (src.get("orcaSessionId"), src.get("sessionId"), src.get("session_ref"))
                )
    for item in candidates:
        if isinstance(item, str) and (cleaned := item.strip()) and not _is_terminal_handle(cleaned):
            return cleaned
    return None


def _extract_request_id(payload: dict[str, Any]) -> str | None:
    result = _unwrap_result(payload)
    launch = _as_dict(result.get("launch"))
    sources: list[dict[str, Any]] = [
        d
        for d in (
            _as_dict(launch.get("prompt")) if launch else None,
            _as_dict(result.get("prompt")),
            _extract_launch_receipt(payload),
            *(_as_dict(p.get(k)) for k in ("receipt", "send") for p in (result, payload)),
            result,
            payload,
        )
        if d is not None
    ]
    for parent in (result, payload):
        if err := _as_dict(parent.get("error")):
            sources.append(err)
            sources.extend(
                d for k in ("details", "data", "receipt") if (d := _as_dict(err.get(k))) is not None
            )
    return _first_str(*(src.get(k) for src in sources for k in ("requestId", "request_id")))


def _extract_message_text(entry: dict[str, Any]) -> str:
    if direct := _first_str(*(entry.get(k) for k in ("text", "body", "message"))):
        return direct
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts = [
            txt
            for block in content
            if (
                txt := _first_str(
                    block
                    if isinstance(block, str)
                    else (block.get("text") if isinstance(block, dict) else None)
                )
            )
        ]
        return "\n".join(parts)
    return ""


def _entry_role(entry: Mapping[str, Any]) -> str:
    return str(entry.get("role") or entry.get("sender") or entry.get("kind") or "").lower()


def _find_transcript_list(result: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    for list_key in ("entries", "messages", "turns", "history"):
        if isinstance(raw_list := result.get(list_key), list):
            return [item for item in raw_list if isinstance(item, dict)]
    return None


def _count_transcript_entries(payload: dict[str, Any]) -> int:
    items = _find_transcript_list(_unwrap_result(payload))
    return len(items) if items is not None else 0


def _extract_agent_read_text(
    payload: dict[str, Any],
    *,
    prior_entry_count: int = 0,
    request_id: str | None = None,
    turn_confirmed: bool = False,
    prompt_text: str | None = None,
) -> str:
    """Extract ONLY the current turn's assistant output (never leaking a prior turn's reply)."""
    result = _unwrap_result(payload)
    is_limited = any(
        src.get(k)
        for src in (result, payload)
        for k in ("limited", "truncated", "hasMore", "has_more")
    )

    if (dict_items := _find_transcript_list(result)) is not None:
        # 1. Exact requestId match when Orca tags transcript entries with requestId
        if request_id:
            by_req = [
                txt
                for item in dict_items
                if str(item.get("requestId") or item.get("request_id") or "").strip() == request_id
                and _entry_role(item) in _ASSISTANT_ROLES
                and (txt := _extract_message_text(item))
            ]
            if by_req:
                return "\n".join(by_req)

        # 2. Locate the current turn's user message (preferring prompt match when provided)
        last_user_idx = matched_prompt_idx = -1
        cleaned_prompt = prompt_text.strip() if isinstance(prompt_text, str) else ""
        for idx, item in enumerate(dict_items):
            if _entry_role(item) in _USER_ROLES:
                last_user_idx = idx
                if (
                    cleaned_prompt
                    and (entry_txt := _extract_message_text(item))
                    and (
                        entry_txt == cleaned_prompt
                        or cleaned_prompt.startswith(entry_txt)
                        or entry_txt.startswith(cleaned_prompt)
                    )
                ):
                    matched_prompt_idx = idx
        target_user_idx = matched_prompt_idx if matched_prompt_idx >= 0 else last_user_idx

        # 3. Slice strictly to current-turn entries (respecting capped sliding windows)
        if is_limited:
            if turn_confirmed and target_user_idx >= 0:
                start_idx = target_user_idx + 1
            elif prior_entry_count == 0:
                start_idx = target_user_idx + 1 if target_user_idx >= 0 else 0
            else:
                return ""
        else:
            start_idx = max(0, min(prior_entry_count, len(dict_items)))
            if target_user_idx >= 0:
                start_idx = max(start_idx, target_user_idx + 1)

        assistant_texts: list[str] = []
        unlabelled_texts: list[str] = []
        for item in dict_items[start_idx:]:
            if not (txt := _extract_message_text(item)):
                continue
            role = _entry_role(item)
            if role in _ASSISTANT_ROLES:
                assistant_texts.append(txt)
            elif not role:
                unlabelled_texts.append(txt)
        return "\n".join(assistant_texts or unlabelled_texts)

    return (
        _first_str(
            *(result.get(k) for k in ("lastReply", "last_reply", "response", "text", "output"))
        )
        or ""
    )


def _extract_agent_show_state(payload: dict[str, Any]) -> str:
    """Extract Orca session state from `agent show` with active > failed > idle precedence."""
    result = _unwrap_result(payload)
    containers: list[Mapping[str, Any]] = [result]
    if payload is not result:
        containers.append(payload)
    for source in (result, payload) if payload is not result else (result,):
        places = source.get("places")
        if isinstance(places, list):
            containers.extend(place for place in places if isinstance(place, Mapping))

    states: list[str] = []
    for container in containers:
        for key in ("state", "mainAgentState"):
            raw = container.get(key)
            if isinstance(raw, str) and (norm := raw.strip().lower()):
                states.append(norm)

    for state in states:
        if state in _ACTIVE_AGENT_STATES:
            return state
    for state in states:
        if state in _FAILED_AGENT_STATES:
            return state
    for state in states:
        if state in _IDLE_AGENT_STATES:
            return state
    return ""


def _extract_terminal_error_entry(
    payload: dict[str, Any],
    *,
    prior_entry_count: int = 0,
    request_id: str | None = None,
    prompt_text: str | None = None,
) -> str | None:
    """Return trailing error text if the current turn ended on an error entry without reply."""
    result = _unwrap_result(payload)
    is_limited = any(
        src.get(k)
        for src in (result, payload)
        for k in ("limited", "truncated", "hasMore", "has_more")
    )
    dict_items = _find_transcript_list(result)
    if dict_items is None:
        return None

    turn_entries: list[dict[str, Any]] | None = None
    if request_id:
        by_req = [
            item
            for item in dict_items
            if str(item.get("requestId") or item.get("request_id") or "").strip() == request_id
        ]
        if by_req:
            turn_entries = by_req

    if turn_entries is None:
        last_user_idx = matched_prompt_idx = -1
        cleaned_prompt = prompt_text.strip() if isinstance(prompt_text, str) else ""
        for idx, item in enumerate(dict_items):
            if _entry_role(item) in _USER_ROLES:
                last_user_idx = idx
                if (
                    cleaned_prompt
                    and (entry_txt := _extract_message_text(item))
                    and (
                        entry_txt == cleaned_prompt
                        or cleaned_prompt.startswith(entry_txt)
                        or entry_txt.startswith(cleaned_prompt)
                    )
                ):
                    matched_prompt_idx = idx
        target_user_idx = matched_prompt_idx if matched_prompt_idx >= 0 else last_user_idx

        if prior_entry_count <= 0:
            start_idx = target_user_idx + 1 if target_user_idx >= 0 else 0
        elif is_limited:
            if matched_prompt_idx < 0:
                return None
            start_idx = matched_prompt_idx + 1
        else:
            start_idx = max(prior_entry_count, target_user_idx + 1)
        turn_entries = dict_items[start_idx:]

    for item in reversed(turn_entries):
        kind = str(item.get("kind") or "").strip().lower()
        role = str(item.get("role") or "").strip().lower()
        if kind == "error" or role == "error":
            return (
                _extract_message_text(item)
                or _first_str(item.get("error"), item.get("detail"))
                or "Orca agent session ended with an error entry"
            )
        if _entry_role(item) in _ASSISTANT_ROLES and _extract_message_text(item):
            return None
    return None


class OrcaCLIClient:
    """Safe, deterministic subprocess wrapper around the Orca CLI (`--json`)."""

    def __init__(
        self,
        *,
        cli_bin: str | None = None,
        environment: str | None = None,
        runner_fn: SubprocessFn | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        base_env: Mapping[str, str] | None = None,
        platform: str | None = None,
        which_fn: WhichFn | None = None,
        max_retries: int = 3,
        retry_delay_sec: float = 1.5,
        command_timeout_sec: int = 120,
    ) -> None:
        self._base_env: dict[str, str] | None = dict(base_env) if base_env is not None else None
        self.cli_bin = resolve_orca_cli_bin(
            cli_bin, env=self._base_env, platform=platform, which_fn=which_fn
        )
        self.environment = _first_str(environment)
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self._sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self.max_retries = max(0, max_retries)
        self.retry_delay_sec = max(0.0, retry_delay_sec)
        self.command_timeout_sec = max(5, command_timeout_sec)
        self._agent_read_limit_unsupported = False
        self._worktree_list_limit_unsupported = False

    def _build_env(self) -> dict[str, str]:
        return build_sanitized_env(base_env=self._base_env, extra_allow=set(ORCA_EXTRA_ENV_KEYS))

    def _build_argv(self, args: list[str]) -> list[str]:
        if args and args[0].strip().lower() == "open":
            raise OrcaCLIError(
                "Refusing to invoke `orca open` from ForgeCruise control plane "
                "(must never steal desktop focus)."
            )
        argv = [self.cli_bin, *args]
        if self.environment and "--environment" not in args:
            if "--json" in argv:
                idx = argv.index("--json")
                argv[idx:idx] = ["--environment", self.environment]
            else:
                argv.extend(["--environment", self.environment])
        return argv

    def invoke_json(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout_sec: int | None = None,
        allowed_exit_codes: set[int] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Invoke an Orca CLI `--json` subcommand with bounded retry on `runtime_unavailable`."""
        argv = self._build_argv(args)
        env = self._build_env()
        effective_timeout = timeout_sec if timeout_sec is not None else self.command_timeout_sec
        ok_codes = allowed_exit_codes if allowed_exit_codes is not None else {0}
        cmd_label = " ".join(args[:2])

        for attempt in range(self.max_retries + 1):
            try:
                proc = self._runner_fn(
                    argv,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise OrcaCLIError(
                    f"Orca CLI binary not found: {self.cli_bin}", code="binary_not_found"
                ) from exc
            except OSError as exc:
                raise OrcaCLIError(f"Orca CLI launch failed: {exc}", code="launch_failed") from exc
            except subprocess.TimeoutExpired as exc:
                raise OrcaCLIError(
                    f"Orca CLI timed out after {effective_timeout}s ({cmd_label})",
                    code="cli_timeout",
                ) from exc

            parsed = _parse_json_object(proc.stdout)
            explicit_error = parsed is not None and parsed.get("ok") is False
            is_error = proc.returncode != 0 or explicit_error
            code, message = (
                _extract_error_code_and_message(parsed, proc.stdout, proc.stderr, proc.returncode)
                if is_error
                else (None, "")
            )
            if (
                is_error
                and code == "runtime_unavailable"
                and attempt < self.max_retries
                and _is_readonly_orca_command(args)
            ):
                if self.retry_delay_sec > 0:
                    self._sleep_fn(self.retry_delay_sec)
                continue

            if proc.returncode not in ok_codes:
                raise OrcaCLIError(
                    f"Orca CLI failed ({cmd_label}): {message}",
                    code=code,
                    exit_code=proc.returncode,
                    payload=parsed,
                )
            if explicit_error and proc.returncode == 0:
                raise OrcaCLIError(
                    f"Orca CLI returned error ({cmd_label}): {message}",
                    code=code,
                    exit_code=proc.returncode,
                    payload=parsed,
                )
            if parsed is None:
                if proc.returncode == 0 and not proc.stdout.strip():
                    return proc.returncode, {}
                raise OrcaCLIError(
                    f"Orca CLI did not emit valid JSON ({cmd_label}): {proc.stdout.strip()[:240]}",
                    code="invalid_json",
                    exit_code=proc.returncode,
                )
            return proc.returncode, parsed

        raise OrcaCLIError(
            f"Orca CLI failed after {self.max_retries + 1} attempts ({cmd_label})",
            code="runtime_unavailable",
        )

    def run_json(
        self, args: list[str], *, cwd: Path | None = None, timeout_sec: int | None = None
    ) -> dict[str, Any]:
        """Invoke an Orca CLI `--json` subcommand requiring exit code 0."""
        _code, payload = self.invoke_json(args, cwd=cwd, timeout_sec=timeout_sec)
        return payload

    def _run_with_optional_flag(
        self,
        base_args: list[str],
        flag: str,
        value: str | None,
        unsupported_attr: str | None = None,
    ) -> dict[str, Any]:
        if value and not (unsupported_attr and getattr(self, unsupported_attr)):
            try:
                return self.run_json([*base_args, flag, value, "--json"])
            except OrcaCLIError as exc:
                if not _is_unsupported_flag_error(exc, flag):
                    raise
                if unsupported_attr:
                    setattr(self, unsupported_attr, True)
        return self.run_json([*base_args, "--json"])

    def status(self) -> dict[str, Any]:
        """Query `orca status --json` without ever launching or focusing Orca."""
        return self.run_json(["status", "--json"])

    def repo_list(self) -> list[dict[str, Any]]:
        """List repositories registered with Orca."""
        return _extract_list_items(
            self.run_json(["repo", "list", "--json"]), "repos", "repositories", "items"
        )

    def repo_add(self, repo_path: Path) -> dict[str, Any]:
        """Register `repo_path` with Orca via `orca repo add --path <path> --json`."""
        return self.run_json(["repo", "add", "--path", str(repo_path), "--json"])

    def worktree_show(self, selector: str) -> dict[str, Any]:
        """Look up a single Orca-tracked worktree directly via `orca worktree show`."""
        cleaned = selector.strip()
        if not cleaned:
            raise OrcaCLIError(
                "Refusing to call `worktree show` with an empty selector.", code="invalid_selector"
            )
        return self.run_json(["worktree", "show", "--worktree", cleaned, "--json"])

    def worktree_list_payload(
        self, *, repo_selector: str | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """Return raw JSON payload from `orca worktree list` (including coverage metadata)."""
        base_args = ["worktree", "list", *(["--repo", repo_selector] if repo_selector else [])]
        return self._run_with_optional_flag(
            base_args,
            "--limit",
            str(limit) if limit is not None else None,
            "_worktree_list_limit_unsupported",
        )

    def worktree_list(
        self, *, repo_selector: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """List Orca-tracked worktrees (optionally filtered by repo selector)."""
        return _extract_list_items(
            self.worktree_list_payload(repo_selector=repo_selector, limit=limit),
            "worktrees",
            "items",
        )

    def worktree_create(
        self,
        *,
        repo_selector: str,
        name: str,
        base_branch: str,
        branch: str | None = None,
        setup_policy: str = "skip",
    ) -> dict[str, Any]:
        """Create a background Orca-tracked worktree (never passing `--activate`)."""
        base_args = [
            "worktree",
            "create",
            "--repo",
            repo_selector,
            "--name",
            name,
            "--base-branch",
            base_branch,
            "--no-parent",
            "--setup",
            setup_policy,
        ]
        return self._run_with_optional_flag(base_args, "--branch", _normalize_branch_name(branch))

    def worktree_set(
        self,
        selector: str,
        *,
        workspace_status: str | None = None,
        comment: str | None = None,
        unread: bool | None = None,
    ) -> dict[str, Any]:
        """Update Orca worktree card status, comment, and unread indicator."""
        args = ["worktree", "set", "--worktree", selector]
        if workspace_status is not None:
            args.extend(["--workspace-status", workspace_status])
        if comment is not None:
            args.extend(["--comment", comment])
        if unread is True:
            args.append("--unread")
        elif unread is False:
            args.append("--read")
        return self.run_json([*args, "--json"])

    def worktree_rm(self, selector: str, *, force: bool = False) -> dict[str, Any]:
        """Remove an Orca-tracked worktree using an explicit selector (never current/active)."""
        cleaned = selector.strip()
        if not cleaned or cleaned.lower() in {"current", "active"}:
            raise OrcaCLIError(
                f"Refusing to call `worktree rm` with implicit selector {selector!r}; "
                "use an explicit `id:<repoId>::<worktreePath>` selector."
            )
        return self.run_json(
            ["worktree", "rm", "--worktree", cleaned, *(["--force"] if force else []), "--json"]
        )

    def reference_add(self, selector: str, url: str) -> dict[str, Any]:
        """Attach a PR/MR/issue URL to an Orca worktree."""
        return self.run_json(["reference", "add", url, "--worktree", selector, "--json"])

    def agent_installed(self) -> dict[str, Any]:
        """Query installed Orca coding agents via `orca agent installed --json`."""
        return self.run_json(["agent", "installed", "--json"])

    def agent_launch(
        self,
        *,
        agent: str,
        worktree_selector: str,
        prompt: str,
        surface: str = "chat",
        model: str | None = None,
        effort: str | None = None,
    ) -> dict[str, Any]:
        """Launch a visible Orca agent session inside `worktree_selector`."""
        clean_model, clean_effort = _validate_model_and_effort(model, effort)
        args = [
            "agent",
            "launch",
            "--agent",
            agent,
            "--worktree",
            worktree_selector,
            "--surface",
            surface,
            *(["--model", clean_model] if clean_model else []),
            *(["--effort", clean_effort] if clean_effort else []),
            "--prompt",
            prompt,
            "--json",
        ]
        return self.run_json(args)

    def agent_send(self, session_ref: str, prompt: str) -> dict[str, Any]:
        """Continue an existing visible Orca chat session with a follow-up prompt."""
        return self.run_json(["agent", "send", _guard_session_ref(session_ref), prompt, "--json"])

    def agent_show(self, session_ref: str) -> dict[str, Any]:
        """Inspect metadata for an existing Orca chat session."""
        return self.run_json(["agent", "show", _guard_session_ref(session_ref), "--json"])

    def agent_wait(self, request_id: str, *, timeout_sec: int) -> tuple[int, dict[str, Any]]:
        """Wait up to `timeout_sec` (clamped to Orca's 600s max) for a chat turn to complete."""
        bounded = max(1, min(_MAX_ORCA_WAIT_CHUNK_SEC, int(timeout_sec)))
        return self.invoke_json(
            ["agent", "wait", request_id, "--timeout", str(bounded), "--json"],
            timeout_sec=bounded + 30,
            allowed_exit_codes={0, 1, 2},
        )

    def agent_read(self, session_ref: str, *, limit: int | None = None) -> dict[str, Any]:
        """Read conversation history / transcript for `session_ref`."""
        return self._run_with_optional_flag(
            ["agent", "read", _guard_session_ref(session_ref)],
            "--limit",
            str(limit) if limit is not None else None,
            "_agent_read_limit_unsupported",
        )

    def terminal_close(self, handle: str) -> tuple[bool, str]:
        """Close a spawned Orca terminal fail-closed; confirm ONLY on `ptyKilled is True`."""
        cleaned = handle.strip() if isinstance(handle, str) else ""
        if not cleaned or not _is_terminal_handle(cleaned):
            return (
                False,
                f"Refusing to invoke `terminal close` on non-terminal handle {handle!r}",
            )
        try:
            payload = self.run_json(
                ["terminal", "close", "--terminal", cleaned, "--json"],
                timeout_sec=15,
            )
        except OrcaCLIError as exc:
            return False, str(exc)

        if not payload:
            return (
                False,
                "Orca `terminal close` returned empty stdout `{}`; cannot confirm ptyKilled=true",
            )
        if payload.get("ok") is False or payload.get("error"):
            return False, f"Orca `terminal close` returned error: {payload.get('error')!r}"
        result = _as_dict(payload.get("result"))
        if result is None or result.get("ok") is False or result.get("error"):
            return False, "Orca `terminal close` response missing valid `result` object"
        close_info = _as_dict(result.get("close"))
        if close_info is None:
            return False, "Orca `terminal close` response missing `result.close` metadata"
        pty_killed = close_info.get("ptyKilled")
        if pty_killed is True:
            return True, "ptyKilled"
        return (
            False,
            f"Orca `terminal close` did not confirm result.close.ptyKilled=true "
            f"(got {pty_killed!r})",
        )

    def agent_cancel(self, session_ref: str, *, request_id: str | None = None) -> tuple[bool, str]:
        """Attempt strictly fail-closed turn cancellation via `orca agent cancel`."""
        try:
            clean_ref = _guard_session_ref(session_ref)
        except OrcaCLIError as exc:
            return False, str(exc)
        args = [
            "agent",
            "cancel",
            clean_ref,
            *(["--request", request_id] if request_id else []),
            "--json",
        ]
        try:
            payload = self.run_json(args, timeout_sec=15)
        except OrcaCLIError as exc:
            if _is_unsupported_subcommand(exc, "cancel"):
                return (
                    False,
                    "Orca CLI does not support cancelling an active turn; "
                    "preserving worktree safely",
                )
            return False, str(exc)

        result = _unwrap_result(payload)
        cancelled_flag = next(
            (
                v
                for src in (result, payload)
                for k in ("cancelled", "canceled")
                if (v := src.get(k)) is not None
            ),
            None,
        )
        if cancelled_flag is True:
            return True, "cancelled"
        if cancelled_flag is False:
            return False, str(result.get("detail") or result.get("reason") or "cancel refused")
        status = (
            _first_str(result.get("status"), result.get("state"), payload.get("status"))
            or "unknown"
        ).lower()
        return (
            False,
            f"Orca CLI did not explicitly confirm cancelled=true (status={status}); "
            "preserving worktree safely",
        )

    def bot_item_add(
        self,
        *,
        title: str,
        bot_name: str,
        status: str = "in-progress",
        description: str | None = None,
        link: str | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Create a bot tracking item via `orca bot item add --status ... --for bot:<name>`."""
        clean_title = title.strip()
        clean_bot = bot_name.strip().removeprefix("bot:")
        if not clean_title:
            raise OrcaCLIError("Orca bot item title cannot be empty.", code="invalid_title")
        if not clean_bot:
            raise OrcaCLIError("Orca bot_name cannot be empty.", code="invalid_bot_name")
        args = [
            "bot",
            "item",
            "add",
            "--title",
            clean_title,
            "--status",
            status.strip() or "in-progress",
            "--for",
            f"bot:{clean_bot}",
        ]
        if description and description.strip():
            args.extend(["--description", description.strip()])
        if link and link.strip():
            args.extend(["--link", link.strip()])
        args.append("--json")
        return self.run_json(args, timeout_sec=timeout_sec)

    def bot_item_set(
        self,
        item_id: str,
        *,
        status: str | None = None,
        comment: str | None = None,
        note: str | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Update an Orca bot item via `orca bot item set <id>`."""
        clean_id = item_id.strip()
        if not clean_id:
            raise OrcaCLIError("Orca bot item_id cannot be empty.", code="invalid_item_id")
        args = ["bot", "item", "set", clean_id]
        if status is not None and status.strip():
            args.extend(["--status", status.strip()])
        if comment is not None and comment.strip():
            args.extend(["--comment", comment.strip()])
        if note is not None and note.strip():
            args.extend(["--note", note.strip()])
        args.append("--json")
        return self.run_json(args, timeout_sec=timeout_sec)

    def bot_item_done(
        self,
        item_id: str,
        *,
        note: str | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Close an Orca bot item via `orca bot item done <id>`."""
        clean_id = item_id.strip()
        if not clean_id:
            raise OrcaCLIError("Orca bot item_id cannot be empty.", code="invalid_item_id")
        args = ["bot", "item", "done", clean_id]
        if note is not None and note.strip():
            args.extend(["--note", note.strip()])
        args.append("--json")
        return self.run_json(args, timeout_sec=timeout_sec)


def extract_bot_item_id(payload: dict[str, Any]) -> str | None:
    """Extract a canonical string item identifier from an `orca bot item add --json` payload."""
    result = _unwrap_result(payload)
    item = _as_dict(result.get("item")) or _as_dict(payload.get("item"))
    candidates: list[Any] = []
    for src in (item, result, payload):
        if src is None:
            continue
        candidates.extend((src.get("id"), src.get("itemId"), src.get("item_id"), src.get("number")))
    for raw in candidates:
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int) and raw >= 0:
            return str(raw)
        if isinstance(raw, str) and (cleaned := raw.strip()):
            return cleaned
    return None


class OrcaWorktreeObserver:
    """Non-fatal `WorktreeObserver` projecting ForgeCruise lifecycle state to Orca ADE."""

    def __init__(
        self, sandbox: OrcaWorktreeSandbox | None = None, *, client: OrcaCLIClient | None = None
    ) -> None:
        self._sandbox = sandbox
        self.client = client or (sandbox.client if sandbox is not None else OrcaCLIClient())

    def _selector_for(self, worktree_path: Path) -> str:
        if self._sandbox is not None:
            return self._sandbox._worktree_selector(worktree_path, allow_lookup=False)
        return f"path:{worktree_path.expanduser().resolve()}"

    def worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return internal Orca metadata (`ade_provider`, `ade_workspace_ref`) for RunRecord."""
        return (
            self._sandbox._worktree_metadata(worktree_path)
            if self._sandbox is not None
            else {"ade_provider": "orca"}
        )

    def on_worktree_status(
        self, worktree_path: Path, *, status: str, comment: str = "", needs_human: bool = False
    ) -> None:
        """Project lifecycle status, comment, and unread attention flag to Orca (non-fatal)."""
        normalized = status.strip().lower()
        with contextlib.suppress(Exception):
            self.client.worktree_set(
                self._selector_for(worktree_path),
                workspace_status=_ORCA_WORKSPACE_STATUS_MAP.get(normalized, "in-progress"),
                comment=comment,
                unread=bool(needs_human or normalized in {"needs_human", "needs-human"}),
            )

    def on_worktree_reference(
        self, worktree_path: Path, *, url: str, kind: str = "pull_request"
    ) -> None:
        """Attach a PR/MR reference URL to the Orca worktree (non-fatal)."""
        _ = kind
        if cleaned_url := url.strip():
            with contextlib.suppress(Exception):
                self.client.reference_add(self._selector_for(worktree_path), cleaned_url)


class OrcaWorktreeSandbox(GitWorktreeSandbox):
    """Orca-tracked isolated worktree sandbox inheriting all deterministic Git/verify guards."""

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
        boundary_policy: BoundaryPolicyConfig | None = None,
        orca_config: OrcaConfig | None = None,
        client: OrcaCLIClient | None = None,
        worktrees_root: Path | None = None,
        state_dir: Path | None = None,
        verify_scratch_root: Path | None = None,
        verify_executor: VerifyExecutor | None = None,
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        verify_timeout_sec: int = DEFAULT_VERIFY_TIMEOUT_SEC,
        verify_idle_timeout_sec: int = DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
        verify_env_allowlist: Sequence[str] | None = None,
        verify_env_passthrough: Sequence[str] | None = None,
        verify_env_forbidden_keys: Sequence[str] | None = None,
        verify_proxy_url: str | None = None,
        verify_cache_dir: str | None = None,
        verify_transient_retries: int = 0,
        verify_total_budget_sec: int | None = None,
        verify_retry_backoff_sec: float = 2.0,
        submodules: SubmoduleMode | str = SubmoduleMode.NONE,
        submodule_mirrors: Mapping[str, str] | None = None,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
    ) -> None:
        super().__init__(
            repo_root,
            protected_paths=protected_paths,
            boundary_policy=boundary_policy,
            worktrees_root=worktrees_root,
            state_dir=state_dir,
            verify_scratch_root=verify_scratch_root,
            verify_executor=verify_executor,
            project_id=project_id,
            include_engine_python=include_engine_python,
            prepend_worktree_pythonpath=prepend_worktree_pythonpath,
            git_bin=git_bin,
            verify_timeout_sec=verify_timeout_sec,
            verify_idle_timeout_sec=verify_idle_timeout_sec,
            verify_env_allowlist=verify_env_allowlist,
            verify_env_passthrough=verify_env_passthrough,
            verify_env_forbidden_keys=verify_env_forbidden_keys,
            verify_proxy_url=verify_proxy_url,
            verify_cache_dir=verify_cache_dir,
            verify_transient_retries=verify_transient_retries,
            verify_total_budget_sec=verify_total_budget_sec,
            verify_retry_backoff_sec=verify_retry_backoff_sec,
            submodules=submodules,
            submodule_mirrors=submodule_mirrors,
            author_name=author_name,
            author_email=author_email,
        )
        self.orca_config = orca_config or OrcaConfig()
        self.client = client or OrcaCLIClient(
            cli_bin=self.orca_config.cli_bin, environment=self.orca_config.environment
        )
        self._orca_state_lock = threading.RLock()
        self._repo_selector_cache: str | None = self.orca_config.repo_selector
        self._worktree_refs: dict[Path, str] = {}

    def build_observer(self) -> OrcaWorktreeObserver:
        """Build an `OrcaWorktreeObserver` backed by this sandbox's private selector registry."""
        return OrcaWorktreeObserver(self, client=self.client)

    def _targeting_local_runtime(self) -> bool:
        return not self.client.environment or self.client.environment.strip().lower() == "local"

    def _find_repo_selector_readonly(self) -> str | None:
        """Resolve Orca repo selector via cache or `repo list` without auto-registering."""
        with self._orca_state_lock:
            if self._repo_selector_cache:
                return self._repo_selector_cache
        target_resolved = self.repo_root.expanduser().resolve()
        try:
            repos = self.client.repo_list()
        except OrcaCLIError as exc:
            raise WorkspaceError(
                f"Failed to list Orca repositories for {target_resolved}: {exc}"
            ) from exc
        for entry in repos:
            raw_path = entry.get("path") or entry.get("rootPath") or entry.get("repoPath")
            raw_id = entry.get("id")
            if isinstance(raw_path, str) and raw_path.strip() and isinstance(raw_id, str):
                with contextlib.suppress(OSError):
                    if Path(raw_path).expanduser().resolve() == target_resolved:
                        selector = raw_id if raw_id.startswith("id:") else f"id:{raw_id}"
                        with self._orca_state_lock:
                            self._repo_selector_cache = selector
                        return selector
        return None

    def _resolve_repo_selector(self) -> str:
        if selector := self._find_repo_selector_readonly():
            return selector
        target_resolved = self.repo_root.expanduser().resolve()
        if not self.orca_config.auto_register_repo:
            raise WorkspaceError(
                f"Repository {target_resolved} is not registered in Orca and "
                "`orca.auto_register_repo` is disabled."
            )
        try:
            added = self.client.repo_add(target_resolved)
        except OrcaCLIError as exc:
            raise WorkspaceError(
                f"Failed to register repository {target_resolved} in Orca: {exc}"
            ) from exc
        result = _unwrap_result(added)
        repo_obj = _as_dict(result.get("repo")) or result
        added_id = str(repo_obj.get("id") or result.get("id") or "").strip()
        if not added_id:
            raise WorkspaceError(
                f"Orca `repo add` did not return a repository ID for {target_resolved}: {added!r}"
            )
        selector = added_id if added_id.startswith("id:") else f"id:{added_id}"
        with self._orca_state_lock:
            self._repo_selector_cache = selector
        return selector

    def _list_linked_git_worktrees(self) -> dict[Path, tuple[str | None, bool]]:
        """Map canonical linked Git worktree paths (excluding primary) to `(branch, exists)`."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if proc.returncode != 0:
            return {}
        main_root = self.repo_root.expanduser().resolve()
        linked: dict[Path, tuple[str | None, bool]] = {}
        current_wt: Path | None = None
        current_branch: str | None = None

        def _commit() -> None:
            if current_wt is None:
                return
            try:
                resolved = current_wt.expanduser().resolve()
            except OSError:
                resolved = current_wt
            if resolved != main_root:
                linked[resolved] = (current_branch, current_wt.is_dir())

        for line in (raw.strip() for raw in proc.stdout.splitlines()):
            if not line:
                _commit()
                current_wt = current_branch = None
            elif line.startswith("worktree "):
                _commit()
                current_wt, current_branch = Path(line.removeprefix("worktree ").strip()), None
            elif line.startswith("branch "):
                current_branch = (
                    _normalize_branch_name(line.removeprefix("branch ").strip()) or None
                )
        _commit()
        return linked

    def _is_verified_owned_worktree(
        self,
        resolved_path: Path,
        *,
        item: Mapping[str, Any] | None = None,
        clean_id: str | None = None,
        spec_id: str | None = None,
        branch_name: str | None = None,
    ) -> bool:
        with self._orca_state_lock:
            tracked_ref = self._worktree_refs.get(resolved_path)
        if tracked_ref is not None and (clean_id is None or tracked_ref == clean_id):
            return True
        if self.worktrees_root is not None:
            with contextlib.suppress(OSError):
                if resolved_path.is_relative_to(self.worktrees_root.expanduser().resolve()):
                    return True
        if tokens := _expected_spec_tokens(spec_id, branch_name):
            item_name = (
                str(item.get("name") or item.get("displayName") or "").strip()
                if isinstance(item, Mapping)
                else ""
            )
            return _label_matches_spec_tokens(item_name or resolved_path.name, tokens)
        return False

    def _verify_created_worktree(
        self, payload: dict[str, Any], *, repo_selector: str
    ) -> tuple[str, Path]:
        wt_ref, wt_path = _extract_worktree_ref_and_path(payload)
        wt_item = _extract_worktree_item(payload)
        expected_repo_id = repo_selector.strip().removeprefix("id:")
        item_repo_id = _extract_item_repo_id(wt_item, wt_ref)
        if expected_repo_id and item_repo_id and item_repo_id != expected_repo_id:
            raise WorkspaceError(
                f"Orca `worktree create` returned worktree {wt_ref!r} for repo "
                f"{item_repo_id!r}, expected {expected_repo_id!r}."
            )
        if not _is_local_execution_host(wt_item, targeting_local=self._targeting_local_runtime()):
            raise WorkspaceError(f"Orca `worktree create` returned non-local worktree {wt_ref!r}.")
        if _is_main_worktree_item(wt_item):
            raise WorkspaceError("Orca returned the primary checkout")
        if not wt_path.is_dir():
            raise WorkspaceError(
                f"Orca `worktree create` returned missing worktree directory: {wt_path}"
            )
        resolved = wt_path.expanduser().resolve()
        main_root = self.repo_root.expanduser().resolve()
        if resolved == main_root:
            raise WorkspaceError("Orca returned the primary checkout")
        if resolved not in self._list_linked_git_worktrees():
            raise WorkspaceError(
                f"Orca `worktree create` path {resolved} is not registered as a linked Git "
                f"worktree of {main_root}."
            )
        return wt_ref, wt_path

    def _find_existing_orca_worktree(
        self,
        *,
        repo_selector: str,
        spec_id: str | None = None,
        branch_name: str | None = None,
        worktree_path: Path | None = None,
        require_ownership: bool = True,
    ) -> tuple[str, Path] | None:
        try:
            payload = self.client.worktree_list_payload(
                repo_selector=repo_selector or None, limit=_DEFAULT_WORKTREE_LIST_LIMIT
            )
        except OrcaCLIError as exc:
            raise WorkspaceError(f"Failed to list Orca worktrees: {exc}") from exc

        items = _extract_list_items(payload, "worktrees", "items")
        targeting_local = self._targeting_local_runtime()
        coverage_error = _check_worktree_list_coverage(
            payload, items, targeting_local=targeting_local
        )
        expected_repo_id = repo_selector.strip().removeprefix("id:") if repo_selector else ""
        main_root = self.repo_root.expanduser().resolve()
        target_path = worktree_path.expanduser().resolve() if worktree_path is not None else None
        target_branch = _normalize_branch_name(branch_name) if branch_name is not None else None
        linked_worktrees = self._list_linked_git_worktrees()

        matches: list[tuple[str, Path]] = []
        for item in items:
            raw_id = str(item.get("id") or "").strip()
            raw_path = str(item.get("path") or item.get("worktreePath") or "").strip()
            if not raw_path and "::" in raw_id:
                raw_path = raw_id.split("::", 1)[1].strip()
            if not raw_id or not raw_path:
                continue
            clean_id = raw_id.removeprefix("id:")
            item_repo_id = _extract_item_repo_id(item, clean_id)
            if expected_repo_id and item_repo_id and item_repo_id != expected_repo_id:
                continue
            try:
                resolved_candidate = Path(raw_path).expanduser().resolve()
            except OSError:
                continue
            if not (
                (target_path is not None and resolved_candidate == target_path)
                or (target_branch is not None and _extract_item_branch(item) == target_branch)
            ):
                continue

            if expected_repo_id and item_repo_id != expected_repo_id:
                raise WorkspaceError(
                    f"Orca worktree {clean_id!r} cannot be verified as belonging to repository "
                    f"{expected_repo_id!r}."
                )
            if not _is_local_execution_host(item, targeting_local=targeting_local):
                raise WorkspaceError(
                    f"Orca worktree {clean_id!r} ({resolved_candidate}) is not on the local "
                    "execution host; refusing to reuse."
                )
            if resolved_candidate == main_root or _is_main_worktree_item(item):
                raise WorkspaceError(
                    f"Orca worktree {clean_id!r} points to the primary checkout {main_root}; "
                    "refusing to reuse or modify."
                )
            if target_branch is not None:
                linked_info = linked_worktrees.get(resolved_candidate)
                if linked_info is None or not linked_info[1] or not resolved_candidate.is_dir():
                    raise WorkspaceError(
                        f"Orca worktree {clean_id!r} ({resolved_candidate}) is not an existing "
                        f"linked Git worktree of {main_root}; refusing to reuse."
                    )
                if require_ownership and not self._is_verified_owned_worktree(
                    resolved_candidate,
                    item=item,
                    clean_id=clean_id,
                    spec_id=spec_id,
                    branch_name=target_branch,
                ):
                    raise WorkspaceError(
                        f"Orca worktree {clean_id!r} ({resolved_candidate}) holding branch "
                        f"{target_branch!r} is not verified as ForgeCruise-owned; refusing to "
                        "reuse or reset."
                    )
            matches.append((clean_id, resolved_candidate))

        if len(matches) > 1:
            raise WorkspaceError(
                f"Ambiguous Orca worktree match ({len(matches)} worktrees: "
                f"{', '.join(str(p) for _, p in matches)}); refusing to reuse."
            )
        if len(matches) == 1:
            clean_id, matched = matches[0]
            if target_branch is not None:
                actual = linked_worktrees[matched][0]
                if actual != target_branch:
                    raise WorkspaceError(
                        f"Orca worktree {clean_id!r} has Git branch {actual!r}, "
                        f"expected {target_branch!r}; refusing to reuse."
                    )
            return matches[0]
        if coverage_error:
            raise WorkspaceError(
                f"{coverage_error}; cannot prove absence of matching Orca worktree."
            )
        return None

    def _find_git_worktree_for_branch(self, branch_name: str) -> Path | None:
        target_branch = _normalize_branch_name(branch_name)
        if not target_branch:
            return None
        holders = [
            path
            for path, (br, _exists) in self._list_linked_git_worktrees().items()
            if br == target_branch
        ]
        if len(holders) > 1:
            raise WorkspaceError(
                f"Ambiguous Git worktrees holding branch {target_branch!r}: "
                + ", ".join(str(p) for p in holders)
            )
        return holders[0] if holders else None

    def _guard_other_branch_holder(
        self,
        branch_name: str,
        *,
        spec_id: str | None = None,
        exclude_path: Path | None = None,
        detach_verified: bool = False,
        reject_verified: bool = False,
    ) -> None:
        """Fail closed on unverified (or any, when `reject_verified`) holder of `branch_name`."""
        normalized_branch = _normalize_branch_name(branch_name)
        if not normalized_branch:
            return
        if reject_verified:
            main_proc = self._run_git(
                ["symbolic-ref", "--short", "-q", "HEAD"], cwd=self.repo_root, check=False
            )
            if (
                main_proc.returncode == 0
                and _normalize_branch_name(main_proc.stdout) == normalized_branch
            ):
                raise WorkspaceError(
                    f"Branch {normalized_branch!r} is checked out in primary checkout "
                    f"{self.repo_root.expanduser().resolve()}; refusing to detach or reset."
                )
        holder_wt = self._find_git_worktree_for_branch(normalized_branch)
        if holder_wt is None:
            return
        try:
            holder_resolved = holder_wt.expanduser().resolve()
        except OSError:
            holder_resolved = holder_wt
        if exclude_path is not None:
            with contextlib.suppress(OSError):
                if holder_resolved == exclude_path.expanduser().resolve():
                    return
        if not holder_wt.is_dir():
            if reject_verified:
                raise WorkspaceError(
                    f"Branch {normalized_branch!r} is registered to missing worktree "
                    f"{holder_resolved}; refusing to detach or reset."
                )
            if detach_verified:
                self._run_git(["worktree", "prune"], check=False)
            return
        if not self._is_verified_owned_worktree(
            holder_resolved, spec_id=spec_id, branch_name=normalized_branch
        ):
            raise WorkspaceError(
                f"Branch {normalized_branch!r} is checked out in unverified worktree "
                f"{holder_resolved}; refusing to detach or reset."
            )
        if reject_verified:
            raise WorkspaceError(
                f"Branch {normalized_branch!r} is already checked out in worktree "
                f"{holder_resolved}; refusing to detach or reset."
            )
        if detach_verified:
            self._run_git(["checkout", "--detach"], cwd=holder_wt, check=True)

    def _resolve_worktree_ref(
        self,
        worktree_path: Path,
        *,
        allow_lookup: bool = False,
        raise_on_lookup_error: bool = False,
    ) -> str | None:
        resolved = worktree_path.expanduser().resolve()
        with self._orca_state_lock:
            if cached := self._worktree_refs.get(resolved):
                return cached
        if not allow_lookup:
            return None

        try:
            shown = self.client.worktree_show(f"path:{resolved}")
        except OrcaCLIError as exc:
            if _is_selector_not_found(exc):
                return None
            if not _is_unsupported_subcommand(exc, "show"):
                if raise_on_lookup_error:
                    raise WorkspaceError(
                        f"Failed to look up Orca worktree {resolved}: {exc}"
                    ) from exc
                return None
            # Fallback to repo-scoped `worktree list` ONLY when `worktree show` is unsupported
            try:
                repo_selector = self._find_repo_selector_readonly()
                found = (
                    self._find_existing_orca_worktree(
                        repo_selector=repo_selector, worktree_path=resolved, require_ownership=False
                    )
                    if repo_selector is not None
                    else None
                )
            except WorkspaceError:
                if raise_on_lookup_error:
                    raise
                return None
            if found is None:
                return None
            wt_ref = found[0]
        else:
            wt_item = _extract_worktree_item(shown)
            wt_ref, wt_path = _extract_worktree_ref_and_path(shown)
            err_msg = (
                f"Orca `worktree show` returned mismatched path {wt_path} for {resolved}."
                if wt_path.expanduser().resolve() != resolved
                else (
                    f"Orca `worktree show` returned non-local worktree {wt_ref!r} for {resolved}."
                    if not _is_local_execution_host(
                        wt_item, targeting_local=self._targeting_local_runtime()
                    )
                    else None
                )
            )
            if err_msg:
                if raise_on_lookup_error:
                    raise WorkspaceError(err_msg)
                return None

        with self._orca_state_lock:
            self._worktree_refs[resolved] = wt_ref
        return wt_ref

    def _worktree_selector(self, worktree_path: Path, *, allow_lookup: bool = False) -> str:
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=allow_lookup)
        return f"id:{ref}" if ref else f"path:{worktree_path.expanduser().resolve()}"

    def _worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        meta = {"ade_provider": "orca"}
        if ref := self._resolve_worktree_ref(worktree_path, allow_lookup=False):
            meta["ade_workspace_ref"] = ref
        return meta

    def _is_strict_ancestor(self, ancestor_sha: str, descendant_sha: str, *, cwd: Path) -> bool:
        clean_anc = ancestor_sha.strip()
        clean_desc = descendant_sha.strip()
        if (
            not clean_anc
            or not clean_desc
            or clean_anc.startswith("-")
            or clean_desc.startswith("-")
        ):
            return False
        proc = self._run_git(
            ["merge-base", "--is-ancestor", clean_anc, clean_desc],
            cwd=cwd,
            check=False,
        )
        return proc.returncode == 0

    def _verify_local_branch_can_advance(
        self, normalized_branch: str, commit_sha: str, *, cwd: Path
    ) -> str | None:
        local_proc = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{normalized_branch}"],
            cwd=cwd,
            check=False,
        )
        if local_proc.returncode != 0:
            return None
        local_sha = local_proc.stdout.strip()
        if local_sha != commit_sha and not self._is_strict_ancestor(local_sha, commit_sha, cwd=cwd):
            raise WorkspaceError(
                f"Local branch {normalized_branch!r} ({local_sha[:12]}) is ahead of or "
                f"diverged from resolved SHA {commit_sha[:12]}; refusing to overwrite."
            )
        return local_sha

    def _validate_worktree_identity(
        self,
        worktree_path: Path,
        normalized_branch: str,
        *,
        spec_id: str | None = None,
        verified_owned: bool = False,
    ) -> Path:
        if not worktree_path.is_dir():
            raise WorkspaceError(f"Orca worktree directory does not exist: {worktree_path}")
        resolved = worktree_path.expanduser().resolve()
        main_root = self.repo_root.expanduser().resolve()
        if resolved == main_root:
            raise WorkspaceError("Orca returned the primary checkout")
        if resolved not in self._list_linked_git_worktrees():
            raise WorkspaceError(
                f"Refusing to mutate {resolved}: not registered as a linked Git worktree of "
                f"{main_root}."
            )
        if not verified_owned and not self._is_verified_owned_worktree(
            resolved, spec_id=spec_id, branch_name=normalized_branch
        ):
            raise WorkspaceError(
                f"Refusing to mutate unverified Orca worktree {resolved} for branch "
                f"{normalized_branch!r}."
            )
        return resolved

    def _read_current_branch(self, worktree_path: Path) -> str:
        current_proc = self._run_git(
            ["symbolic-ref", "--short", "-q", "HEAD"], cwd=worktree_path, check=False
        )
        return _normalize_branch_name(current_proc.stdout) if current_proc.returncode == 0 else ""

    def _ensure_clean_worktree(self, worktree_path: Path) -> None:
        if self._run_git(
            ["status", "--porcelain", "--ignore-submodules=none", "--untracked-files=all"],
            cwd=worktree_path,
        ).stdout:
            raise WorkspaceError("Refusing dirty Orca worktree")

    def _fast_forward_branch_head(self, worktree_path: Path, commit_sha: str) -> None:
        current_head = self.get_head_sha(worktree_path)
        if current_head == commit_sha:
            return
        if not self._is_strict_ancestor(current_head, commit_sha, cwd=worktree_path):
            raise WorkspaceError("Orca checkout differs from resolved branch SHA")
        self._run_git(
            [
                "-c",
                "submodule.recurse=false",
                "merge",
                "--ff-only",
                "--no-autostash",
                "--no-overwrite-ignore",
                commit_sha,
            ],
            cwd=worktree_path,
            check=True,
        )
        updated_head = self.get_head_sha(worktree_path)
        if updated_head != commit_sha:
            raise WorkspaceError(
                f"Orca fast-forward left HEAD at {updated_head}, expected {commit_sha}."
            )

    def _tree_entry_mode(self, rev: str, rel_path: str, *, cwd: Path) -> str | None:
        proc = self._run_git(
            ["ls-tree", "-z", rev, "--", rel_path],
            cwd=cwd,
            check=False,
            literal_pathspecs=True,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        for entry in proc.stdout.split("\x00"):
            if not entry or "\t" not in entry:
                continue
            meta, raw_path = entry.split("\t", 1)
            if raw_path != rel_path:
                continue
            fields = meta.split()
            if len(fields) == 3:
                return fields[0]
        return None

    @staticmethod
    def _dir_contains_symlink(root_dir: Path) -> bool:
        stack: list[Path] = [root_dir]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                return True
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                        except OSError:
                            return True
            except OSError:
                return True
        return False

    def _preflight_retained_submodules(
        self,
        wt_path: Path,
        *,
        current_head: str,
        align_sha: str,
        target_plan: Sequence[_PlannedSubmodule],
    ) -> tuple[list[_PlannedSubmodule], bool, list[str]]:
        """Validate current and newly introduced submodule paths before advancing `HEAD`."""
        if self.submodules == SubmoduleMode.NONE:
            return [], True, []
        resolved_wt = wt_path.resolve(strict=True)
        current_plan = self._plan_submodules(current_head, cwd=wt_path)
        current_by_path = {entry.rel_path: entry for entry in current_plan}
        already_assembled: set[str] = set()

        for entry in current_plan:
            parts = entry.rel_path.split("/")
            cur = resolved_wt
            for seg in parts[:-1]:
                cur = cur / seg
                try:
                    if cur.is_symlink():
                        raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")
                    if cur.exists() and not cur.is_dir():
                        raise WorkspaceError(
                            f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: "
                            f"intermediate path {cur} is not a directory"
                        )
                except OSError as exc:
                    raise WorkspaceError(
                        f"Unable to inspect submodule path {entry.rel_path!r} ({cur}): {exc}"
                    ) from exc

            target = cur / parts[-1]
            try:
                if target.is_symlink():
                    raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")
                if not target.exists():
                    continue
                if not target.is_dir():
                    raise WorkspaceError(
                        f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: "
                        f"expected directory at {target}"
                    )
                resolved_target = target.resolve(strict=True)
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to inspect submodule path {entry.rel_path!r} ({target}): {exc}"
                ) from exc

            if (
                resolved_target != target
                or resolved_target == resolved_wt
                or not resolved_target.is_relative_to(resolved_wt)
            ):
                raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")

            try:
                has_entries = any(target.iterdir())
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to inspect submodule directory {entry.rel_path!r}: {exc}"
                ) from exc
            if not has_entries:
                continue

            git_marker = target / ".git"
            if git_marker.is_symlink() or not git_marker.exists():
                raise WorkspaceError(
                    f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: missing .git"
                )
            top_proc = self._run_git(["rev-parse", "--show-toplevel"], cwd=target, check=False)
            if top_proc.returncode != 0 or not top_proc.stdout.strip():
                raise WorkspaceError(
                    f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: "
                    "invalid Git repository"
                )
            try:
                if Path(top_proc.stdout.strip()).resolve(strict=True) != resolved_target:
                    raise WorkspaceError(
                        f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: "
                        "nested .git does not match submodule root"
                    )
            except OSError as exc:
                raise WorkspaceError(
                    f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: {exc}"
                ) from exc

            status_proc = self._run_git(
                [
                    "status",
                    "--porcelain",
                    "--ignore-submodules=none",
                    "--untracked-files=all",
                    "--ignored",
                ],
                cwd=target,
                check=False,
            )
            if status_proc.returncode != 0 or status_proc.stdout:
                raise WorkspaceError(f"Refusing dirty Orca worktree submodule {entry.rel_path!r}")
            head_proc = self._run_git(["rev-parse", "--verify", "HEAD"], cwd=target, check=False)
            if head_proc.returncode != 0 or head_proc.stdout.strip().lower() != entry.oid.lower():
                raise WorkspaceError(
                    f"Refusing dirty Orca worktree submodule {entry.rel_path!r}: "
                    f"HEAD differs from pinned {entry.oid}"
                )
            already_assembled.add(entry.rel_path)

        def _owning_validated_repo(rel_path: str) -> tuple[Path, str, str, bool] | None:
            path_parts = rel_path.split("/")
            for cut in range(len(path_parts) - 1, 0, -1):
                candidate = "/".join(path_parts[:cut])
                if candidate in current_by_path:
                    anc = current_by_path[candidate]
                    if anc.rel_path not in already_assembled:
                        return None
                    return (
                        resolved_wt / anc.rel_path,
                        anc.oid,
                        rel_path.removeprefix(f"{anc.rel_path}/"),
                        True,
                    )
            return wt_path, current_head, rel_path, False

        for entry in target_plan:
            if entry.rel_path in current_by_path:
                continue
            parts = entry.rel_path.split("/")
            cur = resolved_wt
            intermediate_is_tracked_file = False
            for idx, seg in enumerate(parts[:-1]):
                cur = cur / seg
                try:
                    if cur.is_symlink():
                        raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")
                    if cur.exists() and not cur.is_dir():
                        prefix_rel = "/".join(parts[: idx + 1])
                        owner = _owning_validated_repo(prefix_rel)
                        mode = (
                            self._tree_entry_mode(owner[1], owner[2], cwd=owner[0])
                            if owner is not None
                            else None
                        )
                        if mode in {"100644", "100755"}:
                            intermediate_is_tracked_file = True
                            break
                        raise WorkspaceError(
                            f"Refusing newly added submodule path {entry.rel_path!r}: "
                            f"intermediate path {cur} is not a directory"
                        )
                except OSError as exc:
                    raise WorkspaceError(
                        f"Unable to inspect newly added submodule path {entry.rel_path!r} "
                        f"({cur}): {exc}"
                    ) from exc
            if intermediate_is_tracked_file:
                continue

            target = resolved_wt / entry.rel_path
            try:
                if target.is_symlink():
                    raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")
                if not target.exists():
                    continue
                if not target.is_dir():
                    owner = _owning_validated_repo(entry.rel_path)
                    mode = (
                        self._tree_entry_mode(owner[1], owner[2], cwd=owner[0])
                        if owner is not None
                        else None
                    )
                    if mode in {"100644", "100755"}:
                        continue
                    raise WorkspaceError(
                        f"Refusing newly added submodule path {entry.rel_path!r}: "
                        f"regular file exists at {target}"
                    )
                resolved_target = target.resolve(strict=True)
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to inspect newly added submodule path {entry.rel_path!r} "
                    f"({target}): {exc}"
                ) from exc

            if (
                resolved_target != target
                or resolved_target == resolved_wt
                or not resolved_target.is_relative_to(resolved_wt)
            ):
                raise WorkspaceError(f"Refusing symlinked submodule {entry.rel_path!r}")

            try:
                has_entries = any(target.iterdir())
            except OSError as exc:
                raise WorkspaceError(
                    f"Unable to inspect newly added submodule directory {entry.rel_path!r}: {exc}"
                ) from exc
            if has_entries:
                owner = _owning_validated_repo(entry.rel_path)
                if (
                    owner is not None
                    and self._tree_entry_mode(owner[1], owner[2], cwd=owner[0]) == "040000"
                ):
                    owner_clean = owner[3]
                    if not owner_clean:
                        dir_status = self._run_git(
                            [
                                "status",
                                "--porcelain",
                                "--ignore-submodules=none",
                                "--untracked-files=all",
                                "--ignored",
                                "--",
                                owner[2],
                            ],
                            cwd=owner[0],
                            check=False,
                            literal_pathspecs=True,
                        )
                        owner_clean = dir_status.returncode == 0 and not dir_status.stdout
                    if owner_clean and not self._dir_contains_symlink(target):
                        continue
                raise WorkspaceError(
                    f"Refusing newly added submodule path {entry.rel_path!r}: "
                    f"unexpected non-empty directory at {target}"
                )

        all_target_already_assembled = current_head == align_sha and all(
            entry.rel_path in already_assembled for entry in target_plan
        )

        dropped_replaced_by_tree: list[str] = []
        if current_head != align_sha:
            current_top = {entry.rel_path for entry in current_plan if entry.depth == 1}
            target_top = {entry.rel_path for entry in target_plan if entry.depth == 1}
            for rel_path in sorted(current_top - target_top):
                disk_path = resolved_wt / rel_path
                if (
                    disk_path.is_dir()
                    and self._tree_entry_mode(align_sha, rel_path, cwd=wt_path) == "040000"
                ):
                    dropped_replaced_by_tree.append(rel_path)

        return current_plan, all_target_already_assembled, dropped_replaced_by_tree

    @contextlib.contextmanager
    def _stash_replaced_submodule_dirs(
        self, wt_path: Path, rel_paths: Sequence[str]
    ) -> Iterator[None]:
        """Temporarily stash verified dropped submodules replaced by tracked trees during merge."""
        if not rel_paths:
            yield
            return
        resolved_wt = wt_path.resolve(strict=True)
        try:
            stash_root = Path(tempfile.mkdtemp(prefix=".fc-submod-stash-", dir=resolved_wt.parent))
        except OSError as exc:
            raise WorkspaceError(
                f"Failed to prepare temporary stash for replaced submodules in {wt_path}: {exc}"
            ) from exc
        moved: list[tuple[Path, Path]] = []
        succeeded = False
        try:
            for idx, rel_path in enumerate(rel_paths):
                src = resolved_wt / rel_path
                if not src.is_dir():
                    continue
                dst = stash_root / str(idx)
                os.rename(src, dst)
                src.mkdir()
                moved.append((src, dst))
            yield
            succeeded = True
        except Exception:
            for src, dst in reversed(moved):
                if dst.exists():
                    with contextlib.suppress(OSError):
                        if src.is_dir() and not any(src.iterdir()):
                            src.rmdir()
                    if not src.exists():
                        src.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(dst, src)
            raise
        finally:
            if succeeded:
                for _src, dst in moved:
                    if dst.exists():
                        _make_scratch_tree_writable(dst)
                        shutil.rmtree(dst, ignore_errors=True)
            with contextlib.suppress(OSError):
                shutil.rmtree(stash_root)

    def _align_worktree_checkout(
        self,
        worktree_path: Path,
        branch_name: str,
        commit_sha: str,
        *,
        spec_id: str | None = None,
        verified_owned: bool = False,
        reset_if_on_branch: bool = True,
        newly_created: bool = False,
        clean_untracked: bool = False,
    ) -> None:
        normalized_branch = _normalize_branch_name(branch_name)
        resolved = self._validate_worktree_identity(
            worktree_path,
            normalized_branch,
            spec_id=spec_id,
            verified_owned=verified_owned,
        )
        if not reset_if_on_branch:
            self._ensure_clean_worktree(worktree_path)

        current_branch = self._read_current_branch(worktree_path)
        if not reset_if_on_branch:
            if not newly_created:
                if current_branch != normalized_branch:
                    if not current_branch:
                        raise WorkspaceError(
                            f"Refusing retained Orca worktree {resolved} with detached HEAD; "
                            f"expected branch {normalized_branch!r}."
                        )
                    raise WorkspaceError(
                        f"Refusing retained Orca worktree {resolved} on branch "
                        f"{current_branch!r}; expected {normalized_branch!r}."
                    )
                self._guard_other_branch_holder(
                    normalized_branch,
                    spec_id=spec_id,
                    exclude_path=resolved,
                    detach_verified=False,
                    reject_verified=True,
                )
                self._fast_forward_branch_head(worktree_path, commit_sha)
                return

            self._guard_other_branch_holder(
                normalized_branch,
                spec_id=spec_id,
                exclude_path=resolved,
                detach_verified=False,
                reject_verified=True,
            )
            if current_branch == normalized_branch:
                self._fast_forward_branch_head(worktree_path, commit_sha)
                return

            local_sha = self._verify_local_branch_can_advance(
                normalized_branch, commit_sha, cwd=worktree_path
            )
            if local_sha == commit_sha:
                checkout_args = ["checkout", normalized_branch]
            elif local_sha is not None:
                checkout_args = ["checkout", "-B", normalized_branch, commit_sha]
            else:
                checkout_args = ["checkout", "-b", normalized_branch, commit_sha]
            if self.submodules != SubmoduleMode.NONE:
                _make_scratch_tree_writable(worktree_path)
            self._run_git(checkout_args, cwd=worktree_path, check=True)
            updated_head = self.get_head_sha(worktree_path)
            if updated_head != commit_sha:
                raise WorkspaceError(
                    f"Orca checkout left HEAD at {updated_head}, expected {commit_sha}."
                )
            return

        if current_branch == normalized_branch:
            if self.submodules != SubmoduleMode.NONE:
                _make_scratch_tree_writable(worktree_path)
            self._run_git(["reset", "--hard", commit_sha], cwd=worktree_path, check=True)
            if clean_untracked:
                clean_flags = "-ffd" if self.submodules != SubmoduleMode.NONE else "-fd"
                self._run_git(["clean", clean_flags], cwd=worktree_path, check=False)
            return

        self._guard_other_branch_holder(
            normalized_branch, spec_id=spec_id, exclude_path=resolved, detach_verified=True
        )
        local_proc = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{normalized_branch}"],
            cwd=worktree_path,
            check=False,
        )
        checkout_args = (
            ["checkout", normalized_branch]
            if local_proc.returncode == 0 and local_proc.stdout.strip() == commit_sha
            else ["checkout", "-B", normalized_branch, commit_sha]
        )
        if self.submodules != SubmoduleMode.NONE:
            _make_scratch_tree_writable(worktree_path)
        self._run_git(checkout_args, cwd=worktree_path, check=True)
        if clean_untracked:
            clean_flags = "-ffd" if self.submodules != SubmoduleMode.NONE else "-fd"
            self._run_git(["clean", clean_flags], cwd=worktree_path, check=False)

    def _acquire_worktree(
        self,
        *,
        spec_id: str,
        branch_name: str,
        align_sha: str,
        create_base_branch: str,
        reset_if_on_branch: bool,
        clean_untracked: bool = False,
        pass_branch_if_new: bool = False,
        create_error_context: str,
    ) -> Path:
        submodule_plan = self._plan_submodules(align_sha)
        repo_selector = self._resolve_repo_selector()
        clean_name = spec_id.strip().upper()
        normalized_branch = _normalize_branch_name(branch_name)
        existing = self._find_existing_orca_worktree(
            repo_selector=repo_selector, spec_id=clean_name, branch_name=normalized_branch
        )
        newly_created = existing is None or not existing[1].is_dir()
        if existing is not None and not newly_created:
            wt_ref, wt_path = existing
        else:
            self._guard_other_branch_holder(
                normalized_branch,
                spec_id=clean_name,
                detach_verified=False,
                reject_verified=not reset_if_on_branch,
            )
            if not reset_if_on_branch:
                self._verify_local_branch_can_advance(
                    normalized_branch, align_sha, cwd=self.repo_root
                )
            create_branch: str | None = None
            if pass_branch_if_new:
                local_ref = self._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{normalized_branch}"], check=False
                )
                create_branch = None if local_ref.returncode == 0 else normalized_branch
            try:
                created = self.client.worktree_create(
                    repo_selector=repo_selector,
                    name=clean_name,
                    base_branch=create_base_branch,
                    branch=create_branch,
                    setup_policy=self.orca_config.setup_policy,
                )
            except OrcaCLIError as exc:
                raise WorkspaceError(
                    f"Failed to create Orca {create_error_context}: {exc}"
                ) from exc
            wt_ref, wt_path = self._verify_created_worktree(created, repo_selector=repo_selector)

        with self._orca_state_lock:
            self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
        try:
            prior_submodule_paths: set[str] = set()
            submodules_already_aligned = False
            replaced_by_tree_paths: list[str] = []

            if not newly_created and not reset_if_on_branch:
                resolved_wt = self._validate_worktree_identity(
                    wt_path,
                    normalized_branch,
                    spec_id=clean_name,
                    verified_owned=True,
                )
                current_branch = self._read_current_branch(wt_path)
                if current_branch != normalized_branch:
                    if not current_branch:
                        raise WorkspaceError(
                            f"Refusing retained Orca worktree {resolved_wt} with detached HEAD; "
                            f"expected branch {normalized_branch!r}."
                        )
                    raise WorkspaceError(
                        f"Refusing retained Orca worktree {resolved_wt} on branch "
                        f"{current_branch!r}; expected {normalized_branch!r}."
                    )
                self._guard_other_branch_holder(
                    normalized_branch,
                    spec_id=clean_name,
                    exclude_path=resolved_wt,
                    detach_verified=False,
                    reject_verified=True,
                )
                current_head = self.get_head_sha(wt_path)
                if current_head != align_sha and not self._is_strict_ancestor(
                    current_head, align_sha, cwd=wt_path
                ):
                    raise WorkspaceError("Orca checkout differs from resolved branch SHA")

                if self.submodules != SubmoduleMode.NONE:
                    (
                        current_plan,
                        submodules_already_aligned,
                        replaced_by_tree_paths,
                    ) = self._preflight_retained_submodules(
                        wt_path,
                        current_head=current_head,
                        align_sha=align_sha,
                        target_plan=submodule_plan,
                    )
                    prior_submodule_paths = {
                        entry.rel_path for entry in current_plan if entry.depth == 1
                    }

                self._ensure_clean_worktree(wt_path)
            elif self.submodules != SubmoduleMode.NONE and not newly_created:
                with contextlib.suppress(WorkspaceError):
                    prior_submodule_paths = self._top_level_gitlink_paths(
                        self.get_head_sha(wt_path), cwd=wt_path
                    )

            with self._stash_replaced_submodule_dirs(wt_path, replaced_by_tree_paths):
                self._align_worktree_checkout(
                    wt_path,
                    normalized_branch,
                    align_sha,
                    spec_id=clean_name,
                    verified_owned=True,
                    reset_if_on_branch=reset_if_on_branch,
                    newly_created=newly_created,
                    clean_untracked=clean_untracked,
                )

            if self.submodules != SubmoduleMode.NONE:
                try:
                    self._prune_dropped_submodule_dirs(
                        wt_path,
                        prior_paths=prior_submodule_paths,
                        keep_paths={entry.rel_path for entry in submodule_plan},
                    )
                    if submodule_plan and not submodules_already_aligned:
                        self._assemble_submodules_for_worktree(
                            wt_path, align_sha, plan=submodule_plan
                        )
                except Exception as exc:
                    if not newly_created:
                        raise WorkspaceError(
                            f"Submodule synchronization partially failed in retained Orca "
                            f"worktree {wt_path} after aligning checkout to {align_sha[:12]}; "
                            f"retained worktree was preserved without automatic rollback and "
                            f"requires manual recovery: {exc}"
                        ) from exc
                    raise
        except Exception:
            if newly_created:
                self.cleanup_worktree(wt_path)
            raise
        return wt_path

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or safely reuse an Orca-tracked worktree aligned to `branch_name`."""
        with self.repo_locks.git_admin():
            base_sha = self._resolve_target_sha(target_branch)
            wt_path = self._acquire_worktree(
                spec_id=spec_id,
                branch_name=branch_name,
                align_sha=base_sha,
                create_base_branch=target_branch,
                reset_if_on_branch=True,
                clean_untracked=True,
                pass_branch_if_new=True,
                create_error_context=f"worktree for {spec_id.strip().upper()}",
            )
            return wt_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Reuse or create an Orca worktree on existing `branch_name` without resetting it."""
        with self.repo_locks.git_admin():
            self._resolve_target_sha(target_branch)
            branch_sha = self._resolve_target_sha(branch_name)
            wt_path = self._acquire_worktree(
                spec_id=spec_id,
                branch_name=branch_name,
                align_sha=branch_sha,
                create_base_branch=target_branch,
                reset_if_on_branch=False,
                create_error_context=f"worktree for existing branch {branch_name!r}",
            )
            return wt_path, self.resolve_base_sha(wt_path, target_branch)

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Reuse or create an Orca worktree on `source_branch` for Promotion verification."""
        with self.repo_locks.git_admin():
            target_sha = self._resolve_target_sha(target_branch)
            source_sha = self._resolve_target_sha(source_branch)
            wt_path = self._acquire_worktree(
                spec_id=spec_id,
                branch_name=source_branch,
                align_sha=source_sha,
                create_base_branch=source_branch,
                reset_if_on_branch=False,
                create_error_context=f"promotion worktree for {source_branch!r}",
            )
            head_sha = self.get_head_sha(wt_path)
            merge_base_sha = self._run_git(
                ["merge-base", target_sha, head_sha], cwd=wt_path, check=True
            ).stdout.strip()
            return wt_path, merge_base_sha, head_sha

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove a registered Orca worktree fail-closed without bypassing refusal via `rmtree`."""
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")
        with self.repo_locks.git_admin():
            resolved = worktree_path.expanduser().resolve()
            if resolved == self.repo_root.expanduser().resolve():
                raise WorkspaceError("Refusing to remove primary Orca checkout")
            if not self.is_registered_worktree(worktree_path):
                # Never invoke `orca worktree rm` or `shutil.rmtree` on unregistered paths;
                # preserve non-worktree directories safely across all lifecycle callers.
                self._run_git(["worktree", "prune"], check=False)
                return
            ref = self._resolve_worktree_ref(
                worktree_path, allow_lookup=True, raise_on_lookup_error=True
            )
            if ref is not None:
                if ref.strip().lower() in {"current", "active"}:
                    raise WorkspaceError(
                        f"Refusing to remove Orca worktree with implicit ref {ref!r}"
                    )
                try:
                    self.client.worktree_rm(f"id:{ref}", force=False)
                except OrcaCLIError as exc:
                    if not _is_selector_not_found(exc):
                        raise WorkspaceError(
                            f"Failed to remove Orca worktree {ref!r}; preserving worktree safely: "
                            f"{exc}"
                        ) from exc
                with self._orca_state_lock:
                    self._worktree_refs.pop(resolved, None)

            if worktree_path.exists() or worktree_path.is_symlink():
                super().cleanup_worktree(worktree_path)
            else:
                self._run_git(["worktree", "prune"], check=False)


class OrcaAgentRunner:
    """Coding/Auto-Fix-only `AgentRunner` driving visible Orca sessions.

    Independent Review always runs headless; calling `run_review()` raises a clear error.
    """

    def __init__(
        self,
        *,
        orca_config: OrcaConfig | None = None,
        client: OrcaCLIClient | None = None,
        model: str | None = None,
        effort: ReasoningEffort | None = None,
        coding_timeout_sec: int | None = None,
        review_timeout_sec: int | None = None,
        sandbox: OrcaWorktreeSandbox | None = None,
        monotonic_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.orca_config = orca_config or OrcaConfig()
        if self.orca_config.surface == "terminal":
            raise ConfigError(
                "OrcaAgentRunner requires `orca.surface: chat` (structured chat sessions) and "
                "cannot run with `orca.surface: terminal`; set `orca.surface: chat` or use "
                "`sandbox: orca` with a headless coding runner such as `antigravity` or `codex`."
            )
        self.client = client or OrcaCLIClient(
            cli_bin=self.orca_config.cli_bin, environment=self.orca_config.environment
        )
        self.model = _first_str(model)
        self.effort = effort
        self.coding_timeout_sec = (
            coding_timeout_sec if coding_timeout_sec is not None else DEFAULT_CODING_TIMEOUT_SEC
        )
        self.review_timeout_sec = (
            review_timeout_sec if review_timeout_sec is not None else DEFAULT_REVIEW_TIMEOUT_SEC
        )
        self._sandbox = sandbox
        self._monotonic: Callable[[], float] = monotonic_fn or time.monotonic
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep

    def _worktree_selector(self, worktree_path: Path) -> str:
        if self._sandbox is not None:
            return self._sandbox._worktree_selector(worktree_path, allow_lookup=False)
        return f"path:{worktree_path.expanduser().resolve()}"

    def _best_effort_partial_output(
        self,
        session_ref: str,
        *,
        prior_entry_count: int = 0,
        request_id: str | None = None,
        prompt_text: str | None = None,
    ) -> str:
        try:
            text = _extract_agent_read_text(
                self.client.agent_read(session_ref, limit=_ORCA_AGENT_READ_LIMIT),
                prior_entry_count=prior_entry_count,
                request_id=request_id,
                turn_confirmed=False,
                prompt_text=prompt_text,
            )
        except Exception:
            return ""
        return text if len(text) <= 2400 else f"{text[:2400]}\n... [truncated]"

    def _handle_stop_cancellation(self, session_ref: str, *, request_id: str | None = None) -> None:
        confirmed, detail = self.client.agent_cancel(session_ref, request_id=request_id)
        if confirmed:
            raise RunnerExecutionError(f"Orca agent turn cancelled cleanly ({detail})")
        raise OrcaCancellationUnconfirmedError(
            f"Orca agent turn cancellation could not be confirmed ({detail}); preserving worktree."
        )

    def _raise_timeout_with_cancel(
        self,
        *,
        session_ref: str,
        request_id: str | None,
        timeout_sec: int,
        start_monotonic: float,
        prior_entry_count: int = 0,
        prompt_text: str | None = None,
    ) -> None:
        elapsed_ms = int((self._monotonic() - start_monotonic) * 1000)
        confirmed, detail = self.client.agent_cancel(session_ref, request_id=request_id)
        partial = self._best_effort_partial_output(
            session_ref,
            prior_entry_count=prior_entry_count,
            request_id=request_id,
            prompt_text=prompt_text,
        )
        msg = (
            f"Orca agent turn timed out after {timeout_sec}s"
            if confirmed
            else f"Orca agent turn timed out after {timeout_sec}s and turn cancellation "
            f"could not be confirmed ({detail})"
        )
        raise RunnerTimeoutError(
            msg,
            timeout_sec=timeout_sec,
            elapsed_ms=elapsed_ms,
            partial_output=partial,
            cancellation_confirmed=confirmed,
        )

    def _wait_for_request(
        self,
        *,
        session_ref: str,
        request_id: str,
        timeout_sec: int,
        start_monotonic: float,
        prior_entry_count: int = 0,
        prompt_text: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        deadline = start_monotonic + timeout_sec
        while True:
            if stop_event is not None and stop_event.is_set():
                self._handle_stop_cancellation(session_ref, request_id=request_id)
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                self._raise_timeout_with_cancel(
                    session_ref=session_ref,
                    request_id=request_id,
                    timeout_sec=timeout_sec,
                    start_monotonic=start_monotonic,
                    prior_entry_count=prior_entry_count,
                    prompt_text=prompt_text,
                )

            max_chunk = (
                max(1, int(math.ceil(self.orca_config.poll_interval_sec)))
                if stop_event is not None
                else _MAX_ORCA_WAIT_CHUNK_SEC
            )
            chunk = min(_MAX_ORCA_WAIT_CHUNK_SEC, max_chunk, max(1, int(math.ceil(remaining))))
            before_call = self._monotonic()
            exit_code, payload = self.client.agent_wait(request_id, timeout_sec=chunk)
            result = _unwrap_result(payload)
            status = (_first_str(result.get("status"), payload.get("status")) or "").lower()
            outcome = (_first_str(result.get("outcome"), payload.get("outcome")) or "").lower()

            if status == "done":
                if outcome == "success":
                    return
                detail = str(result.get("detail") or result.get("error") or outcome or "missing")
                raise RunnerExecutionError(
                    f"Orca agent turn completed without outcome='success' "
                    f"(outcome={outcome or 'missing'}): {detail}"
                )
            if status == "refused":
                detail = str(result.get("detail") or result.get("reason") or "refused")
                raise _OrcaSessionUnavailableError(
                    f"Orca chat session {session_ref} refused turn before execution: {detail}",
                    code="refused",
                    exit_code=exit_code,
                    payload=payload,
                )
            if status in {"shared", "fenced", "unproven"}:
                detail = str(result.get("detail") or result.get("reason") or status)
                raise OrcaCancellationUnconfirmedError(
                    f"Orca chat session {session_ref} returned status={status!r}: {detail}; "
                    "preserving worktree."
                )
            if status == "timed_out" or exit_code == 2:
                if stop_event is not None and stop_event.is_set():
                    self._handle_stop_cancellation(session_ref, request_id=request_id)
                after_call = self._monotonic()
                if after_call >= deadline:
                    self._raise_timeout_with_cancel(
                        session_ref=session_ref,
                        request_id=request_id,
                        timeout_sec=timeout_sec,
                        start_monotonic=start_monotonic,
                        prior_entry_count=prior_entry_count,
                        prompt_text=prompt_text,
                    )
                if after_call <= before_call:
                    self._sleep(
                        min(self.orca_config.poll_interval_sec, max(0.0, deadline - after_call))
                    )
                continue

            detail = str(
                result.get("detail")
                or result.get("error")
                or payload.get("error")
                or f"status={status or 'unknown'} exit={exit_code}"
            )
            raise RunnerExecutionError(f"Orca agent wait failed: {detail}")

    def _poll_until_idle(
        self,
        *,
        session_ref: str,
        timeout_sec: int,
        start_monotonic: float,
        prior_entry_count: int = 0,
        request_id: str | None = None,
        prompt_text: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        deadline = start_monotonic + timeout_sec
        while True:
            if stop_event is not None and stop_event.is_set():
                self._handle_stop_cancellation(session_ref, request_id=request_id)
            try:
                payload = self.client.agent_read(session_ref, limit=_ORCA_AGENT_READ_LIMIT)
            except OrcaCLIError as exc:
                raise OrcaCancellationUnconfirmedError(
                    f"Orca `agent read` failed while polling live session {session_ref}: {exc}; "
                    "preserving worktree."
                ) from exc
            result = _unwrap_result(payload)
            state = (_first_str(result.get("state"), payload.get("state")) or "").lower()
            if state in _FAILED_AGENT_STATES:
                detail = str(result.get("error") or result.get("detail") or state)
                raise RunnerExecutionError(f"Orca agent session failed ({state}): {detail}")

            confirmed_payload: dict[str, Any] | None = None
            if state in _IDLE_AGENT_STATES:
                confirmed_payload = payload
            elif not state:
                show_payload: dict[str, Any] = {}
                try:
                    show_payload = self.client.agent_show(session_ref)
                except OrcaCLIError:
                    show_state = ""
                else:
                    show_state = _extract_agent_show_state(show_payload)

                if show_state in _FAILED_AGENT_STATES:
                    show_result = _unwrap_result(show_payload)
                    detail = str(
                        show_result.get("error") or show_result.get("detail") or show_state
                    )
                    raise RunnerExecutionError(
                        f"Orca agent session failed ({show_state}): {detail}"
                    )
                if show_state in _IDLE_AGENT_STATES:
                    try:
                        fresh_payload = self.client.agent_read(
                            session_ref, limit=_ORCA_AGENT_READ_LIMIT
                        )
                    except OrcaCLIError as exc:
                        raise OrcaCancellationUnconfirmedError(
                            f"Orca `agent read` failed while confirming idle session "
                            f"{session_ref}: {exc}; preserving worktree."
                        ) from exc
                    fresh_result = _unwrap_result(fresh_payload)
                    fresh_state = (
                        _first_str(fresh_result.get("state"), fresh_payload.get("state")) or ""
                    ).lower()
                    if fresh_state in _FAILED_AGENT_STATES:
                        detail = str(
                            fresh_result.get("error") or fresh_result.get("detail") or fresh_state
                        )
                        raise RunnerExecutionError(
                            f"Orca agent session failed ({fresh_state}): {detail}"
                        )
                    if not fresh_state or fresh_state in _IDLE_AGENT_STATES:
                        confirmed_payload = fresh_payload

            if confirmed_payload is not None:
                if err_text := _extract_terminal_error_entry(
                    confirmed_payload,
                    prior_entry_count=prior_entry_count,
                    request_id=request_id,
                    prompt_text=prompt_text,
                ):
                    raise RunnerExecutionError(f"Orca agent session ended with error: {err_text}")
                return confirmed_payload
            now = self._monotonic()
            if now >= deadline:
                confirmed, detail = self.client.agent_cancel(session_ref, request_id=request_id)
                if not confirmed:
                    raise OrcaCancellationUnconfirmedError(
                        f"Orca agent turn timed out after {timeout_sec}s while polling "
                        f"{session_ref} and turn cancellation could not be confirmed ({detail}); "
                        "preserving worktree."
                    )
                elapsed_ms = int((now - start_monotonic) * 1000)
                partial = self._best_effort_partial_output(
                    session_ref,
                    prior_entry_count=prior_entry_count,
                    request_id=request_id,
                    prompt_text=prompt_text,
                )
                raise RunnerTimeoutError(
                    f"Orca agent turn timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                    cancellation_confirmed=True,
                )
            self._sleep(min(self.orca_config.poll_interval_sec, max(0.0, deadline - now)))

    def _build_coding_result(self, session_ref: str, text: str, elapsed_ms: int) -> CodingResult:
        return CodingResult(
            summary=text.splitlines()[0][:160] if text else "Orca coding completed",
            output_log=text,
            duration_ms=elapsed_ms,
            session_ref=session_ref,
        )

    def _try_continue_session(
        self,
        *,
        session_ref: str,
        prompt: str,
        timeout_sec: int,
        start_monotonic: float,
        stop_event: threading.Event | None,
    ) -> CodingResult | None:
        """Continue a chat session; return None ONLY on confirmed pre-acceptance refusal."""
        prior_entry_count = 0
        with contextlib.suppress(OrcaCLIError):
            prior_entry_count = _count_transcript_entries(
                self.client.agent_read(session_ref, limit=_ORCA_AGENT_READ_LIMIT)
            )

        try:
            send_payload = self.client.agent_send(session_ref, prompt)
        except OrcaCLIError as exc:
            if receipt_id := _extract_request_id(exc.payload or {}):
                send_payload = {"requestId": receipt_id}
            else:
                code = (exc.code or "").strip().lower()
                status = str(_unwrap_result(exc.payload or {}).get("status") or "").lower()
                if code in _PRE_ACCEPTANCE_SEND_REJECTION_CODES or status == "refused":
                    return None
                raise OrcaCancellationUnconfirmedError(
                    f"Cannot verify ambiguous Orca `agent send` on {session_ref}: {exc}; "
                    "preserving worktree."
                ) from exc

        send_result = _unwrap_result(send_payload)
        send_status = (
            _first_str(send_result.get("status"), send_payload.get("status")) or ""
        ).lower()
        request_id = _extract_request_id(send_payload)
        if send_status == "refused" and not request_id:
            return None
        if not request_id:
            raise OrcaCancellationUnconfirmedError(
                f"Ambiguous Orca `agent send` returned no requestId "
                f"(status={send_status or 'unknown'}); preserving worktree."
            )

        try:
            self._wait_for_request(
                session_ref=session_ref,
                request_id=request_id,
                timeout_sec=timeout_sec,
                start_monotonic=start_monotonic,
                prior_entry_count=prior_entry_count,
                prompt_text=prompt,
                stop_event=stop_event,
            )
        except _OrcaSessionUnavailableError as exc:
            if exc.code == "refused":
                return None
            raise OrcaCancellationUnconfirmedError(str(exc)) from exc
        except OrcaCLIError as exc:
            raise OrcaCancellationUnconfirmedError(
                f"Orca `agent wait` failed for accepted turn {request_id} on {session_ref}: {exc}; "
                "preserving worktree."
            ) from exc

        try:
            read_payload = self.client.agent_read(session_ref, limit=_ORCA_AGENT_READ_LIMIT)
        except OrcaCLIError as exc:
            raise RunnerExecutionError(
                f"Orca `agent read` failed after accepted turn on {session_ref}: {exc}"
            ) from exc

        text = _extract_agent_read_text(
            read_payload,
            prior_entry_count=prior_entry_count,
            request_id=request_id,
            turn_confirmed=True,
            prompt_text=prompt,
        )
        return self._build_coding_result(
            session_ref, text, int((self._monotonic() - start_monotonic) * 1000)
        )

    def _close_spawned_terminal_or_escalate(
        self,
        *,
        term_handle: str | None,
        confirmed_message: str,
        unconfirmed_context: str,
        cause: Exception | None = None,
    ) -> NoReturn:
        if term_handle:
            closed, close_detail = self.client.terminal_close(term_handle)
            if closed:
                err = RunnerExecutionError(f"{confirmed_message} (closed terminal {term_handle})")
                if cause is not None:
                    raise err from cause
                raise err
            unconfirmed = OrcaCancellationUnconfirmedError(
                f"{unconfirmed_context} (terminal {term_handle!r}; close unconfirmed: "
                f"{close_detail}); preserving worktree."
            )
            if cause is not None:
                raise unconfirmed from cause
            raise unconfirmed
        unconfirmed = OrcaCancellationUnconfirmedError(
            f"{unconfirmed_context} (no closable terminal handle returned); preserving worktree."
        )
        if cause is not None:
            raise unconfirmed from cause
        raise unconfirmed

    def _launch_and_collect(
        self,
        *,
        agent: str,
        worktree_path: Path,
        prompt: str,
        model: str | None,
        effort: str | None,
        timeout_sec: int,
        start_monotonic: float,
        stop_event: threading.Event | None = None,
    ) -> tuple[str, str, int]:
        if stop_event is not None and stop_event.is_set():
            raise RunnerExecutionError("Orca agent launch cancelled by stop_event")
        try:
            launch_payload = self.client.agent_launch(
                agent=agent,
                worktree_selector=self._worktree_selector(worktree_path),
                prompt=prompt,
                surface=self.orca_config.surface,
                model=model,
                effort=effort,
            )
        except OrcaCLIError as exc:
            err_payload = exc.payload if isinstance(exc.payload, dict) else {}
            err_term_handle = _extract_terminal_handle(err_payload)
            err_outcome_kind = _extract_launch_outcome_kind(err_payload)
            if err_term_handle is not None or err_outcome_kind == "terminal":
                self._close_spawned_terminal_or_escalate(
                    term_handle=err_term_handle,
                    confirmed_message=f"Orca agent launch failed after spawning terminal: {exc}",
                    unconfirmed_context=f"Orca agent launch failed after spawning terminal ({exc})",
                    cause=exc,
                )
            err_session_ref = _extract_session_ref(err_payload)
            if err_session_ref is not None:
                raise OrcaCancellationUnconfirmedError(
                    f"Orca agent launch failed after creating chat session {err_session_ref} "
                    f"({exc}); preserving worktree."
                ) from exc
            err_op_id = _extract_operation_id(err_payload)
            err_req_id = _extract_request_id(err_payload)
            err_code = (exc.code or "").strip().lower()
            err_status = (
                _first_str(
                    _unwrap_result(err_payload).get("status"),
                    err_payload.get("status"),
                )
                or ""
            ).lower()
            if (
                err_op_id is not None
                or err_req_id is not None
                or err_code in _UNCERTAIN_LAUNCH_ERROR_CODES
                or err_status in {"unproven", "fenced", "timed_out"}
            ):
                raise OrcaCancellationUnconfirmedError(
                    f"Orca agent launch outcome is uncertain/lost ({exc}); preserving worktree."
                ) from exc
            raise RunnerExecutionError(f"Orca agent launch failed: {exc}") from exc

        # Classify spawned handles BEFORE prompt validation so no live terminal or chat agent leaks
        outcome_kind = _extract_launch_outcome_kind(launch_payload)
        term_handle = _extract_terminal_handle(launch_payload)
        session_ref = _extract_session_ref(launch_payload)

        if outcome_kind == "terminal" or term_handle is not None:
            if outcome_kind == "terminal":
                confirmed_msg = (
                    "Orca `agent launch` fell back to a terminal surface "
                    "(`outcome.kind == 'terminal'`) while `orca.surface='chat'` is configured; "
                    "cannot track or resume a terminal handle as a chat session"
                )
                unconfirmed_ctx = (
                    "Orca `agent launch` fell back to a terminal surface "
                    "(`outcome.kind == 'terminal'`)"
                )
            else:
                confirmed_msg = (
                    f"Orca `agent launch` returned terminal handle {term_handle!r} instead of a "
                    "valid Orca session ID"
                )
                unconfirmed_ctx = (
                    f"Orca `agent launch` spawned terminal handle {term_handle!r} instead of a "
                    "valid Orca session ID"
                )
            self._close_spawned_terminal_or_escalate(
                term_handle=term_handle,
                confirmed_message=confirmed_msg,
                unconfirmed_context=unconfirmed_ctx,
            )

        try:
            _validate_launch_prompt(launch_payload)
        except RunnerExecutionError as exc:
            if session_ref is not None:
                raise OrcaCancellationUnconfirmedError(
                    f"Orca `agent launch` created chat session {session_ref} before prompt "
                    f"delivery failed ({exc}); preserving worktree."
                ) from exc
            raise

        if not session_ref:
            raise OrcaCancellationUnconfirmedError(
                "Orca `agent launch` returned an ambiguous reply without a valid Orca session ID "
                f"({launch_payload!r}); preserving worktree."
            )

        request_id = _extract_request_id(launch_payload)
        turn_confirmed = False
        if request_id:
            try:
                self._wait_for_request(
                    session_ref=session_ref,
                    request_id=request_id,
                    timeout_sec=timeout_sec,
                    start_monotonic=start_monotonic,
                    prompt_text=prompt,
                    stop_event=stop_event,
                )
            except _OrcaSessionUnavailableError as exc:
                raise RunnerExecutionError(str(exc)) from exc
            except OrcaCLIError as exc:
                raise OrcaCancellationUnconfirmedError(
                    f"Orca `agent wait` failed for launched session {session_ref} "
                    f"(request {request_id}): {exc}; preserving worktree."
                ) from exc
            turn_confirmed = True
            try:
                read_payload = self.client.agent_read(session_ref, limit=_ORCA_AGENT_READ_LIMIT)
            except OrcaCLIError as exc:
                raise RunnerExecutionError(
                    f"Failed to read Orca session {session_ref} after turn completion: {exc}"
                ) from exc
        else:
            read_payload = self._poll_until_idle(
                session_ref=session_ref,
                timeout_sec=timeout_sec,
                start_monotonic=start_monotonic,
                prompt_text=prompt,
                stop_event=stop_event,
            )

        text = _extract_agent_read_text(
            read_payload,
            prior_entry_count=0,
            request_id=request_id,
            turn_confirmed=turn_confirmed,
            prompt_text=prompt,
        )
        return session_ref, text, int((self._monotonic() - start_monotonic) * 1000)

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Run Coding or Auto-Fix in a visible Orca session, continuing chat sessions safely."""
        if self.orca_config.surface == "terminal":
            raise RunnerExecutionError(
                "OrcaAgentRunner requires `orca.surface: chat` (structured chat sessions) and "
                "refuses to invoke `agent launch` with `orca.surface: terminal`."
            )
        if stop_event is not None and stop_event.is_set():
            raise RunnerExecutionError("Orca coding cancelled by stop_event")
        effective_timeout = (
            request.timeout_sec or self.orca_config.turn_timeout_sec or self.coding_timeout_sec
        )
        effective_model = _first_str(request.model) or self.model
        effective_effort = request.effort if request.effort is not None else self.effort
        effective_model, effort_str = _validate_model_and_effort(
            effective_model, effective_effort.value if effective_effort is not None else None
        )
        if request.session_ref and _is_terminal_handle(request.session_ref):
            raise RunnerExecutionError(
                f"Refusing to resume terminal handle {request.session_ref!r} as an Orca chat "
                "session; expected an Orca session ID."
            )
        prompt = build_coding_prompt(request, lessons)
        if len(prompt.encode()) >= 128 * 1024:
            raise RunnerExecutionError(
                "Orca prompt exceeds argv limit, reduce context or use a stdin runner"
            )
        start = self._monotonic()
        if request.session_ref and self.orca_config.surface == "chat":
            continued = self._try_continue_session(
                session_ref=request.session_ref,
                prompt=prompt,
                timeout_sec=effective_timeout,
                start_monotonic=start,
                stop_event=stop_event,
            )
            if continued is not None:
                return continued

        session_ref, text, elapsed_ms = self._launch_and_collect(
            agent=self.orca_config.coding_agent,
            worktree_path=request.worktree_path,
            prompt=prompt,
            model=effective_model,
            effort=effort_str,
            timeout_sec=effective_timeout,
            start_monotonic=start,
            stop_event=stop_event,
        )
        return self._build_coding_result(session_ref, text, elapsed_ms)

    def run_review(
        self, request: ReviewRequest, *, stop_event: threading.Event | None = None
    ) -> ReviewResult:
        """Orca ADE is strictly Coding/Auto-Fix only; Independent Review always runs headless."""
        _ = (request, stop_event)
        raise RunnerExecutionError(
            "OrcaAgentRunner supports visible Coding/Auto-Fix sessions only; Independent Review "
            "always runs headless. Configure `review_runner` to `antigravity`, `codex`, or `mock`."
        )
