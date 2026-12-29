"""Deterministic unit tests for FIX-039 bounded transient remote Git retry & reconciliation."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import GitHubAppConfig, HostAuthConfig
from forgecruise.engine._git_ops import (
    PromotionRefMissing,
    TargetGitOps,
    _default_interruptible_wait,
    is_transient_git_transport_error,
)
from forgecruise.hosts import GitHostError, GitHubCLIAdapter, GitLabAdapter
from forgecruise.workspace import GitRepoLocks, GitWorktreeSandbox, WorkspaceError

_GIT_BASE = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null"]


def test_retry_module_imports_without_tests_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pytest console script in CI has only the application package installed."""
    monkeypatch.setitem(sys.modules, "tests", None)
    monkeypatch.delitem(sys.modules, "tests.conftest", raising=False)
    runpy.run_path(__file__)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        [*_GIT_BASE, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def _assert_git_admin_unlocked_from_other_thread(repo_locks: GitRepoLocks) -> None:
    """Verify `git_admin()` is truly released (RLock must be tested from another thread)."""
    acquired: list[bool] = []
    errors: list[BaseException] = []

    def _probe() -> None:
        try:
            with repo_locks.git_admin(blocking=False):
                acquired.append(True)
        except BaseException as exc:  # pragma: no cover - surfaced via assertion below
            errors.append(exc)

    thread = threading.Thread(target=_probe)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "Lock probe thread timed out"
    assert not errors, f"git_admin() remained locked during backoff: {errors[0]}"
    assert acquired == [True]


def _setup_repo_with_origin_and_worktree(
    tmp_path: Path,
    branch_name: str = "fc/FIX-039-retry-test",
    *,
    push_initial_branch: bool = False,
) -> tuple[Path, Path, Path, str, str]:
    """Create bare `origin`, main checkout, and linked candidate worktree with a commit."""
    origin = tmp_path / "origin.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "--bare", "-b", "main")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "ForgeCruise Test")
    _git(repo, "config", "user.email", "test@forgecruise.local")
    (repo / "app").mkdir()
    (repo / "app" / "service.py").write_text("version = 1\n", encoding="utf-8")
    _git(repo, "add", "app/service.py")
    _git(repo, "commit", "-m", "chore: bootstrap fixture repo")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", "main")
    base_sha = _git(repo, "rev-parse", "HEAD")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-b", branch_name, str(wt), "main")

    if push_initial_branch:
        _git(wt, "push", "origin", f"{base_sha}:refs/heads/{branch_name}")
        _git(repo, "fetch", "origin")

    (wt / "app" / "service.py").write_text(
        'def greet(name: str) -> str:\n    return f"hi {name}"\n',
        encoding="utf-8",
    )
    _git(wt, "add", "app/service.py")
    _git(wt, "commit", "-m", "fix: candidate commit")
    head_sha = _git(wt, "rev-parse", "HEAD")
    return repo, origin, wt, base_sha, head_sha


def _make_sandbox(repo: Path, repo_locks: GitRepoLocks) -> GitWorktreeSandbox:
    return GitWorktreeSandbox(
        repo,
        protected_paths=[".github/", ".forgecruise/"],
        repo_locks=repo_locks,
    )


def _real_runner(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
    text: bool = True,
    timeout: float | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=capture_output,
        text=text,
        timeout=timeout,
        check=check,
    )


def _subcommand_of(cmd: list[str]) -> str:
    """Extract the git subcommand from a prefixed git argv list."""
    idx = 1
    while idx < len(cmd):
        if cmd[idx] == "-c":
            idx += 2
            continue
        return cmd[idx]
    return ""


class _RotatingTokenProvider:
    def __init__(self, tokens: list[str]) -> None:
        self._tokens = list(tokens)
        self._index = 0
        self.calls = 0
        self.config = GitHubAppConfig(
            app_id=12345,
            installation_id=67890,
            api_base_url="https://api.github.com",
        )

    def get_token(self) -> str:
        self.calls += 1
        token = self._tokens[min(self._index, len(self._tokens) - 1)]
        self._index += 1
        return token

    def get_cached_token(self) -> str | None:
        if self._index == 0:
            return None
        return self._tokens[min(self._index - 1, len(self._tokens) - 1)]


# ---------------------------------------------------------------------------
# 1. Transient transport classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "detail",
    [
        "fatal: unable to access 'https://github.com/o/r.git/': gnutls_handshake() failed: "
        "The TLS connection was non-properly terminated.",
        "fatal: unable to access 'https://github.com/o/r.git/': SSL_ERROR_SYSCALL",
        "fatal: unable to access 'https://github.com/o/r.git/': "
        "OpenSSL SSL_read: Connection reset by peer, errno 104",
        "fatal: unable to access 'https://github.com/o/r.git/': "
        "Failed to connect to github.com port 443",
        "fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com",
        "ssh: connect to host github.com port 22: Connection timed out\n"
        "fatal: Could not read from remote repository.",
        "fetch-pack: unexpected disconnect while reading sideband packet\nfatal: early EOF",
        "error: RPC failed; curl 56 GnuTLS recv error (-9)",
        "fatal: unable to access 'https://github.com/o/r.git/': "
        "The requested URL returned error: 502",
        "error: RPC failed; HTTP 503 curl 22 The requested URL returned error: 503",
        "fatal: unable to access 'https://github.com/o/r.git/': 504 Gateway Time-out",
        "Git command timed out after 120s",
        # Branch names containing 403/404 must not suppress a genuine transient TLS drop.
        "To https://github.com/o/fc/FIX-403-tls.git: gnutls_handshake() failed",
    ],
)
def test_classifier_accepts_genuine_transient_transport_errors(detail: str) -> None:
    assert is_transient_git_transport_error(detail) is True


