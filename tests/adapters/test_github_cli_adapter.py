"""Offline subprocess fixture tests for `GitHubCLIAdapter`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.hosts.github import GitHostError, GitHubCLIAdapter
from forgecruise.models import CheckStatus, PullRequestState, SpecContract, SpecKind, SpecStatus


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FEAT-001",
        slug="stream-events",
        title="Add SSE event endpoint",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        body_markdown="## Goal\nStream runtime events.\n",
    )


def test_github_cli_adapter_create_edit_checks_approve_and_merge(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    pr_exists = False
    approved = False
    checks: list[dict[str, Any]] = [
        {"name": "backend", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ]

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal pr_exists, approved
        recorded_cmds.append(list(argv))

        if argv[1:3] == ["pr", "view"]:
            if "--json" in argv and argv[-1] == "mergeCommit":
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"mergeCommit": {"oid": "abc123def456"}}), stderr=""
                )
            if not pr_exists:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="no pull requests found for branch"
                )
            payload = {
                "number": 42,
                "url": "https://github.com/example/repo/pull/42",
                "headRefName": "fc/FEAT-001-stream-events",
                "baseRefName": "main",
                "headRefOid": "deadbeef1234",
                "state": "OPEN",
                "reviewDecision": "APPROVED" if approved else "REVIEW_REQUIRED",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": checks,
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        if argv[1:3] == ["pr", "create"]:
            pr_exists = True
            return subprocess.CompletedProcess(
                argv, 0, stdout="https://github.com/example/repo/pull/42\n", stderr=""
            )

        if argv[1:3] == ["pr", "review"]:
            approved = True
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        git_bin="git",
        push_branch=True,
        runner_fn=fake_runner,
    )
    spec = _sample_spec()

    # First sync pushes branch and creates PR #42
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-001-stream-events",
        target_branch="main",
        head_sha="deadbeef1234",
        body="Autonomous PR",
    )
    assert pr.number == 42
    assert pr.state == PullRequestState.OPEN
    assert pr.approved is False
    assert pr.checks_status == CheckStatus.PASSED
    assert any("core.hooksPath=/dev/null" in cmd for cmd in recorded_cmds)
    assert any(cmd[:3] == [adapter.gh_bin, "pr", "create"] for cmd in recorded_cmds)

    # Second sync edits existing PR instead of creating a duplicate
    checks = [{"name": "backend", "status": "COMPLETED", "conclusion": "FAILURE"}]
    updated = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-001-stream-events",
        target_branch="main",
        head_sha="deadbeef1234",
        body="Updated PR body",
    )
    assert updated.checks_status == CheckStatus.FAILED
    assert any(cmd[:3] == [adapter.gh_bin, "pr", "edit"] for cmd in recorded_cmds)

    # Comment, approve, and squash-merge
    adapter.post_comment(pr_number=42, body="Independent review clean")
    approved_pr = adapter.approve_pull_request(pr_number=42)
    assert approved_pr.approved is True

    merge_oid = adapter.merge_pull_request(
        pr_number=42,
        target_branch="main",
        commit_title="feat: Add SSE event endpoint (FEAT-001)",
    )
    assert merge_oid == "abc123def456"


def test_github_cli_adapter_surfaces_auth_errors(tmp_path: Path) -> None:
    def failing_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 401: Bad credentials")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=failing_runner)
    with pytest.raises(GitHostError, match="Bad credentials"):
        adapter.get_pull_request(branch_name="fc/FEAT-001-stream-events")
