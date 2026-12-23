"""Offline `LocalGitAdapter` simulating branch PRs, checks, approvals, and squash merge."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from forgecruise.models import CheckStatus, MergeStrategy, PullRequestInfo, SpecContract
from forgecruise.store import RuntimeStore
from forgecruise.workspace import GitRepoLocks, build_sanitized_env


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
        repo_locks: GitRepoLocks | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.store = store
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.repo_locks = repo_locks or GitRepoLocks()

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", *args]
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

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Ensure local `branch_name` exists, creating it from `base_branch` if missing."""
        with self.repo_locks.git_admin():
            existing = self._run_git(
                ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                check=False,
            )
            if existing.returncode == 0:
                return existing.stdout.strip()

            base_sha: str | None = None
            for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
                proc = self._run_git(["rev-parse", "--verify", ref], check=False)
                if proc.returncode == 0:
                    base_sha = proc.stdout.strip()
                    break
            if base_sha is None:
                raise LocalGitError(
                    f"Base branch {base_branch!r} does not exist in {self.repo_root}"
                )

            create_proc = self._run_git(["branch", branch_name, base_sha], check=False)
            if create_proc.returncode != 0:
                recheck = self._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{branch_name}"],
                    check=False,
                )
                if recheck.returncode == 0:
                    return recheck.stdout.strip()
                detail = create_proc.stderr.strip() or create_proc.stdout.strip()
                raise LocalGitError(
                    f"Failed to create local branch {branch_name!r} from {base_branch!r}: {detail}"
                )
            return base_sha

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
        """Create or update a local Pull Request record and verify Git mergeability."""
        _ = force_push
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

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open local Pull Requests matching `branch_prefix` with live mergeability."""
        prs = self.store.list_open_local_prs(branch_prefix=branch_prefix)
        return [
            pr.model_copy(
                update={"mergeable": self._is_mergeable(pr.target_branch, pr.branch_name)}
            )
            for pr in prs
        ]

    def set_commit_status(
        self,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Persist a local commit status in SQLite WAL."""
        self.store.set_local_commit_status(
            sha=sha,
            state=state,
            context=context,
            description=description,
            target_url=target_url,
        )

    def get_failed_checks_log(
        self, *, pr_number: int, head_sha: str, max_bytes: int = 12288
    ) -> str:
        """Return a concise local failure summary if local PR checks recorded a failure."""
        if max_bytes <= 0:
            return ""
        pr = self.store.get_local_pr(pr_number=pr_number)
        if pr is None or pr.checks_status != CheckStatus.FAILED:
            return ""
        if head_sha.strip() and pr.head_sha and pr.head_sha != head_sha.strip():
            return ""
        summary = pr.checks_summary.strip()
        if not summary:
            return ""
        encoded = summary.encode("utf-8")
        if len(encoded) <= max_bytes:
            return summary
        return encoded[:max_bytes].decode("utf-8", errors="ignore")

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

    def merge_pull_request(
        self,
        *,
        pr_number: int,
        target_branch: str,
        commit_title: str,
        merge_strategy: MergeStrategy = MergeStrategy.SQUASH,
    ) -> str:
        """Merge `pr_number` into `target_branch` using `squash`, `merge`, or `rebase`."""
        with self.repo_locks.merge_branch(target_branch):
            pr = self.store.get_local_pr(pr_number=pr_number)
            if pr is None:
                raise LocalGitError(f"Local Pull Request #{pr_number} does not exist")

            target_ref = f"refs/heads/{target_branch}"
            with self.repo_locks.git_admin():
                target_sha = self._run_git(["rev-parse", "--verify", target_ref]).stdout.strip()
                source_sha = self._run_git(
                    ["rev-parse", "--verify", f"refs/heads/{pr.branch_name}"]
                ).stdout.strip()

                if merge_strategy == MergeStrategy.REBASE:
                    commits = [
                        line.strip()
                        for line in self._run_git(
                            [
                                "rev-list",
                                "--reverse",
                                "--topo-order",
                                "--no-merges",
                                f"{target_sha}..{source_sha}",
                            ]
                        ).stdout.splitlines()
                        if line.strip()
                    ]
                    if not commits:
                        raise LocalGitError(
                            f"No non-merge commits to rebase from "
                            f"{pr.branch_name} onto {target_branch}"
                        )
                    current_tip = target_sha
                    for commit_oid in commits:
                        parent_sha = self._run_git(["rev-parse", f"{commit_oid}^"]).stdout.strip()
                        merge_tree = self._run_git(
                            [
                                "merge-tree",
                                "--write-tree",
                                f"--merge-base={parent_sha}",
                                current_tip,
                                commit_oid,
                            ],
                            check=False,
                        )
                        if merge_tree.returncode != 0:
                            detail = merge_tree.stdout.strip() or merge_tree.stderr.strip()
                            raise LocalGitError(
                                f"Rebase conflict replaying {commit_oid[:8]} "
                                f"onto {target_branch}: {detail}"
                            )
                        tree_sha = merge_tree.stdout.splitlines()[0].strip()
                        meta = self._run_git(
                            ["show", "-s", "--format=%an%x00%ae%x00%B", commit_oid]
                        ).stdout
                        parts = meta.split("\x00", 2)
                        author_name = (
                            parts[0].strip()
                            if len(parts) > 0 and parts[0].strip()
                            else "ForgeCruise Merger"
                        )
                        author_email = (
                            parts[1].strip()
                            if len(parts) > 1 and parts[1].strip()
                            else "merger@forgecruise.local"
                        )
                        commit_msg = (
                            parts[2].strip()
                            if len(parts) > 2 and parts[2].strip()
                            else commit_title
                        )
                        current_tip = self._run_git(
                            [
                                "-c",
                                f"user.name={author_name}",
                                "-c",
                                f"user.email={author_email}",
                                "commit-tree",
                                tree_sha,
                                "-p",
                                current_tip,
                                "-m",
                                commit_msg,
                            ]
                        ).stdout.strip()
                    merge_sha = current_tip
                else:
                    merge_tree = self._run_git(
                        ["merge-tree", "--write-tree", target_sha, source_sha],
                        check=False,
                    )
                    if merge_tree.returncode != 0:
                        detail = merge_tree.stdout.strip() or merge_tree.stderr.strip()
                        raise LocalGitError(
                            f"Merge conflict merging {pr.branch_name} "
                            f"into {target_branch}: {detail}"
                        )
                    tree_sha = merge_tree.stdout.splitlines()[0].strip()

                    parent_args = ["-p", target_sha]
                    if merge_strategy == MergeStrategy.MERGE and source_sha != target_sha:
                        parent_args.extend(["-p", source_sha])

                    merge_sha = self._run_git(
                        [
                            "-c",
                            "user.name=ForgeCruise Merger",
                            "-c",
                            "user.email=merger@forgecruise.local",
                            "commit-tree",
                            tree_sha,
                            *parent_args,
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