@pytest.mark.parametrize(
    "detail",
    [
        "",
        "fatal: Authentication failed for 'https://github.com/o/r.git/'",
        "remote: Permission denied (publickey).",
        "fatal: unable to access 'https://github.com/o/r.git/': "
        "The requested URL returned error: 401",
        "fatal: unable to access 'https://github.com/o/r.git/': "
        "The requested URL returned error: 403",
        "! [rejected] abc -> refs/heads/fc/FIX-039 (non-fast-forward)",
        "! [rejected] abc -> refs/heads/fc/FIX-039 (stale info)",
        "! [remote rejected] abc -> refs/heads/main (pre-receive hook declined)",
        "remote: error: GH006: Protected branch update failed",
        "fatal: Repository not found. (HTTP 404)",
        "fatal: not a git repository (or any of the parent directories): .git",
        "error: src refspec missing does not match any",
        # Permanent errors MUST strictly override transient substrings in the same stderr.
        "fatal: Authentication failed (gnutls_handshake() failed)",
        "remote: Permission denied after Connection reset by peer",
        "HTTP 401 Unauthorized; RPC failed; curl 56",
        "The requested URL returned error: 403; The TLS connection was non-properly terminated",
        "! [rejected] head -> refs/heads/fc/x (non-fast-forward)\nConnection timed out",
        "! [rejected] head -> refs/heads/fc/x (stale info)\nearly EOF",
        "! [remote rejected] head -> refs/heads/main (pre-receive hook declined)\nHTTP 503",
        "remote: Protected branch hook failed after unexpected disconnect",
        "fatal: Repository not found (404)\nCould not resolve host",
        "fatal: not a git repository\ntimed out",
    ],
)
def test_classifier_rejects_permanent_errors_even_with_transient_substrings(detail: str) -> None:
    assert is_transient_git_transport_error(detail) is False


# ---------------------------------------------------------------------------
# 2. publish_candidate() transient retry, reconciliation, revalidation & locking
# ---------------------------------------------------------------------------


def test_publish_candidate_retries_transient_tls_and_releases_git_admin_during_backoff(
    tmp_path: Path,
) -> None:
    branch = "fc/FIX-039-tls-retry"
    repo, origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    seen_cmds: list[list[str]] = []
    push_attempts = 0
    backoff_calls: list[float] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        seen_cmds.append(list(cmd))
        sub = _subcommand_of(cmd)
        if sub == "push":
            push_attempts += 1
            if push_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fatal: unable to access 'https://github.com/o/r.git/': "
                    "gnutls_handshake() failed: The TLS connection was non-properly terminated.",
                )
            if push_attempts == 2:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fetch-pack: unexpected disconnect while reading sideband packet\n"
                    "fatal: early EOF",
                )
        return _real_runner(cmd, **kwargs)

    def wait_fn(delay: float, stop_event: threading.Event | None) -> bool:
        _ = stop_event
        backoff_calls.append(delay)
        _assert_git_admin_unlocked_from_other_thread(repo_locks)
        return True

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.25,
        wait_fn=wait_fn,
    )

    # A concurrent verification checkout shares the publisher's Git config.
    verification = tmp_path / "verification"
    _git(repo, "worktree", "add", "--detach", str(verification), base_sha)
    snapshot = sandbox._capture_checkout_git_snapshot(verification)
    assert snapshot is not None and snapshot.common_dir == repo / ".git"

    pub_host = ops.publish_candidate(
        wt,
        branch,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha=base_sha,
    )

    assert isinstance(pub_host, GitHubCLIAdapter)
    assert pub_host is not host
    assert host.push_branch is True
    assert pub_host.push_branch is False
    assert push_attempts == 3
    assert backoff_calls == [0.25, 0.5]
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == head_sha
    assert sandbox._validate_checkout_git_snapshot(snapshot) is None

    push_cmds = [cmd for cmd in seen_cmds if _subcommand_of(cmd) == "push"]
    assert len(push_cmds) == 3
    expected_lease = f"--force-with-lease=refs/heads/{branch}:{base_sha}"
    for push_cmd in push_cmds:
        assert expected_lease in push_cmd
        assert f"{head_sha}:refs/heads/{branch}" in push_cmd


