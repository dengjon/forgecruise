"""Offline `LocalGitAdapter` simulating branch PRs, checks, approvals, and squash merge."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from forgecruise.models import (
    MergeStrategy,
    PullRequestInfo,
    PullRequestState,
    SpecContract,
)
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
        push_branch: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.store = store
        self.git_bin = shutil.which(git_bin) or "/usr/bin/git"
        self.push_branch = push_branch
        self.commit_statuses: dict[tuple[str, str], dict[str, str | None]] = {}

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

    def _has_origin_remote(self) -> bool:
        proc = self._run_git(["remote", "get-url", "origin"], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def _resolve_ref_sha(self, branch: str, *, prefer_remote: bool = False) -> str | None:
        refs = (
            (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}")
            if prefer_remote
            else (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
        )
        for ref in refs:
            proc = self._run_git(["rev-parse", "--verify", ref], check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        return None

    def _is_mergeable(
        self, target_branch: str, branch_name: str, *, prefer_remote: bool = False
    ) -> bool:
        target_sha = self._resolve_ref_sha(target_branch, prefer_remote=prefer_remote)
        head_sha = self._resolve_ref_sha(branch_name, prefer_remote=prefer_remote)
        if target_sha is None or head_sha is None:
            return False
        merge_tree = self._run_git(
            ["merge-tree", "--write-tree", target_sha, head_sha],
            check=False,
        )
        return merge_tree.returncode == 0

    def _refresh_open_pr(self, pr: PullRequestInfo) -> PullRequestInfo:
        """Refresh mergeability and live branch head SHA for an open Pull Request."""
        if pr.state != PullRequestState.OPEN:
            return pr
        prefer_remote = self.push_branch and self._has_origin_remote()
        if prefer_remote:
            self._run_git(
                [
                    "fetch",
                    "origin",
                    f"+refs/heads/{pr.target_branch}:refs/remotes/origin/{pr.target_branch}",
                ],
                check=False,
            )
            self._run_git(
                [
                    "fetch",
                    "origin",
                    f"+refs/heads/{pr.branch_name}:refs/remotes/origin/{pr.branch_name}",
                ],
                check=False,
            )
        live_head = self._resolve_ref_sha(pr.branch_name, prefer_remote=prefer_remote)
        mergeable = self._is_mergeable(
            pr.target_branch, pr.branch_name, prefer_remote=prefer_remote
        )
        if live_head is not None and live_head != pr.head_sha:
            pr = self.store.update_local_pr_head(pr_number=pr.number, head_sha=live_head)
        return pr.model_copy(update={"mergeable": mergeable})

    def push_branch_ref(
        self,
        *,
        branch_name: str,
        head_sha: str = "",
        force_push: bool = True,
    ) -> None:
        """Push `branch_name` to `origin` when `push_branch=True` and remote exists."""
        if not self.push_branch or not self._has_origin_remote():
            return
        if force_push:
            self._run_git(["push", "--force-with-lease", "origin", branch_name], check=True)
            return
        remote_proc = self._run_git(
            ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
            check=False,
        )
        remote_sha = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
        if not head_sha or remote_sha != head_sha:
            self._run_git(["push", "origin", branch_name], check=True)

    def ensure_branch(self, *, branch_name: str, base_branch: str) -> str:
        """Ensure local `branch_name` exists, creating it from `base_branch` if missing."""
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
            raise LocalGitError(f"Base branch {base_branch!r} does not exist in {self.repo_root}")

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
        if self.push_branch and self._has_origin_remote():
            push_proc = self._run_git(
                ["push", "origin", f"{base_sha}:refs/heads/{branch_name}"],
                check=False,
            )
            if push_proc.returncode != 0:
                self._run_git(["fetch", "origin", branch_name], check=False)
                remote_sha = self._run_git(
                    ["rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"],
                    check=False,
                )
                if remote_sha.returncode == 0 and remote_sha.stdout.strip():
                    return remote_sha.stdout.strip()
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
        self.push_branch_ref(
            branch_name=branch_name,
            head_sha=head_sha,
            force_push=force_push,
        )
        title = f"{spec.id}: {spec.title}"
        pr = self.store.upsert_local_pr(
            spec_id=spec.id,
            branch_name=branch_name,
            target_branch=target_branch,
            title=title,
            body=body,
            head_sha=head_sha,
        )
        prefer_remote = self.push_branch and self._has_origin_remote()
        mergeable = self._is_mergeable(target_branch, branch_name, prefer_remote=prefer_remote)
        return pr.model_copy(update={"mergeable": mergeable})

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Load local Pull Request status including real-time head SHA and mergeability."""
        pr = self.store.get_local_pr(branch_name=branch_name, pr_number=pr_number)
        if pr is None:
            return None
        return self._refresh_open_pr(pr)

    def list_open_pull_requests(self, branch_prefix: str = "fc/") -> list[PullRequestInfo]:
        """List open local Pull Requests whose head branch starts with `branch_prefix`."""
        prs = self.store.list_local_prs(
            state=PullRequestState.OPEN,
            branch_prefix=branch_prefix,
        )
        return [self._refresh_open_pr(pr) for pr in prs]

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Append a comment to the local Pull Request record."""
        self.store.append_local_pr_comment(pr_number=pr_number, body=body)

    def set_commit_status(
        self,
        *,
        sha: str,
        state: str,
        context: str,
        description: str = "",
        target_url: str | None = None,
    ) -> None:
        """Record a deterministic local commit status entry for `(sha, context)`."""
        self.commit_statuses[(sha, context)] = {
            "state": state,
            "description": description,
            "target_url": target_url,
        }

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Mark the local Pull Request as human-approved."""
        existing = self.store.get_local_pr(pr_number=pr_number)
        if existing is not None and existing.state == PullRequestState.OPEN:
            self._refresh_open_pr(existing)
        pr = self.store.set_local_pr_approved(pr_number=pr_number, approver=approver)
        prefer_remote = self.push_branch and self._has_origin_remote()
        mergeable = self._is_mergeable(
            pr.target_branch, pr.branch_name, prefer_remote=prefer_remote
        )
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
        pr = self.store.get_local_pr(pr_number=pr_number)
        if pr is None:
            raise LocalGitError(f"Local Pull Request #{pr_number} does not exist")

        target_ref = f"refs/heads/{target_branch}"
        prefer_remote = self.push_branch and self._has_origin_remote()
        if prefer_remote:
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
                    f"+refs/heads/{pr.branch_name}:refs/remotes/origin/{pr.branch_name}",
                ],
                check=False,
            )

        target_sha = self._resolve_ref_sha(target_branch, prefer_remote=prefer_remote)
        if target_sha is None:
            raise LocalGitError(
                f"Target branch {target_branch!r} does not exist in {self.repo_root}"
            )
        head_symref = self._run_git(
            ["symbolic-ref", "-q", "HEAD"],
            check=False,
        ).stdout.strip()
        local_target_proc = self._run_git(["rev-parse", "--verify", target_ref], check=False)
        if local_target_proc.returncode != 0:
            self._run_git(["update-ref", target_ref, target_sha], check=True)
        else:
            local_target_sha = local_target_proc.stdout.strip()
            if local_target_sha != target_sha:
                if head_symref == target_ref:
                    self._run_git(["read-tree", "-u", "-m", local_target_sha, target_sha])
                self._run_git(["update-ref", target_ref, target_sha, local_target_sha], check=True)

        source_sha = self._resolve_ref_sha(pr.branch_name, prefer_remote=prefer_remote)
        if source_sha is None:
            raise LocalGitError(f"PR branch {pr.branch_name!r} does not exist in {self.repo_root}")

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
                    f"No non-merge commits to rebase from {pr.branch_name} onto {target_branch}"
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
                        f"Rebase conflict replaying {commit_oid[:8]} onto {target_branch}: {detail}"
                    )
                tree_sha = merge_tree.stdout.splitlines()[0].strip()
                meta = self._run_git(["show", "-s", "--format=%an%x00%ae%x00%B", commit_oid]).stdout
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
                    parts[2].strip() if len(parts) > 2 and parts[2].strip() else commit_title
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
                    f"Merge conflict merging {pr.branch_name} into {target_branch}: {detail}"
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

        if head_symref == target_ref:
            self._run_git(["read-tree", "-u", "-m", target_sha, merge_sha])

        self._run_git(["update-ref", target_ref, merge_sha, target_sha])
        if self.push_branch and self._has_origin_remote():
            self._run_git(["push", "origin", f"{merge_sha}:refs/heads/{target_branch}"], check=True)
            self._run_git(
                [
                    "fetch",
                    "origin",
                    f"+refs/heads/{target_branch}:refs/remotes/origin/{target_branch}",
                ],
                check=False,
            )
        self.store.set_local_pr_merged(pr_number=pr_number, merge_sha=merge_sha)
        return merge_sha
