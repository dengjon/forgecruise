"""Sandbox-delegated target-Git remote/branch helpers under `git_admin()` with `-c gc.auto=0`."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from concurrent.futures import Future
from copy import copy
from pathlib import Path

from forgecruise.handoff import _git_subprocess_env
from forgecruise.hosts import BitbucketAdapter, GitHostError, GitHubCLIAdapter, GitLabAdapter
from forgecruise.hosts._common import SubprocessFn, check_branch_arg
from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter
from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import PullRequestInfo
from forgecruise.ports import GitHostAdapter, WorkspaceSandbox
from forgecruise.workspace import GitRepoLocks, WorkspaceError, run_subprocess_bounded

PROMOTION_FETCH_TIMEOUT_SEC = 5.0


class PromotionRefMissing(WorkspaceError):
    """Origin definitively reported a missing source or target."""


class PromotionAuthError(WorkspaceError):
    """The configured adapter could not authenticate a promotion refresh."""


def _credential_rejected(exc: GitHostError) -> bool:
    # The App provider exposes only GitHostError. Match its local key errors
    # and explicit denials, never arbitrary text inside an HTTP error body.
    message = str(exc)
    if message.startswith("GitHub App token request failed (HTTP 403)"):
        return "rate limit" not in message.lower()
    return message.startswith(
        (
            "GitHub App token request failed (HTTP 401)",
            "GitHub App token request failed (HTTP 404)",
            "GitHub App private key",
            "Invalid GitHub App private key",
            "Decoded GitHub App private key",
            "Decoded base64 material is not a valid PEM private key",
            "Failed to sign GitHub App JWT",
        )
    )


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
        self._promotion_transport: threading.Thread | None = None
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
        for branch in (source, target):
            check_branch_arg(branch)
            refs.append(f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        args = [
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
        deadline = time.monotonic() + timeout_sec

        def bounded(
            cmd: list[str], *, cwd: Path, env: Mapping[str, str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkspaceError("Promotion fetch timed out")
            result = run_subprocess_bounded(
                cmd,
                cwd=cwd,
                env={**env, "LC_ALL": "C"},
                timeout_sec=remaining,
                stop_event=stop_event,
            )
            if result.cancelled or result.timed_out:
                raise WorkspaceError("Promotion fetch cancelled or timed out")
            return subprocess.CompletedProcess(cmd, result.returncode, result.stdout, result.stderr)

        with self.repo_locks.git_admin(blocking=False):
            for attempt in range(2):
                try:
                    result = self._promotion_fetch(args, bounded, deadline, stop_event)
                except GitHostError as exc:
                    if not _credential_rejected(exc):
                        raise WorkspaceError("Promotion refresh temporarily unavailable") from exc
                    raise PromotionAuthError(
                        "Promotion fetch failed. Check the Git host adapter credentials."
                    ) from exc
                if not result.returncode:
                    return
                for branch in (source, target):
                    missing = f"fatal: couldn't find remote ref refs/heads/{branch}"
                    if missing in result.stderr.splitlines():
                        raise PromotionRefMissing(missing)
                # Never persist raw Git diagnostics containing credentials or remote URLs.
                if any(
                    marker in result.stderr.lower()
                    for marker in (
                        "authentication failed",
                        "could not read username",
                        "permission denied (publickey",
                        "returned error: 401",
                        "returned error: 403",
                        "access denied",
                        "repository not found",
                    )
                ):
                    raise PromotionAuthError(
                        "Promotion fetch denied. Check origin and the Git host adapter credentials."
                    )
                if not (
                    attempt == 0
                    and time.monotonic() < deadline
                    and any(
                        marker in result.stderr
                        for marker in (
                            "cannot lock ref",
                            "exists; cannot create",
                            "some local refs could not be updated",
                        )
                    )
                    and self._prune_conflicting_origin_tracking_refs((source, target))
                ):
                    raise WorkspaceError(f"Promotion fetch failed (exit {result.returncode})")

    def _promotion_fetch(
        self,
        args: list[str],
        runner: SubprocessFn,
        deadline: float,
        stop_event: threading.Event | None,
    ) -> subprocess.CompletedProcess[str]:
        """Bound GitHub App token minting as well as the Git process, under git_admin."""
        if not isinstance(self.host, GitHubCLIAdapter) or self.host.token_provider is None:
            return self._remote_git(args, check=False, runner=runner)

        # The provider may block in HTTP or on its cache lock. Allow at most one
        # outstanding request, and never start Git after the caller has left.
        if self._promotion_transport is not None and self._promotion_transport.is_alive():
            raise WorkspaceError("Promotion authentication still in progress")
        result: Future[subprocess.CompletedProcess[str]] = Future()

        def start_git(*argv: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            if not result.set_running_or_notify_cancel():
                raise WorkspaceError("Promotion fetch cancelled")
            return runner(*argv, **kwargs)

        def fetch() -> None:
            try:
                proc = self._remote_git(args, check=False, runner=start_git)
            except Exception as exc:
                if not result.cancelled() and (
                    result.running() or result.set_running_or_notify_cancel()
                ):
                    result.set_exception(exc)
            else:
                result.set_result(proc)

        worker = self._promotion_transport = threading.Thread(target=fetch, daemon=True)
        worker.start()
        while worker.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (stop_event is not None and stop_event.is_set()):
                if result.cancel():
                    raise WorkspaceError("Promotion fetch cancelled or timed out")
                # Git started first. Keep the lock until process-group cleanup finishes.
                worker.join()
                break
            worker.join(timeout=min(remaining, 0.05))
        return result.result()

    def has_origin(self) -> bool:
        proc = self.run_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _remote_git(
        self, args: list[str], *, check: bool, runner: SubprocessFn | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Use the same credentials as the adapter's push, including Bitbucket's facade."""
        host = self.host.delegate if isinstance(self.host, BitbucketAdapter) else self.host
        if runner is not None:
            if not isinstance(
                host,
                (GitHubCLIAdapter, GitLabAdapter, BitbucketServerAdapter, BitbucketCloudAdapter),
            ):
                return runner(
                    self._remote_command(args), cwd=self.repo_root, env=_git_subprocess_env()
                )
            # Keep adapter credential helpers and askpass lifetime, replacing only
            # process execution on a private copy so concurrent pushes are unaffected.
            host = copy(host)
            host._runner_fn = runner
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

    def fetch_origin(self) -> None:
        if not self.has_origin():
            return
        with self.repo_locks.git_admin():
            try:
                self._remote_git(["fetch", "origin", "--prune"], check=True)
            except GitHostError as exc:
                raise WorkspaceError(str(exc)) from exc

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
            try:
                self._remote_git(
                    ["fetch", "origin", f"+refs/heads/{target_branch}:{ref}"], check=True
                )
            except GitHostError as exc:
                raise WorkspaceError(str(exc)) from exc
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