def test_publish_candidate_reconciles_exact_ref_on_final_attempt_without_extra_push(
    tmp_path: Path,
) -> None:
    """When even the final attempt drops after updating origin, exact-ref ls-remote succeeds."""
    branch = "fc/FIX-039-final-reconcile"
    repo, origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_attempts = 0
    ls_attempts = 0
    backoff_calls: list[float] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts, ls_attempts
        sub = _subcommand_of(cmd)
        if sub == "push":
            push_attempts += 1
            if push_attempts == 3:
                # Real push lands on origin, then transport drops before Git reports exit 0.
                real_proc = _real_runner(cmd, **kwargs)
                assert real_proc.returncode == 0
            return subprocess.CompletedProcess(
                cmd,
                128,
                "",
                "fatal: unable to access 'https://github.com/o/r.git/': "
                "OpenSSL SSL_read: Connection reset by peer",
            )
        if sub == "ls-remote":
            ls_attempts += 1
            # Prove exact-ref reconciliation runs outside git_admin().
            _assert_git_admin_unlocked_from_other_thread(repo_locks)
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.1,
        wait_fn=lambda d, _ev: (backoff_calls.append(d), True)[1],
    )

    pub_host = ops.publish_candidate(
        wt,
        branch,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha=base_sha,
    )

    assert isinstance(pub_host, GitHubCLIAdapter)
    assert pub_host.push_branch is False
    assert push_attempts == 3
    assert ls_attempts == 3
    assert backoff_calls == [0.1, 0.2]
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == head_sha


def test_publish_candidate_reconciles_ignores_prefix_colliding_ref(tmp_path: Path) -> None:
    """Exact-ref ls-remote must NOT match `refs/heads/<branch>-other`."""
    branch = "fc/FIX-039-exact"
    repo, _origin, wt, _base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=False
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_attempts = 0

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        sub = _subcommand_of(cmd)
        if sub == "push":
            push_attempts += 1
            if push_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd, 128, "", "fatal: early EOF\nerror: RPC failed; curl 56"
                )
            return _real_runner(cmd, **kwargs)
        if sub == "ls-remote":
            # Prefix-colliding ref has head_sha, exact ref is absent -> must NOT succeed early.
            return subprocess.CompletedProcess(
                cmd,
                0,
                f"{head_sha}\trefs/heads/{branch}-other\n",
                "",
            )
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    ops.publish_candidate(
        wt,
        branch,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha="",
    )
    # Because prefix-colliding ref was ignored, attempt 2 actually ran and succeeded.
    assert push_attempts == 2


def test_publish_candidate_refuses_replay_when_ls_remote_unknown_or_fails(tmp_path: Path) -> None:
    branch = "fc/FIX-039-unknown-ls"
    repo, _origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_attempts = 0
    ls_attempts = 0

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts, ls_attempts
        sub = _subcommand_of(cmd)
        if sub == "push":
            push_attempts += 1
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: gnutls_handshake() failed: TLS drop"
            )
        if sub == "ls-remote":
            ls_attempts += 1
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: Could not resolve host: github.com"
            )
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    with pytest.raises(WorkspaceError, match="Unable to reconcile"):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
        )

    assert push_attempts == 1
    assert ls_attempts == 3


def test_publish_candidate_refuses_replay_when_remote_tip_changed_unexpectedly(
    tmp_path: Path,
) -> None:
    """If remote tip changed to another commit after transient push error, fail closed."""
    branch = "fc/FIX-039-changed-tip"
    repo, origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    # Simulate an external collaborator pushing a different commit via an isolated clone (LES-002).
    collab = tmp_path / "collab"
    _git(tmp_path, "clone", str(origin), str(collab))
    _git(collab, "config", "user.name", "Human")
    _git(collab, "config", "user.email", "human@example.com")
    _git(collab, "checkout", "-b", branch, f"origin/{branch}")
    (collab / "human.txt").write_text("manual push\n", encoding="utf-8")
    _git(collab, "add", "human.txt")
    _git(collab, "commit", "-m", "chore: human commit")
    human_sha = _git(collab, "rev-parse", "HEAD")

    push_attempts = 0

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        if _subcommand_of(cmd) == "push":
            push_attempts += 1
            # External push arrives while our push drops transiently.
            _git(collab, "push", "origin", f"{human_sha}:refs/heads/{branch}")
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: gnutls_handshake() failed: TLS drop"
            )
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    with pytest.raises(WorkspaceError, match="changed unexpectedly"):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
        )

    assert push_attempts == 1
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == human_sha


def test_publish_candidate_preserves_empty_create_only_lease_and_refuses_created_branch(
    tmp_path: Path,
) -> None:
    """Empty create-only lease (`refs/heads/<branch>:`) is preserved on retries & fails closed."""
    branch = "fc/FIX-039-create-only"
    repo, origin, wt, _base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=False
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if _subcommand_of(cmd) == "push":
            push_cmds.append(list(cmd))
            if len(push_cmds) == 1:
                return subprocess.CompletedProcess(
                    cmd, 128, "", "fatal: SSL_ERROR_SYSCALL\nerror: RPC failed; curl 56"
                )
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    ops.publish_candidate(
        wt,
        branch,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha="",
    )

    assert len(push_cmds) == 2
    for cmd in push_cmds:
        assert f"--force-with-lease=refs/heads/{branch}:" in cmd
        assert f"{head_sha}:refs/heads/{branch}" in cmd
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == head_sha

    # Now verify fail-closed when create-only lease expects absent ref, but another commit appears.
    branch2 = "fc/FIX-039-create-race"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "-b", branch2, str(wt2), "main")
    (wt2 / "app" / "service.py").write_text("x = 2\n", encoding="utf-8")
    _git(wt2, "add", "app/service.py")
    _git(wt2, "commit", "-m", "fix: race candidate")
    head2 = _git(wt2, "rev-parse", "HEAD")

    race_pushes = 0

    def race_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal race_pushes
        if _subcommand_of(cmd) == "push":
            race_pushes += 1
            # Another actor created branch2 with main's commit before our ls-remote.
            main_sha = _git(origin, "rev-parse", "refs/heads/main")
            _git(origin, "update-ref", f"refs/heads/{branch2}", main_sha)
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: Connection reset by peer")
        return _real_runner(cmd, **kwargs)

    ops2 = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=race_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(WorkspaceError, match="changed unexpectedly"):
        ops2.publish_candidate(
            wt2,
            branch2,
            head2,
            force=True,
            handoff=False,
            expected_remote_sha="",
        )
    assert race_pushes == 1


