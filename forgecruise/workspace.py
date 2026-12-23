"""Isolated Git worktree sandbox, hook/environment sanitizer, and deterministic path verifier."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from functools import cache
from pathlib import Path
from uuid import uuid4

from forgecruise.config import worktrees_dir_path
from forgecruise.models import (
    CommandExecutionResult,
    FileDiffStat,
    PathBoundaryCheck,
    SpecContract,
)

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


class GitRepoLocks:
    """Two-tier reentrant lock registry synchronizing shared Git repository mutations.

    Global lock ordering (must be strictly observed across all callers):
        ``merge_branch(target_branch)`` -> ``git_admin()`` -> ``spec_store`` -> ``runtime_store``

    - ``merge_branch(target_branch)`` serializes merges targeting the same branch while
      allowing merges targeting different branches to proceed concurrently.
    - ``git_admin()`` serializes short shared ``.git`` metadata operations such as
      ``worktree add/remove/prune``, ``git fetch``, ``git branch``, and ``update-ref``.
    """

    def __init__(self) -> None:
        self._admin_lock = threading.RLock()
        self._branch_registry_lock = threading.Lock()
        self._branch_locks: dict[str, threading.RLock] = {}

    def _get_branch_lock(self, target_branch: str) -> threading.RLock:
        key = target_branch.strip()
        with self._branch_registry_lock:
            lock = self._branch_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._branch_locks[key] = lock
            return lock

    @contextmanager
    def git_admin(self) -> Iterator[None]:
        """Acquire the reentrant lock guarding shared `.git` metadata operations."""
        with self._admin_lock:
            yield

    @contextmanager
    def merge_branch(self, target_branch: str) -> Iterator[None]:
        """Acquire the per-branch reentrant lock for merges targeting `target_branch`."""
        branch_lock = self._get_branch_lock(target_branch)
        with branch_lock:
            yield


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


def _normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path without stripping leading dots on dotfiles/dotdirs."""
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def match_repo_path_rule(rel_path: str, rule: str) -> bool:
    """Return True if `rel_path` matches directory prefix, exact path, or glob `rule`."""
    norm_path = _normalize_repo_rel_path(rel_path)
    norm_rule = _normalize_repo_rel_path(rule)
    if not norm_path or not norm_rule:
        return False

    if norm_rule.endswith("/"):
        return norm_path.startswith(norm_rule)

    if any(ch in norm_rule for ch in ("*", "?")):
        return bool(_glob_to_regex(norm_rule).match(norm_path))

    return norm_path == norm_rule or norm_path.startswith(f"{norm_rule}/")


def _segment_globs_intersect(pat_a: str, pat_b: str) -> bool:
    """Return True if two single-segment glob patterns (`*`, `?`, literals) share a match."""
    len_a = len(pat_a)
    len_b = len(pat_b)

    @cache
    def _dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i < len_a and pat_a[i] == "*":
            return _dp(i + 1, j) or (j < len_b and _dp(i, j + 1))
        if j < len_b and pat_b[j] == "*":
            return _dp(i, j + 1) or (i < len_a and _dp(i + 1, j))
        if i == len_a or j == len_b:
            return False
        if pat_a[i] == "?" or pat_b[j] == "?" or pat_a[i] == pat_b[j]:
            return _dp(i + 1, j + 1)
        return False

    return _dp(0, 0)


def _segments_may_overlap(segs_a: tuple[str, ...], segs_b: tuple[str, ...]) -> bool:
    """Return True if two path-segment pattern tuples (with `**` wildcards) can match a path."""
    len_a = len(segs_a)
    len_b = len(segs_b)

    @cache
    def _dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i < len_a and segs_a[i] == "**":
            return _dp(i + 1, j) or (j < len_b and _dp(i, j + 1))
        if j < len_b and segs_b[j] == "**":
            return _dp(i, j + 1) or (i < len_a and _dp(i + 1, j))
        if i == len_a or j == len_b:
            return False
        if _segment_globs_intersect(segs_a[i], segs_b[j]):
            return _dp(i + 1, j + 1)
        return False

    return _dp(0, 0)


