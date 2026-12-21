"""Typed `GitHubCLIAdapter` wrapping official `gh pr` commands with JSON output."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from forgecruise.models import CheckStatus, PullRequestInfo, PullRequestState, SpecContract

SubprocessFn = Callable[..., subprocess.CompletedProcess[str]]

GH_PR_JSON_FIELDS = (
    "number,url,headRefName,baseRefName,headRefOid,state,"
    "reviewDecision,mergeStateStatus,statusCheckRollup"
)

FAILED_CHECK_CONCLUSIONS = frozenset(
    {
        "ACTION_REQUIRED",
        "CANCELLED",
        "ERROR",
        "FAILURE",
        "STALE",
        "STARTUP_FAILURE",
        "TIMED_OUT",
    }
)


class GitHostError(RuntimeError):
    """Raised when `gh` or remote Git push/merge operations fail."""


def _rollup_checks(items: list[dict[str, Any]] | None) -> tuple[CheckStatus, str]:
    if not items:
        return CheckStatus.PASSED, "No status checks configured"

    failed_names: list[str] = []
    pending_names: list[str] = []

    for item in items:
        name = str(item.get("name") or item.get("context") or "check")
        status = str(item.get("status") or "").upper()
        state = str(item.get("state") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()

        if conclusion in FAILED_CHECK_CONCLUSIONS or state in {"ERROR", "FAILURE"}:
            failed_names.append(name)
        elif (status and status != "COMPLETED") or state == "PENDING":
            pending_names.append(name)

    if failed_names:
        return CheckStatus.FAILED, f"Failed checks: {', '.join(failed_names)}"
    if pending_names:
        return CheckStatus.PENDING, f"Pending checks: {', '.join(pending_names)}"
    return CheckStatus.PASSED, f"{len(items)} check(s) green"


def _parse_gh_pr_payload(data: dict[str, Any]) -> PullRequestInfo:
    raw_state = str(data.get("state") or "OPEN").upper()
    if raw_state == "MERGED":
        state = PullRequestState.MERGED
    elif raw_state == "CLOSED":
        state = PullRequestState.CLOSED
    else:
        state = PullRequestState.OPEN

    review_decision = str(data.get("reviewDecision") or "").upper()
    merge_state = str(data.get("mergeStateStatus") or "CLEAN").upper()
    mergeable = merge_state not in {"CONFLICTING", "DIRTY"}
    checks_raw = data.get("statusCheckRollup")
    checks_list = checks_raw if isinstance(checks_raw, list) else None
    checks_status, checks_summary = _rollup_checks(checks_list)

    return PullRequestInfo(
        number=int(data["number"]),
        url=str(data.get("url") or ""),
        branch_name=str(data.get("headRefName") or ""),
        target_branch=str(data.get("baseRefName") or ""),
        head_sha=str(data.get("headRefOid") or ""),
        state=state,
        approved=(review_decision == "APPROVED"),
        checks_status=checks_status,
        checks_summary=checks_summary,
        mergeable=mergeable,
    )


class GitHubCLIAdapter:
    """Thin typed wrapper over official `gh pr` commands."""

    def __init__(
        self,
        repo_root: Path,
        *,
        gh_bin: str = "gh",
        git_bin: str = "git",
        push_branch: bool = True,
        runner_fn: SubprocessFn | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.gh_bin = shutil.which(gh_bin) or gh_bin
        self.git_bin = shutil.which(git_bin) or git_bin
        self.push_branch = push_branch
        self._runner_fn: SubprocessFn = runner_fn or subprocess.run

    def _exec(self, argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = self._runner_fn(
            argv,
            cwd=self.repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise GitHostError(f"Command failed ({' '.join(argv[:3])}): {detail}")
        return proc

    def get_pull_request(
        self, *, branch_name: str, pr_number: int | None = None
    ) -> PullRequestInfo | None:
        """Query `gh pr view <selector> --json ...` and parse normalized `PullRequestInfo`."""
        selector = str(pr_number) if pr_number is not None else branch_name
        proc = self._exec(
            [self.gh_bin, "pr", "view", selector, "--json", GH_PR_JSON_FIELDS],
            check=False,
        )
        if proc.returncode != 0:
            err_lower = (proc.stderr or proc.stdout or "").lower()
            if "no pull requests found" in err_lower or "could not resolve" in err_lower:
                return None
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
            raise GitHostError(f"gh pr view failed for {selector!r}: {detail}")

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid JSON from gh pr view: {exc}") from exc

        if not isinstance(payload, dict):
            raise GitHostError("Expected JSON object from gh pr view")
        return _parse_gh_pr_payload(payload)

    def ensure_pull_request(
        self,
        *,
        spec: SpecContract,
        branch_name: str,
        target_branch: str,
        head_sha: str,
        body: str,
    ) -> PullRequestInfo:
        """Push `branch_name` (when enabled) and create or update the GitHub Pull Request."""
        if self.push_branch:
            self._exec(
                [
                    self.git_bin,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "push",
                    "--force-with-lease",
                    "origin",
                    branch_name,
                ]
            )

        title = f"{spec.id}: {spec.title}"
        existing = self.get_pull_request(branch_name=branch_name)
        if existing is not None and existing.state == PullRequestState.OPEN:
            self._exec(
                [
                    self.gh_bin,
                    "pr",
                    "edit",
                    str(existing.number),
                    "--title",
                    title,
                    "--body",
                    body,
                ]
            )
            refreshed = self.get_pull_request(branch_name=branch_name, pr_number=existing.number)
            if refreshed is None:
                raise GitHostError(f"PR #{existing.number} disappeared after gh pr edit")
            return refreshed

        self._exec(
            [
                self.gh_bin,
                "pr",
                "create",
                "--head",
                branch_name,
                "--base",
                target_branch,
                "--title",
                title,
                "--body",
                body,
            ]
        )
        created = self.get_pull_request(branch_name=branch_name)
        if created is None:
            raise GitHostError(f"PR for branch {branch_name!r} not visible after gh pr create")
        return created

    def post_comment(self, *, pr_number: int, body: str) -> None:
        """Post a comment on GitHub PR `pr_number` via `gh pr comment`."""
        self._exec([self.gh_bin, "pr", "comment", str(pr_number), "--body", body])

    def approve_pull_request(
        self, *, pr_number: int, approver: str = "engineer"
    ) -> PullRequestInfo:
        """Submit an approving review via `gh pr review --approve`."""
        _ = approver
        self._exec([self.gh_bin, "pr", "review", str(pr_number), "--approve"])
        refreshed = self.get_pull_request(branch_name="", pr_number=pr_number)
        if refreshed is None:
            raise GitHostError(f"PR #{pr_number} not found after gh pr review --approve")
        return refreshed

    def merge_pull_request(self, *, pr_number: int, target_branch: str, commit_title: str) -> str:
        """Squash-merge `pr_number` via `gh pr merge --squash` and return merge commit OID."""
        _ = target_branch
        self._exec(
            [
                self.gh_bin,
                "pr",
                "merge",
                str(pr_number),
                "--squash",
                "--delete-branch",
                "--subject",
                commit_title,
            ]
        )
        view_proc = self._exec([self.gh_bin, "pr", "view", str(pr_number), "--json", "mergeCommit"])
        try:
            payload = json.loads(view_proc.stdout)
        except json.JSONDecodeError as exc:
            raise GitHostError(f"Invalid mergeCommit JSON from gh pr view: {exc}") from exc

        merge_commit = payload.get("mergeCommit") if isinstance(payload, dict) else None
        if isinstance(merge_commit, dict) and merge_commit.get("oid"):
            return str(merge_commit["oid"])
        return "merged"