@pytest.mark.parametrize("drift_mode", ["commit_head", "detach_head"])
def test_publish_candidate_revalidates_local_state_and_head_sha_before_retry(
    tmp_path: Path, drift_mode: str
) -> None:
    """If worktree branch or HEAD drifts during retry backoff, attempt 2 fails without pushing."""
    branch = f"fc/FIX-039-drift-{drift_mode}"
    repo, _origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_attempts = 0

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        if _subcommand_of(cmd) == "push":
            push_attempts += 1
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: gnutls_handshake() failed")
        return _real_runner(cmd, **kwargs)

    def mutate_during_backoff(_delay: float, _ev: threading.Event | None) -> bool:
        if drift_mode == "commit_head":
            (wt / "app" / "service.py").write_text("drifted = True\n", encoding="utf-8")
            _git(wt, "add", "app/service.py")
            _git(wt, "commit", "-m", "chore: drifted commit")
        else:
            _git(wt, "checkout", "--detach", head_sha)
        return True

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.1,
        wait_fn=mutate_during_backoff,
    )

    expected_msg = "drifted from" if drift_mode == "commit_head" else "not attached to"
    with pytest.raises(WorkspaceError, match=expected_msg):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
        )

    assert push_attempts == 1


def test_publish_candidate_does_not_retry_permanent_error_with_transient_substring(
    tmp_path: Path,
) -> None:
    branch = "fc/FIX-039-permanent"
    repo, _origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    calls: list[str] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = _subcommand_of(cmd)
        calls.append(sub)
        if sub == "push":
            return subprocess.CompletedProcess(
                cmd,
                128,
                "",
                "remote: Permission denied (HTTP 403) while gnutls_handshake() failed",
            )
        return _real_runner(cmd, **kwargs)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    with pytest.raises(GitHostError, match="403"):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
        )

    # Zero retries and zero reconciliation ls-remote calls on permanent errors.
    assert calls == ["push"]