def _rule_to_segments(norm_rule: str, *, other_norm: str) -> tuple[str, ...] | None:
    """Convert a normalized path rule into segment tokens, or None if inline `**` appears."""
    if norm_rule.endswith("/"):
        parts = [seg for seg in norm_rule.rstrip("/").split("/") if seg]
        if not parts:
            return None
        if any("**" in seg and seg != "**" for seg in parts):
            return None
        return (*parts, "*", "**")

    has_glob = any(ch in norm_rule for ch in ("*", "?"))
    parts = [seg for seg in norm_rule.split("/") if seg]
    if not parts:
        return None
    if not has_glob:
        last = parts[-1]
        looks_like_file = "." in last[1:]
        if looks_like_file and not other_norm.startswith(f"{norm_rule}/"):
            return tuple(parts)
        return (*parts, "**")

    if any("**" in seg and seg != "**" for seg in parts):
        return None
    return tuple(parts)


def _static_prefix_segments(norm_rule: str) -> list[str]:
    prefix: list[str] = []
    for seg in norm_rule.rstrip("/").split("/"):
        if not seg or "*" in seg or "?" in seg:
            break
        prefix.append(seg)
    return prefix


def _path_rules_may_overlap(rule_a: str, rule_b: str) -> bool:
    norm_a = _normalize_repo_rel_path(rule_a)
    norm_b = _normalize_repo_rel_path(rule_b)
    if not norm_a or not norm_b:
        return False

    has_glob_a = any(ch in norm_a for ch in ("*", "?"))
    has_glob_b = any(ch in norm_b for ch in ("*", "?"))
    if not has_glob_a and not has_glob_b:
        base_a = norm_a.rstrip("/")
        base_b = norm_b.rstrip("/")
        if not base_a or not base_b:
            return False
        return (
            base_a == base_b or base_a.startswith(f"{base_b}/") or base_b.startswith(f"{base_a}/")
        )

    segs_a = _rule_to_segments(norm_a, other_norm=norm_b)
    segs_b = _rule_to_segments(norm_b, other_norm=norm_a)
    if segs_a is not None and segs_b is not None:
        return _segments_may_overlap(segs_a, segs_b)

    # Conservative fallback for exotic inline `**` patterns (e.g. `foo/a**b.py`)
    prefix_a = _static_prefix_segments(norm_a)
    prefix_b = _static_prefix_segments(norm_b)
    return all(seg_a == seg_b for seg_a, seg_b in zip(prefix_a, prefix_b, strict=False))


def paths_may_overlap(paths_a: list[str], paths_b: list[str]) -> bool:
    """Return True if two `allowed_paths` rule lists can match a common repository path.

    Returns False when either list is empty (optimistic non-blocking for unrestricted Specs).
    Supports normalized directory prefixes, exact paths, dotfiles/dotdirs, and glob rules.
    """
    if not paths_a or not paths_b:
        return False
    norm_list_a = [norm for raw in paths_a if (norm := _normalize_repo_rel_path(raw))]
    norm_list_b = [norm for raw in paths_b if (norm := _normalize_repo_rel_path(raw))]
    if not norm_list_a or not norm_list_b:
        return False
    for rule_a in norm_list_a:
        for rule_b in norm_list_b:
            if _path_rules_may_overlap(rule_a, rule_b):
                return True
    return False


