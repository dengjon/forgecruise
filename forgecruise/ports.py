"""Extensibility protocols for Spec storage, worktree sandboxes, agent runners, and Git hosts."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from forgecruise.models import (
    CodingRequest,
    CodingResult,
    CommandExecutionResult,
    Lesson,
    MergeStrategy,
    PathBoundaryCheck,
    PullRequestInfo,
    ReviewRequest,
    ReviewResult,
    SpecContract,
)


@runtime_checkable
class SpecStore(Protocol):
    """Persistence contract for unified Markdown + YAML Spec files."""

    def list_specs(self, *, include_archived: bool = True) -> list[SpecContract]:
        """List all specs ordered deterministically by ID."""

    def get_spec(self, spec_id: str) -> SpecContract:
        """Load a single spec by ID from active or archive storage."""

    def save_spec(self, spec: SpecContract) -> SpecContract:
        """Persist frontmatter and body updates to disk."""

    def archive_spec(self, spec_id: str) -> SpecContract:
        """Mark a spec as merged and relocate it to archive storage."""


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

    def snapshot_worktree_state(self, worktree_path: Path) -> str:
        """Return deterministic SHA-256 digest of HEAD, status, and working-tree diff."""

    def get_head_sha(self, worktree_path: Path) -> str:
        """Return current HEAD commit SHA inside `worktree_path`."""

    def run_verify(self, worktree_path: Path, verify_cmd: str) -> CommandExecutionResult:
        """Execute `verify_cmd` inside `worktree_path` with sanitized environment variables."""

    def run_verify_with_trial_merge(
        self, worktree_path: Path, target_branch: str, verify_cmd: str
    ) -> CommandExecutionResult:
        """Run `verify_cmd` against an ephemeral detached trial-merge with `target_branch`."""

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
        """Execute a proposed PoC reproducer test inside an isolated detached scratch worktree."""

    def cleanup_worktree(self, worktree_path: Path) -> None:
        """Remove an isolated worktree directory cleanly."""

    def report_worktree_status(
        self,
        worktree_path: Path,
        *,
        status: str,
        comment: str = "",
        needs_attention: bool = False,
    ) -> None:
        """Optional non-fatal lifecycle projection hook for ADE-backed sandboxes."""

    def attach_worktree_reference(
        self,
        worktree_path: Path,
        *,
        url: str,
        kind: str = "pull_request",
    ) -> None:
        """Optional non-fatal PR/MR URL attachment hook for ADE-backed sandboxes."""

    def get_worktree_metadata(self, worktree_path: Path) -> dict[str, str]:
        """Return optional ADE metadata (`ade_provider`, `ade_workspace_ref`, etc.)."""


@runtime_checkable
class AgentRunner(Protocol):
    """Execution adapter for Coding/Auto-Fix runs and epistemically isolated Review runs."""

    def run_coding(self, request: CodingRequest, lessons: list[Lesson]) -> CodingResult:
        """Execute initial coding or Auto-Fix inside `request.worktree_path` with scoped lessons."""

    def run_review(self, request: ReviewRequest) -> ReviewResult:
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
    ) -> PullRequestInfo:
        """Open a Pull Request for `branch_name` or update the existing open PR."""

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
    ) -> str:
        """Merge `pr_number` into `target_branch` using `merge_strategy` and return merge SHA."""