def test_publish_candidate_refreshes_sanitized_credentials_github_and_gitlab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every retry attempt constructs fresh sanitized credentials (tokens + askpass)."""
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "should-never-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "should-never-leak-2")

    # Part A: GitHubCLIAdapter refreshes installation token on every attempt & scrubs env.
    branch_gh = "fc/FIX-039-gh-creds"
    repo_gh, _origin_gh, wt_gh, base_gh, head_gh = _setup_repo_with_origin_and_worktree(
        tmp_path / "gh", branch_gh, push_initial_branch=True
    )
    locks_gh = GitRepoLocks()
    sandbox_gh = _make_sandbox(repo_gh, locks_gh)
    token_provider = _RotatingTokenProvider(["ghs_tok_1", "ghs_tok_2", "ghs_tok_3"])
    observed_gh_tokens: list[tuple[str, str | None]] = []

    def gh_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env") or {}
        assert "AWS_SECRET_ACCESS_KEY" not in env
        assert "OPENAI_API_KEY" not in env
        sub = _subcommand_of(cmd)
        observed_gh_tokens.append((sub, env.get("GH_TOKEN")))
        if sub == "push" and len([s for s, _ in observed_gh_tokens if s == "push"]) == 1:
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: The TLS connection was non-properly terminated."
            )
        return _real_runner(cmd, **kwargs)

    gh_host = GitHubCLIAdapter(
        repo_gh,
        token_provider=token_provider,  # type: ignore[arg-type]
        runner_fn=gh_runner,
        repo_locks=locks_gh,
    )
    ops_gh = TargetGitOps(
        repo_root=repo_gh,
        sandbox=sandbox_gh,
        host=gh_host,
        repo_locks=locks_gh,
        remote_retry_base_delay_sec=0.0,
    )
    ops_gh.publish_candidate(
        wt_gh,
        branch_gh,
        head_gh,
        force=True,
        handoff=False,
        expected_remote_sha=base_gh,
    )
    assert observed_gh_tokens == [
        ("push", "ghs_tok_1"),
        ("ls-remote", "ghs_tok_2"),
        ("push", "ghs_tok_3"),
    ]
    assert token_provider.calls == 3

    # Part B: GitLabAdapter constructs a fresh ephemeral GIT_ASKPASS script per attempt.
    branch_gl = "fc/FIX-039-gl-askpass"
    repo_gl, _origin_gl, wt_gl, base_gl, head_gl = _setup_repo_with_origin_and_worktree(
        tmp_path / "gl", branch_gl, push_initial_branch=True
    )
    locks_gl = GitRepoLocks()
    sandbox_gl = _make_sandbox(repo_gl, locks_gl)

    monkeypatch.setenv("FC_TEST_GL_HUMAN", "human-secret-must-be-stripped")
    gl_tokens = iter(["glpat-token-1", "glpat-token-2", "glpat-token-3"])
    seen_askpass: list[tuple[str, str, str]] = []

    def gl_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env") or {}
        assert "AWS_SECRET_ACCESS_KEY" not in env
        assert "OPENAI_API_KEY" not in env
        assert "FC_TEST_GL_HUMAN" not in env
        askpass = env.get("GIT_ASKPASS", "")
        password = env.get("FC_GIT_PASSWORD", "")
        assert askpass and Path(askpass).is_file()
        # Every previous attempt's askpass file must already have been torn down.
        for _, prev_path, _ in seen_askpass:
            assert prev_path != askpass
            assert not os.path.exists(prev_path)
        sub = _subcommand_of(cmd)
        seen_askpass.append((sub, askpass, password))
        if sub == "push" and len([s for s, _, _ in seen_askpass if s == "push"]) == 1:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: Connection reset by peer")
        return _real_runner(cmd, **kwargs)

    gl_host = GitLabAdapter(
        repo_gl,
        host_auth=HostAuthConfig(
            provider="gitlab",
            token_env="FC_TEST_GL_BOT",
            human_token_env="FC_TEST_GL_HUMAN",
        ),
        runner_fn=gl_runner,
        repo_locks=locks_gl,
    )
    monkeypatch.setattr(gl_host, "_effective_remote_url", lambda: "https://gitlab.example/o/r.git")
    monkeypatch.setattr(gl_host, "_resolve_bot_token", lambda: next(gl_tokens))

    ops_gl = TargetGitOps(
        repo_root=repo_gl,
        sandbox=sandbox_gl,
        host=gl_host,
        repo_locks=locks_gl,
        remote_retry_base_delay_sec=0.0,
    )
    ops_gl.publish_candidate(
        wt_gl,
        branch_gl,
        head_gl,
        force=True,
        handoff=False,
        expected_remote_sha=base_gl,
    )
    assert [(sub, pw) for sub, _, pw in seen_askpass] == [
        ("push", "glpat-token-1"),
        ("ls-remote", "glpat-token-2"),
        ("push", "glpat-token-3"),
    ]
    for _, askpass_path, _ in seen_askpass:
        assert not os.path.exists(askpass_path)


def test_publish_candidate_honors_stop_event_during_backoff(tmp_path: Path) -> None:
    branch = "fc/FIX-039-stop-event"
    repo, _origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    stop_event = threading.Event()
    push_attempts = 0

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        if _subcommand_of(cmd) == "push":
            push_attempts += 1
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: gnutls_handshake() failed")
        return _real_runner(cmd, **kwargs)

    def interrupt_wait(delay: float, ev: threading.Event | None) -> bool:
        assert ev is stop_event
        assert delay > 0
        stop_event.set()
        return _default_interruptible_wait(delay, ev)

    host = GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks)
    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=host,
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=30.0,
        wait_fn=interrupt_wait,
    )

    t0 = time.monotonic()
    with pytest.raises(WorkspaceError, match="cancelled"):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
            stop_event=stop_event,
        )
    assert time.monotonic() - t0 < 2.0
    assert push_attempts == 1


# ---------------------------------------------------------------------------
# 3. Scoped fetch & ls-remote retries + promotion deadlines + out-of-scope guard
# ---------------------------------------------------------------------------


def test_ls_remote_branch_sha_retries_transient_errors_and_honors_permanent(
    tmp_path: Path,
) -> None:
    branch = "fc/FIX-039-ls-retry"
    repo, _origin, _wt, base_sha, _head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    attempts = 0
    delays: list[float] = []

    def flaky_ls(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: Failed to connect to github.com port 443"
            )
        return _real_runner(cmd, **kwargs)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=flaky_ls, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.2,
        wait_fn=lambda d, _ev: (delays.append(d), True)[1],
    )

    assert ops.ls_remote_branch_sha(branch) == (True, base_sha)
    assert attempts == 3
    assert delays == [0.2, 0.4]

    # Permanent 403 error must NOT retry.
    perm_attempts = 0

    def perm_ls(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal perm_attempts
        _ = kwargs
        perm_attempts += 1
        return subprocess.CompletedProcess(
            cmd,
            128,
            "",
            "fatal: The requested URL returned error: 403 (Connection reset by peer)",
        )

    ops_perm = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=perm_ls, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    assert ops_perm.ls_remote_branch_sha(branch) == (False, None)
    assert perm_attempts == 1


def test_fetch_origin_and_verify_remote_target_retry_outside_git_admin(tmp_path: Path) -> None:
    repo, _origin, _wt, base_sha, _head_sha = _setup_repo_with_origin_and_worktree(tmp_path)
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    fetch_calls = 0
    backoff_calls: list[float] = []

    def flaky_fetch(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal fetch_calls
        if _subcommand_of(cmd) == "fetch":
            fetch_calls += 1
            if fetch_calls in {1, 3}:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fatal: unable to access '...': The requested URL returned error: 503",
                )
        return _real_runner(cmd, **kwargs)

    def wait_fn(delay: float, _ev: threading.Event | None) -> bool:
        backoff_calls.append(delay)
        _assert_git_admin_unlocked_from_other_thread(repo_locks)
        return True

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=flaky_fetch, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.15,
        wait_fn=wait_fn,
    )

    ops.fetch_origin()
    ops.verify_remote_target("main", base_sha)

    assert fetch_calls == 4
    assert backoff_calls == [0.15, 0.15]

    # Non-transient target mismatch in verify_remote_target must NOT retry.
    mismatch_calls = 0

    def ok_fetch(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal mismatch_calls
        if _subcommand_of(cmd) == "fetch":
            mismatch_calls += 1
        return _real_runner(cmd, **kwargs)

    ops_mismatch = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=ok_fetch, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(WorkspaceError, match="Remote target changed"):
        ops_mismatch.verify_remote_target("main", "0" * 40)
    assert mismatch_calls == 1


def test_fetch_promotion_refs_retries_transient_and_respects_deadline_and_stop_event(
    tmp_path: Path,
) -> None:
    repo, _origin, _wt, _base_sha, _head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, "feat/promo-src", push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    # 1. Transient TLS error retries outside git_admin() and succeeds within deadline.
    calls = 0
    delays: list[float] = []

    def flaky_promo(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return subprocess.CompletedProcess(
                cmd,
                128,
                "",
                "fatal: unable to access '...': gnutls_handshake() failed: "
                "The TLS connection was non-properly terminated.",
            )
        return _real_runner(cmd, **kwargs)

    def wait_fn(delay: float, _ev: threading.Event | None) -> bool:
        delays.append(delay)
        _assert_git_admin_unlocked_from_other_thread(repo_locks)
        return True

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=flaky_promo, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.2,
        wait_fn=wait_fn,
    )
    ops.fetch_promotion_refs("feat/promo-src", "main", stop_event=None, timeout_sec=5.0)
    assert calls == 2
    assert delays == [0.2]

    # 2. Tight deadline prevents sleeping past promotion budget (stops after attempt 1).
    tight_calls = 0
    tight_sleeps: list[float] = []

    def always_transient(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal tight_calls
        _ = kwargs
        tight_calls += 1
        return subprocess.CompletedProcess(cmd, 128, "", "fatal: Connection timed out")

    ops_tight = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=always_transient, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=1.0,
        wait_fn=lambda d, _ev: (tight_sleeps.append(d), True)[1],
    )
    t0 = time.monotonic()
    with pytest.raises(WorkspaceError, match="Connection timed out"):
        ops_tight.fetch_promotion_refs("feat/promo-src", "main", stop_event=None, timeout_sec=0.15)
    assert time.monotonic() - t0 < 0.5
    assert tight_calls == 1
    assert tight_sleeps == []

    # 3. stop_event immediately aborts without running fetch.
    stop_event = threading.Event()
    stop_event.set()
    with pytest.raises(WorkspaceError, match="cancelled or timed out"):
        ops_tight.fetch_promotion_refs(
            "feat/promo-src", "main", stop_event=stop_event, timeout_sec=5.0
        )
    assert tight_calls == 1


def test_push_branch_to_origin_remains_unretried_out_of_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out-of-scope target-branch publication (`push_branch_to_origin`) stays single-attempt."""
    repo, _origin, _wt, _base_sha, _head_sha = _setup_repo_with_origin_and_worktree(tmp_path)
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_calls = 0
    orig_run: Callable[..., Any] = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal push_calls
        if isinstance(cmd, list) and _subcommand_of(cmd) == "push":
            push_calls += 1
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: gnutls_handshake() failed: TLS drop"
            )
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr("forgecruise.engine._git_ops.subprocess.run", spy_run)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(WorkspaceError, match="gnutls_handshake"):
        ops.push_branch_to_origin(repo, "main", force=False)
    assert push_calls == 1


