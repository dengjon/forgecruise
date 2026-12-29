"""Sandbox-delegated target-Git remote/branch helpers under `git_admin()` with `-c gc.auto=0`."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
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
REMOTE_GIT_MAX_ATTEMPTS = 3
REMOTE_GIT_RETRY_BASE_DELAY_SEC = 0.5

WaitFn = Callable[[float, threading.Event | None], bool]

# Permanent failures ALWAYS override transient substrings (fail closed).
_PERMANENT_STANDALONE_TOKEN_RE = re.compile(
    r"(?<![0-9a-zA-Z_/-])"
    r"(?:401|403|404|unauthorized|forbidden|corrupt|corrupted|gh006|non-fast-forward)"
    r"(?![0-9a-zA-Z_/-])",
)
_PERMANENT_INDEX_LOCK_RE = re.compile(
    r"(?<![0-9a-zA-Z_-])index\.lock(?![0-9a-zA-Z_/-])",
)
_COMMAND_WRAPPER_PREFIX_RE = re.compile(
    r"^(?:Git operation failed|Target Git command failed) \([^)]*\): ",
)
_PERMANENT_GIT_ERROR_MARKERS: tuple[str, ...] = (
    # Auth / authorization
    "authentication failed",
    "permission denied",
    "permission to ",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "invalid username or password",
    "invalid username or token",
    "bad credentials",
    "access denied",
    "host key verification failed",
    "(publickey)",
    # Ref rejection / non-fast-forward / hooks / protected branches
    "[rejected]",
    "[remote rejected]",
    "fetch first",
    "stale info",
    "remote rejected",
    "pre-receive hook declined",
    "hook declined",
    "protected branch",
    "updates were rejected",
    "cannot lock ref",
    "exists; cannot create",
    "failed to update ref",
    "src refspec",
    "dst refspec",
    # Invalid ref / repository not found
    "repository not found",
    "does not appear to be a git repository",
    "couldn't find remote ref",
    "could not find remote ref",
    "not a valid object name",
    "invalid refspec",
    "bad revision",
    "ambiguous argument",
    "no such remote",
    # Local Git / control-plane errors
    "not a git repository",
    "unknown revision",
    "bad object",
    "unknown option",
    "usage: git",
    "bad config",
    "unable to create '",
    "git administration lock is busy",
    "worktree is not attached",
    "drifted from",
    "remote target changed",
)

_TRANSIENT_HTTP_5XX_RE = re.compile(
    r"(?:\b(?:http(?:/[0-9.]+)?|status(?:\s+code)?|returned(?:\s+error)?|error|curl)"
    r"\s*[:=]?\s*50[234]\b|"
    r"\b50[234]\s+(?:bad\s+gateway|service\s+unavailable|gateway\s+time-?out)\b)",
)
_TRANSIENT_GIT_ERROR_MARKERS: tuple[str, ...] = (
    "gnutls_handshake() failed",
    "gnutls_handshake",
    "the tls connection was non-properly terminated",
    "ssl_error_syscall",
    "openssl ssl_read",
    "openssl ssl_connect",
    "ssl connect error",
    "tls handshake timeout",
    "failed to connect",
    "could not resolve host",
    "temporary failure in name resolution",
    "connection reset by peer",
    "connection reset",
    "connection timed out",
    "operation timed out",
    "timed out",
    "unexpected disconnect",
    "early eof",
    "rpc failed; curl",
    "the remote end hung up unexpectedly",
    "proxy connect aborted",
    "failure when receiving data from the peer",
    "recv failure",
    "empty reply from server",
    "broken pipe",
    "network is unreachable",
    "connection closed by remote host",
)


def is_transient_git_transport_error(detail: str) -> bool:
    """Return True only for genuine transient remote Git transport errors.

    Permanent authentication, authorization, ref-rejection, repository-not-found,
    and local Git failures strictly override any transient substring in `detail`.
    """
    if not detail:
        return False
    lowered = detail.lower()
    if _PERMANENT_STANDALONE_TOKEN_RE.search(lowered):
        return False
    if _PERMANENT_INDEX_LOCK_RE.search(lowered):
        return False
    if any(marker in lowered for marker in _PERMANENT_GIT_ERROR_MARKERS):
        return False
    if _TRANSIENT_HTTP_5XX_RE.search(lowered):
        return True
    return any(marker in lowered for marker in _TRANSIENT_GIT_ERROR_MARKERS)


def _extract_git_error_detail(
    exc: BaseException,
    args: Sequence[str] | None = None,
) -> str:
    """Strip command-argv wrapper prefixes so branch slugs in argv cannot poison classification."""
    text = str(exc)
    if args:
        for prefix in (
            f"Git operation failed ({' '.join(args[:2])}): ",
            f"Target Git command failed ({' '.join(args[:3])}): ",
        ):
            if text.startswith(prefix):
                return text[len(prefix) :]
    return _COMMAND_WRAPPER_PREFIX_RE.sub("", text, count=1)


def _is_transient_git_exception(
    exc: BaseException,
    *,
    args: Sequence[str] | None = None,
) -> bool:
    if isinstance(exc, subprocess.TimeoutExpired):
        return True
    if isinstance(
        exc,
        (TimeoutError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError),
    ):
        return True
    return is_transient_git_transport_error(_extract_git_error_detail(exc, args=args))


def _default_interruptible_wait(
    delay_sec: float,
    stop_event: threading.Event | None = None,
) -> bool:
    """Wait for `delay_sec` unless interrupted by `stop_event`; return False if stopped."""
    if stop_event is not None and stop_event.is_set():
        return False
    if delay_sec <= 0:
        return True
    if stop_event is not None:
        return not stop_event.wait(delay_sec)
    time.sleep(delay_sec)
    return True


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
        remote_retry_max_attempts: int = REMOTE_GIT_MAX_ATTEMPTS,
        remote_retry_base_delay_sec: float = REMOTE_GIT_RETRY_BASE_DELAY_SEC,
        wait_fn: WaitFn | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.sandbox = sandbox
        self.host = host
        self.repo_locks = repo_locks
        self._git_bin = getattr(sandbox, "git_bin", None) or shutil.which("git") or "/usr/bin/git"
        self._remote_retry_max_attempts = max(1, int(remote_retry_max_attempts))
        self._remote_retry_base_delay_sec = max(0.0, float(remote_retry_base_delay_sec))
        self._wait_fn: WaitFn = wait_fn or _default_interruptible_wait

    def _wait_for_retry(
        self,
        attempt: int,
        *,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> bool:
        """Wait interruptibly outside `git_admin()`; return False if cancelled or out of budget."""
        if stop_event is not None and stop_event.is_set():
            return False
        delay = self._remote_retry_base_delay_sec * (2 ** max(0, attempt - 1))
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (delay > 0 and remaining <= delay):
                return False
        if delay <= 0:
            return True
        if not self._wait_fn(delay, stop_event):
            return False
        if stop_event is not None and stop_event.is_set():
            return False
        return not (deadline is not None and deadline - time.monotonic() <= 0)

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

        def _exec_once(budget_sec: float) -> tuple[int, str, bool, BaseException | None]:
            if stop_event is not None and stop_event.is_set():
                return 1, "", True, None
            if budget_sec <= 0:
                return 1, "", True, None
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
                except (GitHostError, WorkspaceError, subprocess.TimeoutExpired, OSError) as exc:
                    if aborted_flag or (stop_event is not None and stop_event.is_set()):
                        return 1, "", True, exc
                    return 1, str(exc), False, exc
                if aborted_flag or (stop_event is not None and stop_event.is_set()):
                    return 1, "", True, None
                detail = proc.stderr if proc.stderr else proc.stdout
                return proc.returncode, detail, False, None
            res = run_subprocess_bounded(
                cmd,
                cwd=self.repo_root,
                env=_git_subprocess_env({"LC_ALL": "C"}),
                timeout_sec=budget_sec,
                stop_event=stop_event,
            )
            return res.returncode, res.stderr, bool(res.cancelled or res.timed_out), None

        pruned_df_conflict = False
        for attempt in range(1, self._remote_retry_max_attempts + 1):
            remaining = deadline - time.monotonic()
            if (stop_event is not None and stop_event.is_set()) or remaining <= 0:
                raise WorkspaceError("Promotion fetch cancelled or timed out")

            with self.repo_locks.git_admin(blocking=False):
                returncode, stderr, aborted, exc = _exec_once(remaining)
                remaining_after = deadline - time.monotonic()
                if (
                    not pruned_df_conflict
                    and remaining_after > 0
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
                    pruned_df_conflict = True
                    returncode, stderr, aborted, exc = _exec_once(remaining_after)

            if aborted:
                raise WorkspaceError("Promotion fetch cancelled or timed out")
            if returncode == 0:
                return

            for branch in (source, target):
                missing = f"fatal: couldn't find remote ref refs/heads/{branch}"
                if missing in stderr.splitlines():
                    raise PromotionRefMissing(missing)

            is_transient = (
                _is_transient_git_exception(exc, args=fetch_args)
                if exc is not None
                else is_transient_git_transport_error(stderr)
            )
            if attempt < self._remote_retry_max_attempts and is_transient:
                if self._wait_for_retry(attempt, stop_event=stop_event, deadline=deadline):
                    continue
                if (stop_event is not None and stop_event.is_set()) or (
                    deadline - time.monotonic() <= 0
                ):
                    raise WorkspaceError("Promotion fetch cancelled or timed out") from exc

            detail = stderr.strip() or f"exit {returncode}"
            raise WorkspaceError(f"Promotion fetch failed: {detail}") from exc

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

    def ls_remote_branch_sha(
        self,
        branch_name: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> tuple[bool, str | None]:
        """Query `origin` for `refs/heads/<branch_name>` using authenticated host transport."""
        ref = f"refs/heads/{branch_name}"
        ls_args = ["ls-remote", "--refs", "origin", ref]
        for attempt in range(1, self._remote_retry_max_attempts + 1):
            if stop_event is not None and stop_event.is_set():
                return False, None
            try:
                proc = self._remote_git(ls_args, check=False)
            except (GitHostError, WorkspaceError, subprocess.TimeoutExpired, OSError) as exc:
                if (
                    attempt < self._remote_retry_max_attempts
                    and _is_transient_git_exception(exc, args=ls_args)
                    and self._wait_for_retry(attempt, stop_event=stop_event)
                ):
                    continue
                return False, None
            if proc.returncode == 0:
                matched_sha: str | None = None
                for line in proc.stdout.splitlines():
                    sha, sep, name = line.partition("\t")
                    if sep and name == ref:
                        if not sha or sha.strip() != sha:
                            return False, None
                        if matched_sha is not None and matched_sha != sha:
                            return False, None
                        matched_sha = sha
                return True, matched_sha
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            if (
                attempt < self._remote_retry_max_attempts
                and is_transient_git_transport_error(detail)
                and self._wait_for_retry(attempt, stop_event=stop_event)
            ):
                continue
            return False, None
        return False, None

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

    def _validate_candidate_local_state(
        self,
        worktree: Path,
        branch_name: str,
        ref: str,
        head_sha: str,
    ) -> None:
        branch = self.run_git(["symbolic-ref", "-q", "HEAD"], cwd=worktree)
        if branch.returncode or branch.stdout.strip() != ref:
            raise WorkspaceError(f"Worktree is not attached to {ref}")
        if (
            self.sandbox.get_head_sha(worktree) != head_sha
            or self.sandbox.resolve_local_branch_sha(branch_name) != head_sha
        ):
            raise WorkspaceError(f"Worktree HEAD or {ref} drifted from {head_sha}")

    @staticmethod
    def _build_candidate_push_args(
        ref: str,
        head_sha: str,
        *,
        force: bool,
        expected_remote_sha: str | None,
    ) -> list[str]:
        args = ["push"]
        # Without an early observation (e.g. manual handoff), allow fast-forward only.
        if force and expected_remote_sha is not None:
            args.append(f"--force-with-lease={ref}:{expected_remote_sha}")
        args.extend(["origin", f"{head_sha}:{ref}"])
        return args

    def _is_commit_ancestor(self, ancestor_sha: str, descendant_sha: str) -> bool:
        with self.repo_locks.git_admin():
            proc = self.run_git(
                ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha],
                check=False,
            )
            return proc.returncode == 0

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
        stop_event: threading.Event | None = None,
    ) -> GitHostAdapter:
        """Publish only the checked commit and return a host for PR metadata operations."""
        check_branch_arg(branch_name)
        ref = f"refs/heads/{branch_name}"
        base_host = self.host.delegate if isinstance(self.host, BitbucketAdapter) else self.host

        return_host: GitHostAdapter
        if isinstance(
            base_host,
            (GitHubCLIAdapter, GitLabAdapter, BitbucketServerAdapter, BitbucketCloudAdapter),
        ):
            is_remote_adapter = True
            if not push_only and not base_host.push_branch:
                with self.repo_locks.git_admin():
                    self._validate_candidate_local_state(worktree, branch_name, ref, head_sha)
                return base_host
            # Never toggle a shared adapter while another worker is publishing.
            copied_host = copy(base_host)
            copied_host.push_branch = False
            return_host = copied_host
        else:
            is_remote_adapter = False
            with self.repo_locks.git_admin():
                self._validate_candidate_local_state(worktree, branch_name, ref, head_sha)
                if (
                    not (push_only or (isinstance(base_host, LocalGitAdapter) and handoff))
                    or not self.has_origin()
                ):
                    return base_host
            return_host = base_host

        # Only pin `expected_remote_sha` when an explicit `--force-with-lease` is active.
        # When `force=False` (fast-forward only), callers may pass a non-matching or stale
        # `expected_remote_sha`; pin instead from the live pre-push `ls-remote` observation.
        use_explicit_lease = force and expected_remote_sha is not None
        has_pinned_expectation = use_explicit_lease
        pinned_remote_sha: str | None = expected_remote_sha or None if use_explicit_lease else None

        if is_remote_adapter and not force:
            if stop_event is not None and stop_event.is_set():
                raise WorkspaceError("Candidate publication cancelled")
            with self.repo_locks.git_admin():
                self._validate_candidate_local_state(worktree, branch_name, ref, head_sha)
            pre_ls_ok, pre_remote_sha = self.ls_remote_branch_sha(
                branch_name, stop_event=stop_event
            )
            if pre_ls_ok and pre_remote_sha == head_sha:
                return return_host
            if pre_ls_ok:
                has_pinned_expectation = True
                pinned_remote_sha = pre_remote_sha

        for attempt in range(1, self._remote_retry_max_attempts + 1):
            if stop_event is not None and stop_event.is_set():
                raise WorkspaceError("Candidate publication cancelled")

            push_exc: BaseException | None = None
            push_args: list[str] = []
            with self.repo_locks.git_admin():
                self._validate_candidate_local_state(worktree, branch_name, ref, head_sha)
                if not is_remote_adapter and not self.has_origin():
                    return return_host
                push_args = self._build_candidate_push_args(
                    ref,
                    head_sha,
                    force=force,
                    expected_remote_sha=expected_remote_sha,
                )
                try:
                    self._remote_git(push_args, check=True)
                except (GitHostError, WorkspaceError, subprocess.TimeoutExpired, OSError) as exc:
                    push_exc = exc

            if push_exc is None:
                return return_host

            if not _is_transient_git_exception(push_exc, args=push_args):
                raise push_exc

            # Ambiguous transient push failure: ALWAYS reconcile exact remote ref outside
            # `git_admin()`, including on the final attempt.
            ls_ok, remote_sha = self.ls_remote_branch_sha(branch_name, stop_event=stop_event)
            if ls_ok and remote_sha == head_sha:
                return return_host

            if not ls_ok:
                if stop_event is not None and stop_event.is_set():
                    raise WorkspaceError(
                        f"Candidate publication cancelled after transient push failure: {push_exc}"
                    ) from push_exc
                raise WorkspaceError(
                    f"Unable to reconcile {ref} via ls-remote after transient push failure "
                    f"(refusing replay): {push_exc}"
                ) from push_exc

            if has_pinned_expectation and remote_sha != pinned_remote_sha:
                raise WorkspaceError(
                    f"Remote tip for {ref} changed unexpectedly "
                    f"(expected {pinned_remote_sha or '<absent>'}, observed "
                    f"{remote_sha or '<absent>'}) after transient push failure "
                    f"(refusing replay): {push_exc}"
                ) from push_exc

            if not use_explicit_lease:
                if remote_sha is not None and not self._is_commit_ancestor(remote_sha, head_sha):
                    raise WorkspaceError(
                        f"Remote tip {remote_sha} for {ref} is not an ancestor of {head_sha} "
                        f"after transient push failure (refusing replay): {push_exc}"
                    ) from push_exc
                if not has_pinned_expectation:
                    has_pinned_expectation = True
                    pinned_remote_sha = remote_sha

            if attempt >= self._remote_retry_max_attempts:
                raise push_exc

            if not self._wait_for_retry(attempt, stop_event=stop_event):
                raise WorkspaceError(
                    f"Candidate publication cancelled during retry backoff: {push_exc}"
                ) from push_exc

        return return_host

    def _fetch_once(self, args: list[str]) -> None:
        try:
            self._remote_git(["fetch", *args], check=True)
        except GitHostError as exc:
            raise WorkspaceError(str(exc)) from exc

    def _fetch(
        self,
        args: list[str],
        *,
        stop_event: threading.Event | None = None,
    ) -> None:
        full_args = ["fetch", *args]
        for attempt in range(1, self._remote_retry_max_attempts + 1):
            if stop_event is not None and stop_event.is_set():
                raise WorkspaceError("Remote fetch cancelled")
            fetch_exc: BaseException | None = None
            with self.repo_locks.git_admin():
                try:
                    self._fetch_once(args)
                except (WorkspaceError, subprocess.TimeoutExpired, OSError) as exc:
                    fetch_exc = exc
            if fetch_exc is None:
                return
            if attempt < self._remote_retry_max_attempts and _is_transient_git_exception(
                fetch_exc, args=full_args
            ):
                if not self._wait_for_retry(attempt, stop_event=stop_event):
                    raise WorkspaceError(f"Remote fetch cancelled: {fetch_exc}") from fetch_exc
                continue
            if isinstance(fetch_exc, WorkspaceError):
                raise fetch_exc
            raise WorkspaceError(f"Remote fetch failed: {fetch_exc}") from fetch_exc

    def fetch_origin(self, *, stop_event: threading.Event | None = None) -> None:
        if not self.has_origin():
            return
        self._fetch(["origin", "--prune"], stop_event=stop_event)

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

    def verify_remote_target(
        self,
        target_branch: str,
        expected: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> None:
        """Re-fetch the exact target after a trial, without local-ref fallback."""
        if not self.has_origin():
            return
        ref = f"refs/remotes/origin/{target_branch}"
        fetch_args = ["origin", f"+refs/heads/{target_branch}:{ref}"]
        full_fetch_args = ["fetch", *fetch_args]
        for attempt in range(1, self._remote_retry_max_attempts + 1):
            if stop_event is not None and stop_event.is_set():
                raise WorkspaceError("Remote target verification cancelled")
            fetch_exc: BaseException | None = None
            with self.repo_locks.git_admin():
                try:
                    self._fetch_once(fetch_args)
                except (WorkspaceError, subprocess.TimeoutExpired, OSError) as exc:
                    fetch_exc = exc
                if fetch_exc is None:
                    if (
                        self.run_git(["rev-parse", "--verify", ref], check=True).stdout.strip()
                        != expected
                    ):
                        raise WorkspaceError("Remote target changed during merge verification")
                    return
            assert fetch_exc is not None
            if attempt < self._remote_retry_max_attempts and _is_transient_git_exception(
                fetch_exc, args=full_fetch_args
            ):
                if not self._wait_for_retry(attempt, stop_event=stop_event):
                    raise WorkspaceError(
                        f"Remote target verification cancelled: {fetch_exc}"
                    ) from fetch_exc
                continue
            if isinstance(fetch_exc, WorkspaceError):
                raise fetch_exc
            raise WorkspaceError(f"Remote target verification failed: {fetch_exc}") from fetch_exc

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
