"""Sandbox-delegated target-Git remote/branch helpers under `git_admin()` with `-c gc.auto=0`."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from copy import copy
from pathlib import Path

from forgecruise.handoff import _git_subprocess_env
from forgecruise.hosts import BitbucketAdapter, GitHostError, GitHubCLIAdapter, GitLabAdapter
from forgecruise.hosts._common import check_branch_arg
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter
from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import PullRequestInfo
from forgecruise.ports import GitHostAdapter, WorkspaceSandbox
from forgecruise.workspace import GitRepoLocks, WorkspaceError, run_subprocess_bounded

PROMOTION_FETCH_TIMEOUT_SEC = 5.0


class PromotionRefMissing(WorkspaceError):
    """Origin definitively reported a missing source or target."""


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
        cmd = self._remote_command(args)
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

    def _remote_command(self, args: list[str]) -> list[str]:
        return [
            self._git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "gc.auto=0",
            "-c",
            "protocol.ext.allow=never",
            *args,
        ]

    def _prune_conflicting_origin_tracking_refs(self, branches: tuple[str, ...]) -> bool:
        """Delete stale local `refs/remotes/origin/*` refs causing D/F namespace conflicts."""
        proc = self.run_git(
            ["for-each-ref", "--format=%(refname)", "refs/remotes/origin/"],
            check=False,
        )
        if proc.returncode != 0:
            return False
        existing = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        targets = [f"refs/remotes/origin/{b}" for b in branches]
        removed = False
        for ref in existing:
            if any(
                (ref != target and (ref.startswith(f"{target}/") or target.startswith(f"{ref}/")))
                for target in targets
            ):
                del_proc = self.run_git(["update-ref", "-d", ref], check=False)
                if del_proc.returncode == 0:
                    removed = True
        return removed

    def fetch_promotion_refs(
        self,
        source: str,
        target: str,
        *,
        stop_event: threading.Event | None,
        timeout_sec: float = PROMOTION_FETCH_TIMEOUT_SEC,
    ) -> None:
        """Refresh exactly the promotion pair without applying origin's configured refmap."""
        if not self.has_origin():
            return
        refs = []
        for branch in dict.fromkeys((source, target)):
            check_branch_arg(branch)
            refs.append(f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        fetch_args = [
            "fetch",
            "--atomic",
            "--no-prune",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--refmap=",
            "origin",
            *refs,
        ]
        host = self.host.delegate if isinstance(self.host, BitbucketAdapter) else self.host
        use_adapter_transport = not isinstance(host, LocalGitAdapter) and callable(
            getattr(host, "_exec_git", None) or getattr(host, "_run_git", None)
        )
        cmd = self._remote_command(fetch_args)
        deadline = time.monotonic() + timeout_sec

        def _exec_once(budget_sec: float) -> tuple[int, str, bool]:
            if stop_event is not None and stop_event.is_set():
                return 1, "", True
            if use_adapter_transport:
                aborted_flag = False
                bounded_host = copy(host)
                orig_runner = getattr(bounded_host, "_runner_fn", None)

                def _bounded_runner(
                    run_cmd: list[str],
                    *,
                    cwd: Path | None = None,
                    env: dict[str, str] | None = None,
                    capture_output: bool = True,
                    text: bool = True,
                    timeout: float | None = None,
                    check: bool = False,
                ) -> subprocess.CompletedProcess[str]:
                    nonlocal aborted_flag
                    _ = (capture_output, text, check)
                    remaining = min(budget_sec, deadline - time.monotonic())
                    eff_timeout = min(timeout, remaining) if timeout is not None else remaining
                    if eff_timeout <= 0:
                        aborted_flag = True
                        raise subprocess.TimeoutExpired(run_cmd, budget_sec)
                    res = run_subprocess_bounded(
                        run_cmd,
                        cwd=cwd or self.repo_root,
                        env=env,
                        timeout_sec=max(0.05, eff_timeout),
                        stop_event=stop_event,
                    )
                    if res.cancelled or res.timed_out:
                        aborted_flag = True
                        raise subprocess.TimeoutExpired(run_cmd, eff_timeout)
                    return subprocess.CompletedProcess(
                        run_cmd, res.returncode, res.stdout, res.stderr
                    )

                if (orig_runner is None or orig_runner is subprocess.run) and hasattr(
                    bounded_host, "_runner_fn"
                ):
                    bounded_host._runner_fn = _bounded_runner
                transport = getattr(bounded_host, "_exec_git", None) or getattr(
                    bounded_host, "_run_git", None
                )
                assert callable(transport)
                try:
                    proc = transport(fetch_args, check=False)
                except (GitHostError, WorkspaceError, OSError) as exc:
                    if aborted_flag or (stop_event is not None and stop_event.is_set()):
                        return 1, "", True
                    raise WorkspaceError(f"Promotion fetch failed: {exc}") from exc
                if aborted_flag or (stop_event is not None and stop_event.is_set()):
                    return 1, "", True
                return proc.returncode, proc.stderr, False
            res = run_subprocess_bounded(
                cmd,
                cwd=self.repo_root,
                env=_git_subprocess_env({"LC_ALL": "C"}),
                timeout_sec=budget_sec,
                stop_event=stop_event,
            )
            return res.returncode, res.stderr, bool(res.cancelled or res.timed_out)

        with self.repo_locks.git_admin(blocking=False):
            returncode, stderr, aborted = _exec_once(timeout_sec)
            remaining = deadline - time.monotonic()
            if (
                remaining > 0
                and not aborted
                and returncode != 0
                and any(
                    marker in stderr
                    for marker in (
                        "cannot lock ref",
                        "exists; cannot create",
                        "some local refs could not be updated",
                    )
                )
                and self._prune_conflicting_origin_tracking_refs((source, target))
            ):
                returncode, stderr, aborted = _exec_once(remaining)
        if aborted:
            raise WorkspaceError("Promotion fetch cancelled or timed out")
        if returncode:
            for branch in (source, target):
                missing = f"fatal: couldn't find remote ref refs/heads/{branch}"
                if missing in stderr.splitlines():
                    raise PromotionRefMissing(missing)
            raise WorkspaceError(f"Promotion fetch failed: {stderr.strip()}")

    def has_origin(self) -> bool:
        proc = self.run_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _remote_git(self, args: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
        """Use the same credentials as the adapter's push, including Bitbucket's facade."""
        host = self.host.delegate if isinstance(self.host, BitbucketAdapter) else self.host
        if not isinstance(host, LocalGitAdapter):
            transport = getattr(host, "_exec_git", None) or getattr(host, "_run_git", None)
            if callable(transport):
                return transport(args, check=check)  # type: ignore[no-any-return]
        return self.run_git(args, check=check, allow_network=True)

    def ls_remote_branch_sha(self, branch_name: str) -> tuple[bool, str | None]:
        """Query `origin` for `refs/heads/<branch_name>` using authenticated host transport."""
        ref = f"refs/heads/{branch_name}"
        try:
            proc = self._remote_git(["ls-remote", "--refs", "origin", ref], check=False)
        except (GitHostError, WorkspaceError, OSError):
            return False, None
        if proc.returncode != 0:
            return False, None
        for line in proc.stdout.splitlines():
            sha, _, name = line.partition("\t")
            if name == ref:
                return True, sha
        return True, None

    def publication_baseline(self, branch_name: str) -> str:
        """Pin origin's last observed tip before coding. Empty means create only."""
        check_branch_arg(branch_name)
        proc = self.run_git(
            ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch_name}"]
        )
        if proc.returncode == 1:
            return ""
        if proc.returncode or not proc.stdout.strip():
            raise WorkspaceError(f"Cannot pin origin/{branch_name}: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def publish_candidate(
        self,
        worktree: Path,
        branch_name: str,
        head_sha: str,
        *,
        force: bool,
        handoff: bool,
        push_only: bool = False,
        expected_remote_sha: str | None = None,
    ) -> GitHostAdapter:
        """Publish only the checked commit and return a host for PR metadata operations."""
        check_branch_arg(branch_name)
        ref = f"refs/heads/{branch_name}"
        host = self.host.delegate if isinstance(self.host, BitbucketAdapter) else self.host
        with self.repo_locks.git_admin():
            branch = self.run_git(["symbolic-ref", "-q", "HEAD"], cwd=worktree)
            if branch.returncode or branch.stdout.strip() != ref:
                raise WorkspaceError(f"Worktree is not attached to {ref}")
            if (
                self.sandbox.get_head_sha(worktree) != head_sha
                or self.sandbox.resolve_local_branch_sha(branch_name) != head_sha
            ):
                raise WorkspaceError(f"Worktree HEAD or {ref} drifted from {head_sha}")

            if isinstance(
                host,
                (GitHubCLIAdapter, GitLabAdapter, BitbucketServerAdapter, BitbucketCloudAdapter),
            ):
                if not push_only and not host.push_branch:
                    return host
                # Never toggle a shared adapter while another worker is publishing.
                host = copy(host)
                host.push_branch = False
                if not force and self.ls_remote_branch_sha(branch_name) == (True, head_sha):
                    return host
            elif (
                not (push_only or (isinstance(host, LocalGitAdapter) and handoff))
                or not self.has_origin()
            ):
                return host

            args = ["push"]
            # Without an early observation (e.g. manual handoff), allow fast-forward only.
            if force and expected_remote_sha is not None:
                args.append(f"--force-with-lease={ref}:{expected_remote_sha}")
            args.extend(["origin", f"{head_sha}:{ref}"])
            self._remote_git(args, check=True)
        return host

    def _fetch(self, args: list[str]) -> None:
        try:
            self._remote_git(["fetch", *args], check=True)
        except GitHostError as exc:
            raise WorkspaceError(str(exc)) from exc

    def fetch_origin(self) -> None:
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            self._fetch(["origin", "--prune"])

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

    def push_branch_to_origin(self, cwd: Path, branch_name: str, *, force: bool = False) -> None:
        if not self.has_origin():
            return
        args = ["push"]
        if force:
            raise WorkspaceError("Target branches require fast-forward publication")
        args.extend(["origin", f"refs/heads/{branch_name}:refs/heads/{branch_name}"])
        with self.repo_locks.git_admin():
            self.run_git(args, cwd=cwd, check=True, allow_network=True)

    def verify_remote_target(self, target_branch: str, expected: str) -> None:
        """Re-fetch the exact target after a trial, without local-ref fallback."""
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            ref = f"refs/remotes/origin/{target_branch}"
            self._fetch(["origin", f"+refs/heads/{target_branch}:{ref}"])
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
