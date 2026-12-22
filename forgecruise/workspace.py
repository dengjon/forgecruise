"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from forgecruise.config import worktrees_dir_path
from forgecruise.models import CommandExecutionResult, PathBoundaryCheck, SpecContract

SAFE_ENV_WHITELIST: frozenset[str] = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "PATH",
        "PYTHONPATH",
        "SYSTEMROOT",
        "TEMP",
        "TERM",
        "TMP",
        "TMPDIR",
        "USER",
        "VIRTUAL_ENV",
    }
)

SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_B64",
        "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH",
        "GH_ENTERPRISE_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GIT_ASKPASS",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_SSH_COMMAND",
        "GIT_WORK_TREE",
        "OPENAI_API_KEY",
        "SSH_AGENT_PID",
        "SSH_AUTH_SOCK",
    }
)


class WorkspaceError(RuntimeError):
    """Raised when Git worktree management or verification setup fails."""


def build_sanitized_env(
    base_env: dict[str, str] | None = None,
    *,
    extra_allow: set[str] | None = None,
    extra_env: dict[str, str] | None = None,
    include_engine_python: bool = True,
) -> dict[str, str]:
    """Construct a minimal environment stripping tokens, SSH sockets, and Git overrides."""
    source = dict(os.environ) if base_env is None else dict(base_env)
    allowed = set(SAFE_ENV_WHITELIST)
    if not include_engine_python:
        allowed.discard("VIRTUAL_ENV")
        allowed.discard("PYTHONPATH")
    if extra_allow:
        allowed |= extra_allow

    clean: dict[str, str] = {}
    for key, value in source.items():
        if key in SENSITIVE_ENV_KEYS and (extra_allow is None or key not in extra_allow):
            continue
        if key in allowed:
            clean[key] = value

    if include_engine_python:
        py_bin_dir = str(Path(sys.executable).parent)
        existing_path = clean.get("PATH", "/usr/bin:/bin")
        path_parts = existing_path.split(os.pathsep) if existing_path else []
        if py_bin_dir not in path_parts:
            clean["PATH"] = f"{py_bin_dir}{os.pathsep}{existing_path}"

    if extra_env:
        for key, value in extra_env.items():
            if key in SENSITIVE_ENV_KEYS and (extra_allow is None or key not in extra_allow):
                continue
            clean[key] = value

    clean["GIT_TERMINAL_PROMPT"] = "0"
    clean.setdefault("LANG", "C.UTF-8")
    return clean


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a repository glob pattern (`**`, `*`, `?`) into an anchored regex."""
    i = 0
    n = len(pattern)
    out: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def match_repo_path_rule(rel_path: str, rule: str) -> bool:
    """Return True if `rel_path` matches directory prefix, exact path, or glob `rule`."""
    norm_path = rel_path.strip().replace("\\", "/").lstrip("./")
    norm_rule = rule.strip().replace("\\", "/")
    while norm_rule.startswith("./"):
        norm_rule = norm_rule[2:]
    if not norm_path or not norm_rule:
        return False

    if norm_rule.endswith("/"):
        return norm_path.startswith(norm_rule)

    if any(ch in norm_rule for ch in ("*", "?")):
        return bool(_glob_to_regex(norm_rule).match(norm_path))

    return norm_path == norm_rule or norm_path.startswith(f"{norm_rule}/")


def evaluate_path_boundaries(
    *,
    changed_files: list[str],
    protected_paths: list[str],
    allowed_paths: list[str],
    authorized_protected_paths: list[str],
) -> PathBoundaryCheck:
    """Deterministically check changed files against `protected_paths` and `allowed_paths`."""
    deduped = sorted(
        {item.strip().replace("\\", "/").lstrip("./") for item in changed_files if item.strip()}
    )
    unauthorized_protected: list[str] = []
    outside_allowed: list[str] = []

    for rel_file in deduped:
        is_protected = any(match_repo_path_rule(rel_file, rule) for rule in protected_paths)
        is_authorized = any(
            match_repo_path_rule(rel_file, rule) for rule in authorized_protected_paths
        )
        if is_protected and not is_authorized:
            unauthorized_protected.append(rel_file)

        if allowed_paths:
            in_allowed = any(match_repo_path_rule(rel_file, rule) for rule in allowed_paths)
            if not (in_allowed or is_authorized):
                outside_allowed.append(rel_file)

    reasons: list[str] = []
    if unauthorized_protected:
        joined = ", ".join(unauthorized_protected)
        reasons.append(f"Touched protected_paths without authorization: {joined}")
    if outside_allowed:
        joined = ", ".join(outside_allowed)
        reasons.append(f"Touched files outside allowed_paths: {joined}")

    passed = not unauthorized_protected and not outside_allowed
    return PathBoundaryCheck(
        passed=passed,
        changed_files=deduped,
        unauthorized_protected=unauthorized_protected,
        outside_allowed=outside_allowed,
        reason="; ".join(reasons),
    )


class GitWorktreeSandbox:
    """Control-plane isolated Git worktree sandbox enforcing hook disabling & clean env."""

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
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
        self.repo_root = repo_root
        self.protected_paths = list(protected_paths)
        self.worktrees_root = worktrees_root or worktrees_dir_path(repo_root)
        self.state_dir = state_dir
        self.project_id = project_id
        self.include_engine_python = include_engine_python
        self.prepend_worktree_pythonpath = prepend_worktree_pythonpath
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.verify_timeout_sec = verify_timeout_sec
        self.author_name = author_name
        self.author_email = author_email

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", *args]
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.repo_root,
            env=build_sanitized_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(f"Git command failed ({' '.join(args)}): {detail}")
        return proc

    def _resolve_target_sha(self, target_branch: str) -> str:
        remote_ref = f"refs/remotes/origin/{target_branch}"
        remote_proc = self._run_git(["rev-parse", "--verify", remote_ref], check=False)
        if remote_proc.returncode == 0:
            return remote_proc.stdout.strip()

        local_ref = f"refs/heads/{target_branch}"
        local_proc = self._run_git(["rev-parse", "--verify", local_ref], check=False)
        if local_proc.returncode == 0:
            return local_proc.stdout.strip()

        raise WorkspaceError(f"Target branch {target_branch!r} does not exist in {self.repo_root}")

    def _has_origin_remote(self) -> bool:
        proc = self._run_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def branch_exists(self, branch: str) -> bool:
        """Return True if `branch` exists in remote-tracking or local refs."""
        for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
            proc = self._run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0:
                return True
        return False

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or reset an isolated Git worktree for `spec_id` off `target_branch`."""
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        base_sha = self._resolve_target_sha(target_branch)
        worktree_path = self.worktrees_root / spec_id.strip().upper()

        if worktree_path.exists():
            self.cleanup_worktree(worktree_path)

        self._run_git(["worktree", "prune"], check=False)
        self._run_git(
            ["worktree", "add", "-B", branch_name, str(worktree_path), base_sha],
            check=True,
        )
        return worktree_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Check out an existing remote or local branch and compute merge-base against target."""
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        has_origin = self._has_origin_remote()
        if has_origin:
            self._run_git(
                [
                    "fetch",
                    "origin",
                    f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
                ],
                check=False,
            )
            self._run_git(
                [
                    "fetch",
                    "origin",
                    f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}",
                ],
                check=False,
            )

        branch_sha: str | None = None
        candidate_refs = (
            (f"refs/remotes/origin/{branch_name}", f"refs/heads/{branch_name}")
            if has_origin
            else (f"refs/heads/{branch_name}", f"refs/remotes/origin/{branch_name}")
        )
        for ref in candidate_refs:
            proc = self._run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                branch_sha = proc.stdout.strip()
                break

        if branch_sha is None:
            raise WorkspaceError(
                f"Existing branch {branch_name!r} does not exist in {self.repo_root}"
            )

        worktree_path = self.worktrees_root / spec_id.strip().upper()
        if worktree_path.exists():
            self.cleanup_worktree(worktree_path)

        self._run_git(["worktree", "prune"], check=False)
        self._run_git(
            ["worktree", "add", "-B", branch_name, str(worktree_path), branch_sha],
            check=True,
        )
        base_sha = self.resolve_base_sha(worktree_path, target_branch)
        return worktree_path, base_sha

    def resolve_base_sha(self, worktree_path: Path, target_branch: str) -> str:
        """Compute merge-base SHA against `origin/<target_branch>` or `<target_branch>`."""
        target_sha: str | None = None
        for ref in (f"refs/remotes/origin/{target_branch}", f"refs/heads/{target_branch}"):
            proc = self._run_git(
                ["rev-parse", "--verify", ref],
                cwd=worktree_path,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                target_sha = proc.stdout.strip()
                break
        if target_sha is None:
            raise WorkspaceError(
                f"Target branch {target_branch!r} does not exist in {worktree_path}"
            )
        head_sha = self.get_head_sha(worktree_path)
        mb_proc = self._run_git(
            ["merge-base", target_sha, head_sha],
            cwd=worktree_path,
            check=False,
        )
        if mb_proc.returncode == 0 and mb_proc.stdout.strip():
            return mb_proc.stdout.strip()
        return target_sha

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return a deterministic SHA-256 digest over HEAD, status, diffs, and untracked files."""
        hasher = hashlib.sha256()
        head_sha = self.get_head_sha(worktree_path)
        hasher.update(b"HEAD\0")
        hasher.update(head_sha.encode("utf-8"))

        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all"],
            cwd=worktree_path,
        ).stdout
        hasher.update(b"\0STATUS\0")
        hasher.update(status_out.encode("utf-8"))

        unstaged_diff = self._run_git(["diff", "--binary"], cwd=worktree_path).stdout
        hasher.update(b"\0DIFF\0")
        hasher.update(unstaged_diff.encode("utf-8"))

        staged_diff = self._run_git(["diff", "--cached", "--binary"], cwd=worktree_path).stdout
        hasher.update(b"\0CACHED\0")
        hasher.update(staged_diff.encode("utf-8"))

        untracked_out = self._run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            cwd=worktree_path,
        ).stdout
        hasher.update(b"\0UNTRACKED\0")
        for rel_line in sorted(item for item in untracked_out.split("\0") if item):
            hasher.update(rel_line.encode("utf-8"))
            hasher.update(b"\0")
            abs_path = worktree_path / rel_line
            if abs_path.is_symlink():
                hasher.update(b"SYMLINK:")
                hasher.update(os.readlink(abs_path).encode("utf-8", errors="surrogateescape"))
            elif abs_path.is_file():
                hasher.update(b"FILE:")
                hasher.update(abs_path.read_bytes())
            else:
                hasher.update(b"OTHER")
            hasher.update(b"\0")
        return hasher.hexdigest()

    def report_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        """Optional non-fatal lifecycle projection hook (default no-op in `GitWorktreeSandbox`)."""
        _ = (worktree_path, status, comment, needs_attention)

    def attach_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """Optional non-fatal PR/MR reference hook (default no-op in `GitWorktreeSandbox`)."""
        _ = (worktree_path, url, kind)

    def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return optional ADE metadata (`ade_provider`, `ade_workspace_ref`); default `{}`."""
        _ = worktree_path
        return {}

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Check out existing `source_branch` without resetting it to `target_branch`."""
        self.worktrees_root.mkdir(parents=True, exist_ok=True)
        target_sha = self._resolve_target_sha(target_branch)
        source_sha = self._resolve_target_sha(source_branch)
        worktree_path = self.worktrees_root / spec_id.strip().upper()

        if worktree_path.exists():
            self.cleanup_worktree(worktree_path)

        self._run_git(["worktree", "prune"], check=False)
        local_proc = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{source_branch}"], check=False
        )
        if local_proc.returncode == 0 and local_proc.stdout.strip() == source_sha:
            self._run_git(["worktree", "add", str(worktree_path), source_branch], check=True)
        else:
            self._run_git(
                ["worktree", "add", "-B", source_branch, str(worktree_path), source_sha],
                check=True,
            )

        head_sha = self.get_head_sha(worktree_path)
        merge_base_sha = self._run_git(
            ["merge-base", target_sha, head_sha],
            cwd=worktree_path,
        ).stdout.strip()
        return worktree_path, merge_base_sha, head_sha

    def check_branch_mergeability(
        self, source_branch: str, target_branch: str
    ) -> tuple[bool, list[str], int]:
        """Return `(mergeable, conflict_files, commits_ahead)` for `target..source`."""
        target_sha = self._resolve_target_sha(target_branch)
        try:
            source_sha = self._resolve_target_sha(source_branch)
        except WorkspaceError:
            commit_proc = self._run_git(
                ["rev-parse", "--verify", f"{source_branch}^{{commit}}"],
                check=False,
            )
            if commit_proc.returncode != 0 or not commit_proc.stdout.strip():
                raise
            source_sha = commit_proc.stdout.strip()
        count_proc = self._run_git(
            ["rev-list", "--count", f"{target_sha}..{source_sha}"],
            check=True,
        )
        commits_ahead = int(count_proc.stdout.strip())

        merge_proc = self._run_git(
            [
                "merge-tree",
                "--write-tree",
                "--name-only",
                "--no-messages",
                target_sha,
                source_sha,
            ],
            check=False,
        )
        if merge_proc.returncode == 0:
            return True, [], commits_ahead
        if merge_proc.returncode == 1:
            conflict_files = sorted(
                {line.strip() for line in merge_proc.stdout.splitlines()[1:] if line.strip()}
            )
            return False, conflict_files, commits_ahead
        detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
        raise WorkspaceError(
            f"git merge-tree failed for {source_branch!r} -> {target_branch!r}: {detail}"
        )

    def is_ancestor(self, ancestor_sha: str, target_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of `target_branch`."""
        if not ancestor_sha.strip() or not self.branch_exists(target_branch):
            return False
        target_sha = self._resolve_target_sha(target_branch)
        proc = self._run_git(
            ["merge-base", "--is-ancestor", ancestor_sha.strip(), target_sha],
            check=False,
        )
        return proc.returncode == 0

    def merge_target_into_worktree(
        self, worktree_path: Path, target_branch: str
    ) -> tuple[bool, str, str]:
        """Cleanly merge `target_branch` into `worktree_path` when `target_branch` moved ahead."""
        target_sha = self._resolve_target_sha(target_branch)
        head_sha = self.get_head_sha(worktree_path)
        anc = self._run_git(
            ["merge-base", "--is-ancestor", target_sha, head_sha],
            cwd=worktree_path,
            check=False,
        )
        if anc.returncode == 0:
            merge_base = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return True, merge_base, head_sha

        merge_proc = self._run_git(
            [
                "-c",
                f"user.name={self.author_name}",
                "-c",
                f"user.email={self.author_email}",
                "merge",
                "--no-edit",
                target_sha,
            ],
            cwd=worktree_path,
            check=False,
        )
        if merge_proc.returncode != 0:
            self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
            merge_base = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return False, merge_base, head_sha

        new_head = self.get_head_sha(worktree_path)
        new_base = self._run_git(
            ["merge-base", target_sha, new_head],
            cwd=worktree_path,
        ).stdout.strip()
        return True, new_base, new_head

    def collect_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        """Collect all committed, staged, unstaged, and untracked files since `base_sha`."""
        committed = self._run_git(
            ["diff", "--name-only", f"{base_sha}...HEAD"],
            cwd=worktree_path,
        ).stdout.splitlines()
        unstaged = self._run_git(
            ["diff", "--name-only", "HEAD"],
            cwd=worktree_path,
        ).stdout.splitlines()
        staged = self._run_git(
            ["diff", "--name-only", "--cached"],
            cwd=worktree_path,
        ).stdout.splitlines()
        untracked = self._run_git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=worktree_path,
        ).stdout.splitlines()
        combined = {*committed, *unstaged, *staged, *untracked}
        return sorted(item.strip() for item in combined if item.strip())

    def check_path_boundaries(
        self, worktree_path: Path, base_sha: str, spec: SpecContract
    ) -> PathBoundaryCheck:
        """Inspect diff paths against `spec.allowed_paths` and project `protected_paths`."""
        changed = self.collect_changed_files(worktree_path, base_sha)
        return evaluate_path_boundaries(
            changed_files=changed,
            protected_paths=self.protected_paths,
            allowed_paths=spec.allowed_paths,
            authorized_protected_paths=spec.authorized_protected_paths,
        )

    def commit_all(self, worktree_path: Path, message: str) -> str:
        """Stage and commit worktree modifications with hooks disabled, returning HEAD SHA."""
        status = self._run_git(["status", "--porcelain"], cwd=worktree_path).stdout.strip()
        if status:
            self._run_git(["add", "-A"], cwd=worktree_path)
            self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "commit",
                    "-m",
                    message,
                ],
                cwd=worktree_path,
            )
        return self.get_head_sha(worktree_path)

    def get_diff(self, worktree_path: Path, base_sha: str) -> str:
        """Return unified diff between `base_sha` and worktree state including untracked files."""
        parts: list[str] = []
        tracked = self._run_git(
            ["diff", base_sha],
            cwd=worktree_path,
        ).stdout
        if tracked:
            parts.append(tracked)

        untracked_out = self._run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            cwd=worktree_path,
        ).stdout
        for rel_line in sorted(item for item in untracked_out.split("\0") if item):
            untracked_diff = self._run_git(
                ["diff", "--no-index", "--", "/dev/null", rel_line],
                cwd=worktree_path,
                check=False,
            ).stdout
            if untracked_diff:
                parts.append(untracked_diff)

        return "\n".join(part.rstrip("\n") for part in parts if part) + ("\n" if parts else "")

    def get_head_sha(self, worktree_path: Path) -> str:
        """Return full HEAD commit SHA inside `worktree_path`."""
        return self._run_git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()

    def run_verify(self, worktree_path: Path, verify_cmd: str) -> CommandExecutionResult:
        """Execute `verify_cmd` inside `worktree_path` with sanitized environment variables."""
        extra_env: dict[str, str] = {
            "FORGECRUISE_WORKTREE_DIR": str(worktree_path),
            "FORGECRUISE_REPO_DIR": str(self.repo_root),
        }
        if self.state_dir is not None:
            extra_env["FORGECRUISE_STATE_DIR"] = str(self.state_dir)
        if self.project_id:
            extra_env["FORGECRUISE_PROJECT_ID"] = self.project_id

        env = build_sanitized_env(
            include_engine_python=self.include_engine_python,
            extra_env=extra_env,
        )
        if self.prepend_worktree_pythonpath:
            existing_pp = env.get("PYTHONPATH", "").strip()
            env["PYTHONPATH"] = (
                f"{worktree_path}{os.pathsep}{existing_pp}" if existing_pp else str(worktree_path)
            )

        start = time.monotonic()
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", verify_cmd],
                cwd=worktree_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.verify_timeout_sec,
                check=False,
            )
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
                duration_ms=elapsed_ms,
            )
        except subprocess.TimeoutExpired as exc:
            elapsed_ms = int((time.monotonic() - start) * 1000)
            return CommandExecutionResult(
                command=verify_cmd,
                exit_code=124,
                stdout=exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or ""),
                stderr=f"Verification timed out after {self.verify_timeout_sec}s",
                duration_ms=elapsed_ms,
            )

    def run_verify_with_trial_merge(
        self, worktree_path: Path, target_branch: str, verify_cmd: str
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against a detached trial-merge with `target_branch` when behind."""
        target_sha = self._resolve_target_sha(target_branch)
        head_sha = self.get_head_sha(worktree_path)
        anc = self._run_git(
            ["merge-base", "--is-ancestor", target_sha, head_sha],
            cwd=worktree_path,
            check=False,
        )
        if anc.returncode == 0:
            return self.run_verify(worktree_path, verify_cmd)

        branch_proc = self._run_git(
            ["symbolic-ref", "--short", "-q", "HEAD"],
            cwd=worktree_path,
            check=False,
        )
        original_branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None

        try:
            self._run_git(["checkout", "--detach", head_sha], cwd=worktree_path, check=True)
            merge_proc = self._run_git(
                [
                    "-c",
                    f"user.name={self.author_name}",
                    "-c",
                    f"user.email={self.author_email}",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    target_sha,
                ],
                cwd=worktree_path,
                check=False,
            )
            if merge_proc.returncode != 0:
                self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
                detail = merge_proc.stderr.strip() or merge_proc.stdout.strip()
                return CommandExecutionResult(
                    command=verify_cmd,
                    exit_code=1,
                    stdout=merge_proc.stdout,
                    stderr=f"Trial merge with {target_branch!r} failed: {detail}",
                    duration_ms=0,
                )
            return self.run_verify(worktree_path, verify_cmd)
        finally:
            self._run_git(["merge", "--abort"], cwd=worktree_path, check=False)
            self._run_git(["reset", "--hard", head_sha], cwd=worktree_path, check=False)
            if original_branch:
                self._run_git(
                    ["checkout", "--force", original_branch],
                    cwd=worktree_path,
                    check=True,
                )
            else:
                self._run_git(
                    ["checkout", "--force", "--detach", head_sha],
                    cwd=worktree_path,
                    check=True,
                )

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an isolated worktree directory cleanly."""
        if worktree_path.exists():
            proc = self._run_git(
                ["worktree", "remove", "--force", str(worktree_path)],
                check=False,
            )
            if proc.returncode != 0 and worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
        self._run_git(["worktree", "prune"], check=False)