def test_publish_candidate_exhausts_three_attempts_and_reconciles_final_attempt(
    tmp_path: Path,
) -> None:
    """Exhausting 3 transient pushes with unchanged remote raises after 3rd ls-remote."""
    branch = "fc/FIX-039-exhausted"
    repo, _origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    events: list[str] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        sub = _subcommand_of(cmd)
        events.append(sub)
        if sub == "push":
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: gnutls_handshake() failed: TLS drop"
            )
        return _real_runner(cmd, **kwargs)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=fake_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )

    with pytest.raises(GitHostError, match="gnutls_handshake"):
        ops.publish_candidate(
            wt,
            branch,
            head_sha,
            force=True,
            handoff=False,
            expected_remote_sha=base_sha,
        )

    assert events == ["push", "ls-remote", "push", "ls-remote", "push", "ls-remote"]


def test_publish_candidate_without_lease_refuses_diverged_tip_and_allows_ff_ancestor(
    tmp_path: Path,
) -> None:
    """Fast-forward mode (`expected_remote_sha=None`) fails closed on non-ancestor remote tip."""
    branch = "fc/FIX-039-ff-only"
    repo, origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    # First: remote tip is base_sha (an ancestor of head_sha) -> retry allowed and succeeds.
    push_cmds: list[list[str]] = []

    def ff_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if _subcommand_of(cmd) == "push":
            push_cmds.append(list(cmd))
            if len(push_cmds) == 1:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: Connection reset by peer")
        return _real_runner(cmd, **kwargs)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=ff_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    ops.publish_candidate(
        wt,
        branch,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha=None,
    )
    assert len(push_cmds) == 2
    assert all(not any(tok.startswith("--force-with-lease") for tok in c) for c in push_cmds)
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == head_sha

    # Second: diverged commit pushed externally -> ls-remote shows non-ancestor -> refuse replay.
    branch2 = "fc/FIX-039-ff-diverged"
    wt2 = tmp_path / "wt2"
    _git(repo, "worktree", "add", "-b", branch2, str(wt2), "main")
    (wt2 / "app" / "service.py").write_text("v = 2\n", encoding="utf-8")
    _git(wt2, "add", "app/service.py")
    _git(wt2, "commit", "-m", "fix: local commit")
    head2 = _git(wt2, "rev-parse", "HEAD")

    collab = tmp_path / "collab2"
    _git(tmp_path, "clone", str(origin), str(collab))
    _git(collab, "config", "user.name", "Human")
    _git(collab, "config", "user.email", "human@example.com")
    _git(collab, "checkout", "-b", branch2, "origin/main")
    (collab / "diverged.txt").write_text("external\n", encoding="utf-8")
    _git(collab, "add", "diverged.txt")
    _git(collab, "commit", "-m", "chore: diverged commit")
    _git(collab, "push", "origin", f"HEAD:refs/heads/{branch2}")
    assert _git(origin, "rev-parse", f"refs/heads/{branch2}") != base_sha

    div_pushes = 0

    def div_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal div_pushes
        if _subcommand_of(cmd) == "push":
            div_pushes += 1
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: early EOF")
        return _real_runner(cmd, **kwargs)

    ops_div = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=div_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(WorkspaceError, match="not an ancestor"):
        ops_div.publish_candidate(
            wt2,
            branch2,
            head2,
            force=True,
            handoff=False,
            expected_remote_sha=None,
        )
    assert div_pushes == 1


