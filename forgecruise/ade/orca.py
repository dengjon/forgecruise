"""Lightweight Coding-only Orca ADE CLI client, worktree sandbox, observer, and agent runner."""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from forgecruise.config import BoundaryPolicyConfig, OrcaConfig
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
from forgecruise.workspace import GitWorktreeSandbox, WorkspaceError, build_sanitized_env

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
_UNAVAILABLE_SESSION_STATUSES: frozenset[str] = frozenset({"fenced", "refused", "unproven"})
_ACTIVE_AGENT_STATES: frozenset[str] = frozenset(
    {"starting", "queued", "working", "running", "pending", "in_progress"}
)
_FAILED_AGENT_STATES: frozenset[str] = frozenset({"failed", "error"})
_CANCELLED_AGENT_STATES: frozenset[str] = frozenset(
    {"cancelled", "canceled", "stopped", "idle", "done", "completed"}
)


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
    if _is_linux(platform):
        normalized = Path(resolved).as_posix()
        if normalized in _LINUX_GNOME_ORCA_PATHS:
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

    if cli_bin is not None and cli_bin.strip():
        explicit = cli_bin.strip()
        resolved_explicit = lookup(explicit) or explicit
        return _guard_linux_gnome_orca(resolved_explicit, platform=platform)

    env_cmd = source_env.get("ORCA_CLI_COMMAND", "").strip()
    if env_cmd:
        resolved_env = lookup(env_cmd) or env_cmd
        return _guard_linux_gnome_orca(resolved_env, platform=platform)

    if source_env.get("ORCA_DEV_REPO_ROOT", "").strip():
        return lookup("orca-dev") or "orca-dev"

    in_orca_terminal = bool(source_env.get("ORCA_TERMINAL_HANDLE", "").strip())
    if _is_linux(platform) and not in_orca_terminal:
        return lookup("orca-ide") or "orca-ide"

    candidate = lookup("orca") or "orca"
    if _is_linux(platform) and Path(candidate).as_posix() in _LINUX_GNOME_ORCA_PATHS:
        return lookup("orca-ide") or "orca-ide"
    return _guard_linux_gnome_orca(candidate, platform=platform)


def _parse_json_object(raw_stdout: str) -> dict[str, Any] | None:
    stripped = raw_stdout.strip()
    if not stripped:
        return None
    try:
        parsed: Any = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _extract_error_code_and_message(
    payload: dict[str, Any] | None,
    stdout: str,
    stderr: str,
    returncode: int,
) -> tuple[str | None, str]:
    explicit_error = payload is not None and payload.get("ok") is False
    if returncode == 0 and not explicit_error:
        return None, ""

    code: str | None = None
    message = ""
    if payload is not None:
        err = payload.get("error")
        if isinstance(err, dict):
            raw_code = err.get("code")
            code = str(raw_code).strip() if raw_code else None
            message = str(err.get("message") or err.get("detail") or "").strip()
        elif isinstance(err, str) and err.strip():
            message = err.strip()
        if code is None and isinstance(payload.get("code"), str):
            code = payload["code"].strip() or None
        if not message and isinstance(payload.get("message"), str):
            message = payload["message"].strip()

    if not message:
        message = stderr.strip() or stdout.strip() or f"exit {returncode}"
    if code is None and "runtime_unavailable" in f"{stdout}\n{stderr}\n{message}".lower():
        code = "runtime_unavailable"
    return code, message


