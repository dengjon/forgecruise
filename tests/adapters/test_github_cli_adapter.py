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


def test_github_app_token_provider_mints_and_caches_installation_token(tmp_path: Path) -> None:
    from io import BytesIO

    from forgecruise.config import GitHubAppConfig
    from forgecruise.hosts.github import (
        GitHubAppTokenProvider,
        resolve_github_app_provider,
    )

    calls: list[tuple[str, str]] = []
    current_time = [1_700_000_000.0]

    class _FakeResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._buf = BytesIO(json.dumps(payload).encode("utf-8"))

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(req: Any, timeout: float = 15.0) -> _FakeResponse:
        _ = timeout
        calls.append((req.full_url, str(req.get_header("Authorization"))))
        return _FakeResponse(
            {
                "token": f"ghs_install_token_{len(calls)}",
                "expires_at": "2023-11-14T23:13:20Z",
            }
        )

    provider = GitHubAppTokenProvider(
        app_id="6325411",
        installation_id="195584585",
        sign_fn=lambda data: b"signed:" + data[:8],
        urlopen_fn=fake_urlopen,
        clock_fn=lambda: current_time[0],
    )

    first = provider.get_token()
    second = provider.get_token()
    assert first == "ghs_install_token_1"
    assert second == "ghs_install_token_1"
    assert len(calls) == 1
    assert calls[0][0].endswith("/app/installations/195584585/access_tokens")
    assert calls[0][1].startswith("Bearer ")

    # Advance clock past cache margin -> refreshes cleanly
    current_time[0] += 3600.0
    refreshed = provider.get_token()
    assert refreshed == "ghs_install_token_2"
    assert len(calls) == 2

    # Env vars override config values cleanly
    key_file = tmp_path / "bot.pem"
    key_file.write_text("dummy", encoding="utf-8")
    resolved = resolve_github_app_provider(
        github_app=GitHubAppConfig(app_id="111", installation_id="222"),
        env={
            "FORGECRUISE_GITHUB_APP_ID": "6325411",
            "FORGECRUISE_GITHUB_APP_INSTALLATION_ID": "195584585",
            "FORGECRUISE_GITHUB_APP_PRIVATE_KEY_PATH": str(key_file),
        },
    )
    assert resolved is not None
    assert resolved.app_id == "6325411"
    assert resolved.installation_id == "195584585"
    assert resolved.private_key_path == key_file


def test_github_cli_adapter_uses_bot_for_pr_ops_and_human_for_approve_with_latest_reviews(
    tmp_path: Path,
) -> None:
    from forgecruise.hosts.github import GitHubAppTokenProvider

    recorded: list[tuple[list[str], dict[str, str] | None]] = []
    pr_exists = False
    approved = False

    class _StubProvider(GitHubAppTokenProvider):
        def __init__(self) -> None:
            super().__init__(
                app_id="6325411",
                installation_id="195584585",
                sign_fn=lambda _b: b"sig",
            )

        def get_token(self, *, force_refresh: bool = False) -> str:
            _ = force_refresh
            return "ghs_bot_installation_token"

    def fake_runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal pr_exists, approved
        recorded.append((list(argv), kwargs.get("env")))
        if argv[1:3] == ["pr", "view"]:
            if not pr_exists:
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="no pull requests found for branch"
                )
            # Simulate an unprotected branch where reviewDecision is empty,
            # while latestReviews carries the human APPROVED review.
            payload = {
                "number": 7,
                "url": "https://github.com/dengjon/forgecruise/pull/7",
                "headRefName": "fc/FEAT-001-stream-events",
                "baseRefName": "master",
                "headRefOid": "cafebabe",
                "state": "OPEN",
                "reviewDecision": "",
                "latestReviews": [{"state": "APPROVED"}] if approved else [],
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        if argv[1:3] == ["pr", "create"]:
            pr_exists = True
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1:3] == ["pr", "review"]:
            approved = True
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        git_bin="git",
        push_branch=True,
        token_provider=_StubProvider(),
        runner_fn=fake_runner,
    )
    pr = adapter.ensure_pull_request(
        spec=_sample_spec(),
        branch_name="fc/FEAT-001-stream-events",
        target_branch="master",
        head_sha="cafebabe",
        body="Bot PR",
    )
    assert pr.number == 7
    assert pr.approved is False

    # Push used GIT_CONFIG_* extraheader (bot identity, token kept out of argv)
    push_cmd, push_env = recorded[0]
    assert "push" in push_cmd
    assert "ghs_bot_installation_token" not in " ".join(push_cmd)
    assert push_env is not None
    assert push_env.get("GIT_CONFIG_KEY_2") == "http.https://github.com/.extraheader"
    assert push_env.get("GIT_CONFIG_VALUE_2", "").startswith("AUTHORIZATION: basic ")

    # PR create used bot GH_TOKEN
    create_entries = [(cmd, env) for cmd, env in recorded if cmd[1:3] == ["pr", "create"]]
    assert len(create_entries) == 1
    assert create_entries[0][1] is not None
    assert create_entries[0][1].get("GH_TOKEN") == "ghs_bot_installation_token"

    # Human approval runs WITHOUT overriding env with bot token, and latestReviews marks approved
    approved_pr = adapter.approve_pull_request(pr_number=7)
    assert approved_pr.approved is True
    review_entries = [(cmd, env) for cmd, env in recorded if cmd[1:3] == ["pr", "review"]]
    assert len(review_entries) == 1
    assert review_entries[0][1] is None
