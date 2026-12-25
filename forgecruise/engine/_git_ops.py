"""Sandbox-delegated target-Git remote/branch helpers under `git_admin()` with `-c gc.auto=0`."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from forgecruise.handoff import _git_subprocess_env
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import PullRequestInfo
from forgecruise.ports import GitHostAdapter, WorkspaceSandbox
from forgecruise.workspace import GitRepoLocks, WorkspaceError

_FULL_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class TargetGitOps:
    """Target-repo Git operations routed through `WorkspaceSandbox` + `GitRepoLocks`."""

    def __init__(
        self,
        *,
        repo_root: Path,
        sandbox: WorkspaceSandbox,
        host: GitHostAdapter,
        repo_locks: GitRepoLocks,
    ) -> None:
        self.repo_root = repo_root
        self.sandbox = sandbox
        self.host = host
        self.repo_locks = repo_locks
        self._git_bin = getattr(sandbox, "git_bin", None) or shutil.which("git") or "/usr/bin/git"

    def run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = False,
        allow_network: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        is_remote = allow_network or (
            bool(args) and args[0] in {"fetch", "push", "pull", "ls-remote"}
        )
        sandbox_git = getattr(self.sandbox, "_run_git", None)
        if not is_remote and callable(sandbox_git):
            return sandbox_git(args, cwd=cwd or self.repo_root, check=check)  # type: ignore[no-any-return]
        cmd = [
            self._git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "gc.auto=0",
            "-c",
            "protocol.ext.allow=never",
            *args,
        ]
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.repo_root,
            env=_git_subprocess_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(f"Target Git command failed ({' '.join(args[:3])}): {detail}")
        return proc

    def has_origin(self) -> bool:
        proc = self.run_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def fetch_origin(self) -> None:
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            self.run_git(["fetch", "origin", "--prune"], check=True, allow_network=True)

    def sync_local_target_branch_from_origin(self, target_branch: str) -> None:
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            remote_ref = f"refs/remotes/origin/{target_branch}"
            r_proc = self.run_git(["rev-parse", "--verify", remote_ref], check=False)
            if r_proc.returncode != 0 or not r_proc.stdout.strip():
                return
            remote_sha = r_proc.stdout.strip()
            local_ref = f"refs/heads/{target_branch}"
            l_proc = self.run_git(["rev-parse", "--verify", local_ref], check=False)
            if l_proc.returncode == 0 and l_proc.stdout.strip() == remote_sha:
                return
            head_proc = self.run_git(["symbolic-ref", "--short", "HEAD"], check=False)
            checked_out = head_proc.stdout.strip() if head_proc.returncode == 0 else None
            if checked_out == target_branch:
                st = self.run_git(["status", "--porcelain", "--untracked-files=no"], check=False)
                if st.returncode == 0 and not st.stdout.strip():
                    self.run_git(["merge", "--ff-only", remote_ref], check=True)
                if (
                    self.run_git(["rev-parse", "--verify", local_ref], check=True).stdout.strip()
                    != remote_sha
                ):
                    raise WorkspaceError(f"Cannot synchronize checked out target {target_branch}")
            else:
                checked = self.run_git(["worktree", "list", "--porcelain"], check=True)
                if f"branch {local_ref}" in checked.stdout.splitlines():
                    raise WorkspaceError(f"Target {target_branch} is checked out elsewhere")
                previous = l_proc.stdout.strip() if l_proc.returncode == 0 else ""
                if (
                    previous
                    and self.run_git(
                        ["merge-base", "--is-ancestor", previous, remote_sha]
                    ).returncode
                ):
                    raise WorkspaceError(
                        f"Refusing non-fast-forward target update: {target_branch}"
                    )
                self.run_git(["update-ref", local_ref, remote_sha, previous], check=True)

    @staticmethod
    def _validate_pinned_lease_args(branch_name: str, expected_remote_sha: str) -> str:
        if (
            not branch_name
            or branch_name.startswith("-")
            or ":" in branch_name
            or any(ch.isspace() for ch in branch_name)
        ):
            raise WorkspaceError(f"Invalid branch name for pinned push: {branch_name!r}")
        cleaned_expected = expected_remote_sha.strip()
        if not _FULL_HEX_SHA_RE.fullmatch(cleaned_expected):
            raise WorkspaceError(
                "Invalid expected_remote_sha for pinned force-with-lease push: "
                f"{expected_remote_sha!r}"
            )
        return cleaned_expected

    def push_branch_to_origin(
        self,
        cwd: Path,
        branch_name: str,
        *,
        force: bool = False,
        expected_remote_sha: str | None = None,
    ) -> None:
        if not self.has_origin():
            return
        args = ["push"]
        if expected_remote_sha is not None:
            cleaned_expected = self._validate_pinned_lease_args(branch_name, expected_remote_sha)
            args.append(f"--force-with-lease=refs/heads/{branch_name}:{cleaned_expected}")
        elif force:
            args.append("--force-with-lease")
        args.extend(["origin", f"refs/heads/{branch_name}:refs/heads/{branch_name}"])
        with self.repo_locks.git_admin():
            self.run_git(args, cwd=cwd, check=True, allow_network=True)

    def push_branch_with_pinned_lease(
        self,
        cwd: Path,
        branch_name: str,
        *,
        expected_remote_sha: str,
    ) -> None:
        """Push `branch_name` once with `--force-with-lease=refs/heads/<branch>:<sha>`."""
        cleaned_expected = self._validate_pinned_lease_args(branch_name, expected_remote_sha)
        if isinstance(self.host, LocalGitAdapter):
            self.push_branch_to_origin(cwd, branch_name, expected_remote_sha=cleaned_expected)
            return
        adapter = getattr(self.host, "_delegate", self.host)
        if not getattr(adapter, "push_branch", True):
            return
        host_run_git = getattr(adapter, "_run_git", None) or getattr(adapter, "_exec_git", None)
        if callable(host_run_git):
            args = [
                "push",
                f"--force-with-lease=refs/heads/{branch_name}:{cleaned_expected}",
                "origin",
                f"refs/heads/{branch_name}:refs/heads/{branch_name}",
            ]
            with self.repo_locks.git_admin():
                host_run_git(args, check=True)
            return
        self.push_branch_to_origin(cwd, branch_name, expected_remote_sha=cleaned_expected)

    def verify_remote_target(self, target_branch: str, expected: str) -> None:
        """Re-fetch the exact target after a trial, without local-ref fallback."""
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            ref = f"refs/remotes/origin/{target_branch}"
            self.run_git(
                ["fetch", "origin", f"+refs/heads/{target_branch}:{ref}"],
                check=True,
                allow_network=True,
            )
            if self.run_git(["rev-parse", "--verify", ref], check=True).stdout.strip() != expected:
                raise WorkspaceError("Remote target changed during merge verification")

    def resolve_target_branch_sha(self, target_branch: str) -> str:
        """Resolve authoritative target SHA (invoking sandbox hook; local-first for LocalGit)."""
        sandbox_sha = self.sandbox.resolve_branch_sha(target_branch)
        if isinstance(self.host, LocalGitAdapter):
            proc = self.run_git(
                ["rev-parse", "--verify", f"refs/heads/{target_branch}"], check=False
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        return sandbox_sha

    def resolve_live_pr_head_sha(self, branch_name: str, pr: PullRequestInfo) -> str | None:
        live_sha = pr.head_sha.strip() if pr.head_sha else ""
        if isinstance(self.host, LocalGitAdapter):
            r_proc = self.run_git(
                ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"], check=False
            )
            l_proc = self.run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"], check=False
            )
            r_sha = r_proc.stdout.strip() if r_proc.returncode == 0 else ""
            l_sha = l_proc.stdout.strip() if l_proc.returncode == 0 else ""
            if r_sha and l_sha and r_sha != l_sha:
                anc = self.run_git(["merge-base", "--is-ancestor", r_sha, l_sha], check=False)
                return l_sha if anc.returncode == 0 else r_sha
            if r_sha:
                return r_sha
            if l_sha:
                return l_sha
        return live_sha or None