def test_fetch_promotion_refs_does_not_retry_missing_remote_ref(tmp_path: Path) -> None:
    repo, _origin, _wt, _base_sha, _head_sha = _setup_repo_with_origin_and_worktree(tmp_path)
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    calls = 0

    def missing_ref_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        _ = kwargs
        calls += 1
        return subprocess.CompletedProcess(
            cmd,
            128,
            "",
            "fatal: couldn't find remote ref refs/heads/feat/missing\n",
        )

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=missing_ref_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(PromotionRefMissing, match="feat/missing"):
        ops.fetch_promotion_refs("feat/missing", "main", stop_event=None, timeout_sec=5.0)
    assert calls == 1


def test_publish_candidate_force_false_ignores_stale_or_head_expected_remote_sha(
    tmp_path: Path,
) -> None:
    """Finding 1: `force=False` pins pre-push `ls-remote` tip rather than `expected_remote_sha`."""
    # Case 1: Post-conflict convergence passes force=False, expected_remote_sha=H2 while origin=H1.
    branch = "fc/FIX-039-force-false-post-conflict"
    repo, origin, wt, h1, h2 = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    pushes = 0

    def flaky_push(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal pushes
        if _subcommand_of(cmd) == "push":
            pushes += 1
            if pushes == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fatal: unable to access 'https://github.com/o/r.git/': "
                    "gnutls_handshake() failed: The TLS connection was non-properly terminated.",
                )
        return _real_runner(cmd, **kwargs)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=flaky_push, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    ops.publish_candidate(
        wt,
        branch,
        h2,
        force=False,
        handoff=False,
        expected_remote_sha=h2,
    )
    assert pushes == 2
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == h2

    # Case 2: Autofix round 2 passes force=False with stale expected_remote_sha=H1 while origin=H2.
    (wt / "app" / "service.py").write_text("v = 3\n", encoding="utf-8")
    _git(wt, "add", "app/service.py")
    _git(wt, "commit", "-m", "fix: autofix round 2")
    h3 = _git(wt, "rev-parse", "HEAD")

    pushes = 0
    ops.publish_candidate(
        wt,
        branch,
        h3,
        force=False,
        handoff=False,
        expected_remote_sha=h1,
    )
    assert pushes == 2
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == h3

    # Case 3: force=False with already-diverged remote tip MUST fail closed (no replay).
    branch_div = "fc/FIX-039-force-false-diverged"
    wt_div = tmp_path / "wt-div"
    _git(repo, "worktree", "add", "-b", branch_div, str(wt_div), "main")
    (wt_div / "app" / "service.py").write_text("local = 1\n", encoding="utf-8")
    _git(wt_div, "add", "app/service.py")
    _git(wt_div, "commit", "-m", "fix: local commit")
    local_head = _git(wt_div, "rev-parse", "HEAD")

    collab = tmp_path / "collab-div"
    _git(tmp_path, "clone", str(origin), str(collab))
    _git(collab, "config", "user.name", "Human")
    _git(collab, "config", "user.email", "human@example.com")
    _git(collab, "checkout", "-b", branch_div, "origin/main")
    (collab / "remote.txt").write_text("diverged\n", encoding="utf-8")
    _git(collab, "add", "remote.txt")
    _git(collab, "commit", "-m", "chore: diverged remote")
    _git(collab, "push", "origin", f"HEAD:refs/heads/{branch_div}")

    div_pushes = 0

    def always_tls_drop(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal div_pushes
        if _subcommand_of(cmd) == "push":
            div_pushes += 1
            return subprocess.CompletedProcess(
                cmd, 128, "", "fatal: gnutls_handshake() failed: TLS drop"
            )
        return _real_runner(cmd, **kwargs)

    ops_div = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=always_tls_drop, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    with pytest.raises(WorkspaceError, match="not an ancestor"):
        ops_div.publish_candidate(
            wt_div,
            branch_div,
            local_head,
            force=False,
            handoff=False,
            expected_remote_sha=local_head,
        )
    assert div_pushes == 1


@pytest.mark.parametrize(
    "branch_slug",
    [
        "fc/FIX-101-handle-forbidden-response",
        "fc/FIX-102-unauthorized-webhook",
        "fc/FIX-103-corrupt-index-recovery",
        "fc/FIX-104-gh006-handling",
        "fc/FIX-105-non-fast-forward-check",
    ],
)
def test_publish_candidate_retries_transient_tls_for_branches_with_permanent_keyword_slugs(
    tmp_path: Path, branch_slug: str
) -> None:
    """Finding 2: command-argv wrapper containing keyword branch slugs must not block retries."""
    repo, origin, wt, base_sha, head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch_slug, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    push_attempts = 0

    def flaky_tls_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal push_attempts
        if _subcommand_of(cmd) == "push":
            push_attempts += 1
            if push_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fatal: unable to access 'https://github.com/o/r.git/': "
                    "gnutls_handshake() failed: The TLS connection was non-properly terminated.",
                )
        return _real_runner(cmd, **kwargs)

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=GitHubCLIAdapter(repo, runner_fn=flaky_tls_runner, repo_locks=repo_locks),
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    ops.publish_candidate(
        wt,
        branch_slug,
        head_sha,
        force=True,
        handoff=False,
        expected_remote_sha=base_sha,
    )
    assert push_attempts == 2
    assert _git(origin, "rev-parse", f"refs/heads/{branch_slug}") == head_sha


