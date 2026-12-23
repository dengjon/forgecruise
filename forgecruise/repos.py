"""Managed Git repository checkout and language-agnostic project setup runner."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    HostAuthConfig,
    WorkspaceContext,
    WorkspaceMode,
    normalize_git_url,
)
from forgecruise.hosts.github import GitHubAppTokenProvider
from forgecruise.models import CommandExecutionResult
from forgecruise.workspace import GitRepoLocks, WorkspaceError, build_sanitized_env

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

_ASKPASS_SCRIPT = (
    "#!/bin/sh\n"
    'case "$1" in\n'
    "  *Username*|*username*) printf '%s\\n' \"${FC_GIT_USERNAME:-}\" ;;\n"
    "  *) printf '%s\\n' \"${FC_GIT_PASSWORD:-}\" ;;\n"
    "esac\n"
)

_URL_CREDS_RE = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)


def _scrub_git_error(text: str, secrets: tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        if not secret:
            continue
        cleaned = cleaned.replace(secret, "[REDACTED]")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted and quoted != secret:
            cleaned = cleaned.replace(quoted, "[REDACTED]")
    return _URL_CREDS_RE.sub("https://[REDACTED]@", cleaned)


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
        setup_timeout_sec: int = 600,
        runner_fn: SubprocessFn | None = None,
        env: Mapping[str, str] | None = None,
        repo_locks: GitRepoLocks | None = None,
    ) -> None:
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.token_provider = token_provider
        self.host_auth = host_auth
        self.setup_timeout_sec = setup_timeout_sec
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
            or host_auth.provider not in {"gitlab", "bitbucket"}
            or not self._is_http_url(repo_url)
        ):
            return None
        base_env = self._base_env()
        bot_token = host_auth.resolve_bot_token(base_env)
        if not bot_token:
            return None
        secrets: list[str] = [bot_token]
        if host_auth.provider == "gitlab":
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
        self, repo_url: str | None, host_auth: HostAuthConfig | None = None
    ) -> tuple[dict[str, str], list[str], tuple[str, ...]]:
        effective_auth = host_auth if host_auth is not None else self.host_auth
        prefix = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0"]
        env = dict(self._base_env())
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_B64, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_PATH, None)
        if effective_auth and effective_auth.human_token_env:
            env.pop(effective_auth.human_token_env, None)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"

        secrets: list[str] = []
        if self._use_bot_http_auth(repo_url, effective_auth) and self.token_provider is not None:
            gh_token = self.token_provider.get_token()
            env["GH_TOKEN"] = gh_token
            secrets.append(gh_token)
            prefix.extend(["-c", "credential.helper=!gh auth git-credential"])
        return env, prefix, tuple(secrets)

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        repo_url: str | None,
        host_auth: HostAuthConfig | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        effective_auth = host_auth if host_auth is not None else self.host_auth
        env, prefix, base_secrets = self._git_env_and_prefix(repo_url, effective_auth)
        askpass = (
            None
            if self._use_bot_http_auth(repo_url, effective_auth)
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
                proc = self._runner_fn(
                    [*prefix, "-c", "credential.helper=", *args],
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
        else:
            all_secrets = base_secrets
            proc = self._runner_fn(
                [*prefix, *args],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

        if check and proc.returncode != 0:
            raw_detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            detail = _scrub_git_error(raw_detail, all_secrets)
            raise WorkspaceError(f"Git repo sync failed ({' '.join(args[:2])}): {detail}")
        return proc

    def run_setup(self, ctx: WorkspaceContext) -> CommandExecutionResult:
        """Execute `ctx.config.setup_cmd` inside `ctx.target_repo` with sanitized env."""
        setup_cmd = ctx.config.setup_cmd
        if not setup_cmd:
            return CommandExecutionResult(command="", exit_code=0, duration_ms=0)

        ctx.state_dir.mkdir(parents=True, exist_ok=True)
        extra_env = {
            "FORGECRUISE_REPO_DIR": str(ctx.target_repo),
            "FORGECRUISE_STATE_DIR": str(ctx.state_dir),
        }
        if ctx.project_id:
            extra_env["FORGECRUISE_PROJECT_ID"] = ctx.project_id

        env = build_sanitized_env(
            include_engine_python=(ctx.mode == WorkspaceMode.SINGLE_REPO),
            extra_env=extra_env,
        )
        start = time.monotonic()
        try:
            proc = self._runner_fn(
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

        if not result.succeeded:
            raise WorkspaceError(
                f"Project setup_cmd failed (exit={result.exit_code}): {result.combined_output}"
            )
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

        if not git_marker.exists():
            if target_dir.exists() and any(target_dir.iterdir()):
                raise WorkspaceError(
                    f"Managed repo path {target_dir} exists and is not a Git repository."
                )
            self._run_git(
                ["clone", repo_url, str(target_dir)],
                cwd=target_dir.parent,
                repo_url=repo_url,
                host_auth=effective_auth,
                check=True,
            )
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

        # Verify origin URL matches configured repo_url when possible
        origin_proc = self._run_git(
            ["remote", "get-url", "origin"],
            cwd=target_dir,
            repo_url=repo_url,
            host_auth=effective_auth,
            check=False,
        )
        if origin_proc.returncode == 0 and origin_proc.stdout.strip():
            existing_url = origin_proc.stdout.strip()
            if normalize_git_url(existing_url) != normalize_git_url(repo_url):
                raise WorkspaceError(
                    f"Managed repo at {target_dir} has origin {existing_url!r}, "
                    f"which does not match configured repo_url {repo_url!r}."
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

        setup_res = self.run_setup(ctx) if (run_setup and ctx.config.setup_cmd) else None
        return RepoSyncResult(
            repo_path=target_dir,
            action="fetched",
            repo_url=repo_url,
            setup_executed=setup_res is not None,
            setup_result=setup_res,
        )
