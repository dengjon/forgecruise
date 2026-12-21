"""Offline `LocalGitAdapter` simulating branch PRs, checks, approvals, and squash merge."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from forgecruise.models import PullRequestInfo, SpecContract
from forgecruise.store import RuntimeStore
from forgecruise.workspace import build_sanitized_env


class LocalGitError(RuntimeError):
    """Raised when local Git PR operations or squash merges fail."""


class LocalGitAdapter:
    """Offline Git host adapter backed by local branches and SQLite WAL PR metadata."""

    def __init__(
        self,
        repo_root: Path,
        store: RuntimeStore,
        *,
        git_bin: str = "git",
    ) -> None:
        self.repo_root = repo_root
        self.store = store
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", *args]
        proc = subprocess.run(
            cmd,
            cwd=self.repo_root,
            env=build_sanitized_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise LocalGitError(f"Local Git operation failed ({' '.join(args)}): {detail}")
        return proc

    def _is_mergeable(self, target_branch: str, branch_name: str) -> bool:
        target_ok = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{target_branch}"],
            check=False,
        )
        head_ok = self._run_git(
            ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
            check=False,
        )
        if target_ok.returncode != 0 or head_ok.returncode != 0:
            return False
        merge_tree = self._run_git(
            ["merge-tree", "--write-tree", target_branch, branch_name],
            check=False,
        )
        return merge_tree.returncode == 0

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
    ) -> PullRequestInfo:
        """Create or update a local Pull Request record and verify Git mergeability."""
        title = f"{spec.id}: {spec.title}"
        pr = self.store.upsert_local_pr(
            spec_id=spec.id,
            branch_name=branch_name,
            target_branch=target_branch,
            title=title,
            body=body,
            head_sha=head_sha,
        )
        mergeable = self._is_mergeable(target_branch, branch_name)
        return pr.model_copy(update={"mergeable": mergeable})

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Load local Pull Request status including real-time mergeability."""
        pr = self.store.get_local_pr(branch_name=branch_name, pr_number=pr_number)
        if pr is None:
            return None
        if pr.state.value == "merged":
            return pr
        mergeable = self._is_mergeable(pr.target_branch, pr.branch_name)
        return pr.model_copy(update={"mergeable": mergeable})

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Append a comment to the local Pull Request record."""
        self.store.append_local_pr_comment(pr_number=pr_number, body=body)

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Mark the local Pull Request as human-approved."""
        pr = self.store.set_local_pr_approved(pr_number=pr_number, approver=approver)
        mergeable = self._is_mergeable(pr.target_branch, pr.branch_name)
        return pr.model_copy(update={"mergeable": mergeable})

    def merge_pull_request(self, *, pr_number: int, target_branch: str, commit_title: str) -> str:
        """Squash-merge `pr_number` into `target_branch` cleanly using Git two-tree plumbing."""
        pr = self.store.get_local_pr(pr_number=pr_number)
        if pr is None:
            raise LocalGitError(f"Local Pull Request #{pr_number} does not exist")

        target_ref = f"refs/heads/{target_branch}"
        target_sha = self._run_git(["rev-parse", "--verify", target_ref]).stdout.strip()

        merge_tree = self._run_git(
            ["merge-tree", "--write-tree", target_branch, pr.branch_name],
            check=False,
        )
        if merge_tree.returncode != 0:
            detail = merge_tree.stdout.strip() or merge_tree.stderr.strip()
            raise LocalGitError(
                f"Merge conflict merging {pr.branch_name} into {target_branch}: {detail}"
            )
        tree_sha = merge_tree.stdout.splitlines()[0].strip()

        merge_sha = self._run_git(
            [
                "-c",
                "user.name=ForgeCruise Merger",
                "-c",
                "user.email=merger@forgecruise.local",
                "commit-tree",
                tree_sha,
                "-p",
                target_sha,
                "-m",
                commit_title,
            ]
        ).stdout.strip()

        head_symref = self._run_git(
            ["symbolic-ref", "-q", "HEAD"],
            check=False,
        ).stdout.strip()

        if head_symref == target_ref:
            self._run_git(["read-tree", "-u", "-m", target_sha, merge_sha])

        self._run_git(["update-ref", target_ref, merge_sha, target_sha])
        self.store.set_local_pr_merged(pr_number=pr_number, merge_sha=merge_sha)
        return merge_sha
