"""Managed Git repository checkout and language-agnostic project setup runner."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    ENV_GITHUB_APP_PRIVATE_KEY_PATH,
    WorkspaceContext,
    WorkspaceMode,
    normalize_git_url,
)
from forgecruise.hosts.github import GitHubAppTokenProvider
from forgecruise.models import CommandExecutionResult
from forgecruise.workspace import WorkspaceError, build_sanitized_env

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]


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
        setup_timeout_sec: int = 600,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.token_provider = token_provider
        self.setup_timeout_sec = setup_timeout_sec
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run

    def _use_bot_http_auth(self, repo_url: str | None) -> bool:
        if self.token_provider is None or not repo_url:
            return False
        lowered = repo_url.strip().lower()
        return lowered.startswith("https://") or lowered.startswith("http://")

    def _git_env_and_prefix(self, repo_url: str | None) -> tuple[dict[str, str], list[str]]:
        prefix = [self.git_bin, "-c", "core.hooksPath=/dev/null"]
        env = dict(os.environ)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_B64, None)
        env.pop(ENV_GITHUB_APP_PRIVATE_KEY_PATH, None)
        env["GIT_TERMINAL_PROMPT"] = "0"

        if self._use_bot_http_auth(repo_url) and self.token_provider is not None:
            env["GH_TOKEN"] = self.token_provider.get_token()
            prefix.extend(["-c", "credential.helper=!gh auth git-credential"])
        return env, prefix

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        repo_url: str | None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        env, prefix = self._git_env_and_prefix(repo_url)
        proc = self._runner_fn(
            [*prefix, *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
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
            self._run_git(
                ["fetch", "--prune", "origin"],
                cwd=target_dir,
                repo_url=repo_url,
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
