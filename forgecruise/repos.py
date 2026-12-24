"""Managed Git repository checkout and language-agnostic project setup runner."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from forgecruise.config import (
    HostAuthConfig,
    WorkspaceContext,
    WorkspaceMode,
    normalize_git_url,
)
from forgecruise.hosts.github import GitHubAppTokenProvider
from forgecruise.models import CommandExecutionResult
from forgecruise.workspace import (
    GitRepoLocks,
    WorkspaceError,
    build_sanitized_env,
    run_subprocess_bounded,
)

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

SETUP_OK_MARKER = ".forgecruise-setup-ok"

_REPO_GIT_EXTRA_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ALL_PROXY",
        "GH_CONFIG_DIR",
        "GIT_SSL_CAINFO",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_FILE",
        "XDG_CONFIG_HOME",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)

_REPO_SSH_EXTRA_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GIT_SSH_COMMAND",
        "SSH_AGENT_PID",
        "SSH_AUTH_SOCK",
    }
)

_ASKPASS_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  *Username*|*username*) printf '%s\\n' \"${FC_GIT_USERNAME:-}\" ;;\n"
    "  *) printf '%s\\n' \"${FC_GIT_PASSWORD:-}\" ;;\n"
    "esac\n"
)

_URL_CREDS_RE = re.compile(r"(https?://)[^/\s@]+@", re.IGNORECASE)


def _scrub_git_error(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")
    return _URL_CREDS_RE.sub(r"\1[REDACTED]@", cleaned)


class RepoSyncResult(BaseModel):
    """Outcome summary returned by `RepoManager.ensure_ready`."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    repo_path: Path
    action: Literal["cloned", "fetched", "local"]
    repo_url: str | None = None
    setup_executed: bool = False
    setup_result: CommandExecutionResult | None = None