def _unwrap_result(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("result")
    if isinstance(inner, dict):
        return inner
    return payload


def _extract_list_items(payload: dict[str, Any], *keys: str) -> list[dict[str, Any]]:
    containers: list[Any] = [payload]
    if "result" in payload:
        containers.insert(0, payload["result"])
    for container in containers:
        if isinstance(container, list):
            return [item for item in container if isinstance(item, dict)]
        if isinstance(container, dict):
            for key in keys:
                val = container.get(key)
                if isinstance(val, list):
                    return [item for item in val if isinstance(item, dict)]
    return []


def _extract_worktree_ref_and_path(payload: dict[str, Any]) -> tuple[str, Path]:
    result = _unwrap_result(payload)
    raw_wt = result.get("worktree")
    wt: dict[str, Any] = raw_wt if isinstance(raw_wt, dict) else result

    raw_id = str(wt.get("id") or result.get("id") or "").strip()
    raw_path = str(wt.get("path") or wt.get("worktreePath") or result.get("path") or "").strip()
    if not raw_path and "::" in raw_id:
        raw_path = raw_id.split("::", 1)[1].strip()
    if not raw_id and raw_path:
        repo_id = str(wt.get("repoId") or result.get("repoId") or "").strip()
        if repo_id:
            raw_id = f"{repo_id}::{raw_path}"
    if not raw_id or not raw_path:
        raise WorkspaceError(
            f"Orca `worktree create` returned incomplete worktree metadata: {payload!r}"
        )
    if raw_id.startswith("id:"):
        raw_id = raw_id[3:]
    return raw_id, Path(raw_path)


def _extract_session_ref(payload: dict[str, Any]) -> str | None:
    result = _unwrap_result(payload)
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else None
    outcome = (
        launch.get("outcome")
        if isinstance(launch, dict) and isinstance(launch.get("outcome"), dict)
        else None
    )
    candidates: list[Any] = []
    if isinstance(outcome, dict):
        candidates.extend([outcome.get("orcaSessionId"), outcome.get("handle")])
    if isinstance(launch, dict):
        candidates.extend([launch.get("orcaSessionId"), launch.get("sessionId")])
    candidates.extend(
        [
            result.get("orcaSessionId"),
            result.get("sessionId"),
            result.get("session_ref"),
            result.get("handle"),
            result.get("agentTerminalHandle"),
            payload.get("orcaSessionId"),
            payload.get("sessionId"),
            payload.get("session_ref"),
        ]
    )
    for item in candidates:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return None


def _extract_request_id(payload: dict[str, Any]) -> str | None:
    result = _unwrap_result(payload)
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else None
    launch_prompt = (
        launch.get("prompt")
        if isinstance(launch, dict) and isinstance(launch.get("prompt"), dict)
        else None
    )
    top_prompt = result.get("prompt") if isinstance(result.get("prompt"), dict) else None
    candidates: list[Any] = []
    if isinstance(launch_prompt, dict):
        candidates.extend([launch_prompt.get("requestId"), launch_prompt.get("request_id")])
    if isinstance(top_prompt, dict):
        candidates.extend([top_prompt.get("requestId"), top_prompt.get("request_id")])
    candidates.extend(
        [
            result.get("requestId"),
            result.get("request_id"),
            payload.get("requestId"),
            payload.get("request_id"),
        ]
    )
    for item in candidates:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return None


def _extract_message_text(entry: dict[str, Any]) -> str:
    for key in ("text", "body", "message"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    content = entry.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str) and block.strip():
                parts.append(block.strip())
            elif isinstance(block, dict):
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        if parts:
            return "\n".join(parts)
    return ""


def _count_transcript_entries(payload: dict[str, Any]) -> int:
    result = _unwrap_result(payload)
    for list_key in ("entries", "messages", "turns", "history"):
        raw_list = result.get(list_key)
        if isinstance(raw_list, list):
            return len(raw_list)
    return 0


def _extract_agent_read_text(
    payload: dict[str, Any],
    *,
    prior_entry_count: int = 0,
    request_id: str | None = None,
) -> str:
    """Extract ONLY the current turn's assistant output (never leaking a prior turn's reply)."""
    result = _unwrap_result(payload)

    for list_key in ("entries", "messages", "turns", "history"):
        raw_list = result.get(list_key)
        if not isinstance(raw_list, list):
            continue
        dict_items = [item for item in raw_list if isinstance(item, dict)]

        # 1. Exact requestId match when Orca tags entries with requestId
        if request_id:
            req_matches = [
                item
                for item in dict_items
                if str(item.get("requestId") or item.get("request_id") or "").strip() == request_id
            ]
            if req_matches:
                assistant_for_req = [
                    txt
                    for item in req_matches
                    if str(item.get("role") or item.get("sender") or item.get("kind") or "").lower()
                    in {"assistant", "agent", "model", "reply"}
                    and (txt := _extract_message_text(item))
                ]
                if assistant_for_req:
                    return "\n".join(assistant_for_req)

        # 2. Slice strictly to entries belonging to the current turn (after prior_entry_count
        #    and after the most recent user message) so stale prior replies are never returned.
        start_idx = max(0, min(prior_entry_count, len(dict_items)))
        last_user_idx = -1
        for idx, item in enumerate(dict_items):
            role = str(item.get("role") or item.get("sender") or item.get("kind") or "").lower()
            if role in {"user", "human", "prompt"}:
                last_user_idx = idx
        if last_user_idx >= 0:
            start_idx = max(start_idx, last_user_idx + 1)

        current_slice = dict_items[start_idx:]
        assistant_texts: list[str] = []
        unlabelled_texts: list[str] = []
        for item in current_slice:
            txt = _extract_message_text(item)
            if not txt:
                continue
            role = str(item.get("role") or item.get("sender") or item.get("kind") or "").lower()
            if role in {"assistant", "agent", "model", "reply"}:
                assistant_texts.append(txt)
            elif not role:
                unlabelled_texts.append(txt)
        if assistant_texts:
            return "\n".join(assistant_texts)
        if unlabelled_texts:
            return "\n".join(unlabelled_texts)
        return ""

    for key in ("lastReply", "last_reply", "response", "text", "output"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    return ""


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
            cli_bin,
            env=self._base_env,
            platform=platform,
            which_fn=which_fn,
        )
        self.environment = environment.strip() if environment and environment.strip() else None
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self._sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self.max_retries = max(0, max_retries)
        self.retry_delay_sec = max(0.0, retry_delay_sec)
        self.command_timeout_sec = max(5, command_timeout_sec)

    def _build_env(self) -> dict[str, str]:
        return build_sanitized_env(
            base_env=self._base_env,
            extra_allow=set(ORCA_EXTRA_ENV_KEYS),
        )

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
                    f"Orca CLI binary not found: {self.cli_bin}",
                    code="binary_not_found",
                ) from exc
            except OSError as exc:
                raise OrcaCLIError(f"Orca CLI launch failed: {exc}", code="launch_failed") from exc
            except subprocess.TimeoutExpired as exc:
                raise OrcaCLIError(
                    f"Orca CLI timed out after {effective_timeout}s ({' '.join(args[:2])})",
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
                and args[:2] != ["agent", "send"]
            ):
                if self.retry_delay_sec > 0:
                    self._sleep_fn(self.retry_delay_sec)
                continue

            if proc.returncode not in ok_codes:
                raise OrcaCLIError(
                    f"Orca CLI failed ({' '.join(args[:2])}): {message}",
                    code=code,
                    exit_code=proc.returncode,
                    payload=parsed,
                )

            if explicit_error and proc.returncode == 0:
                raise OrcaCLIError(
                    f"Orca CLI returned error ({' '.join(args[:2])}): {message}",
                    code=code,
                    exit_code=proc.returncode,
                    payload=parsed,
                )

            if parsed is None:
                if proc.returncode == 0 and not proc.stdout.strip():
                    return proc.returncode, {}
                raise OrcaCLIError(
                    f"Orca CLI did not emit valid JSON ({' '.join(args[:2])}): "
                    f"{proc.stdout.strip()[:240]}",
                    code="invalid_json",
                    exit_code=proc.returncode,
                )
            return proc.returncode, parsed

        raise OrcaCLIError(
            f"Orca CLI failed after {self.max_retries + 1} attempts ({' '.join(args[:2])})",
            code="runtime_unavailable",
        )

    def run_json(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Invoke an Orca CLI `--json` subcommand requiring exit code 0."""
        _code, payload = self.invoke_json(args, cwd=cwd, timeout_sec=timeout_sec)
        return payload

    def status(self) -> dict[str, Any]:
        """Query `orca status --json` without ever launching or focusing Orca."""
        return self.run_json(["status", "--json"])

    def repo_list(self) -> list[dict[str, Any]]:
        """List repositories registered with Orca."""
        payload = self.run_json(["repo", "list", "--json"])
        return _extract_list_items(payload, "repos", "repositories", "items")

    def repo_add(self, repo_path: Path) -> dict[str, Any]:
        """Register `repo_path` with Orca via `orca repo add --path <path> --json`."""
        return self.run_json(["repo", "add", "--path", str(repo_path), "--json"])

    def worktree_list(self, *, repo_selector: str | None = None) -> list[dict[str, Any]]:
        """List Orca-tracked worktrees (optionally filtered by repo selector)."""
        args = ["worktree", "list"]
        if repo_selector:
            args.extend(["--repo", repo_selector])
        args.append("--json")
        payload = self.run_json(args)
        return _extract_list_items(payload, "worktrees", "items")

    def worktree_create(
        self,
        *,
        repo_selector: str,
        name: str,
        base_branch: str,
        setup_policy: str = "skip",
    ) -> dict[str, Any]:
        """Create a background Orca-tracked worktree (never passing `--activate`)."""
        return self.run_json(
            [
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
                "--json",
            ]
        )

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
        args.append("--json")
        return self.run_json(args)

    def worktree_rm(self, selector: str, *, force: bool = True) -> dict[str, Any]:
        """Remove an Orca-tracked worktree using an explicit selector (never current/active)."""
        cleaned = selector.strip()
        if not cleaned or cleaned.lower() in {"current", "active"}:
            raise OrcaCLIError(
                f"Refusing to call `worktree rm` with implicit selector {selector!r}; "
                "use an explicit `id:<repoId>::<worktreePath>` selector."
            )
        args = ["worktree", "rm", "--worktree", cleaned]
        if force:
            args.append("--force")
        args.append("--json")
        return self.run_json(args)

    def reference_add(self, selector: str, url: str) -> dict[str, Any]:
        """Attach a PR/MR/issue URL to an Orca worktree."""
        return self.run_json(["reference", "add", url, "--worktree", selector, "--json"])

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
        args = [
            "agent",
            "launch",
            "--agent",
            agent,
            "--worktree",
            worktree_selector,
            "--surface",
            surface,
        ]
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        args.extend(["--prompt", prompt, "--json"])
        return self.run_json(args)

    def agent_send(self, session_ref: str, prompt: str) -> dict[str, Any]:
        """Continue an existing visible Orca chat session with a follow-up prompt."""
        return self.run_json(["agent", "send", session_ref, prompt, "--json"])

    def agent_wait(self, request_id: str, *, timeout_sec: int) -> tuple[int, dict[str, Any]]:
        """Wait up to `timeout_sec` (clamped to Orca's 600s max) for a chat turn to complete."""
        bounded = max(1, min(_MAX_ORCA_WAIT_CHUNK_SEC, int(timeout_sec)))
        return self.invoke_json(
            ["agent", "wait", request_id, "--timeout", str(bounded), "--json"],
            timeout_sec=bounded + 30,
            allowed_exit_codes={0, 1, 2},
        )

    def agent_read(self, session_ref: str) -> dict[str, Any]:
        """Read conversation history / transcript for `session_ref`."""
        return self.run_json(["agent", "read", session_ref, "--json"])

    def agent_cancel(self, session_ref: str, *, request_id: str | None = None) -> tuple[bool, str]:
        """Attempt confirmed turn cancellation via `orca agent cancel`."""
        args = ["agent", "cancel", session_ref]
        if request_id:
            args.extend(["--request", request_id])
        args.append("--json")
        try:
            payload = self.run_json(args, timeout_sec=15)
        except OrcaCLIError as exc:
            return False, str(exc)

        result = _unwrap_result(payload)
        cancelled_flag = result.get("cancelled")
        if cancelled_flag is None:
            cancelled_flag = result.get("canceled")
        if cancelled_flag is True:
            return True, "cancelled"
        if cancelled_flag is False:
            return False, str(result.get("detail") or result.get("reason") or "cancel refused")

        status = (
            str(result.get("status") or result.get("state") or payload.get("status") or "")
            .strip()
            .lower()
        )
        if status in _CANCELLED_AGENT_STATES:
            return True, status
        if status in _ACTIVE_AGENT_STATES:
            return False, f"session still {status}"

        # Ambiguous cancel response: confirm via agent_read state check
        try:
            read_payload = self.agent_read(session_ref)
            read_result = _unwrap_result(read_payload)
            read_state = (
                str(read_result.get("state") or read_payload.get("state") or "").strip().lower()
            )
            if read_state in _CANCELLED_AGENT_STATES:
                return True, read_state
            return False, f"unconfirmed state after cancel ({read_state or 'unknown'})"
        except OrcaCLIError as exc:
            return False, f"failed to confirm cancel via agent_read: {exc}"


class OrcaWorktreeObserver:
    """Non-fatal `WorktreeObserver` projecting ForgeCruise lifecycle state to Orca ADE."""

    def __init__(
        self,
        sandbox: OrcaWorktreeSandbox | None = None,
        *,
        client: OrcaCLIClient | None = None,
    ) -> None:
        self._sandbox = sandbox
        if client is not None:
            self.client = client
        elif sandbox is not None:
            self.client = sandbox.client
        else:
            self.client = OrcaCLIClient()

    def _selector_for(self, worktree_path: Path) -> str:
        if self._sandbox is not None:
            return self._sandbox._worktree_selector(worktree_path, allow_lookup=False)
        return f"path:{worktree_path.expanduser().resolve()}"

    def worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return internal Orca metadata (`ade_provider`, `ade_workspace_ref`) for RunRecord."""
        if self._sandbox is not None:
            return self._sandbox._worktree_metadata(worktree_path)
        return {"ade_provider": "orca"}

    def on_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_human: bool = False,
    ) -> None:
        """Project lifecycle status, comment, and unread attention flag to Orca (non-fatal)."""
        normalized = status.strip().lower()
        orca_status = _ORCA_WORKSPACE_STATUS_MAP.get(normalized, "in-progress")
        unread = bool(needs_human or normalized in {"needs_human", "needs-human"})
        selector = self._selector_for(worktree_path)
        with contextlib.suppress(Exception):
            self.client.worktree_set(
                selector,
                workspace_status=orca_status,
                comment=comment,
                unread=unread,
            )

    def on_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """Attach a PR/MR reference URL to the Orca worktree (non-fatal)."""
        _ = kind
        cleaned_url = url.strip()
        if not cleaned_url:
            return
        selector = self._selector_for(worktree_path)
        with contextlib.suppress(Exception):
            self.client.reference_add(selector, cleaned_url)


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
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        verify_timeout_sec: int = 300,
        verify_env_allowlist: Sequence[str] | None = None,
        verify_proxy_url: str | None = None,
        verify_cache_dir: str | None = None,
        verify_transient_retries: int = 0,
        verify_total_budget_sec: int | None = None,
        verify_retry_backoff_sec: float = 2.0,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
    ) -> None:
        super().__init__(
            repo_root,
            protected_paths=protected_paths,
            boundary_policy=boundary_policy,
            worktrees_root=worktrees_root,
            state_dir=state_dir,
            project_id=project_id,
            include_engine_python=include_engine_python,
            prepend_worktree_pythonpath=prepend_worktree_pythonpath,
            git_bin=git_bin,
            verify_timeout_sec=verify_timeout_sec,
            verify_env_allowlist=verify_env_allowlist,
            verify_proxy_url=verify_proxy_url,
            verify_cache_dir=verify_cache_dir,
            verify_transient_retries=verify_transient_retries,
            verify_total_budget_sec=verify_total_budget_sec,
            verify_retry_backoff_sec=verify_retry_backoff_sec,
            author_name=author_name,
            author_email=author_email,
        )
        self.orca_config = orca_config or OrcaConfig()
        self.client = client or OrcaCLIClient(
            cli_bin=self.orca_config.cli_bin,
            environment=self.orca_config.environment,
        )
        self._orca_state_lock = threading.RLock()
        self._repo_selector_cache: str | None = self.orca_config.repo_selector
        self._worktree_refs: dict[Path, str] = {}

    def build_observer(self) -> OrcaWorktreeObserver:
        """Build an `OrcaWorktreeObserver` backed by this sandbox's private selector registry."""
        return OrcaWorktreeObserver(self, client=self.client)

    def _resolve_repo_selector(self) -> str:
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
                try:
                    entry_resolved = Path(raw_path).expanduser().resolve()
                except OSError:
                    continue
                if entry_resolved == target_resolved:
                    selector = raw_id if raw_id.startswith("id:") else f"id:{raw_id}"
                    with self._orca_state_lock:
                        self._repo_selector_cache = selector
                    return selector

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
        raw_repo = result.get("repo")
        repo_obj: dict[str, Any] = raw_repo if isinstance(raw_repo, dict) else result
        added_id = str(repo_obj.get("id") or result.get("id") or "").strip()
        if not added_id:
            raise WorkspaceError(
                f"Orca `repo add` did not return a repository ID for {target_resolved}: {added!r}"
            )
        selector = added_id if added_id.startswith("id:") else f"id:{added_id}"
        with self._orca_state_lock:
            self._repo_selector_cache = selector
        return selector

    def _find_existing_orca_worktree(
        self,
        *,
        repo_selector: str,
        branch_name: str | None = None,
        worktree_path: Path | None = None,
    ) -> tuple[str, Path] | None:
        try:
            items = self.client.worktree_list(repo_selector=repo_selector)
        except Exception:
            return None

        target_path = worktree_path.expanduser().resolve() if worktree_path is not None else None
        for item in items:
            raw_id = str(item.get("id") or "").strip()
            raw_path = str(item.get("path") or item.get("worktreePath") or "").strip()
            if not raw_path and "::" in raw_id:
                raw_path = raw_id.split("::", 1)[1].strip()
            if not raw_id or not raw_path:
                continue
            clean_id = raw_id[3:] if raw_id.startswith("id:") else raw_id
            candidate_path = Path(raw_path)
            if candidate_path.expanduser().resolve() == self.repo_root.expanduser().resolve():
                continue
            if target_path is not None:
                try:
                    if candidate_path.expanduser().resolve() == target_path:
                        return clean_id, candidate_path
                except OSError:
                    pass
            if branch_name is not None:
                item_branch = str(item.get("branch") or item.get("gitBranch") or "").strip()
                if item_branch == branch_name and candidate_path.is_dir():
                    return clean_id, candidate_path
        return None

    def _find_git_worktree_for_branch(self, branch_name: str) -> Path | None:
        """Inspect `git worktree list --porcelain` for a linked worktree holding `branch_name`."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if proc.returncode != 0:
            return None
        target_ref = f"refs/heads/{branch_name}"
        current_wt: Path | None = None
        main_root = self.repo_root.expanduser().resolve()
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                current_wt = None
                continue
            if line.startswith("worktree "):
                current_wt = Path(line[len("worktree ") :].strip())
            elif (
                line.startswith("branch ")
                and current_wt is not None
                and line[len("branch ") :].strip() == target_ref
            ):
                try:
                    if current_wt.expanduser().resolve() != main_root:
                        return current_wt
                except OSError:
                    return current_wt
        return None

    def _resolve_worktree_ref(
        self, worktree_path: Path, *, allow_lookup: bool = False
    ) -> str | None:
        resolved = worktree_path.expanduser().resolve()
        with self._orca_state_lock:
            cached = self._worktree_refs.get(resolved)
            repo_selector = self._repo_selector_cache
        if cached:
            return cached
        if allow_lookup:
            try:
                found = self._find_existing_orca_worktree(
                    repo_selector=repo_selector or "",
                    worktree_path=resolved,
                )
            except Exception:
                found = None
            if found is not None:
                ref, _path = found
                with self._orca_state_lock:
                    self._worktree_refs[resolved] = ref
                return ref
        return None

    def _worktree_selector(self, worktree_path: Path, *, allow_lookup: bool = False) -> str:
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=allow_lookup)
        if ref:
            return f"id:{ref}"
        return f"path:{worktree_path.expanduser().resolve()}"

    def _worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Internal Orca ADE metadata registry helper (not exposed on `WorkspaceSandbox`)."""
        meta = {"ade_provider": "orca"}
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=False)
        if ref:
            meta["ade_workspace_ref"] = ref
        return meta

    def _align_worktree_checkout(
        self,
        worktree_path: Path,
        branch_name: str,
        commit_sha: str,
        *,
        reset_if_on_branch: bool = True,
        clean_untracked: bool = False,
    ) -> None:
        if worktree_path.resolve() == self.repo_root.resolve():
            raise WorkspaceError("Orca returned the primary checkout")
        if (
            not reset_if_on_branch
            and self._run_git(["status", "--porcelain"], cwd=worktree_path).stdout
        ):
            raise WorkspaceError("Refusing dirty Orca worktree")
        current_proc = self._run_git(
            ["symbolic-ref", "--short", "-q", "HEAD"],
            cwd=worktree_path,
            check=False,
        )
        current_branch = current_proc.stdout.strip() if current_proc.returncode == 0 else ""
        if current_branch == branch_name:
            if not reset_if_on_branch and self.get_head_sha(worktree_path) != commit_sha:
                raise WorkspaceError("Orca checkout differs from resolved branch SHA")
            if reset_if_on_branch:
                self._run_git(["reset", "--hard", commit_sha], cwd=worktree_path, check=True)
                if clean_untracked:
                    self._run_git(["clean", "-fd"], cwd=worktree_path, check=False)
            return

        # If another linked worktree still holds `branch_name` (Git 2.44+ exclusivity),
        # detach or prune it cleanly before checking out `branch_name` here.
        holder_wt = self._find_git_worktree_for_branch(branch_name)
        if holder_wt is not None:
            try:
                same_dir = holder_wt.expanduser().resolve() == worktree_path.expanduser().resolve()
            except OSError:
                same_dir = False
            if not same_dir:
                if holder_wt.is_dir():
                    self._run_git(["checkout", "--detach"], cwd=holder_wt, check=False)
                else:
                    self._run_git(["worktree", "prune"], check=False)

        local_proc = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
            cwd=worktree_path,
            check=False,
        )
        if local_proc.returncode == 0 and local_proc.stdout.strip() == commit_sha:
            self._run_git(["checkout", branch_name], cwd=worktree_path, check=True)
        else:
            self._run_git(
                ["checkout", "-B", branch_name, commit_sha],
                cwd=worktree_path,
                check=True,
            )
        if clean_untracked:
            self._run_git(["clean", "-fd"], cwd=worktree_path, check=False)

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or safely reuse an Orca-tracked worktree aligned to `branch_name`."""
        with self.repo_locks.git_admin():
            base_sha = self._resolve_target_sha(target_branch)
            repo_selector = self._resolve_repo_selector()
            clean_name = spec_id.strip().upper()

            # Reuse existing Orca worktree holding `branch_name` (e.g. retry over
            # `keep_worktree_on_needs_human=True`) to honor Git 2.44+ branch exclusivity.
            existing = self._find_existing_orca_worktree(
                repo_selector=repo_selector,
                branch_name=branch_name,
            )
            if existing is not None and existing[1].is_dir():
                wt_ref, wt_path = existing
                self._align_worktree_checkout(
                    wt_path,
                    branch_name,
                    base_sha,
                    reset_if_on_branch=True,
                    clean_untracked=True,
                )
            else:
                try:
                    created = self.client.worktree_create(
                        repo_selector=repo_selector,
                        name=clean_name,
                        base_branch=target_branch,
                        setup_policy=self.orca_config.setup_policy,
                    )
                except OrcaCLIError as exc:
                    raise WorkspaceError(
                        f"Failed to create Orca worktree for {clean_name}: {exc}"
                    ) from exc

                wt_ref, wt_path = _extract_worktree_ref_and_path(created)
                self._align_worktree_checkout(
                    wt_path,
                    branch_name,
                    base_sha,
                    reset_if_on_branch=True,
                    clean_untracked=True,
                )

            with self._orca_state_lock:
                self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
            return wt_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Reuse or create an Orca worktree on existing `branch_name` without resetting it."""
        with self.repo_locks.git_admin():
            self._resolve_target_sha(target_branch)
            branch_sha = self._resolve_target_sha(branch_name)
            repo_selector = self._resolve_repo_selector()
            clean_name = spec_id.strip().upper()

            existing = self._find_existing_orca_worktree(
                repo_selector=repo_selector,
                branch_name=branch_name,
            )
            if existing is not None:
                wt_ref, wt_path = existing
                self._align_worktree_checkout(
                    wt_path, branch_name, branch_sha, reset_if_on_branch=False
                )
            else:
                try:
                    created = self.client.worktree_create(
                        repo_selector=repo_selector,
                        name=clean_name,
                        base_branch=target_branch,
                        setup_policy=self.orca_config.setup_policy,
                    )
                except OrcaCLIError as exc:
                    raise WorkspaceError(
                        f"Failed to create Orca worktree for existing branch {branch_name!r}: {exc}"
                    ) from exc
                wt_ref, wt_path = _extract_worktree_ref_and_path(created)
                self._align_worktree_checkout(
                    wt_path, branch_name, branch_sha, reset_if_on_branch=False
                )

            with self._orca_state_lock:
                self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
            merge_base_sha = self.resolve_base_sha(wt_path, target_branch)
            return wt_path, merge_base_sha

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Reuse or create an Orca worktree on `source_branch` for Promotion verification."""
        with self.repo_locks.git_admin():
            target_sha = self._resolve_target_sha(target_branch)
            source_sha = self._resolve_target_sha(source_branch)
            repo_selector = self._resolve_repo_selector()
            clean_name = spec_id.strip().upper()

            existing = self._find_existing_orca_worktree(
                repo_selector=repo_selector,
                branch_name=source_branch,
            )
            if existing is not None:
                wt_ref, wt_path = existing
                self._align_worktree_checkout(
                    wt_path, source_branch, source_sha, reset_if_on_branch=False
                )
            else:
                try:
                    created = self.client.worktree_create(
                        repo_selector=repo_selector,
                        name=clean_name,
                        base_branch=source_branch,
                        setup_policy=self.orca_config.setup_policy,
                    )
                except OrcaCLIError as exc:
                    raise WorkspaceError(
                        f"Failed to create Orca promotion worktree for {source_branch!r}: {exc}"
                    ) from exc
                wt_ref, wt_path = _extract_worktree_ref_and_path(created)
                self._align_worktree_checkout(
                    wt_path, source_branch, source_sha, reset_if_on_branch=False
                )

            with self._orca_state_lock:
                self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
            head_sha = self.get_head_sha(wt_path)
            merge_base_sha = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=wt_path,
                check=True,
            ).stdout.strip()
            return wt_path, merge_base_sha, head_sha

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an Orca worktree by explicit `id:<ref>`, falling back to Git worktree cleanup."""
        with self.repo_locks.git_admin():
            resolved = worktree_path.expanduser().resolve()
            if resolved == self.repo_root.resolve():
                raise WorkspaceError("Refusing to remove primary Orca checkout")
            ref = self._resolve_worktree_ref(worktree_path, allow_lookup=True)
            if ref and ref.strip().lower() not in {"current", "active"}:
                with contextlib.suppress(Exception):
                    self.client.worktree_rm(f"id:{ref}", force=True)
                with self._orca_state_lock:
                    self._worktree_refs.pop(resolved, None)

            if worktree_path.exists():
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
        self.client = client or OrcaCLIClient(
            cli_bin=self.orca_config.cli_bin,
            environment=self.orca_config.environment,
        )
        self.model = model.strip() if isinstance(model, str) and model.strip() else None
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

    def _effective_timeout(self, request_timeout: int | None, *, stage_timeout: int) -> int:
        return request_timeout or self.orca_config.turn_timeout_sec or stage_timeout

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
    ) -> str:
        try:
            read_payload = self.client.agent_read(session_ref)
            text = _extract_agent_read_text(
                read_payload,
                prior_entry_count=prior_entry_count,
                request_id=request_id,
            )
        except Exception:
            return ""
        if len(text) <= 2400:
            return text
        return f"{text[:2400]}\n... [truncated]"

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
    ) -> None:
        now = self._monotonic()
        elapsed_ms = int((now - start_monotonic) * 1000)
        confirmed, detail = self.client.agent_cancel(session_ref, request_id=request_id)
        partial = self._best_effort_partial_output(
            session_ref,
            prior_entry_count=prior_entry_count,
            request_id=request_id,
        )
        msg = (
            f"Orca agent turn timed out after {timeout_sec}s"
            if confirmed
            else (
                f"Orca agent turn timed out after {timeout_sec}s and turn cancellation "
                f"could not be confirmed ({detail})"
            )
        )
        err = RunnerTimeoutError(
            msg,
            timeout_sec=timeout_sec,
            elapsed_ms=elapsed_ms,
            partial_output=partial,
        )
        err.cancellation_confirmed = confirmed  # type: ignore[attr-defined]
        raise err

    def _wait_for_request(
        self,
        *,
        session_ref: str,
        request_id: str,
        timeout_sec: int,
        start_monotonic: float,
        prior_entry_count: int = 0,
        stop_event: threading.Event | None = None,
    ) -> None:
        deadline = start_monotonic + timeout_sec
        while True:
            if stop_event is not None and stop_event.is_set():
                self._handle_stop_cancellation(session_ref, request_id=request_id)

            now = self._monotonic()
            remaining = deadline - now
            if remaining <= 0:
                self._raise_timeout_with_cancel(
                    session_ref=session_ref,
                    request_id=request_id,
                    timeout_sec=timeout_sec,
                    start_monotonic=start_monotonic,
                    prior_entry_count=prior_entry_count,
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
            status = str(result.get("status") or payload.get("status") or "").strip().lower()
            outcome = str(result.get("outcome") or payload.get("outcome") or "").strip().lower()

            if status == "done" or (exit_code == 0 and not status):
                if outcome and outcome != "success":
                    detail = str(result.get("detail") or result.get("error") or outcome)
                    raise RunnerExecutionError(f"Orca agent turn failed ({outcome}): {detail}")
                return

            if status in _UNAVAILABLE_SESSION_STATUSES:
                detail = str(result.get("detail") or result.get("reason") or status)
                raise _OrcaSessionUnavailableError(
                    f"Orca chat session {session_ref} returned {status}: {detail}",
                    code=status,
                    exit_code=exit_code,
                    payload=payload,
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
                    )
                if after_call <= before_call:
                    delay = min(
                        self.orca_config.poll_interval_sec,
                        max(0.0, deadline - after_call),
                    )
                    self._sleep(delay)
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
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        deadline = start_monotonic + timeout_sec
        while True:
            if stop_event is not None and stop_event.is_set():
                self._handle_stop_cancellation(session_ref, request_id=request_id)

            payload = self.client.agent_read(session_ref)
            result = _unwrap_result(payload)
            state = str(result.get("state") or payload.get("state") or "").strip().lower()
            if state in _FAILED_AGENT_STATES:
                detail = str(result.get("error") or result.get("detail") or state)
                raise RunnerExecutionError(f"Orca agent session failed ({state}): {detail}")
            if state and state not in _ACTIVE_AGENT_STATES:
                return payload
            now = self._monotonic()
            if now >= deadline:
                self._raise_timeout_with_cancel(
                    session_ref=session_ref,
                    request_id=request_id,
                    timeout_sec=timeout_sec,
                    start_monotonic=start_monotonic,
                    prior_entry_count=prior_entry_count,
                )
            self._sleep(min(self.orca_config.poll_interval_sec, max(0.0, deadline - now)))

    def _reconcile_accepted_turn(
        self,
        *,
        session_ref: str,
        request_id: str | None,
        timeout_sec: int,
        start_monotonic: float,
        prior_entry_count: int,
        stop_event: threading.Event | None,
    ) -> dict[str, Any]:
        """Reconcile an already-accepted turn by session/request lookup without double-launching."""
        try:
            return self._poll_until_idle(
                session_ref=session_ref,
                timeout_sec=timeout_sec,
                start_monotonic=start_monotonic,
                prior_entry_count=prior_entry_count,
                request_id=request_id,
                stop_event=stop_event,
            )
        except OrcaCLIError as exc:
            raise RunnerExecutionError(
                f"Failed to reconcile accepted Orca turn on session {session_ref}: {exc}"
            ) from exc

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
        selector = self._worktree_selector(worktree_path)
        try:
            launch_payload = self.client.agent_launch(
                agent=agent,
                worktree_selector=selector,
                prompt=prompt,
                surface=self.orca_config.surface,
                model=model,
                effort=effort,
            )
        except OrcaCLIError as exc:
            raise RunnerExecutionError(f"Orca agent launch failed: {exc}") from exc

        session_ref = _extract_session_ref(launch_payload)
        if not session_ref:
            raise RunnerExecutionError(
                f"Orca `agent launch` did not return a session reference: {launch_payload!r}"
            )

        request_id = _extract_request_id(launch_payload)
        if request_id:
            try:
                self._wait_for_request(
                    session_ref=session_ref,
                    request_id=request_id,
                    timeout_sec=timeout_sec,
                    start_monotonic=start_monotonic,
                    prior_entry_count=0,
                    stop_event=stop_event,
                )
            except _OrcaSessionUnavailableError as exc:
                raise RunnerExecutionError(str(exc)) from exc
            try:
                read_payload = self.client.agent_read(session_ref)
            except OrcaCLIError as exc:
                raise RunnerExecutionError(
                    f"Failed to read Orca session {session_ref} after turn completion: {exc}"
                ) from exc
        else:
            read_payload = self._poll_until_idle(
                session_ref=session_ref,
                timeout_sec=timeout_sec,
                start_monotonic=start_monotonic,
                prior_entry_count=0,
                stop_event=stop_event,
            )

        text = _extract_agent_read_text(read_payload, prior_entry_count=0, request_id=request_id)
        elapsed_ms = int((self._monotonic() - start_monotonic) * 1000)
        return session_ref, text, elapsed_ms

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Run Coding or Auto-Fix in a visible Orca session, continuing chat sessions safely."""
        if stop_event is not None and stop_event.is_set():
            raise RunnerExecutionError("Orca coding cancelled by stop_event")

        effective_timeout = self._effective_timeout(
            request.timeout_sec, stage_timeout=self.coding_timeout_sec
        )
        effective_model = (
            request.model.strip()
            if isinstance(request.model, str) and request.model.strip()
            else self.model
        )
        effective_effort = request.effort if request.effort is not None else self.effort
        effort_str = effective_effort.value if effective_effort is not None else None
        prompt = build_coding_prompt(request, lessons)
        if len(prompt.encode()) >= 128 * 1024:
            raise RunnerExecutionError(
                "Orca prompt exceeds argv limit, reduce context or use a stdin runner"
            )
        start = self._monotonic()

        if request.session_ref and self.orca_config.surface == "chat":
            prior_entry_count = 0
            baseline_known = False
            with contextlib.suppress(OrcaCLIError):
                prior = self.client.agent_read(request.session_ref)
                prior_entry_count = _count_transcript_entries(prior)
                baseline_known = any(
                    isinstance(_unwrap_result(prior).get(key), list)
                    for key in ("entries", "messages", "turns", "history")
                )

            ambiguous_send = False
            # Phase 1: attempt `agent send`. Fall back to `agent launch` ONLY when `agent send`
            # definitively failed before accepting/starting a turn.
            send_payload: dict[str, Any] | None = None
            try:
                send_payload = self.client.agent_send(request.session_ref, prompt)
            except OrcaCLIError as exc:
                code = (exc.code or "").strip().lower()
                status = str(_unwrap_result(exc.payload or {}).get("status") or "").lower()
                rejected = (code or status) in {"fenced", "refused"} or code in {
                    "session_not_found",
                    "session_gone",
                    "session_closed",
                    "session_unavailable",
                    "session_refused",
                    "session_fenced",
                }
                if not rejected or _extract_request_id(exc.payload or {}):
                    # Treat an indeterminate send like acceptance without a request ID.
                    # Never launch again or rely on an unavailable transcript baseline.
                    if not baseline_known:
                        raise OrcaCancellationUnconfirmedError(
                            f"Cannot verify ambiguous Orca agent send: {exc}"
                        ) from exc
                    ambiguous_send = True
                    send_payload = {}

            if send_payload is not None:
                send_result = _unwrap_result(send_payload)
                send_status = (
                    str(send_result.get("status") or send_payload.get("status") or "")
                    .strip()
                    .lower()
                )
                request_id = _extract_request_id(send_payload)

                if send_status == "unproven" and not request_id:
                    raise OrcaCancellationUnconfirmedError(
                        "Cannot verify ambiguous Orca agent send"
                    )
                if send_status in {"fenced", "refused"} and not request_id:
                    send_payload = None
                else:
                    # Phase 2: turn was accepted by Orca! NEVER double-launch on wait/read failure.
                    read_payload: dict[str, Any] | None = None
                    should_fallback_launch = False
                    if request_id:
                        try:
                            self._wait_for_request(
                                session_ref=request.session_ref,
                                request_id=request_id,
                                timeout_sec=effective_timeout,
                                start_monotonic=start,
                                prior_entry_count=prior_entry_count,
                                stop_event=stop_event,
                            )
                        except _OrcaSessionUnavailableError as exc:
                            # Explicitly fenced/refused before execution: safe to launch fresh
                            if exc.code in {"fenced", "refused"}:
                                should_fallback_launch = True
                            else:
                                raise OrcaCancellationUnconfirmedError(str(exc)) from exc
                        except OrcaCLIError:
                            # Transient wait error after turn accepted -> reconcile, never re-launch
                            read_payload = self._reconcile_accepted_turn(
                                session_ref=request.session_ref,
                                request_id=request_id,
                                timeout_sec=effective_timeout,
                                start_monotonic=start,
                                prior_entry_count=prior_entry_count,
                                stop_event=stop_event,
                            )
                        if not should_fallback_launch and read_payload is None:
                            try:
                                read_payload = self.client.agent_read(request.session_ref)
                            except OrcaCLIError as exc:
                                # Turn already completed/accepted -> NEVER fall back to agent_launch
                                raise RunnerExecutionError(
                                    f"Orca `agent read` failed after accepted turn on "
                                    f"{request.session_ref}: {exc}"
                                ) from exc
                    else:
                        # `agent send` succeeded without requestId -> reconcile by polling idle
                        read_payload = self._reconcile_accepted_turn(
                            session_ref=request.session_ref,
                            request_id=None,
                            timeout_sec=effective_timeout,
                            start_monotonic=start,
                            prior_entry_count=prior_entry_count,
                            stop_event=stop_event,
                        )

                    if not should_fallback_launch:
                        assert read_payload is not None
                        text = _extract_agent_read_text(
                            read_payload,
                            prior_entry_count=prior_entry_count,
                            request_id=request_id,
                        )
                        if ambiguous_send and (
                            not text
                            or _count_transcript_entries(read_payload) <= prior_entry_count
                            or str(_unwrap_result(read_payload).get("state") or "").lower()
                            not in {"idle", "done", "completed"}
                        ):
                            raise OrcaCancellationUnconfirmedError(
                                "Cannot confirm completion after ambiguous Orca agent send"
                            )
                        elapsed_ms = int((self._monotonic() - start) * 1000)
                        summary_line = (
                            text.splitlines()[0][:160] if text else "Orca coding completed"
                        )
                        return CodingResult(
                            summary=summary_line,
                            output_log=text,
                            duration_ms=elapsed_ms,
                            session_ref=request.session_ref,
                        )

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
        summary_line = text.splitlines()[0][:160] if text else "Orca coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
            session_ref=session_ref,
        )

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Orca ADE is strictly Coding/Auto-Fix only; Independent Review always runs headless."""
        _ = (request, stop_event)
        raise RunnerExecutionError(
            "OrcaAgentRunner supports visible Coding/Auto-Fix sessions only; Independent Review "
            "always runs headless. Configure `review_runner` to `antigravity`, `codex`, or `mock`."
        )
