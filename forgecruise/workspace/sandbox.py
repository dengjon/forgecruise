"""Focused `GitWorktreeSandbox` owning worktree lifecycle, Git primitives, and delegation."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from forgecruise.config import (
    DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
    DEFAULT_VERIFY_TIMEOUT_SEC,
    BoundaryPolicyConfig,
    SubmoduleMode,
    validate_submodule_mirrors,
    validate_verify_cache_dir,
    validate_verify_env_allowlist,
    validate_verify_env_passthrough,
    validate_verify_proxy_url,
    worktrees_dir_path,
)
from forgecruise.models import (
    ApprovedPathBlob,
    BoundaryApprovalGrant,
    BoundaryNonWaivableReason,
    CommandExecutionResult,
    DiffBudgetStats,
    DiffManifestEntry,
    PathBoundaryCheck,
    SpecContract,
)
from forgecruise.verify_executors import (
    HostVerifyExecutor,
    VerifyExecutor,
)
from forgecruise.workspace import (
    boundaries as _boundaries,
)
from forgecruise.workspace import (
    conflict_merge as _conflict_merge,
)
from forgecruise.workspace import (
    submodules as _submodules,
)
from forgecruise.workspace import (
    verify as _verify,
)
from forgecruise.workspace.boundaries import (
    _BUILD_DIRS,
    _MAX_UNTRACKED_LINECOUNT_BYTES,
    _PYTHON_CACHES,
    _display_path,
    _normalize_repo_rel_path,
    _RawDiffRecord,
    snapshot_path_blobs,
    verify_boundary_grant,
)
from forgecruise.workspace.conflict_merge import (
    ActiveConflictMerge,
    ConflictCommitResult,
    ConflictMergeStartResult,
    ConflictStageResult,
    MergeTreeProbeResult,
)
from forgecruise.workspace.processes import (
    GitRepoLocks,
    WorkspaceError,
    _make_scratch_tree_writable,
    _run_git_hardened,
    _split_nul_paths,
    _validate_pinned_rev,
)
from forgecruise.workspace.submodules import (
    _SUBMODULE_MAX_DEPTH,
    _PlannedSubmodule,
)
from forgecruise.workspace.verify import (
    _EPHEMERAL_VERIFY_HOME_SENTINEL,
    VerifyContext,
    _CheckoutGitSnapshot,
    _VerifySlotAllocator,
)


class GitWorktreeSandbox:
    """Control-plane isolated Git worktree sandbox enforcing hook disabling & clean env."""

    _MAX_UNTRACKED_LINECOUNT_BYTES: int = _MAX_UNTRACKED_LINECOUNT_BYTES
    _PYTHON_CACHES = _PYTHON_CACHES
    _BUILD_DIRS = _BUILD_DIRS
    _EPHEMERAL_VERIFY_HOME_SENTINEL = _EPHEMERAL_VERIFY_HOME_SENTINEL

    def __init__(
        self,
        repo_root: Path,
        *,
        protected_paths: list[str],
        boundary_policy: BoundaryPolicyConfig | None = None,
        worktrees_root: Path | None = None,
        state_dir: Path | None = None,
        verify_scratch_root: Path | None = None,
        verify_executor: VerifyExecutor | None = None,
        project_id: str | None = None,
        include_engine_python: bool = True,
        prepend_worktree_pythonpath: bool = False,
        git_bin: str = "git",
        git_timeout_sec: int = 120,
        verify_timeout_sec: int = DEFAULT_VERIFY_TIMEOUT_SEC,
        verify_idle_timeout_sec: int = DEFAULT_VERIFY_IDLE_TIMEOUT_SEC,
        verify_env_allowlist: Sequence[str] | None = None,
        verify_env_passthrough: Sequence[str] | None = None,
        verify_env_forbidden_keys: Sequence[str] | None = None,
        verify_proxy_url: str | None = None,
        verify_cache_dir: str | None = None,
        verify_transient_retries: int = 0,
        verify_total_budget_sec: int | None = None,
        verify_retry_backoff_sec: float = 2.0,
        submodules: SubmoduleMode | str = SubmoduleMode.NONE,
        submodule_mirrors: Mapping[str, str] | None = None,
        author_name: str = "ForgeCruise Agent",
        author_email: str = "agent@forgecruise.local",
        repo_locks: GitRepoLocks | None = None,
        verify_semaphore: threading.Semaphore | None = None,
    ) -> None:
        if isinstance(verify_transient_retries, bool) or not (0 <= verify_transient_retries <= 3):
            raise WorkspaceError("Invalid verify_transient_retries: expected integer in 0..3.")
        if (
            isinstance(verify_idle_timeout_sec, bool)
            or not isinstance(verify_idle_timeout_sec, int)
            or verify_idle_timeout_sec < 0
        ):
            raise WorkspaceError("Invalid verify_idle_timeout_sec: expected non-negative integer.")
        if verify_total_budget_sec is not None and (
            isinstance(verify_total_budget_sec, bool) or verify_total_budget_sec < 1
        ):
            raise WorkspaceError("Invalid verify_total_budget_sec: expected positive integer.")
        validated_allowlist = validate_verify_env_allowlist(
            verify_env_allowlist, err_cls=WorkspaceError
        )
        normalized_forbidden = tuple(
            dict.fromkeys(
                key.strip()
                for key in (verify_env_forbidden_keys or ())
                if isinstance(key, str) and key.strip()
            )
        )
        validated_passthrough = validate_verify_env_passthrough(
            verify_env_passthrough,
            extra_forbidden_keys=normalized_forbidden,
            err_cls=WorkspaceError,
        )
        validated_proxy = (
            validate_verify_proxy_url(
                verify_proxy_url, key_name="verify_proxy_url", err_cls=WorkspaceError
            )
            if verify_proxy_url is not None
            else None
        )
        validated_cache = (
            validate_verify_cache_dir(
                verify_cache_dir, key_name="verify_cache_dir", err_cls=WorkspaceError
            )
            if verify_cache_dir is not None
            else None
        )
        try:
            validated_submodules = (
                submodules
                if isinstance(submodules, SubmoduleMode)
                else SubmoduleMode(str(submodules).strip().lower())
            )
        except ValueError as exc:
            raise WorkspaceError(
                f"Invalid submodules mode {submodules!r}: expected 'none', 'init', or 'recursive'."
            ) from exc
        validated_mirrors = validate_submodule_mirrors(submodule_mirrors, err_cls=WorkspaceError)
        self.repo_root = repo_root
        self.protected_paths = list(protected_paths)
        self.boundary_policy = boundary_policy or BoundaryPolicyConfig()
        self.worktrees_root = worktrees_root or worktrees_dir_path(repo_root)
        self.state_dir = state_dir
        base_scratch_parent = state_dir or self.worktrees_root.parent
        self.verify_scratch_root = (
            verify_scratch_root
            if verify_scratch_root is not None
            else (base_scratch_parent / "trial-merge-scratch")
        )
        self.verify_executor: VerifyExecutor = (
            verify_executor if verify_executor is not None else HostVerifyExecutor()
        )
        self.project_id = project_id
        self.include_engine_python = include_engine_python
        self.prepend_worktree_pythonpath = prepend_worktree_pythonpath
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.git_timeout_sec = git_timeout_sec
        self.verify_timeout_sec = verify_timeout_sec
        self.verify_idle_timeout_sec = verify_idle_timeout_sec
        self.verify_env_allowlist: tuple[str, ...] = tuple(validated_allowlist)
        self.verify_env_passthrough: tuple[str, ...] = tuple(validated_passthrough)
        self.verify_env_forbidden_keys: tuple[str, ...] = normalized_forbidden
        self.verify_proxy_url = validated_proxy
        self.verify_cache_dir = validated_cache
        self.verify_transient_retries = verify_transient_retries
        self.verify_total_budget_sec = verify_total_budget_sec
        self.verify_retry_backoff_sec = max(0.0, float(verify_retry_backoff_sec))
        self.submodules: SubmoduleMode = validated_submodules
        self.submodule_mirrors: dict[str, str] = validated_mirrors
        self.author_name = author_name
        self.author_email = author_email
        self.repo_locks = repo_locks or GitRepoLocks()
        self.verify_semaphore = verify_semaphore
        self._verify_slot_allocator = _VerifySlotAllocator()

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        timeout_sec: float | None = None,
        stdin_text: str | None = None,
        filesystem_io: bool = False,
        preserve_newlines: bool = False,
        literal_pathspecs: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        effective_timeout = self.git_timeout_sec if timeout_sec is None else timeout_sec
        return _run_git_hardened(
            args,
            cwd=cwd or self.repo_root,
            git_bin=self.git_bin,
            check=check,
            timeout_sec=effective_timeout,
            stdin_text=stdin_text,
            filesystem_io=filesystem_io,
            preserve_newlines=preserve_newlines,
            literal_pathspecs=literal_pathspecs,
        )

    # -- Submodule delegation -------------------------------------------------

    def _validate_git_mirror_dir(self, raw_mirror: str, *, rel_path: str) -> Path:
        return _submodules.validate_git_mirror_dir(self, raw_mirror, rel_path=rel_path)

    def _top_level_gitlink_paths(self, rev: str, *, cwd: Path | None = None) -> set[str]:
        return _submodules.top_level_gitlink_paths(self, rev, cwd=cwd)

    def _index_stage0_gitlinks(self, worktree_path: Path) -> list[tuple[str, str]]:
        return _submodules.index_stage0_gitlinks(self, worktree_path)

    def _plan_submodules_from_top_gitlinks(
        self,
        top_gitlinks: Sequence[tuple[str, str]],
        *,
        ancestor_oids: frozenset[str],
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        return _submodules.plan_submodules_from_top_gitlinks(
            self,
            top_gitlinks,
            ancestor_oids=ancestor_oids,
            max_depth=max_depth,
        )

    def _plan_submodules(
        self,
        rev: str,
        *,
        cwd: Path | None = None,
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        return _submodules.plan_submodules(self, rev, cwd=cwd, max_depth=max_depth)

    def _plan_index_submodules(
        self,
        worktree_path: Path,
        *,
        ancestor_oids: frozenset[str],
        max_depth: int = _SUBMODULE_MAX_DEPTH,
    ) -> list[_PlannedSubmodule]:
        return _submodules.plan_index_submodules(
            self,
            worktree_path,
            ancestor_oids=ancestor_oids,
            max_depth=max_depth,
        )

    def _prune_dropped_submodule_dirs(
        self,
        worktree_path: Path,
        *,
        prior_paths: Iterable[str],
        keep_paths: set[str],
    ) -> None:
        _submodules.prune_dropped_submodule_dirs(
            self,
            worktree_path,
            prior_paths=prior_paths,
            keep_paths=keep_paths,
        )

    def _assemble_submodules_for_worktree(
        self,
        worktree_path: Path,
        rev: str,
        *,
        plan: Sequence[_PlannedSubmodule] | None = None,
    ) -> None:
        _submodules.assemble_submodules_for_worktree(self, worktree_path, rev, plan=plan)

    def _assemble_submodules_archive(
        self,
        checkout_path: Path,
        rev: str,
        *,
        plan: Sequence[_PlannedSubmodule] | None = None,
    ) -> None:
        _submodules.assemble_submodules_archive(self, checkout_path, rev, plan=plan)

    # -- Worktree & branch lifecycle -----------------------------------------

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

    def resolve_local_branch_sha(self, branch: str) -> str:
        """Resolve strictly local `refs/heads/<branch>` tip SHA (never `origin/<branch>`)."""
        cleaned = branch.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid local branch name: {branch!r}")
        local_ref = f"refs/heads/{cleaned}"
        proc = self._run_git(["rev-parse", "--verify", f"{local_ref}^{{commit}}"], check=False)
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise WorkspaceError(
                f"Local branch {cleaned!r} does not exist in {self.repo_root}: {detail}"
            )
        return proc.stdout.strip()

    def worktree_path_for(self, spec_id: str) -> Path:
        """Return the canonical isolated worktree directory path for `spec_id`."""
        return self.worktrees_root / spec_id.strip().upper()

    def _list_git_worktrees(self, *, check: bool = False) -> list[tuple[Path, str | None]]:
        """Parse `git worktree list --porcelain` into `(worktree_path, branch_ref)` pairs."""
        proc = self._run_git(["worktree", "list", "--porcelain"], check=check)
        if proc.returncode != 0:
            return []

        entries: list[tuple[Path, str | None]] = []
        current_path: Path | None = None
        current_branch: str | None = None

        for raw_line in proc.stdout.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                if current_path is not None:
                    entries.append((current_path, current_branch))
                    current_path = None
                    current_branch = None
                continue
            if line.startswith("worktree "):
                if current_path is not None:
                    entries.append((current_path, current_branch))
                current_path = Path(line[len("worktree ") :])
                current_branch = None
            elif line.startswith("branch "):
                current_branch = line[len("branch ") :].strip()

        if current_path is not None:
            entries.append((current_path, current_branch))
        return entries

    def _resolve_branch_worktree_conflict(self, branch_name: str, target_worktree: Path) -> None:
        """Clean stale internal worktrees holding `branch_name` or fail fast on external ones."""
        entries = self._list_git_worktrees(check=False)
        if not entries:
            return

        target_ref = f"refs/heads/{branch_name}"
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

    def create_new_worktree(self, task_id: str, branch_name: str, base_sha: str) -> Path:
        """Create a brand-new worktree via `-b` (never `-B`), failing closed on conflicts."""
        cleaned_task_id = task_id.strip()
        if (
            not cleaned_task_id
            or cleaned_task_id in {".", ".."}
            or "/" in cleaned_task_id
            or "\\" in cleaned_task_id
            or "\x00" in cleaned_task_id
        ):
            raise WorkspaceError(f"Invalid task_id for worktree creation: {task_id!r}")

        cleaned_branch = branch_name.strip()
        if (
            not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            raise WorkspaceError(f"Invalid branch_name for worktree creation: {branch_name!r}")

        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")

        with self.repo_locks.git_admin():
            if self.worktrees_root.is_symlink():
                raise WorkspaceError(
                    f"Refusing to create worktree under symlinked root: {self.worktrees_root}"
                )
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            resolved_root = self.worktrees_root.resolve(strict=True)
            worktree_path = self.worktree_path_for(cleaned_task_id)
            if worktree_path.parent.resolve() != resolved_root:
                raise WorkspaceError(
                    f"Worktree path {worktree_path} escapes configured root {resolved_root}"
                )
            if worktree_path.is_symlink() or worktree_path.exists():
                raise WorkspaceError(
                    f"Refusing to overwrite existing worktree path: {worktree_path}"
                )

            existing_branch = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{cleaned_branch}"],
                check=False,
            )
            if existing_branch.returncode == 0:
                raise WorkspaceError(
                    f"Refusing to overwrite existing local branch {cleaned_branch!r}"
                )

            self._run_git(
                ["rev-parse", "--verify", f"{cleaned_base}^{{commit}}"],
                check=True,
            )
            self._run_git(
                ["worktree", "add", "-b", cleaned_branch, "--", str(worktree_path), cleaned_base],
                check=True,
            )
            return worktree_path

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or reset an isolated Git worktree for `spec_id` off `target_branch`."""
        with self.repo_locks.git_admin():
            self.worktrees_root.mkdir(parents=True, exist_ok=True)
            base_sha = self._resolve_target_sha(target_branch)
            submodule_plan = self._plan_submodules(base_sha)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            self._run_git(
                ["worktree", "add", "-B", branch_name, "--", str(worktree_path), base_sha],
                check=True,
            )
            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, base_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise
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
            submodule_plan = self._plan_submodules(branch_sha)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(branch_name, worktree_path)
            local_proc = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                check=False,
            )
            if local_proc.returncode == 0 and local_proc.stdout.strip() == branch_sha:
                self._run_git(
                    ["worktree", "add", "--", str(worktree_path), branch_name], check=True
                )
            else:
                self._run_git(
                    ["worktree", "add", "-B", branch_name, "--", str(worktree_path), branch_sha],
                    check=True,
                )

            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, branch_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise

            merge_base_sha = self.resolve_base_sha(worktree_path, target_branch)
            return worktree_path, merge_base_sha

    def resolve_commit_oid(self, worktree_path: Path, rev: str) -> str:
        """Resolve and pin any Git revision/ref to a full 40-hex commit OID."""
        cleaned = self._validate_pinned_rev(rev, label="base_sha")
        proc = self._run_git(
            ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"],
            cwd=worktree_path,
            check=False,
        )
        oid = proc.stdout.strip()
        if (
            proc.returncode != 0
            or len(oid) != 40
            or any(c not in "0123456789abcdefABCDEF" for c in oid)
        ):
            raise WorkspaceError(f"Unable to resolve revision {rev!r} to a commit OID.")
        return oid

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
            submodule_plan = self._plan_submodules(source_sha)
            worktree_path = self.worktree_path_for(spec_id)

            if worktree_path.exists():
                self.cleanup_worktree(worktree_path)

            self._run_git(["worktree", "prune"], check=False)
            self._resolve_branch_worktree_conflict(source_branch, worktree_path)
            local_proc = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{source_branch}"], check=False
            )
            if local_proc.returncode == 0 and local_proc.stdout.strip() == source_sha:
                self._run_git(
                    ["worktree", "add", "--", str(worktree_path), source_branch], check=True
                )
            else:
                self._run_git(
                    ["worktree", "add", "-B", source_branch, "--", str(worktree_path), source_sha],
                    check=True,
                )

            if submodule_plan:
                try:
                    self._assemble_submodules_for_worktree(
                        worktree_path, source_sha, plan=submodule_plan
                    )
                except Exception:
                    self.cleanup_worktree(worktree_path)
                    raise

            head_sha = self.get_head_sha(worktree_path)
            merge_base_sha = self._run_git(
                ["merge-base", target_sha, head_sha],
                cwd=worktree_path,
            ).stdout.strip()
            return worktree_path, merge_base_sha, head_sha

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

    def is_local_ancestor(self, ancestor_sha: str, base_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of local `refs/heads/<base_branch>`."""
        cleaned_sha = ancestor_sha.strip()
        cleaned_branch = base_branch.strip()
        if (
            not cleaned_sha
            or cleaned_sha.startswith("-")
            or "\x00" in cleaned_sha
            or any(ch.isspace() for ch in cleaned_sha)
            or not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            return False
        proc = self._run_git(
            ["merge-base", "--is-ancestor", cleaned_sha, f"refs/heads/{cleaned_branch}"],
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

        prior_submodule_paths = (
            self._top_level_gitlink_paths(head_sha, cwd=worktree_path)
            if self.submodules != SubmoduleMode.NONE
            else set()
        )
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
        if self.submodules != SubmoduleMode.NONE:
            try:
                plan = self._plan_submodules(new_head, cwd=worktree_path)
                self._prune_dropped_submodule_dirs(
                    worktree_path,
                    prior_paths=prior_submodule_paths,
                    keep_paths={entry.rel_path for entry in plan},
                )
                if plan:
                    self._assemble_submodules_for_worktree(worktree_path, new_head, plan=plan)
            except Exception:
                _make_scratch_tree_writable(worktree_path)
                self._run_git(["reset", "--hard", head_sha], cwd=worktree_path, check=False)
                self._run_git(["clean", "-ffd"], cwd=worktree_path, check=False)
                with suppress(Exception):
                    self._assemble_submodules_for_worktree(worktree_path, head_sha)
                raise
        new_base = self._run_git(
            ["merge-base", target_sha, new_head],
            cwd=worktree_path,
        ).stdout.strip()
        return True, new_base, new_head

    # -- Conflict-merge delegation -------------------------------------------

    def probe_merge_tree(
        self,
        target_sha: str,
        head_sha: str,
        *,
        cwd: Path | None = None,
    ) -> MergeTreeProbeResult:
        """Run hook-disabled NUL-delimited `git merge-tree` classifying `clean|conflict|error`."""
        return _conflict_merge.probe_merge_tree(self, target_sha, head_sha, cwd=cwd)

    def check_branch_mergeability(
        self, source_branch: str, target_branch: str
    ) -> tuple[bool, list[str], int]:
        """Return `(mergeable, conflict_files, commits_ahead)` for `target..source`."""
        return _conflict_merge.check_branch_mergeability(self, source_branch, target_branch)

    def _read_git_dir(self, worktree_path: Path) -> Path | None:
        return _conflict_merge.read_git_dir(self, worktree_path)

    def _read_merge_head(self, worktree_path: Path) -> str | None:
        return _conflict_merge.read_merge_head(self, worktree_path)

    def _is_self_owned_clean_worktree(self, worktree_path: Path) -> str | None:
        return _conflict_merge.is_self_owned_clean_worktree(self, worktree_path)

    def _read_tree_blob_oids(
        self, worktree_path: Path, commit_sha: str, paths: Sequence[str]
    ) -> dict[str, str]:
        return _conflict_merge._read_tree_blob_oids(self, worktree_path, commit_sha, paths)

    def _list_unmerged_entries(self, worktree_path: Path) -> dict[str, dict[int, tuple[str, str]]]:
        return _conflict_merge.list_unmerged_entries(self, worktree_path)

    def _read_conflict_attrs(
        self, worktree_path: Path, paths: Sequence[str]
    ) -> tuple[dict[str, int] | None, str]:
        return _conflict_merge.read_conflict_attrs(self, worktree_path, paths)

    def _read_blob_bytes(self, worktree_path: Path, oid: str) -> bytes | None:
        return _conflict_merge.read_blob_bytes(self, worktree_path, oid)

    def _read_blob_text_at_rev(self, worktree_path: Path, rev: str, rel_path: str) -> str:
        return _conflict_merge.read_blob_text_at_rev(self, worktree_path, rev, rel_path)

    def _abort_owned_merge_if_matching(
        self, worktree_path: Path, *, expected_head_sha: str, expected_target_sha: str
    ) -> bool:
        return _conflict_merge.abort_owned_merge_if_matching(
            self,
            worktree_path,
            expected_head_sha=expected_head_sha,
            expected_target_sha=expected_target_sha,
        )

    def abort_conflict_merge(self, active_merge: ActiveConflictMerge) -> bool:
        """Abort ONLY our own in-progress conflict merge matching `(H, T)`."""
        return _conflict_merge.abort_conflict_merge(self, active_merge)

    def begin_conflict_merge(
        self,
        worktree_path: Path,
        target_sha: str,
        expected_head_sha: str,
    ) -> ConflictMergeStartResult:
        """Start `git merge --no-commit --no-ff <T>` in a clean worktree for bounded resolution."""
        return _conflict_merge.begin_conflict_merge(
            self, worktree_path, target_sha, expected_head_sha
        )

    def validate_and_stage_conflict_resolution(
        self,
        active_merge: ActiveConflictMerge,
        spec: SpecContract,
    ) -> ConflictStageResult:
        """Validate conflict-marker absence, stage resolved worktree, and check `T -> W`."""
        return _conflict_merge.validate_and_stage_conflict_resolution(self, active_merge, spec)

    def _isolate_post_commit_candidate(
        self,
        worktree_path: Path,
        *,
        original_head_sha: str,
        bad_candidate_sha: str,
        branch_ref: str | None,
    ) -> None:
        _conflict_merge.isolate_post_commit_candidate(
            self,
            worktree_path,
            original_head_sha=original_head_sha,
            bad_candidate_sha=bad_candidate_sha,
            branch_ref=branch_ref,
        )

    def commit_conflict_merge(
        self,
        active_merge: ActiveConflictMerge,
        *,
        expected_tree_oid: str,
        message: str,
    ) -> ConflictCommitResult:
        """Commit 2-parent merge commit and verify `tree == W` and `parents == [H, T]`."""
        return _conflict_merge.commit_conflict_merge(
            self,
            active_merge,
            expected_tree_oid=expected_tree_oid,
            message=message,
        )

    # -- Path-boundary delegation --------------------------------------------

    @staticmethod
    def _split_nul_paths(raw: str) -> list[str]:
        return _split_nul_paths(raw)

    def _contract_violations(
        self, spec: SpecContract, paths: Sequence[str]
    ) -> list[BoundaryNonWaivableReason]:
        return _boundaries.contract_violations(self, spec, paths)

    def _collect_raw_diff_records(
        self, worktree_path: Path, rev_args: list[str]
    ) -> list[_RawDiffRecord]:
        return _boundaries.collect_raw_diff_records(self, worktree_path, rev_args)

    def _ignored_boundary_inputs(self, worktree_path: Path) -> list[str]:
        return _boundaries.ignored_boundary_inputs(self, worktree_path)

    def _collect_ignored_porcelain_paths(self, worktree_path: Path) -> list[str]:
        return _boundaries.collect_ignored_porcelain_paths(self, worktree_path)

    def _collect_raw_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        return _boundaries.collect_raw_changed_files(self, worktree_path, base_sha)

    def _compute_diff_budget_stats(
        self,
        worktree_path: Path,
        base_sha: str,
        raw_untracked: list[str],
        files_changed: int,
    ) -> DiffBudgetStats:
        return _boundaries.compute_diff_budget_stats(
            self, worktree_path, base_sha, raw_untracked, files_changed
        )

    def snapshot_path_blobs(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        paths: list[str],
    ) -> list[ApprovedPathBlob]:
        """Snapshot exact literal Git blob OIDs and modes at `base_sha` and `head_sha`."""
        return snapshot_path_blobs(
            worktree_path,
            base_sha,
            head_sha,
            paths,
            git_bin=self.git_bin,
            timeout_sec=self.git_timeout_sec,
        )

    def verify_boundary_grant(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        spec_sha: str,
        policy_digest: str,
        grant: BoundaryApprovalGrant,
    ) -> set[str]:
        """Return ONLY exact literal paths whose blobs, modes, and commit lineage match `grant`."""
        return verify_boundary_grant(
            worktree_path,
            base_sha,
            head_sha,
            spec_sha,
            policy_digest,
            grant,
            git_bin=self.git_bin,
            timeout_sec=self.git_timeout_sec,
        )

    def collect_changed_files(self, worktree_path: Path, base_sha: str) -> list[str]:
        """Collect all committed, staged, unstaged, and untracked files since `base_sha`.

        Uses 2-dot `git diff --no-renames --name-only -z <base_sha>` (immune to `git mv`
        rename omission, `git reset --hard HEAD~N` rewinds, and `core.quotePath` quoting)
        plus NUL-delimited untracked file enumeration.
        """
        raw_changed = self._collect_raw_changed_files(worktree_path, base_sha)
        combined = {
            norm
            for item in raw_changed
            if item.strip() and (norm := _normalize_repo_rel_path(item)) and norm != "."
        }
        return sorted(_display_path(path) for path in combined)

    def _validate_symlink_boundaries(
        self,
        worktree_path: Path,
        raw_paths: list[str],
        spec: SpecContract,
    ) -> tuple[list[str], list[str], list[str]]:
        return _boundaries.validate_symlink_boundaries(self, worktree_path, raw_paths, spec)

    def check_path_boundaries(
        self,
        worktree_path: Path,
        base_sha: str,
        spec: SpecContract,
        *,
        grant: BoundaryApprovalGrant | None = None,
        spec_sha: str | None = None,
        expected_head_sha: str | None = None,
        require_non_empty_allowed_paths: bool = False,
    ) -> PathBoundaryCheck:
        """Inspect diff paths against layered boundary policy, security guards, and grants."""
        return _boundaries.check_path_boundaries(
            self,
            worktree_path,
            base_sha,
            spec,
            grant=grant,
            spec_sha=spec_sha,
            expected_head_sha=expected_head_sha,
            require_non_empty_allowed_paths=require_non_empty_allowed_paths,
        )

    def _assert_checkout_symlinks_contained(self, checkout_path: Path) -> None:
        _boundaries.assert_checkout_symlinks_contained(self, checkout_path)

    # -- Git diff, inspection, FF-merge & cleanup primitives -----------------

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
        base_sha = self._validate_pinned_rev(base_sha, label="base_sha")
        return self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=none",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                base_sha,
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout

    def get_diff_between(
        self, worktree_path: Path, from_sha: str, to_sha: str
    ) -> tuple[str, list[str]]:
        """Return exact incremental `(delta_diff_text, delta_changed_files)` between two SHAs."""
        from_sha = self._validate_pinned_rev(from_sha, label="from_sha")
        to_sha = self._validate_pinned_rev(to_sha, label="to_sha")
        diff_text = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=none",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                from_sha,
                to_sha,
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        raw_records = self._collect_raw_diff_records(worktree_path, [from_sha, to_sha])
        changed_files_set = {
            rec.display_path for rec in raw_records if rec.norm_path and rec.norm_path != "."
        }
        return diff_text, sorted(changed_files_set)

    @staticmethod
    def _validate_pinned_rev(rev: str, *, label: str) -> str:
        return _validate_pinned_rev(rev, label=label)

    def _get_raw_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")
        cleaned_head = self._validate_pinned_rev(head_sha, label="head_sha")
        raw_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--name-status",
                "--no-renames",
                "--ignore-submodules=none",
                "-z",
                f"{cleaned_base}..{cleaned_head}",
                "--",
            ],
            cwd=worktree_path,
        )
        tokens = raw_proc.stdout.split("\x00")
        if tokens and tokens[-1] == "":
            tokens.pop()
        if len(tokens) % 2 != 0:
            raise WorkspaceError(
                "Malformed git diff --name-status --no-renames -z output (odd NUL token count)"
            )
        entries: list[tuple[str, str]] = []
        for raw_status, raw_path in zip(tokens[::2], tokens[1::2], strict=True):
            status = raw_status.strip().upper()[:1]
            if not status:
                raise WorkspaceError(
                    f"Malformed git diff --name-status status token: {raw_status!r}"
                )
            if not raw_path or raw_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --name-status output: {raw_path!r}")
            entries.append((status, raw_path))
        return entries

    def get_diff_name_status(
        self, worktree_path: Path, base_sha: str, head_sha: str
    ) -> list[tuple[str, str]]:
        """Return pinned `(status, path)` pairs from `diff --name-status --no-renames -z`."""
        raw_entries = self._get_raw_diff_name_status(worktree_path, base_sha, head_sha)
        normalized: list[tuple[str, str]] = []
        for status, raw_path in raw_entries:
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --name-status output: {raw_path!r}")
            normalized.append((status, norm_path))
        normalized.sort(key=lambda item: (item[1], item[0]))
        return normalized

    def get_patch_between(
        self,
        worktree_path: Path,
        base_sha: str,
        head_sha: str,
        *,
        stat: bool = False,
    ) -> str:
        """Return deterministic binary/full-index patch (or `--stat`) for `base_sha..head_sha`."""
        cleaned_base = self._validate_pinned_rev(base_sha, label="base_sha")
        cleaned_head = self._validate_pinned_rev(head_sha, label="head_sha")
        rev_range = f"{cleaned_base}..{cleaned_head}"
        if stat:
            args = [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--stat",
                rev_range,
                "--",
            ]
        else:
            args = [
                "diff",
                "--no-color",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--ignore-submodules=none",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "--submodule=short",
                rev_range,
                "--",
            ]
        return self._run_git(args, cwd=worktree_path, preserve_newlines=True).stdout

    def clean_untracked_worktree_artifacts(self, worktree_path: Path) -> None:
        """Safely remove untracked verify artifacts without touching tracked files or hooks."""
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to clean symlinked worktree path: {worktree_path}")
        try:
            resolved_wt = worktree_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Cannot clean nonexistent worktree path {worktree_path}: {exc}"
            ) from exc
        if not resolved_wt.is_dir():
            raise WorkspaceError(f"Worktree path is not a directory: {resolved_wt}")
        if resolved_wt == self.repo_root.resolve():
            raise WorkspaceError("Refusing to clean primary checkout")

        registered = False
        for wt_entry, _branch_ref in self._list_git_worktrees(check=True):
            try:
                if wt_entry.resolve(strict=True) == resolved_wt:
                    registered = True
                    break
            except OSError:
                continue
        if not registered:
            raise WorkspaceError(f"Refusing to clean unregistered worktree path: {resolved_wt}")

        self._run_git(["clean", "-fdx"], cwd=resolved_wt, check=True)

    def _find_local_ff_collisions(self, base_sha: str, head_sha: str) -> list[str]:
        """Detect untracked or ignored filesystem collisions against `base_sha..head_sha`."""
        raw_diff = self._get_raw_diff_name_status(self.repo_root, base_sha, head_sha)
        if not raw_diff:
            return []

        incoming_paths = [raw_path for _status, raw_path in raw_diff]
        collisions: set[str] = set()

        chunk_size = 500
        for idx in range(0, len(incoming_paths), chunk_size):
            chunk = incoming_paths[idx : idx + chunk_size]
            proc = self._run_git(
                ["--literal-pathspecs", "ls-files", "--others", "-z", "--", *chunk],
                cwd=self.repo_root,
                check=True,
            )
            collisions.update(self._split_nul_paths(proc.stdout))

        non_dir_ancestors: set[str] = set()
        for raw_path in incoming_paths:
            parts = raw_path.split("/")
            for depth in range(1, len(parts)):
                anc = "/".join(parts[:depth])
                full_anc = self.repo_root / anc
                if os.path.lexists(full_anc) and (
                    os.path.islink(full_anc) or not os.path.isdir(full_anc)
                ):
                    non_dir_ancestors.add(anc)

        if non_dir_ancestors:
            anc_list = sorted(non_dir_ancestors)
            for idx in range(0, len(anc_list), chunk_size):
                chunk = anc_list[idx : idx + chunk_size]
                proc = self._run_git(
                    ["--literal-pathspecs", "ls-files", "--others", "-z", "--", *chunk],
                    cwd=self.repo_root,
                    check=True,
                )
                collisions.update(self._split_nul_paths(proc.stdout))

        for status, raw_path in raw_diff:
            if status != "A":
                continue
            full_path = self.repo_root / raw_path
            if os.path.isdir(full_path) and not os.path.islink(full_path):
                tracked = self._run_git(
                    ["--literal-pathspecs", "ls-files", "-z", "--", raw_path],
                    cwd=self.repo_root,
                    check=True,
                ).stdout
                if not tracked:
                    collisions.add(raw_path)

        return sorted(_display_path(item) for item in collisions)

    def _check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str | None,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        cleaned_base_branch = base_branch.strip()
        if (
            not cleaned_base_branch
            or cleaned_base_branch.startswith("-")
            or "\x00" in cleaned_base_branch
            or any(ch.isspace() for ch in cleaned_base_branch)
        ):
            return False, f"Invalid base_branch: {base_branch!r}"
        try:
            cleaned_base_sha = self._validate_pinned_rev(
                expected_base_sha, label="expected_base_sha"
            )
            cleaned_head_sha = self._validate_pinned_rev(
                expected_head_sha, label="expected_head_sha"
            )
        except WorkspaceError as exc:
            return False, str(exc)

        cleaned_branch_name: str | None = None
        if branch_name is not None:
            cleaned_branch_name = branch_name.strip()
            if (
                not cleaned_branch_name
                or cleaned_branch_name.startswith("-")
                or "\x00" in cleaned_branch_name
                or any(ch.isspace() for ch in cleaned_branch_name)
            ):
                return False, f"Invalid branch_name: {branch_name!r}"

        # 1. Absence of in-progress Git operations (checked first so rebase/bisect report clearly).
        git_dir_proc = self._run_git(["rev-parse", "--git-dir"], cwd=self.repo_root, check=False)
        if git_dir_proc.returncode != 0 or not git_dir_proc.stdout.strip():
            detail = git_dir_proc.stderr.strip() or git_dir_proc.stdout.strip() or "unknown error"
            return False, f"Failed to resolve Git directory for {self.repo_root}: {detail}"
        raw_git_dir = Path(git_dir_proc.stdout.strip())
        git_dir = raw_git_dir if raw_git_dir.is_absolute() else (self.repo_root / raw_git_dir)
        in_progress_markers = (
            "MERGE_HEAD",
            "REBASE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "BISECT_LOG",
            "rebase-merge",
            "rebase-apply",
        )
        active_ops = [marker for marker in in_progress_markers if os.path.lexists(git_dir / marker)]
        if active_ops:
            return (
                False,
                f"In-progress Git operation detected ({', '.join(active_ops)}); "
                "finish or abort it before landing.",
            )

        # 2. Symbolic branch check on primary checkout.
        sym_proc = self._run_git(
            ["symbolic-ref", "--quiet", "HEAD"], cwd=self.repo_root, check=False
        )
        expected_base_ref = f"refs/heads/{cleaned_base_branch}"
        if sym_proc.returncode != 0:
            return (
                False,
                f"Primary checkout HEAD is detached; expected symbolic branch "
                f"{expected_base_ref!r}.",
            )
        actual_sym = sym_proc.stdout.strip()
        if actual_sym != expected_base_ref:
            return (
                False,
                f"Primary checkout is on {actual_sym!r}; expected {expected_base_ref!r}.",
            )

        # 3. Zero base drift against strictly local refs/heads/<base_branch>.
        try:
            actual_base_sha = self.resolve_local_branch_sha(cleaned_base_branch)
        except WorkspaceError as exc:
            return False, str(exc)
        if actual_base_sha != cleaned_base_sha:
            return (
                False,
                f"Base branch {cleaned_base_branch!r} drifted: expected {cleaned_base_sha}, "
                f"found {actual_base_sha}.",
            )
        head_proc = self._run_git(
            ["rev-parse", "--verify", "HEAD^{commit}"], cwd=self.repo_root, check=False
        )
        if head_proc.returncode != 0 or head_proc.stdout.strip() != cleaned_base_sha:
            return (
                False,
                f"Primary checkout HEAD does not match expected base SHA {cleaned_base_sha}.",
            )

        # 4. Candidate SHA intact (and candidate branch SHA match when provided).
        if cleaned_branch_name is not None:
            try:
                actual_candidate_sha = self.resolve_local_branch_sha(cleaned_branch_name)
            except WorkspaceError as exc:
                return False, str(exc)
            if actual_candidate_sha != cleaned_head_sha:
                return (
                    False,
                    f"Candidate branch {cleaned_branch_name!r} SHA mismatch: expected "
                    f"{cleaned_head_sha}, found {actual_candidate_sha}.",
                )
        candidate_proc = self._run_git(
            ["rev-parse", "--verify", f"{cleaned_head_sha}^{{commit}}"],
            cwd=self.repo_root,
            check=False,
        )
        if candidate_proc.returncode != 0 or candidate_proc.stdout.strip() != cleaned_head_sha:
            detail = candidate_proc.stderr.strip() or candidate_proc.stdout.strip()
            return (
                False,
                f"Candidate commit {cleaned_head_sha!r} is missing or not a full commit SHA"
                + (f": {detail}" if detail else "."),
            )
        anc_proc = self._run_git(
            ["merge-base", "--is-ancestor", cleaned_base_sha, cleaned_head_sha],
            cwd=self.repo_root,
            check=False,
        )
        if anc_proc.returncode != 0:
            return (
                False,
                f"Cannot fast-forward: {cleaned_base_sha} is not an ancestor of "
                f"{cleaned_head_sha}.",
            )

        # 5. Clean index and tracked working tree.
        tracked_status = self._run_git(
            ["status", "--porcelain", "--untracked-files=no"],
            cwd=self.repo_root,
            check=True,
        ).stdout
        if tracked_status:
            return (
                False,
                "Primary checkout has uncommitted staged or unstaged changes; "
                "commit or stash them before landing.",
            )

        # 6. Zero untracked or ignored file collisions with incoming diff.
        try:
            collisions = self._find_local_ff_collisions(cleaned_base_sha, cleaned_head_sha)
        except WorkspaceError as exc:
            return False, str(exc)
        if collisions:
            joined = ", ".join(collisions)
            return (
                False,
                f"Untracked or ignored file collision(s) would be overwritten by merge: {joined}",
            )

        return True, ""

    def check_local_ff_landing_preconditions(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        branch_name: str,
        expected_head_sha: str,
    ) -> tuple[bool, str]:
        """Verify zero-drift, clean-tree, zero-collision preconditions for local ff-only landing."""
        return self._check_local_ff_landing_preconditions(
            base_branch=base_branch,
            expected_base_sha=expected_base_sha,
            branch_name=branch_name,
            expected_head_sha=expected_head_sha,
        )

    def execute_local_ff_merge(
        self,
        *,
        base_branch: str,
        expected_base_sha: str,
        expected_head_sha: str,
    ) -> str:
        """Execute fail-closed `merge --ff-only --no-overwrite-ignore` under per-branch lock."""
        cleaned_base_branch = base_branch.strip()
        if (
            not cleaned_base_branch
            or cleaned_base_branch.startswith("-")
            or "\x00" in cleaned_base_branch
            or any(ch.isspace() for ch in cleaned_base_branch)
        ):
            raise WorkspaceError(f"Invalid base_branch: {base_branch!r}")
        cleaned_base_sha = self._validate_pinned_rev(expected_base_sha, label="expected_base_sha")
        cleaned_head_sha = self._validate_pinned_rev(expected_head_sha, label="expected_head_sha")

        with self.repo_locks.merge_branch(cleaned_base_branch):
            ok, reason = self._check_local_ff_landing_preconditions(
                base_branch=cleaned_base_branch,
                expected_base_sha=cleaned_base_sha,
                branch_name=None,
                expected_head_sha=cleaned_head_sha,
            )
            if not ok:
                raise WorkspaceError(f"Refusing local ff-only merge: {reason}")

            self._run_git(
                ["merge", "--ff-only", "--no-overwrite-ignore", cleaned_head_sha],
                cwd=self.repo_root,
                check=True,
            )
            landed_sha = self.resolve_local_branch_sha(cleaned_base_branch)
            if landed_sha != cleaned_head_sha:
                raise WorkspaceError(
                    f"Unexpected post-merge SHA on {cleaned_base_branch!r}: "
                    f"expected {cleaned_head_sha}, found {landed_sha}"
                )
            return landed_sha

    def inspect_working_tree_changes(self, worktree_path: Path) -> tuple[bool, list[str]]:
        """Return `(is_dirty, untracked_files)` for `worktree_path` with hooks disabled."""
        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=worktree_path,
        ).stdout
        raw_untracked = self._split_nul_paths(
            self._run_git(
                ["ls-files", "--others", "--exclude-standard", "-z"],
                cwd=worktree_path,
            ).stdout
        )
        untracked_set = {
            cleaned
            for item in raw_untracked
            if (cleaned := item.removeprefix("./")) and cleaned != "."
        }
        return bool(status_out), sorted(untracked_set)

    def get_diff_manifest(
        self,
        worktree_path: Path,
        from_sha: str,
        to_sha: str | None = None,
    ) -> list[DiffManifestEntry]:
        """Return pinned hook-disabled `--no-renames -z` diff manifest entries.

        Supports both pinned SHA-to-SHA (`to_sha` set) and working-tree (`to_sha=None`) diffs,
        reconciling native `--raw -z` and `--numstat -z` inventories fail-closed.
        """
        cleaned_from = self._validate_pinned_rev(from_sha, label="from_sha for diff manifest")
        rev_args = [cleaned_from]
        if to_sha is not None:
            cleaned_to = self._validate_pinned_rev(to_sha, label="to_sha for diff manifest")
            rev_args.append(cleaned_to)

        raw_records = self._collect_raw_diff_records(worktree_path, rev_args)
        raw_entries: dict[str, tuple[str, str, str]] = {}
        for rec in raw_records:
            if not rec.norm_path or rec.norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --raw manifest: {rec.raw_path!r}")
            if rec.display_path in raw_entries:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --raw manifest: {rec.display_path!r}"
                )
            raw_entries[rec.display_path] = (rec.status_code, rec.old_mode, rec.new_mode)

        numstat_proc = self._run_git(
            [
                "diff",
                "--no-color",
                "--numstat",
                "--no-renames",
                "--ignore-submodules=none",
                "-z",
                *rev_args,
                "--",
            ],
            cwd=worktree_path,
        )
        numstat_records = [rec for rec in numstat_proc.stdout.split("\x00") if rec]
        numstat_by_path: dict[str, tuple[bool, int | None, int | None]] = {}
        for record in numstat_records:
            parts = record.split("\t", 2)
            if len(parts) != 3:
                raise WorkspaceError(f"Malformed git diff --numstat -z record: {record!r}")
            added_str, deleted_str, raw_path = parts
            norm_path = _display_path(_normalize_repo_rel_path(raw_path))
            if not norm_path or norm_path == ".":
                raise WorkspaceError(f"Invalid path in git diff --numstat manifest: {raw_path!r}")
            if norm_path in numstat_by_path:
                raise WorkspaceError(
                    f"Duplicate canonical path in git diff --numstat manifest: {norm_path!r}"
                )
            is_binary = added_str == "-" and deleted_str == "-"
            added_lines: int | None = None
            deleted_lines: int | None = None
            if not is_binary:
                try:
                    added_lines = int(added_str)
                    deleted_lines = int(deleted_str)
                except ValueError as exc:
                    raise WorkspaceError(
                        f"Malformed git diff --numstat counts for {norm_path!r}: {record!r}"
                    ) from exc
            numstat_by_path[norm_path] = (is_binary, added_lines, deleted_lines)

        if set(raw_entries) != set(numstat_by_path):
            missing_num = sorted(set(raw_entries) - set(numstat_by_path))
            extra_num = sorted(set(numstat_by_path) - set(raw_entries))
            raise WorkspaceError(
                "Unexplained diff manifest inventory mismatch between --raw and --numstat: "
                f"missing={missing_num}, extra={extra_num}"
            )

        return [
            DiffManifestEntry(
                path=path,
                change_kind=raw_entries[path][0],
                old_mode=raw_entries[path][1],
                new_mode=raw_entries[path][2],
                byte_size=0,
                is_binary=numstat_by_path[path][0],
                added_lines=numstat_by_path[path][1],
                deleted_lines=numstat_by_path[path][2],
            )
            for path in sorted(raw_entries)
        ]

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return deterministic SHA-256 digest over HEAD, status, and working-tree diff."""
        head_sha = self.get_head_sha(worktree_path)
        status_out = self._run_git(
            ["status", "--porcelain", "--untracked-files=all", "-z"],
            cwd=worktree_path,
        ).stdout
        diff_head = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--submodule=short",
                "HEAD",
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        diff_cached = self._run_git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--submodule=short",
                "--cached",
                "--",
            ],
            cwd=worktree_path,
            preserve_newlines=True,
        ).stdout
        untracked = sorted(
            self._split_nul_paths(
                self._run_git(
                    ["ls-files", "--others", "--exclude-standard", "-z"],
                    cwd=worktree_path,
                ).stdout
            )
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
            hasher.update(os.fsencode(part))
            hasher.update(b"\0")
        for rel in untracked:
            target = worktree_path / rel
            hasher.update(b"UNTRACKED\0")
            hasher.update(os.fsencode(rel))
            hasher.update(b"\0")
            if target.is_symlink():
                hasher.update(os.readlink(target).encode("utf-8", errors="surrogateescape"))
            elif target.is_file():
                with target.open("rb") as fh:
                    while chunk := fh.read(65536):
                        hasher.update(chunk)
            hasher.update(b"\0")
        return hasher.hexdigest()

    def get_head_sha(self, worktree_path: Path) -> str:
        """Return full HEAD commit SHA inside `worktree_path`."""
        return self._run_git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()

    def get_symbolic_head_ref(self, worktree_path: Path) -> str | None:
        """Return symbolic `HEAD` ref (e.g. `refs/heads/<branch>`) in `worktree_path`, or None."""
        if not os.path.lexists(worktree_path / ".git"):
            return None
        proc = self._run_git(
            ["symbolic-ref", "--quiet", "HEAD"],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def get_tree_oid(self, worktree_path: Path, ref: str = "HEAD") -> str:
        """Return full Git tree OID for `ref` inside `worktree_path` (hook-disabled)."""
        cleaned_ref = ref.strip()
        if not cleaned_ref or cleaned_ref.startswith("-"):
            raise WorkspaceError(f"Invalid Git ref for tree OID lookup: {ref!r}")
        return self._run_git(
            ["rev-parse", "--verify", f"{cleaned_ref}^{{tree}}"],
            cwd=worktree_path,
        ).stdout.strip()

    def read_pinned_file_lines(
        self, worktree_path: Path, ref: str, file_path: str
    ) -> list[str] | None:
        """Read UTF-8 lines of `file_path` pinned at Git `ref` (hook-disabled), or None."""
        cleaned_ref = ref.strip()
        if not cleaned_ref or cleaned_ref.startswith("-"):
            return None
        if "\x00" in file_path:
            return None
        norm = _normalize_repo_rel_path(file_path)
        if (
            not norm
            or norm == "."
            or norm.startswith("/")
            or norm.endswith("/")
            or ".." in norm.split("/")
        ):
            return None
        proc = self._run_git(
            ["cat-file", "blob", f"{cleaned_ref}:{norm}"],
            cwd=worktree_path,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.splitlines()

    def _is_ephemeral_verification_checkout(self, worktree_path: Path) -> bool:
        """Return True iff `worktree_path` is already an ephemeral scratch verification dir."""
        scratch_root = self.verify_scratch_root.resolve()
        try:
            resolved = worktree_path.resolve(strict=True)
        except OSError:
            return False
        return resolved.parent == scratch_root

    def is_registered_worktree(self, worktree_path: Path) -> bool:
        """Return True iff `worktree_path` is a registered linked worktree of `self.repo_root`."""
        if worktree_path.is_symlink():
            return False
        try:
            resolved_wt = worktree_path.expanduser().resolve()
            resolved_repo = self.repo_root.expanduser().resolve()
        except OSError:
            return False
        if resolved_wt == resolved_repo:
            return False
        for entry_path, _branch_ref in self._list_git_worktrees(check=False):
            try:
                resolved_entry = entry_path.expanduser().resolve()
            except OSError:
                continue
            if resolved_entry == resolved_wt and resolved_entry != resolved_repo:
                return True
        return False

    # -- Verification delegation ---------------------------------------------

    def _has_non_benign_dirty_ignored_paths(
        self, worktree_path: Path, ignored_paths: Sequence[str] | None = None
    ) -> bool:
        return _verify.has_non_benign_dirty_ignored_paths(self, worktree_path, ignored_paths)

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        cache_dir: Path | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` in `worktree_path` with sanitized env, cache isolation & retry."""
        return _verify.run_verify(
            self,
            worktree_path,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def _capture_checkout_git_snapshot(self, checkout: Path) -> _CheckoutGitSnapshot | None:
        return _verify.capture_checkout_git_snapshot(self, checkout)

    def _validate_checkout_git_snapshot(self, snapshot: _CheckoutGitSnapshot) -> str | None:
        return _verify.validate_checkout_git_snapshot(self, snapshot)

    @staticmethod
    def _export_entry(path: Path) -> tuple[int, bytes]:
        return _verify.export_entry(path)

    def _snapshot_exports(self, checkout: Path, head_sha: str) -> dict[Path, tuple[int, bytes]]:
        return _verify.snapshot_exports(self, checkout, head_sha)

    def _verify_checkout(
        self,
        checkout: Path,
        head_sha: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        return _verify.verify_checkout(
            self,
            checkout,
            head_sha,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def _build_verify_extra_env(
        self,
        worktree_path: Path,
        *,
        verify_context: VerifyContext | None = None,
    ) -> dict[str, str]:
        return _verify.build_verify_extra_env(self, worktree_path, verify_context=verify_context)

    def _build_verify_env(
        self,
        worktree_path: Path,
        *,
        isolated_home: Path | str,
        cache_overrides: Mapping[str, str] | None = None,
        base_env: Mapping[str, str] | None = None,
        verify_context: VerifyContext | None = None,
    ) -> dict[str, str]:
        return _verify.build_verify_env(
            self,
            worktree_path,
            isolated_home=isolated_home,
            cache_overrides=cache_overrides,
            base_env=base_env,
            verify_context=verify_context,
        )

    def verify_env_equivalence_snapshot(
        self,
        worktree_path: Path,
        *,
        base_env: Mapping[str, str] | None = None,
    ) -> str:
        """Return a deterministic SHA-256 digest of stable sanitized verification env inputs."""
        return _verify.verify_env_equivalence_snapshot(self, worktree_path, base_env=base_env)

    def _resolve_manifest_commit_oid(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        rev: str,
    ) -> str | None:
        return _verify.resolve_manifest_commit_oid(self, git_cwd, git_prefix, rev)

    def _resolve_manifest_target_sha(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        *,
        ctx_target_sha: str | None,
        target_branch: str | None,
    ) -> tuple[str | None, bool]:
        return _verify.resolve_manifest_target_sha(
            self,
            git_cwd,
            git_prefix,
            ctx_target_sha=ctx_target_sha,
            target_branch=target_branch,
        )

    def _compute_manifest_diff_entries(
        self,
        git_cwd: Path,
        git_prefix: Sequence[str],
        from_oid: str,
        to_oid: str,
    ) -> list[dict[str, str]] | None:
        return _verify.compute_manifest_diff_entries(self, git_cwd, git_prefix, from_oid, to_oid)

    def _build_changed_files_manifest_payload(
        self,
        verify_context: VerifyContext | None,
        *,
        git_snapshot: _CheckoutGitSnapshot | None,
        is_clean_detached: bool,
    ) -> dict[str, object]:
        return _verify.build_changed_files_manifest_payload(
            self,
            verify_context,
            git_snapshot=git_snapshot,
            is_clean_detached=is_clean_detached,
        )

    def _write_changed_files_manifest(self, payload: dict[str, object]) -> tuple[Path, Path]:
        return _verify.write_changed_files_manifest(payload)

    def _run_verify_command(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        reset_checkout_sha: str | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
        git_snapshot: _CheckoutGitSnapshot | None = None,
    ) -> CommandExecutionResult:
        return _verify.run_verify_command(
            self,
            worktree_path,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
            reset_checkout_sha=reset_checkout_sha,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
            git_snapshot=git_snapshot,
        )

    def _run_verify_command_with_manifest(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None,
        cache_dir: Path | None,
        reset_checkout_sha: str | None,
        verify_context: VerifyContext | None,
        effective_timeout_sec: int,
        git_snapshot: _CheckoutGitSnapshot | None,
        manifest_path: Path,
    ) -> CommandExecutionResult:
        return _verify.run_verify_command_with_manifest(
            self,
            worktree_path,
            verify_cmd,
            stop_event=stop_event,
            cache_dir=cache_dir,
            reset_checkout_sha=reset_checkout_sha,
            verify_context=verify_context,
            effective_timeout_sec=effective_timeout_sec,
            git_snapshot=git_snapshot,
            manifest_path=manifest_path,
        )

    def run_verify_with_cache(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        cache_dir: Path | None = None,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` in `worktree_path` with an isolated per-task `cache_dir`."""
        return self._invoke_run_verify(
            worktree_path,
            verify_cmd,
            cache_dir=cache_dir,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def _invoke_run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        cache_dir: Path | None = None,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        return _verify.invoke_run_verify(
            self,
            worktree_path,
            verify_cmd,
            cache_dir=cache_dir,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def run_detached_trial_merge_verify(
        self,
        head_sha: str,
        target_sha: str,
        target_branch: str,
        verify_cmd: str,
        *,
        worktree_path: Path | None = None,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against a detached trial-merge of `head_sha` + `target_sha`."""
        return _verify.run_detached_trial_merge_verify(
            self,
            head_sha,
            target_sha,
            target_branch,
            verify_cmd,
            worktree_path=worktree_path,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    def run_verify_with_trial_merge(
        self,
        worktree_path: Path,
        target_branch: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
        verify_context: VerifyContext | None = None,
        timeout_sec: int | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against an ephemeral detached trial-merge scratch worktree."""
        return _verify.run_verify_with_trial_merge(
            self,
            worktree_path,
            target_branch,
            verify_cmd,
            stop_event=stop_event,
            verify_context=verify_context,
            timeout_sec=timeout_sec,
        )

    @contextmanager
    def detached_checkout(self, rev: str, *, materialize_submodules: bool = True) -> Iterator[Path]:
        """Public context manager yielding a clean detached checkout at pinned `rev`."""
        pinned = self._validate_pinned_rev(rev, label="rev")
        with self._verification_checkout(
            pinned, materialize_submodules=materialize_submodules
        ) as checkout_dir:
            yield checkout_dir

    @contextmanager
    def _verification_checkout(
        self, head_sha: str, *, materialize_submodules: bool = True
    ) -> Iterator[Path]:
        """Check out only committed inputs, never copying ignored dependencies from Coding."""
        with _verify.verification_checkout(
            self, head_sha, materialize_submodules=materialize_submodules
        ) as scratch_dir:
            yield scratch_dir

    # -- Cleanup & branch deletion -------------------------------------------

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove a registered worktree cleanly; never destroy primary or unregistered paths."""
        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")
        resolved_wt = worktree_path.expanduser().resolve()
        resolved_repo = self.repo_root.expanduser().resolve()
        if resolved_wt == resolved_repo:
            raise WorkspaceError("Refusing to remove primary checkout")
        with self.repo_locks.git_admin():
            if not self.is_registered_worktree(worktree_path):
                # Never fall back to destructive `shutil.rmtree` on unregistered paths;
                # preserve non-worktree directories safely without breaking lifecycle
                # callers (`record_external_merge`, `run_retry_spec`, `run_abort_spec`).
                self._run_git(["worktree", "prune"], check=False)
                return
            if worktree_path.exists():
                if self.submodules != SubmoduleMode.NONE:
                    _make_scratch_tree_writable(resolved_wt)
                proc = self._run_git(
                    ["worktree", "remove", "--force", "--", str(resolved_wt)],
                    check=False,
                )
                if proc.returncode != 0 and resolved_wt.exists():
                    proc = self._run_git(
                        ["worktree", "remove", "--force", "--force", "--", str(resolved_wt)],
                        check=False,
                    )
                if proc.returncode != 0 and resolved_wt.exists():
                    _make_scratch_tree_writable(resolved_wt)
                    shutil.rmtree(resolved_wt, ignore_errors=True)
            self._run_git(["worktree", "prune"], check=False)

    def safe_cleanup_worktree(
        self,
        worktree_path: Path,
        *,
        expected_root: Path,
        expected_branch: str,
        expected_head_sha: str,
        allow_dirty: bool = False,
    ) -> None:
        """Verify direct-child registration, branch, and cleanliness before `git worktree remove`.

        Never falls back to `shutil.rmtree`.
        """
        cleaned_branch = expected_branch.strip()
        if (
            not cleaned_branch
            or cleaned_branch.startswith("-")
            or "\x00" in cleaned_branch
            or any(ch.isspace() for ch in cleaned_branch)
        ):
            raise WorkspaceError(f"Invalid expected_branch: {expected_branch!r}")

        cleaned_head = expected_head_sha.strip()
        if not allow_dirty:
            cleaned_head = self._validate_pinned_rev(expected_head_sha, label="expected_head_sha")

        if worktree_path.is_symlink():
            raise WorkspaceError(f"Refusing to remove symlinked worktree path: {worktree_path}")

        try:
            resolved_expected_root = expected_root.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Expected worktrees root does not exist ({expected_root}): {exc}"
            ) from exc
        if not resolved_expected_root.is_dir():
            raise WorkspaceError(
                f"Expected worktrees root is not a directory: {resolved_expected_root}"
            )

        try:
            resolved_wt = worktree_path.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(f"Worktree path does not exist ({worktree_path}): {exc}") from exc
        if not resolved_wt.is_dir():
            raise WorkspaceError(f"Worktree path is not a directory: {resolved_wt}")
        if resolved_wt == self.repo_root.resolve():
            raise WorkspaceError("Refusing to remove primary checkout")
        if resolved_wt.parent != resolved_expected_root:
            raise WorkspaceError(
                f"Refusing to remove worktree {resolved_wt}: not a direct child of "
                f"{resolved_expected_root}"
            )

        expected_ref = f"refs/heads/{cleaned_branch}"
        with self.repo_locks.git_admin():
            matched = False
            matched_branch: str | None = None
            for wt_entry, branch_ref in self._list_git_worktrees(check=True):
                try:
                    if wt_entry.resolve(strict=True) == resolved_wt:
                        matched = True
                        matched_branch = branch_ref
                        break
                except OSError:
                    continue
            if not matched:
                raise WorkspaceError(f"Refusing to remove unregistered worktree: {resolved_wt}")
            if matched_branch != expected_ref:
                raise WorkspaceError(
                    f"Refusing to remove worktree {resolved_wt}: expected branch "
                    f"{expected_ref!r}, found {matched_branch!r}"
                )

            if not allow_dirty:
                status_out = self._run_git(
                    ["status", "--porcelain", "--untracked-files=all"],
                    cwd=resolved_wt,
                    check=True,
                ).stdout
                if status_out != "":
                    raise WorkspaceError(
                        f"Refusing to remove dirty worktree {resolved_wt}: "
                        "uncommitted or untracked changes present"
                    )
                actual_head = self.get_head_sha(resolved_wt)
                if actual_head != cleaned_head:
                    raise WorkspaceError(
                        f"Refusing to remove worktree {resolved_wt}: HEAD {actual_head} "
                        f"does not match expected {cleaned_head}"
                    )

            rm_args = (
                ["worktree", "remove", "--force", "--", str(resolved_wt)]
                if allow_dirty
                else [
                    "-c",
                    "status.showUntrackedFiles=all",
                    "worktree",
                    "remove",
                    "--",
                    str(resolved_wt),
                ]
            )
            self._run_git(rm_args, check=True)
            self._run_git(["worktree", "prune"], check=True)

    def delete_local_branch(
        self, branch_name: str, *, force: bool = False, expected_sha: str | None = None
    ) -> None:
        """Delete local `branch_name` under `repo_locks.git_admin()` (`-d` unless `force=True`)."""
        cleaned = branch_name.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or "\x00" in cleaned
            or any(ch.isspace() for ch in cleaned)
        ):
            raise WorkspaceError(f"Invalid local branch name: {branch_name!r}")
        flag = "-D" if force else "-d"
        with self.repo_locks.git_admin():
            if expected_sha is not None:
                ref = f"refs/heads/{cleaned}"
                listing = self._run_git(["worktree", "list", "--porcelain"], check=True)
                if f"branch {ref}" in listing.stdout.splitlines():
                    raise WorkspaceError(f"Branch {cleaned} is still checked out")
                if not force:
                    self._run_git(["merge-base", "--is-ancestor", expected_sha, "HEAD"], check=True)
                self._run_git(["update-ref", "--no-deref", "-d", ref, expected_sha], check=True)
                return
            self._run_git(["branch", flag, "--", cleaned], check=True)