def evaluate_path_boundaries(
    *,
    changed_files: list[str],
    protected_paths: list[str],
    allowed_paths: list[str],
    authorized_protected_paths: list[str],
) -> PathBoundaryCheck:
    """Deterministically check changed files against `protected_paths` and `allowed_paths`."""
    deduped = sorted(
        {
            norm
            for item in changed_files
            if item.strip() and (norm := _normalize_repo_rel_path(item))
        }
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


def validate_poc_rel_test_path(rel_test_path: str) -> tuple[str, list[str]]:
    """Validate a PoC test path as a safe relative POSIX file path without traversal or `.git`."""
    cleaned = rel_test_path.strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned:
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: must be a non-empty relative POSIX path."
        )
    if cleaned.startswith("/") or cleaned.endswith("/"):
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: must be a relative file path."
        )
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: must be a relative file path."
        )

    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: path traversal or empty segments forbidden."
        )
    if ":" in parts[0]:
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: drive prefixes are forbidden."
        )
    if any(part.lower() == ".git" for part in parts):
        raise WorkspaceError(
            f"Invalid PoC test path {rel_test_path!r}: targeting '.git' is forbidden."
        )
    return "/".join(parts), parts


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
        repo_locks: GitRepoLocks | None = None,
        verify_semaphore: threading.Semaphore | None = None,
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
        self.repo_locks = repo_locks or GitRepoLocks()
        self.verify_semaphore = verify_semaphore

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", *args]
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

    def branch_exists(self, branch: str) -> bool:
        """Return True if `branch` exists in remote-tracking or local refs."""
        for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
            proc = self._run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0:
                return True
        return False

    def resolve_branch_sha(self, branch: str) -> str:
        """Resolve `origin/<branch>` or local `<branch>` tip SHA."""
        return self._resolve_target_sha(branch)

    def worktree_path_for(self, spec_id: str) -> Path:
        """Return the canonical isolated worktree directory path for `spec_id`."""
        return self.worktrees_root / spec_id.strip().upper()

    def _resolve_branch_worktree_conflict(self, branch_name: str, target_worktree: Path) -> None:
        """Clean stale internal worktrees holding `branch_name` or fail fast on external ones."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=False)
        if proc.returncode != 0:
            return

        target_ref = f"refs/heads/{branch_name}"
        entries: list[tuple[Path, str | None]] = []
        current_path: Path | None = None
        current_branch: str | None = None

        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if current_path is not None:
                    entries.append((current_path, current_branch))
                    current_path = None
                    current_branch = None
                continue
            if line.startswith("worktree "):
                if current_path is not None:
                    entries.append((current_path, current_branch))
                current_path = Path(line[len("worktree ") :].strip())
                current_branch = None
            elif line.startswith("branch "):
                current_branch = line[len("branch ") :].strip()

        if current_path is not None:
            entries.append((current_path, current_branch))

        resolved_root = self.worktrees_root.resolve()
        for wt_path, branch_ref in entries:
            if branch_ref != target_ref:
                continue
            resolved_wt = wt_path.resolve()
            if resolved_wt != resolved_root and resolved_wt.is_relative_to(resolved_root):
                self.cleanup_worktree(wt_path)
            else:
                raise WorkspaceError(
                    f"Cannot prepare worktree {target_worktree} for branch {branch_name!r}: "
                    f"branch is already checked out in worktree {wt_path}. "
                    "Switch or detach that worktree before retrying."
                )

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or reset an isolated Git worktree for `spec_id` off `target_branch`."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            base_sha = self._resolve_target_sha(target_branch)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            self._run_git(
                ["worktree", "add", "-B", branch_name, str(worktree_path), base_sha],
                check=True,
            )
            return worktree_path, base_sha

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Check out an existing remote/local branch into a clean worktree."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            # Validate target_branch before creating a worktree so errors do not leak worktrees
            self._resolve_target_sha(target_branch)
            branch_sha = self._resolve_target_sha(branch_name)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            local_proc = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                check=False,
            )
            if local_proc.returncode == 0 and local_proc.stdout.strip() == branch_sha:
                self._run_git(["worktree", "add", str(worktree_path), branch_name], check=True)
            else:
                self._run_git(
                    ["worktree", "add", "-B", branch_name, str(worktree_path), branch_sha],
                    check=True,
                )

            merge_base_sha = self.resolve_base_sha(worktree_path, target_branch)
            return worktree_path, merge_base_sha

    def resolve_base_sha(self, worktree_path: Path, target_branch: str) -> str:
        """Compute merge-base against `origin/<target_branch>` or `<target_branch>`."""
        target_sha: str | None = None
        for ref in (f"refs/remotes/origin/{target_branch}", f"refs/heads/{target_branch}"):
            proc = self._run_git(["rev-parse", "--verify", ref], cwd=worktree_path, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                target_sha = proc.stdout.strip()
                break
        if target_sha is None:
            raise WorkspaceError(
                f"Target branch {target_branch!r} does not exist for worktree {worktree_path}"
            )
        head_sha = self.get_head_sha(worktree_path)
        return self._run_git(
            ["merge-base", target_sha, head_sha],
            cwd=worktree_path,
            check=True,
        ).stdout.strip()

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Check out existing `source_branch` without resetting it to `target_branch`."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            target_sha = self._resolve_target_sha(target_branch)
            source_sha = self._resolve_target_sha(source_branch)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(source_branch, worktree_path)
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
        source_sha = self._resolve_target_sha(source_branch)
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
        """Return unified diff between `base_sha` and current worktree state."""
        return self._run_git(
            ["diff", base_sha],
            cwd=worktree_path,
        ).stdout

    def get_diff_between(
        self, worktree_path: Path, from_sha: str, to_sha: str
    ) -> tuple[str, list[str]]:
        """Return exact incremental `(delta_diff_text, delta_changed_files)` between two SHAs."""
        diff_text = self._run_git(
            ["diff", from_sha, to_sha],
            cwd=worktree_path,
        ).stdout
        raw_names = self._run_git(
            ["diff", "--name-only", from_sha, to_sha],
            cwd=worktree_path,
        ).stdout.splitlines()
        changed_files_set: set[str] = set()
        for item in raw_names:
            cleaned = item.strip().replace("\\", "/")
            while cleaned.startswith("./"):
                cleaned = cleaned[2:]
            if cleaned:
                changed_files_set.add(cleaned)
        return diff_text, sorted(changed_files_set)

    def get_diff_numstat(self, worktree_path: Path, base_sha: str) -> list[FileDiffStat]:
        """Compute deterministic per-file diff statistics (including untracked files)."""
        status_map: dict[str, str] = {}
        name_status_proc = self._run_git(
            ["diff", "--name-status", "-M", base_sha],
            cwd=worktree_path,
            check=False,
        )
        if name_status_proc.returncode == 0:
            for raw_line in name_status_proc.stdout.splitlines():
                parts = raw_line.split("\t")
                if len(parts) < 2:
                    continue
                code = parts[0].strip()
                if code.startswith("R") and len(parts) >= 3:
                    rel_path = parts[2].strip().replace("\\", "/")
                    status_map[rel_path] = "renamed"
                else:
                    rel_path = parts[1].strip().replace("\\", "/")
                    if code.startswith("A"):
                        status_map[rel_path] = "added"
                    elif code.startswith("D"):
                        status_map[rel_path] = "deleted"
                    else:
                        status_map[rel_path] = "modified"

        stats_by_path: dict[str, FileDiffStat] = {}
        numstat_proc = self._run_git(
            ["diff", "--numstat", "-M", base_sha],
            cwd=worktree_path,
            check=False,
        )
        if numstat_proc.returncode == 0:
            for raw_line in numstat_proc.stdout.splitlines():
                parts = raw_line.split("\t")
                if len(parts) < 3:
                    continue
                add_raw, del_raw = parts[0].strip(), parts[1].strip()
                raw_path = parts[2].strip()
                if " => " in raw_path:
                    # Handle git numstat rename notation e.g. a/{old => new}.py or old => new
                    if "{" in raw_path and "}" in raw_path:
                        prefix, rest = raw_path.split("{", 1)
                        inner, suffix = rest.split("}", 1)
                        new_part = inner.split(" => ", 1)[1]
                        raw_path = f"{prefix}{new_part}{suffix}".replace("//", "/")
                    else:
                        raw_path = raw_path.split(" => ", 1)[1]
                rel_path = raw_path.replace("\\", "/")
                while rel_path.startswith("./"):
                    rel_path = rel_path[2:]
                if not rel_path:
                    continue
                additions = int(add_raw) if add_raw.isdigit() else 0
                deletions = int(del_raw) if del_raw.isdigit() else 0
                file_status = status_map.get(rel_path, "modified")
                if file_status not in {"added", "modified", "deleted", "renamed"}:
                    file_status = "modified"
                stats_by_path[rel_path] = FileDiffStat(
                    path=rel_path,
                    additions=additions,
                    deletions=deletions,
                    status=file_status,  # type: ignore[arg-type]
                )

        untracked_proc = self._run_git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=worktree_path,
            check=False,
        )
        if untracked_proc.returncode == 0:
            for raw_line in untracked_proc.stdout.splitlines():
                rel_path = raw_line.strip().replace("\\", "/")
                while rel_path.startswith("./"):
                    rel_path = rel_path[2:]
                if not rel_path or rel_path in stats_by_path:
                    continue
                target = worktree_path / rel_path
                line_count = 0
                if target.is_file() and not target.is_symlink():
                    try:
                        if target.stat().st_size <= 2 * 1024 * 1024:
                            content = target.read_text(encoding="utf-8", errors="ignore")
                            line_count = len(content.splitlines())
                    except OSError:
                        line_count = 0
                stats_by_path[rel_path] = FileDiffStat(
                    path=rel_path,
                    additions=line_count,
                    deletions=0,
                    status="added",
                )

        return sorted(stats_by_path.values(), key=lambda item: item.path)

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return deterministic SHA-256 digest over HEAD, status, and working-tree diff."""
        head_sha = self.get_head_sha(worktree_path)
        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all"],
            cwd=worktree_path,
        ).stdout
        diff_head = self._run_git(["diff", "HEAD"], cwd=worktree_path).stdout
        diff_cached = self._run_git(["diff", "--cached"], cwd=worktree_path).stdout
        untracked = sorted(
            line.strip()
            for line in self._run_git(
                ["ls-files", "--others", "--exclude-standard"],
                cwd=worktree_path,
            ).stdout.splitlines()
            if line.strip()
        )
        hasher = hashlib.sha256()
        for label, part in (
            ("HEAD", head_sha),
            ("STATUS", status_out),
            ("DIFF_HEAD", diff_head),
            ("DIFF_CACHED", diff_cached),
        ):
            hasher.update(label.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(part.encode("utf-8"))
            hasher.update(b"\0")
        for rel in untracked:
            target = worktree_path / rel
            hasher.update(b"UNTRACKED\0")
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            if target.is_symlink():
                hasher.update(os.readlink(target).encode("utf-8", errors="surrogateescape"))
            elif target.is_file():
                hasher.update(target.read_bytes())
            hasher.update(b"\0")
        return hasher.hexdigest()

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

        sem_ctx = self.verify_semaphore if self.verify_semaphore is not None else nullcontext()
        with sem_ctx:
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

    def run_ephemeral_poc_test(
        self,
        worktree_path: Path,
        head_sha: str,
        *,
        rel_test_path: str,
        test_content: str,
        test_cmd: str,
        timeout_sec: int = 120,
    ) -> CommandExecutionResult:
        """Execute a proposed PoC test in an isolated detached scratch worktree and clean up."""
        _ = worktree_path
        norm_rel, parts = validate_poc_rel_test_path(rel_test_path)
        cleaned_cmd = test_cmd.strip()
        if not cleaned_cmd:
            raise WorkspaceError("PoC test_cmd cannot be empty.")
        effective_timeout = max(1, int(timeout_sec))

        base_state_dir = self.state_dir or self.worktrees_root.parent
        scratch_root = base_state_dir / "poc-scratch"
        scratch_root.mkdir(parents=True, exist_ok=True)
        scratch_dir = scratch_root / uuid4().hex

        try:
            with self.repo_locks.git_admin():
                self._run_git(
                    ["worktree", "add", "--detach", str(scratch_dir), head_sha],
                    check=True,
                )
            resolved_root = scratch_dir.resolve()
            cur = scratch_dir
            for part in parts:
                cur = cur / part
                if cur.is_symlink():
                    raise WorkspaceError(
                        f"PoC test path {rel_test_path!r} targets or traverses a symlink."
                    )
                if cur.exists():
                    resolved_cur = cur.resolve()
                    if not resolved_cur.is_relative_to(resolved_root):
                        raise WorkspaceError(
                            f"PoC test path {rel_test_path!r} escapes scratch worktree root."
                        )

            target_path = scratch_dir / norm_rel
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if target_path.is_symlink():
                raise WorkspaceError(
                    f"PoC test path {rel_test_path!r} targets a symlink inside scratch worktree."
                )
            if target_path.is_dir():
                raise WorkspaceError(
                    f"PoC test path {rel_test_path!r} points to an existing directory."
                )
            resolved_target = target_path.resolve()
            if resolved_target == resolved_root or not resolved_target.is_relative_to(
                resolved_root
            ):
                raise WorkspaceError(
                    f"PoC test path {rel_test_path!r} escapes scratch worktree root."
                )
            target_path.write_text(test_content, encoding="utf-8")

            extra_env: dict[str, str] = {
                "FORGECRUISE_WORKTREE_DIR": str(scratch_dir),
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
                    f"{scratch_dir}{os.pathsep}{existing_pp}" if existing_pp else str(scratch_dir)
                )

            start = time.monotonic()
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-c", cleaned_cmd],
                    cwd=scratch_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=effective_timeout,
                    check=False,
                )
                elapsed_ms = int((time.monotonic() - start) * 1000)
                return CommandExecutionResult(
                    command=cleaned_cmd,
                    exit_code=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                    duration_ms=elapsed_ms,
                )
            except subprocess.TimeoutExpired as exc:
                elapsed_ms = int((time.monotonic() - start) * 1000)
                return CommandExecutionResult(
                    command=cleaned_cmd,
                    exit_code=124,
                    stdout=exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or ""),
                    stderr=f"PoC test timed out after {effective_timeout}s",
                    duration_ms=elapsed_ms,
                )
        finally:
            with self.repo_locks.git_admin():
                if scratch_dir.exists():
                    proc_rm = self._run_git(
                        ["worktree", "remove", "--force", str(scratch_dir)],
                        check=False,
                    )
                    if proc_rm.returncode != 0 and scratch_dir.exists():
                        shutil.rmtree(scratch_dir, ignore_errors=True)
                self._run_git(["worktree", "prune"], check=False)

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an isolated worktree directory cleanly."""
        with self.repo_locks.git_admin():
            if worktree_path.exists():
                proc = self._run_git(
                    ["worktree", "remove", "--force", str(worktree_path)],
                    check=False,
                )
                if proc.returncode != 0 and worktree_path.exists():
                    shutil.rmtree(worktree_path, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)

    def report_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        """No-op lifecycle projection hook for plain Git worktrees."""
        _ = (worktree_path, status, comment, needs_attention)

    def attach_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """No-op PR/MR reference URL attachment hook for plain Git worktrees."""
        _ = (worktree_path, url, kind)

    def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return empty ADE metadata mapping for plain Git worktrees."""
        _ = worktree_path
        return {}