def test_verify_remote_target_retries_transient_tls_for_keyword_branch_and_still_blocks_permanent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 2: `Target Git command failed (...)` wrapper & standalone tokens stay accurate."""
    branch = "fc/FIX-101-handle-forbidden-response"
    repo, _origin, _wt, base_sha, _head_sha = _setup_repo_with_origin_and_worktree(
        tmp_path, branch, push_initial_branch=True
    )
    repo_locks = GitRepoLocks()
    sandbox = _make_sandbox(repo, repo_locks)

    # Exercise TargetGitOps.run_git wrapper (`Target Git command failed (fetch origin +refs/...)`).
    fetch_attempts = 0
    orig_run = subprocess.run

    def flaky_subproc(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal fetch_attempts
        if isinstance(cmd, list) and _subcommand_of(cmd) == "fetch":
            fetch_attempts += 1
            if fetch_attempts == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    128,
                    "",
                    "fatal: unable to access 'https://github.com/o/r.git/': "
                    "gnutls_handshake() failed: The TLS connection was non-properly terminated.",
                )
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr("forgecruise.engine._git_ops.subprocess.run", flaky_subproc)

    class _NoTransportHost:
        pass

    ops = TargetGitOps(
        repo_root=repo,
        sandbox=sandbox,
        host=_NoTransportHost(),  # type: ignore[arg-type]
        repo_locks=repo_locks,
        remote_retry_base_delay_sec=0.0,
    )
    ops.verify_remote_target(branch, base_sha)
    assert fetch_attempts == 2

    # Standalone permanent tokens in Git stderr must still classify as permanent (non-retryable).
    for perm_stderr in (
        "remote: Forbidden. (gnutls_handshake() failed)",
        "fatal: Unauthorized (Connection reset by peer)",
        "error: packfile is corrupt (early EOF)",
        "remote: error: GH006: Protected branch update failed (503 Service Unavailable)",
        "! [rejected] a -> b (non-fast-forward)\nearly EOF",
        "fatal: Unable to create '/repo/.git/index.lock': File exists.\ntimed out",
    ):
        assert is_transient_git_transport_error(perm_stderr) is False

    # Keyword branch/repo paths inside stderr must NOT poison genuine transient transport errors.
    for transient_with_slug in (
        "To https://github.com/o/r.git\nrefs/heads/fc/FIX-101-handle-forbidden-response: "
        "gnutls_handshake() failed",
        "refs/heads/fc/FIX-102-unauthorized-webhook: Connection reset by peer",
        "refs/heads/fc/FIX-103-corrupt-index-recovery: early EOF",
        "refs/heads/fc/FIX-104-gh006-handling: RPC failed; curl 56",
        "refs/heads/fc/FIX-105-non-fast-forward-check: timed out",
    ):
        assert is_transient_git_transport_error(transient_with_slug) is True