class RepoManager:
    """Manages isolated Git clones and optional per-project `setup_cmd` execution."""

    def __init__(
        self,
        *,
        git_bin: str = "git",
        token_provider: GitHubAppTokenProvider | None = None,
        host_auth: HostAuthConfig | None = None,
        git_timeout_sec: int = 300,
        setup_timeout_sec: int = 600,
        runner_fn: SubprocessFn | None = None,
        env: Mapping[str, str] | None = None,
        repo_locks: GitRepoLocks | None = None,
    ) -> None:
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.token_provider = token_provider
        self.host_auth = host_auth
        self.git_timeout_sec = git_timeout_sec
        self.setup_timeout_sec = setup_timeout_sec
        self._custom_runner_fn: SubprocessFn | None = runner_fn
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run
        self._env_override = env
        self.repo_locks = repo_locks or GitRepoLocks()

    def _base_env(self) -> Mapping[str, str]:
        return os.environ if self._env_override is None else self._env_override

    @staticmethod
    def _is_http_url(repo_url: str | None) -> bool:
        if not repo_url:
            return False
        lowered = repo_url.strip().lower()
        return lowered.startswith("https://") or lowered.startswith("http://")

    def _use_bot_http_auth(
        self, repo_url: str | None, host_auth: HostAuthConfig | None = None
    ) -> bool:
        effective_auth = host_auth if host_auth is not None else self.host_auth
        if effective_auth is not None and effective_auth.provider in {"gitlab", "bitbucket"}:
            return False
        return self.token_provider is not None and self._is_http_url(repo_url)

    def _resolve_askpass_creds(
        self, repo_url: str | None, host_auth: HostAuthConfig | None
    ) -> tuple[str, str, tuple[str, ...]] | None:
        if (
            host_auth is None
            or host_auth.provider not in {"github", "gitlab", "bitbucket"}
            or not self._is_http_url(repo_url)
        ):
            return None
        base_env = self._base_env()
        bot_token = host_auth.resolve_bot_token(base_env)
        if not bot_token:
            return None
        secrets: list[str] = [bot_token]
        if host_auth.provider == "github":
            username, password = "x-access-token", bot_token
        elif host_auth.provider == "gitlab":
            username, password = "oauth2", bot_token
        elif ":" in bot_token:
            user_part, pass_part = bot_token.split(":", 1)
            username, password = (user_part or "x-token-auth"), pass_part
            if pass_part:
                secrets.append(pass_part)
        else:
            username, password = "x-token-auth", bot_token
        return username, password, tuple(secrets)

    def _git_env_and_prefix(
        self,
        repo_url: str | None,
        host_auth: HostAuthConfig | None = None,
        *,
        authenticate: bool = True,
    ) -> tuple[dict[str, str], list[str], tuple[str, ...]]:
        effective_auth = host_auth if host_auth is not None else self.host_auth
        prefix = [
            self.git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "gc.auto=0",
            "-c",
            "protocol.ext.allow=never",
        ]
        extra_allow = set(_REPO_GIT_EXTRA_ENV_KEYS)
        if authenticate and repo_url and not self._is_http_url(repo_url):
            extra_allow |= _REPO_SSH_EXTRA_ENV_KEYS
        if effective_auth and effective_auth.human_token_env:
            extra_allow.discard(effective_auth.human_token_env)

        env = build_sanitized_env(
            dict(self._base_env()),
            extra_allow=extra_allow,
            include_engine_python=False,
        )
        if effective_auth and effective_auth.human_token_env:
            env.pop(effective_auth.human_token_env, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"

        secrets: list[str] = []
        if (
            authenticate
            and self._use_bot_http_auth(repo_url, effective_auth)
            and self.token_provider is not None
        ):
            gh_token = self.token_provider.get_token()
            env["GH_TOKEN"] = gh_token
            secrets.append(gh_token)
            prefix.extend(
                [
                    "-c",
                    "credential.helper=",
                    "-c",
                    "credential.helper=!gh auth git-credential",
                ]
            )
        return env, prefix, tuple(secrets)

    def _exec_git_cmd(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        if self._custom_runner_fn is not None:
            return self._custom_runner_fn(
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        res = run_subprocess_bounded(
            argv,
            cwd=cwd,
            env=env,
            timeout_sec=self.git_timeout_sec,
            supervise=False,
        )
        stderr = (
            f"Git command timed out after {self.git_timeout_sec}s" if res.timed_out else res.stderr
        )
        return subprocess.CompletedProcess(argv, res.returncode, stdout=res.stdout, stderr=stderr)

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        repo_url: str | None,
        host_auth: HostAuthConfig | None = None,
        authenticate: bool = True,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        effective_auth = host_auth if host_auth is not None else self.host_auth
        env, prefix, base_secrets = self._git_env_and_prefix(
            repo_url, effective_auth, authenticate=authenticate
        )
        askpass = (
            None
            if (not authenticate or self._use_bot_http_auth(repo_url, effective_auth))
            else self._resolve_askpass_creds(repo_url, effective_auth)
        )

        if askpass is not None:
            username, password, askpass_secrets = askpass
            all_secrets = (*base_secrets, *askpass_secrets)
            with tempfile.TemporaryDirectory(prefix="fc-repo-askpass-") as tmp_dir:
                askpass_file = Path(tmp_dir) / "askpass.sh"
                fd = os.open(askpass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(_ASKPASS_SCRIPT)
                env["GIT_ASKPASS"] = str(askpass_file)
                env["FC_GIT_USERNAME"] = username
                env["FC_GIT_PASSWORD"] = password
                proc = self._exec_git_cmd(
                    [*prefix, "-c", "credential.helper=", *args],
                    cwd=cwd,
                    env=env,
                )
        else:
            all_secrets = base_secrets
            proc = self._exec_git_cmd(
                [*prefix, *args],
                cwd=cwd,
                env=env,
            )

        if check and proc.returncode != 0:
            raw_detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            detail = _scrub_git_error(raw_detail, all_secrets)
            safe_args = _scrub_git_error(" ".join(args[:2]), all_secrets)
            raise WorkspaceError(f"Git repo sync failed ({safe_args}): {detail}")
        return proc

    @staticmethod
    def _setup_marker_path(ctx: WorkspaceContext) -> Path:
        return ctx.state_dir / SETUP_OK_MARKER

    def run_setup(
        self,
        ctx: WorkspaceContext,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Execute `ctx.config.setup_cmd` inside `ctx.target_repo` with isolated HOME & pgid."""
        setup_cmd = ctx.config.setup_cmd
        if not setup_cmd:
            return CommandExecutionResult(command="", exit_code=0, duration_ms=0)

        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        marker_path = self._setup_marker_path(ctx)
        marker_path.unlink(missing_ok=True)
        extra_env = {
            "FORGECRUISE_REPO_DIR": str(ctx.target_repo),
            "FORGECRUISE_STATE_DIR": str(ctx.state_dir),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        if ctx.project_id:
            extra_env["FORGECRUISE_PROJECT_ID"] = ctx.project_id

        with tempfile.TemporaryDirectory(prefix="fc-setup-home-") as isolated_home:
            env = build_sanitized_env(
                include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
                extra_env=extra_env,
                isolated_home=isolated_home,
            )
            if self._custom_runner_fn is not None:
                start = time.monotonic()
                try:
                    proc = self._custom_runner_fn(
                        ["/bin/sh", "-c", setup_cmd],
                        cwd=ctx.target_repo,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=self.setup_timeout_sec,
                        check=False,
                    )
                    elapsed_ms = int((time.monotonic() - start) * 1000)
                    result = CommandExecutionResult(
                        command=setup_cmd,
                        exit_code=proc.returncode,
                        stdout=proc.stdout,
                        stderr=proc.stderr,
                        duration_ms=elapsed_ms,
                    )
                except subprocess.TimeoutExpired as exc:
                    elapsed_ms = int((time.monotonic() - start) * 1000)
                    stdout = (
                        exc.stdout.decode("utf-8", errors="replace")
                        if isinstance(exc.stdout, bytes)
                        else (exc.stdout or "")
                    )
                    result = CommandExecutionResult(
                        command=setup_cmd,
                        exit_code=124,
                        stdout=stdout,
                        stderr=f"Project setup_cmd timed out after {self.setup_timeout_sec}s",
                        duration_ms=elapsed_ms,
                    )
            else:
                res = run_subprocess_bounded(
                    ["/bin/sh", "-c", setup_cmd],
                    cwd=ctx.target_repo,
                    env=env,
                    timeout_sec=self.setup_timeout_sec,
                    stop_event=stop_event,
                )
                if res.timed_out:
                    result = CommandExecutionResult(
                        command=setup_cmd,
                        exit_code=124,
                        stdout=res.stdout,
                        stderr=f"Project setup_cmd timed out after {self.setup_timeout_sec}s",
                        duration_ms=res.duration_ms,
                    )
                elif res.cancelled:
                    result = CommandExecutionResult(
                        command=setup_cmd,
                        exit_code=res.returncode,
                        stdout=res.stdout,
                        stderr="Project setup_cmd cancelled by stop signal",
                        duration_ms=res.duration_ms,
                    )
                else:
                    result = CommandExecutionResult(
                        command=setup_cmd,
                        exit_code=res.returncode,
                        stdout=res.stdout,
                        stderr=res.stderr,
                        duration_ms=res.duration_ms,
                    )

        if not result.succeeded:
            raise WorkspaceError(
                f"Project setup_cmd failed (exit={result.exit_code}): {result.combined_output}"
            )
        marker_path.write_text("ok\n", encoding="utf-8")
        return result

    def ensure_ready(
        self,
        ctx: WorkspaceContext,
        *,
        fetch: bool = True,
        run_setup: bool = False,
        run_setup_on_clone: bool = True,
    ) -> RepoSyncResult:
        """Ensure target repository exists locally (cloning/fetching if managed) and run setup."""
        if not ctx.is_managed_checkout:
            if not ctx.target_repo.is_dir():
                raise WorkspaceError(
                    f"Configured target repository directory does not exist: {ctx.target_repo}"
                )
            setup_res = self.run_setup(ctx) if (run_setup and ctx.config.setup_cmd) else None
            return RepoSyncResult(
                repo_path=ctx.target_repo,
                action="local",
                repo_url=ctx.config.repo_url,
                setup_executed=setup_res is not None,
                setup_result=setup_res,
            )

        repo_url = ctx.config.repo_url
        if not repo_url:
            raise WorkspaceError("Managed checkout requires `repo_url` to be configured.")
        effective_auth = self.host_auth if self.host_auth is not None else ctx.config.host_auth

        target_dir = ctx.target_repo
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        git_marker = target_dir / ".git"
        setup_marker = self._setup_marker_path(ctx)

        cloned_now = False
        with self.repo_locks.git_admin():
            if not git_marker.exists():
                if target_dir.exists() and any(target_dir.iterdir()):
                    raise WorkspaceError(
                        f"Managed repo path {target_dir} exists and is not a Git repository."
                    )
                setup_marker.unlink(missing_ok=True)
                self._run_git(
                    ["clone", "--", repo_url, str(target_dir)],
                    cwd=target_dir.parent,
                    repo_url=repo_url,
                    host_auth=effective_auth,
                    check=True,
                )
                cloned_now = True

        if cloned_now:
            setup_res = (
                self.run_setup(ctx)
                if (ctx.config.setup_cmd and (run_setup or run_setup_on_clone))
                else None
            )
            return RepoSyncResult(
                repo_path=target_dir,
                action="cloned",
                repo_url=repo_url,
                setup_executed=setup_res is not None,
                setup_result=setup_res,
            )

        # Read local origin URL without minting remote auth tokens
        origin_proc = self._run_git(
            ["remote", "get-url", "origin"],
            cwd=target_dir,
            repo_url=None,
            host_auth=None,
            authenticate=False,
            check=False,
        )
        if origin_proc.returncode == 0 and origin_proc.stdout.strip():
            existing_url = origin_proc.stdout.strip()
            if normalize_git_url(existing_url) != normalize_git_url(repo_url):
                raise WorkspaceError(
                    f"Managed repo at {target_dir} has origin "
                    f"{_scrub_git_error(existing_url, ())!r}, "
                    f"which does not match configured repo_url "
                    f"{_scrub_git_error(repo_url, ())!r}."
                )

        if fetch:
            with self.repo_locks.git_admin():
                self._run_git(
                    ["fetch", "--prune", "origin"],
                    cwd=target_dir,
                    repo_url=repo_url,
                    host_auth=effective_auth,
                    check=True,
                )

        needs_setup = bool(ctx.config.setup_cmd) and (
            run_setup or (run_setup_on_clone and not setup_marker.is_file())
        )
        setup_res = self.run_setup(ctx) if needs_setup else None
        return RepoSyncResult(
            repo_path=target_dir,
            action="fetched",
            repo_url=repo_url,
            setup_executed=setup_res is not None,
            setup_result=setup_res,
        )
