"""Extensibility protocols for worktree sandboxes, agent runners, and Git hosts."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    DiffManifestEntry,
    Lesson,
    MergeStrategy,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewRequest,
    ReviewResult,
    SpecContract,
)

if TYPE_CHECKING:
    from forgecruise.workspace import (
        ActiveConflictMerge,
        ConflictCommitResult,
        ConflictMergeStartResult,
        ConflictStageResult,
        MergeTreeProbeResult,
    )


@runtime_checkable
class WorkspaceSandbox(Protocol):
    """Isolated Git worktree execution and control-plane verification boundary."""

    def branch_exists(self, branch: str) -> bool:
        """Return True if `branch` exists in remote-tracking or local refs."""

    def resolve_branch_sha(self, branch: str) -> str:
        """Resolve `origin/<branch>` or local `<branch>` tip SHA."""

    def worktree_path_for(self, spec_id: str) -> Path:
        """Return the canonical isolated worktree directory path for `spec_id`."""

    def prepare_worktree(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Create or reset an isolated worktree branched from `target_branch`."""

    def checkout_existing_branch(
        self, spec_id: str, branch_name: str, target_branch: str
    ) -> tuple[Path, str]:
        """Check out an existing remote/local branch into a clean worktree."""

    def resolve_base_sha(self, worktree_path: Path, target_branch: str) -> str:
        """Compute merge-base SHA against `origin/<target_branch>` or `<target_branch>`."""

    def prepare_promotion_worktree(
        self, spec_id: str, source_branch: str, target_branch: str
    ) -> tuple[Path, str, str]:
        """Check out existing `source_branch` without resetting to `target_branch`."""

    def check_branch_mergeability(
        self, source_branch: str, target_branch: str
    ) -> tuple[bool, list[str], int]:
        """Return `(mergeable, conflict_files, commits_ahead)` for `target..source`."""

    def probe_merge_tree(
        self,
        target_sha: str,
        head_sha: str,
        *,
        cwd: Path | None = None,
    ) -> MergeTreeProbeResult:
        """Run hook-disabled NUL `git merge-tree` classifying `clean|conflict|error`."""

    def begin_conflict_merge(
        self,
        worktree_path: Path,
        target_sha: str,
        expected_head_sha: str,
    ) -> ConflictMergeStartResult:
        """Start `git merge --no-commit --no-ff <T>` in a clean worktree and classify conflicts."""

    def validate_and_stage_conflict_resolution(
        self,
        active_merge: ActiveConflictMerge,
        spec: SpecContract,
    ) -> ConflictStageResult:
        """Validate runner conflict edits, stage ONLY conflict paths, and check `T -> W`."""

    def commit_conflict_merge(
        self,
        active_merge: ActiveConflictMerge,
        *,
        expected_tree_oid: str,
        message: str,
    ) -> ConflictCommitResult:
        """Commit 2-parent merge commit and verify `tree == W` and `parents == [H, T]`."""

    def abort_conflict_merge(self, active_merge: ActiveConflictMerge) -> bool:
        """Abort ONLY our own in-progress conflict merge matching `(H, T)`."""

    def is_ancestor(self, ancestor_sha: str, target_branch: str) -> bool:
        """Return True if `ancestor_sha` is an ancestor of `target_branch`."""

    def merge_target_into_worktree(
        self, worktree_path: Path, target_branch: str
    ) -> tuple[bool, str, str]:
        """Merge `target_branch` into `worktree_path` when ahead; return `(ok, base, head)`."""

    def check_path_boundaries(
        self, worktree_path: Path, base_sha: str, spec: SpecContract
    ) -> PathBoundaryCheck:
        """Inspect diff paths against `allowed_paths` and `protected_paths`."""

    def commit_all(self, worktree_path: Path, message: str) -> str:
        """Stage and commit worktree changes with hooks disabled, returning HEAD SHA."""

    def get_diff(self, worktree_path: Path, base_sha: str) -> str:
        """Return unified Git diff between `base_sha` and current worktree HEAD/working tree."""

    def get_diff_between(
        self, worktree_path: Path, from_sha: str, to_sha: str
    ) -> tuple[str, list[str]]:
        """Return exact incremental `(delta_diff_text, delta_changed_files)` between two SHAs."""

    def get_diff_manifest(
        self,
        worktree_path: Path,
        from_sha: str,
        to_sha: str | None = None,
    ) -> list[DiffManifestEntry]:
        """Return pinned hook-disabled `--no-renames -z` diff manifest entries."""

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return deterministic SHA-256 digest of HEAD, status, and working-tree diff."""

    def get_head_sha(self, worktree_path: Path) -> str:
        """Return current HEAD commit SHA inside `worktree_path`."""

    def get_tree_oid(self, worktree_path: Path, ref: str = "HEAD") -> str:
        """Return the Git tree object ID (`<ref>^{tree}`) inside `worktree_path`."""

    def read_pinned_file_lines(
        self, worktree_path: Path, ref: str, file_path: str
    ) -> list[str] | None:
        """Read pinned file lines at Git `ref:file_path`, returning `None` if absent."""

    def run_verify(
        self,
        worktree_path: Path,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Execute `verify_cmd` inside `worktree_path` with sanitized environment variables."""

    def run_verify_with_trial_merge(
        self,
        worktree_path: Path,
        target_branch: str,
        verify_cmd: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against an ephemeral detached trial-merge with `target_branch`."""

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an isolated worktree directory cleanly."""


@runtime_checkable
class WorktreeObserver(Protocol):
    """Optional non-fatal observer projecting worktree lifecycle status and PR references."""

    def on_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_human: bool = False,
    ) -> None:
        """Project lifecycle status (`in_progress`, `in_review`, `needs_human`, `completed`)."""

    def on_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """Attach an external PR/MR reference URL to `worktree_path`."""


@runtime_checkable
class AgentRunner(Protocol):
    """Execution adapter for Coding/Auto-Fix runs and epistemically isolated Review runs."""

    def run_coding(
        self,
        request: CodingRequest,
        lessons: list[Lesson],
        *,
        stop_event: threading.Event | None = None,
    ) -> CodingResult:
        """Execute initial coding or Auto-Fix inside `request.worktree_path` with scoped lessons."""

    def run_review(
        self,
        request: ReviewRequest,
        *,
        stop_event: threading.Event | None = None,
    ) -> ReviewResult:
        """Execute read-only independent code review. Must NEVER accept or inject lessons."""


@runtime_checkable
class GitHostAdapter(Protocol):
    """Pull Request lifecycle adapter across offline Local Git and GitHub CLI (`gh`)."""

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Atomically ensure `branch_name` exists, creating it from `base_branch` if missing."""

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
        force_push: bool = True,
        refresh_number: int | None = None,
    ) -> PullRequestInfo:
        """Open or update a PR. With `refresh_number`, only edit the matching PR without pushing."""

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Fetch current PR state, human approval status, and CI check rollup."""

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open Pull Requests whose head branch starts with `branch_prefix`."""

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Publish a platform-agnostic commit status (`pending`/`success`/`failure`/`error`)."""

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Fetch bounded diagnostic logs for failed remote CI checks on `pr_number`."""

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Publish a structured review or verification comment on the PR."""

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Record human approval on `pr_number`."""

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
        delete_source_branch: bool = True,
        expected_head_sha: str | None = None,
    ) -> str:
        """Merge `pr_number` into `target_branch` using `merge_strategy` and return merge SHA."""
