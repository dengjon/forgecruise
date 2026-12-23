"""Orca ADE CLI client, worktree sandbox, and visible agent runner adapter."""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from forgecruise.config import OrcaConfig
from forgecruise.models import (
    CodingRequest,
    CodingResult,
    Lesson,
    ReviewMode,
    ReviewRequest,
    ReviewResult,
)
from forgecruise.runners.base import (
    DEFAULT_CODING_TIMEOUT_SEC,
    DEFAULT_REVIEW_TIMEOUT_SEC,
    RunnerExecutionError,
    RunnerTimeoutError,
)
from forgecruise.runners.parsing import (
    _parse_review_json,
    _parse_skeptic_verdicts_json,
)
from forgecruise.runners.prompts import (
    build_coding_prompt,
    build_review_prompt,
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


class _OrcaSessionUnavailableError(OrcaCLIError):
    """Internal signal that an existing Orca chat session cannot be continued."""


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
    """Resolve the Orca CLI binary safely without ever invoking GNOME `/usr/bin/orca` on Linux.

    Precedence:
    1. Explicit `cli_bin`
    2. `ORCA_CLI_COMMAND` env var
    3. `orca-dev` when `ORCA_DEV_REPO_ROOT` is set
    4. `orca-ide` on Linux outside an Orca-managed terminal (`ORCA_TERMINAL_HANDLE` unset)
    5. `orca` (falling back to `orca-ide` on Linux if `orca` resolves to `/usr/bin/orca`)
    """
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


def _extract_agent_read_text(payload: dict[str, Any]) -> str:
    result = _unwrap_result(payload)
    for key in ("lastReply", "last_reply", "response", "text", "output"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    for list_key in ("entries", "messages", "turns", "history"):
        raw_list = result.get(list_key)
        if not isinstance(raw_list, list):
            continue
        assistant_texts: list[str] = []
        all_texts: list[str] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            txt = _extract_message_text(item)
            if not txt:
                continue
            all_texts.append(txt)
            role = str(item.get("role") or item.get("sender") or item.get("kind") or "").lower()
            if role in {"assistant", "agent", "model", "reply"}:
                assistant_texts.append(txt)
        if assistant_texts:
            return assistant_texts[-1]
        if all_texts:
            return all_texts[-1]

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

            if is_error and code == "runtime_unavailable" and attempt < self.max_retries:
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


class OrcaWorktreeSandbox(GitWorktreeSandbox):
    """Orca-tracked isolated worktree sandbox inheriting all deterministic Git/verify guards."""

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
        orca_config: OrcaConfig | None = None,
        client: OrcaCLIClient | None = None,
        worktrees_root: Path | None = None,
        state_dir: Path | None = None,
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        verify_timeout_sec: int = 300,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
    ) -> None:
        super().__init__(
            repo_root,
            protected_paths=protected_paths,
            worktrees_root=worktrees_root,
            state_dir=state_dir,
            project_id=project_id,
            include_engine_python=include_engine_python,
            prepend_worktree_pythonpath=prepend_worktree_pythonpath,
            git_bin=git_bin,
            verify_timeout_sec=verify_timeout_sec,
            author_name=author_name,
            author_email=author_email,
        )
        self.orca_config = orca_config or OrcaConfig()
        self.client = client or OrcaCLIClient(
            cli_bin=self.orca_config.cli_bin,
            environment=self.orca_config.environment,
        )
        self._repo_selector_cache: str | None = self.orca_config.repo_selector
        self._worktree_refs: dict[Path, str] = {}

    def _resolve_repo_selector(self) -> str:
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

    def _resolve_worktree_ref(
        self, worktree_path: Path, *, allow_lookup: bool = False
    ) -> str | None:
        resolved = worktree_path.expanduser().resolve()
        cached = self._worktree_refs.get(resolved)
        if cached:
            return cached
        if allow_lookup:
            try:
                repo_selector = self._repo_selector_cache
                found = self._find_existing_orca_worktree(
                    repo_selector=repo_selector or "",
                    worktree_path=resolved,
                )
            except Exception:
                found = None
            if found is not None:
                ref, _path = found
                self._worktree_refs[resolved] = ref
                return ref
        return None

    def _worktree_selector(self, worktree_path: Path, *, allow_lookup: bool = False) -> str:
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=allow_lookup)
        if ref:
            return f"id:{ref}"
        return f"path:{worktree_path.expanduser().resolve()}"

    def _align_worktree_checkout(
        self,
        worktree_path: Path,
        branch_name: str,
        commit_sha: str,
        *,
        reset_if_on_branch: bool = True,
    ) -> None:
        current_proc = self._run_git(
            ["symbolic-ref", "--short", "-q", "HEAD"],
            cwd=worktree_path,
            check=False,
        )
        current_branch = current_proc.stdout.strip() if current_proc.returncode == 0 else ""
        if current_branch == branch_name:
            if reset_if_on_branch:
                self._run_git(["reset", "--hard", commit_sha], cwd=worktree_path, check=True)
            return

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

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create an Orca-tracked background worktree aligned to `branch_name` at `base_sha`."""
        base_sha = self._resolve_target_sha(target_branch)
        repo_selector = self._resolve_repo_selector()
        clean_name = spec_id.strip().upper()
        try:
            created = self.client.worktree_create(
                repo_selector=repo_selector,
                name=clean_name,
                base_branch=target_branch,
                setup_policy=self.orca_config.setup_policy,
            )
        except OrcaCLIError as exc:
            raise WorkspaceError(f"Failed to create Orca worktree for {clean_name}: {exc}") from exc

        wt_ref, wt_path = _extract_worktree_ref_and_path(created)
        self._align_worktree_checkout(wt_path, branch_name, base_sha, reset_if_on_branch=True)
        self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
        self.report_worktree_status(
            wt_path,
            status="in_progress",
            comment=f"Prepared worktree for {clean_name} ({branch_name}).",
        )
        return wt_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Reuse or create an Orca worktree on existing `branch_name` without resetting it."""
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

        self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
        merge_base_sha = self.resolve_base_sha(wt_path, target_branch)
        self.report_worktree_status(
            wt_path,
            status="in_progress",
            comment=f"Checked out {branch_name} for {clean_name}.",
        )
        return wt_path, merge_base_sha

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Reuse or create an Orca worktree on `source_branch` for Promotion verification."""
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

        self._worktree_refs[wt_path.expanduser().resolve()] = wt_ref
        head_sha = self.get_head_sha(wt_path)
        merge_base_sha = self._run_git(
            ["merge-base", target_sha, head_sha],
            cwd=wt_path,
            check=True,
        ).stdout.strip()
        self.report_worktree_status(
            wt_path,
            status="in_progress",
            comment=f"Prepared promotion worktree ({source_branch} -> {target_branch}).",
        )
        return wt_path, merge_base_sha, head_sha

    def report_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        """Project lifecycle status, comment, and unread attention badge to Orca (non-fatal)."""
        normalized = status.strip().lower()
        orca_status = _ORCA_WORKSPACE_STATUS_MAP.get(normalized, "in-progress")
        unread = bool(needs_attention or normalized in {"needs_human", "needs-human"})
        selector = self._worktree_selector(worktree_path, allow_lookup=False)
        try:
            self.client.worktree_set(
                selector,
                workspace_status=orca_status,
                comment=comment,
                unread=unread,
            )
        except Exception:
            return

    def attach_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """Attach a cross-platform PR/MR URL to the Orca worktree (non-fatal)."""
        _ = kind
        cleaned_url = url.strip()
        if not cleaned_url:
            return
        selector = self._worktree_selector(worktree_path, allow_lookup=False)
        try:
            self.client.reference_add(selector, cleaned_url)
        except Exception:
            return

    def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return Orca ADE metadata (`ade_provider`, `ade_workspace_ref`) for `worktree_path`."""
        meta = {"ade_provider": "orca"}
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=False)
        if ref:
            meta["ade_workspace_ref"] = ref
        return meta

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an Orca worktree by explicit `id:<ref>`, falling back to Git worktree cleanup."""
        resolved = worktree_path.expanduser().resolve()
        ref = self._resolve_worktree_ref(worktree_path, allow_lookup=True)
        if ref and ref.strip().lower() not in {"current", "active"}:
            with contextlib.suppress(Exception):
                self.client.worktree_rm(f"id:{ref}", force=True)
            self._worktree_refs.pop(resolved, None)

        if worktree_path.exists():
            super().cleanup_worktree(worktree_path)
        else:
            self._run_git(["worktree", "prune"], check=False)


class OrcaAgentRunner:
    """`AgentRunner` driving visible Orca chat/terminal sessions with reviewer isolation."""

    def __init__(
        self,
        *,
        orca_config: OrcaConfig | None = None,
        client: OrcaCLIClient | None = None,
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
            meta = self._sandbox.get_worktree_metadata(worktree_path)
            ref = meta.get("ade_workspace_ref")
            if ref:
                return f"id:{ref}"
        return f"path:{worktree_path.expanduser().resolve()}"

    def _best_effort_partial_output(self, session_ref: str) -> str:
        try:
            read_payload = self.client.agent_read(session_ref)
            text = _extract_agent_read_text(read_payload)
        except Exception:
            return ""
        if len(text) <= 2400:
            return text
        return f"{text[:2400]}\n... [truncated]"

    def _wait_for_request(
        self,
        *,
        session_ref: str,
        request_id: str,
        timeout_sec: int,
        start_monotonic: float,
    ) -> None:
        deadline = start_monotonic + timeout_sec
        while True:
            now = self._monotonic()
            remaining = deadline - now
            if remaining <= 0:
                elapsed_ms = int((now - start_monotonic) * 1000)
                partial = self._best_effort_partial_output(session_ref)
                raise RunnerTimeoutError(
                    f"Orca agent turn timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )

            chunk = min(_MAX_ORCA_WAIT_CHUNK_SEC, max(1, int(math.ceil(remaining))))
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
                after_call = self._monotonic()
                if after_call >= deadline:
                    elapsed_ms = int((after_call - start_monotonic) * 1000)
                    partial = self._best_effort_partial_output(session_ref)
                    raise RunnerTimeoutError(
                        f"Orca agent turn timed out after {timeout_sec}s",
                        timeout_sec=timeout_sec,
                        elapsed_ms=elapsed_ms,
                        partial_output=partial,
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
    ) -> dict[str, Any]:
        deadline = start_monotonic + timeout_sec
        while True:
            payload = self.client.agent_read(session_ref)
            result = _unwrap_result(payload)
            state = str(result.get("state") or payload.get("state") or "").strip().lower()
            if state and state != "working":
                return payload
            now = self._monotonic()
            if now >= deadline:
                elapsed_ms = int((now - start_monotonic) * 1000)
                partial = _extract_agent_read_text(payload)[:2400]
                raise RunnerTimeoutError(
                    f"Orca agent session timed out after {timeout_sec}s",
                    timeout_sec=timeout_sec,
                    elapsed_ms=elapsed_ms,
                    partial_output=partial,
                )
            self._sleep(min(self.orca_config.poll_interval_sec, max(0.0, deadline - now)))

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
    ) -> tuple[str, str, int]:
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
                )
            except _OrcaSessionUnavailableError as exc:
                raise RunnerExecutionError(str(exc)) from exc
            read_payload = self.client.agent_read(session_ref)
        else:
            read_payload = self._poll_until_idle(
                session_ref=session_ref,
                timeout_sec=timeout_sec,
                start_monotonic=start_monotonic,
            )

        text = _extract_agent_read_text(read_payload)
        elapsed_ms = int((self._monotonic() - start_monotonic) * 1000)
        return session_ref, text, elapsed_ms

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Run Coding or Auto-Fix in a visible Orca session, continuing chat sessions when valid."""
        effective_timeout = self._effective_timeout(
            request.timeout_sec, stage_timeout=self.coding_timeout_sec
        )
        prompt = build_coding_prompt(request, lessons)
        start = self._monotonic()

        if request.session_ref and self.orca_config.surface == "chat":
            try:
                send_payload = self.client.agent_send(request.session_ref, prompt)
                request_id = _extract_request_id(send_payload)
                if not request_id:
                    raise _OrcaSessionUnavailableError(
                        "Orca `agent send` did not return a requestId",
                        code="missing_request_id",
                        payload=send_payload,
                    )
                self._wait_for_request(
                    session_ref=request.session_ref,
                    request_id=request_id,
                    timeout_sec=effective_timeout,
                    start_monotonic=start,
                )
                read_payload = self.client.agent_read(request.session_ref)
                text = _extract_agent_read_text(read_payload)
                elapsed_ms = int((self._monotonic() - start) * 1000)
                summary_line = text.splitlines()[0][:160] if text else "Orca coding completed"
                return CodingResult(
                    summary=summary_line,
                    output_log=text,
                    duration_ms=elapsed_ms,
                    session_ref=request.session_ref,
                )
            except RunnerTimeoutError:
                raise
            except (OrcaCLIError, _OrcaSessionUnavailableError):
                # Existing chat session fenced/refused/unavailable: fall back to a fresh launch
                pass

        session_ref, text, elapsed_ms = self._launch_and_collect(
            agent=self.orca_config.coding_agent,
            worktree_path=request.worktree_path,
            prompt=prompt,
            model=self.orca_config.coding_model,
            effort=self.orca_config.coding_effort,
            timeout_sec=effective_timeout,
            start_monotonic=start,
        )
        summary_line = text.splitlines()[0][:160] if text else "Orca coding completed"
        return CodingResult(
            summary=summary_line,
            output_log=text,
            duration_ms=elapsed_ms,
            session_ref=session_ref,
        )

    def run_review(self, request: ReviewRequest) -> ReviewResult:
        """Launch a brand-new, unlinked Orca review session with zero lessons injected."""
        effective_timeout = self._effective_timeout(
            request.timeout_sec, stage_timeout=self.review_timeout_sec
        )
        prompt = build_review_prompt(request)
        start = self._monotonic()

        review_agent = self.orca_config.review_agent or self.orca_config.coding_agent
        review_session_ref, text, elapsed_ms = self._launch_and_collect(
            agent=review_agent,
            worktree_path=request.worktree_path,
            prompt=prompt,
            model=self.orca_config.review_model,
            effort=self.orca_config.review_effort,
            timeout_sec=effective_timeout,
            start_monotonic=start,
        )

        if request.review_mode == ReviewMode.SKEPTIC_VERIFY:
            summary, verdicts = _parse_skeptic_verdicts_json(text)
            return ReviewResult(
                summary=summary,
                findings=[],
                verdicts=verdicts,
                output_log=text,
                duration_ms=elapsed_ms,
                session_ref=review_session_ref,
            )

        summary, findings = _parse_review_json(
            text,
            run_id=request.run_id,
            round_num=request.round_num,
        )
        return ReviewResult(
            summary=summary,
            findings=findings,
            output_log=text,
            duration_ms=elapsed_ms,
            session_ref=review_session_ref,
        )
