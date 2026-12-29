"""Offline subprocess fixture tests for `GitHubCLIAdapter`."""

from __future__ import annotations

import base64
import errno
import http.client
import io
import json
import socket
import ssl
import stat
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from forgecruise.config import (
    ENV_GITHUB_APP_PRIVATE_KEY,
    ENV_GITHUB_APP_PRIVATE_KEY_B64,
    GitHubAppConfig,
)
from forgecruise.hosts._common import _TrackedHTTPSConnection
from forgecruise.hosts.github import (
    GH_PR_JSON_FIELDS,
    GitHostError,
    GitHubAppTokenProvider,
    GitHubCLIAdapter,
    _default_http_post,
    _parse_gh_pr_payload,
    decode_private_key_material,
)
from forgecruise.hosts.local import LocalGitAdapter
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestState,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.ports import GitHostAdapter
from forgecruise.store import RuntimeStore


def _dummy_pem() -> str:
    begin = "-----" + "BEGIN RSA " + "PRIVATE KEY-----"
    end = "-----" + "END RSA " + "PRIVATE KEY-----"
    return f"{begin}\nMIIEFAKEKEYMATERIALFORUNITTESTS\n{end}\n"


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
            if (
                "--json" in argv
                and "mergeCommit" in argv[-1].split(",")
                and "isCrossRepository" in argv[-1]
            ):
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"state": "MERGED", "mergeCommit": {"oid": "abc123def456"}}),
                    stderr="",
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
                "latestReviews": (
                    [
                        {
                            "state": "APPROVED",
                            "commit": {"oid": "deadbeef1234"},
                            "author": {"login": "alice", "__typename": "User"},
                        }
                    ]
                    if approved
                    else []
                ),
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

    # A refresh must never push, create, or publish evidence for a different head.
    recorded_cmds.clear()

    def refresh(sha: str) -> None:
        adapter.ensure_pull_request(
            spec=spec,
            branch_name=pr.branch_name,
            target_branch="main",
            head_sha=sha,
            body="Final evidence",
            force_push=False,
            refresh_number=pr.number,
        )

    refresh(pr.head_sha)
    with pytest.raises(GitHostError):
        refresh("different")
    pr_exists = False
    with pytest.raises(GitHostError):
        refresh(pr.head_sha)
    pr_exists = True
    assert all(cmd[0] != adapter.git_bin and "create" not in cmd for cmd in recorded_cmds)
    assert sum(cmd[1:3] == ["pr", "edit"] for cmd in recorded_cmds) == 1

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


def test_github_app_token_provider_caches_and_auto_refreshes(tmp_path: Path) -> None:
    fake_pem = tmp_path / "bot.pem"
    fake_pem.write_text("DUMMY PEM FOR UNIT TEST", encoding="utf-8")

    now = [1_700_000_000.0]
    http_calls: list[tuple[str, dict[str, str]]] = []
    mint_count = [0]

    def fake_sign(signing_input: bytes, key_path: Path) -> bytes:
        assert key_path == fake_pem
        assert b"." in signing_input
        return b"signed-bytes"

    def fake_post(url: str, headers: dict[str, str]) -> dict[str, Any]:
        http_calls.append((url, headers))
        mint_count[0] += 1
        return {
            "token": f"ghs_tok_{mint_count[0]}",
            "expires_at": "2023-11-14T23:13:20Z",  # 1700003600.0 (now + 3600)
        }

    cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(fake_pem),
    )
    provider = GitHubAppTokenProvider(
        cfg,
        refresh_margin_sec=300,
        sign_fn=fake_sign,
        http_post_fn=fake_post,
        clock_fn=lambda: now[0],
    )

    assert provider.get_token() == "ghs_tok_1"
    # Still within cache window -> zero extra HTTP calls
    now[0] += 1800.0
    assert provider.get_token() == "ghs_tok_1"
    assert len(http_calls) == 1
    assert "/app/installations/200002/access_tokens" in http_calls[0][0]

    # Within 5-min expiry margin -> automatically mints fresh token
    now[0] = 1_700_003_350.0
    assert provider.get_token() == "ghs_tok_2"
    assert len(http_calls) == 2


def test_github_cli_adapter_uses_bot_token_for_pr_ops_and_human_auth_for_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "ambient-enterprise")
    monkeypatch.setenv(ENV_GITHUB_APP_PRIVATE_KEY, _dummy_pem())
    monkeypatch.setenv(
        ENV_GITHUB_APP_PRIVATE_KEY_B64,
        base64.b64encode(_dummy_pem().encode("utf-8")).decode("ascii"),
    )
    fake_pem = tmp_path / "bot.pem"
    fake_pem.write_text("DUMMY PEM", encoding="utf-8")

    cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(fake_pem),
    )
    provider = GitHubAppTokenProvider(
        cfg,
        sign_fn=lambda _data, _p: b"sig",
        http_post_fn=lambda _u, _h: {"token": "ghs_bot_live_token"},
    )

    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_runner(
        argv: list[str], *, env: dict[str, str] | None = None, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), dict(env) if env is not None else None))
        if argv[1:3] == ["pr", "view"]:
            payload = {
                "number": 7,
                "url": "https://github.com/example/repo/pull/7",
                "headRefName": "fc/FEAT-001-stream-events",
                "baseRefName": "master",
                "headRefOid": "deadbeef",
                "state": "OPEN",
                "reviewDecision": "APPROVED",
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "commit": {"oid": "deadbeef"},
                        "author": {"login": "alice", "__typename": "User"},
                    }
                ],
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        git_bin="git",
        token_provider=provider,
        runner_fn=fake_runner,
    )

    adapter.ensure_pull_request(
        spec=_sample_spec(),
        branch_name="fc/FEAT-001-stream-events",
        target_branch="master",
        head_sha="deadbeef",
        body="Bot PR",
    )
    push_argv, push_env = calls[0]
    assert "credential.helper=!gh auth git-credential" in push_argv
    assert push_env is not None and push_env.get("GH_TOKEN") == "ghs_bot_live_token"
    for _, env in calls:
        assert env and "GITHUB_TOKEN" not in env and "GH_ENTERPRISE_TOKEN" not in env
    assert ENV_GITHUB_APP_PRIVATE_KEY not in push_env
    assert ENV_GITHUB_APP_PRIVATE_KEY_B64 not in push_env

    calls.clear()
    adapter.approve_pull_request(pr_number=7)
    approve_argv, approve_env = calls[0]
    assert approve_argv[1:3] == ["pr", "review"]
    assert approve_env is not None and "GH_TOKEN" not in approve_env
    assert ENV_GITHUB_APP_PRIVATE_KEY not in approve_env
    assert ENV_GITHUB_APP_PRIVATE_KEY_B64 not in approve_env


def test_github_app_token_provider_reads_env_pem_and_base64_and_cleans_ephemeral_file(
    tmp_path: Path,
) -> None:
    pem_text = _dummy_pem()
    escaped_single_line = pem_text.strip().replace("\n", "\\n")
    b64_pem = base64.b64encode(pem_text.encode("utf-8")).decode("ascii")

    seen_paths: list[Path] = []
    seen_contents: list[str] = []

    def fake_sign(signing_input: bytes, key_path: Path) -> bytes:
        assert b"." in signing_input
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
        seen_paths.append(key_path)
        seen_contents.append(key_path.read_text(encoding="utf-8"))
        return b"ephemeral-sig"

    cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(tmp_path / "does-not-exist.pem"),
    )

    # 1. Raw PEM with escaped `\n` from ENV_GITHUB_APP_PRIVATE_KEY
    provider_raw = GitHubAppTokenProvider(
        cfg,
        sign_fn=fake_sign,
        http_post_fn=lambda _u, _h: {"token": "ghs_from_raw_env"},
        env={ENV_GITHUB_APP_PRIVATE_KEY: escaped_single_line},
    )
    assert provider_raw.get_token() == "ghs_from_raw_env"
    assert seen_contents[-1] == pem_text
    assert not seen_paths[-1].exists()

    # 2. Base64 PEM from ENV_GITHUB_APP_PRIVATE_KEY_B64
    provider_b64 = GitHubAppTokenProvider(
        cfg,
        sign_fn=fake_sign,
        http_post_fn=lambda _u, _h: {"token": "ghs_from_b64_env"},
        env={ENV_GITHUB_APP_PRIVATE_KEY_B64: f"  {b64_pem[:12]}\n{b64_pem[12:]}  "},
    )
    assert provider_b64.get_token() == "ghs_from_b64_env"
    assert seen_contents[-1] == pem_text
    assert not seen_paths[-1].exists()

    with pytest.raises(GitHostError, match="Invalid"):
        decode_private_key_material("not-a-pem-or-valid-b64!!!", encoding="auto")


def test_github_app_verify_installation_returns_repos_without_leaking_token(
    tmp_path: Path,
) -> None:
    b64_pem = base64.b64encode(_dummy_pem().encode("utf-8")).decode("ascii")
    get_calls: list[tuple[str, dict[str, str]]] = []

    def fake_post(_url: str, _headers: dict[str, str]) -> dict[str, Any]:
        return {
            "token": "ghs_super_secret_never_serialize",
            "expires_at": "2026-12-21T20:30:00Z",
            "repository_selection": "selected",
            "permissions": {"pull_requests": "write", "contents": "write", "checks": "read"},
        }

    def fake_get(url: str, headers: dict[str, str]) -> dict[str, Any]:
        get_calls.append((url, headers))
        return {
            "total_count": 2,
            "repositories": [
                {"full_name": "example-org/example-repo"},
                {"full_name": "example-org/another-repo"},
            ],
        }

    cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(tmp_path / "unused.pem"),
        bot_name="forgecruise-bot[bot]",
        bot_email="100001+forgecruise-bot[bot]@users.noreply.github.com",
    )
    provider = GitHubAppTokenProvider(
        cfg,
        sign_fn=lambda _d, _p: b"sig",
        http_post_fn=fake_post,
        http_get_fn=fake_get,
        env={ENV_GITHUB_APP_PRIVATE_KEY_B64: b64_pem},
    )

    verification = provider.verify_installation()
    assert verification.app_id == 100001
    assert verification.installation_id == 200002
    assert verification.key_source == f"env:{ENV_GITHUB_APP_PRIVATE_KEY_B64}"
    assert verification.repositories == ["example-org/another-repo", "example-org/example-repo"]
    assert verification.permissions == {
        "checks": "read",
        "contents": "write",
        "pull_requests": "write",
    }
    assert len(get_calls) == 1
    assert get_calls[0][1]["Authorization"] == "Bearer ghs_super_secret_never_serialize"
    assert "ghs_super_secret_never_serialize" not in verification.model_dump_json()


def test_github_cli_adapter_ensure_branch_atomic_and_race_safe(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    remote_branches: dict[str, str] = {"main": "1111111111111111111111111111111111111111"}
    simulate_race = False

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        if "rev-parse" in argv:
            ref = argv[-1]
            prefix = "refs/remotes/origin/"
            if ref.startswith(prefix):
                name = ref[len(prefix) :]
                if name in remote_branches:
                    return subprocess.CompletedProcess(
                        argv, 0, stdout=f"{remote_branches[name]}\n", stderr=""
                    )
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unknown revision")
        if "push" in argv:
            # Verify strictly non-force push with explicit sha:refs/heads/<branch>
            assert "--force" not in argv
            assert "--force-with-lease" not in argv
            refspec = argv[-1]
            sha, dest = refspec.split(":refs/heads/", 1)
            if simulate_race:
                remote_branches[dest] = "2222222222222222222222222222222222222222"
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="! [rejected] non-fast-forward"
                )
            remote_branches[dest] = sha
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", git_bin="git", runner_fn=fake_runner)

    # Normal atomic branch creation
    created_sha = adapter.ensure_branch(branch_name="feat/billing", base_branch="main")
    assert created_sha == "1111111111111111111111111111111111111111"
    assert any(
        "push" in cmd and "1111111111111111111111111111111111111111:refs/heads/feat/billing" in cmd
        for cmd in recorded_cmds
    )

    # Race-safe creation when another worker already pushed the branch on origin
    simulate_race = True
    raced_sha = adapter.ensure_branch(branch_name="feat/raced", base_branch="main")
    assert raced_sha == "2222222222222222222222222222222222222222"


def test_github_cli_adapter_non_force_push_and_merge_strategies(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    remote_sha = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        if "rev-parse" in argv and argv[-1] == "refs/remotes/origin/feat/billing":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{remote_sha}\n", stderr="")
        if argv[1:3] == ["api", "repos/{owner}/{repo}/git/ref/heads/feat/billing"]:
            return subprocess.CompletedProcess(argv, 0, stdout=remote_sha, stderr="")
        if argv[1:3] == ["pr", "view"]:
            if (
                "--json" in argv
                and "mergeCommit" in argv[-1].split(",")
                and "isCrossRepository" in argv[-1]
            ):
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "state": "MERGED",
                            "isCrossRepository": False,
                            "headRefName": "feat/billing",
                            "headRefOid": remote_sha,
                            "mergeCommit": {"oid": "deadbeef0001"},
                        }
                    ),
                    stderr="",
                )
            payload = {
                "number": 99,
                "url": "https://github.com/example/repo/pull/99",
                "headRefName": "feat/billing",
                "baseRefName": "main",
                "headRefOid": remote_sha,
                "state": "OPEN",
                "reviewDecision": "APPROVED",
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "commit": {"oid": remote_sha},
                        "author": {"login": "alice", "__typename": "User"},
                    }
                ],
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [],
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", git_bin="git", runner_fn=fake_runner)
    spec = _sample_spec()

    # 1. force_push=False skips git push when origin/<branch> already equals head_sha
    adapter.ensure_pull_request(
        spec=spec,
        branch_name="feat/billing",
        target_branch="main",
        head_sha=remote_sha,
        body="Promotion PR",
        force_push=False,
    )
    assert not any("push" in cmd for cmd in recorded_cmds)

    # 2. force_push=False fast-forward pushes (never --force-with-lease) when head_sha advanced
    recorded_cmds.clear()
    adapter.ensure_pull_request(
        spec=spec,
        branch_name="feat/billing",
        target_branch="main",
        head_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        body="Promotion PR after autofix",
        force_push=False,
    )
    push_cmds = [cmd for cmd in recorded_cmds if "push" in cmd]
    assert len(push_cmds) == 1
    assert "--force-with-lease" not in push_cmds[0]
    assert "--force" not in push_cmds[0]
    assert push_cmds[0][-2:] == ["origin", "refs/heads/feat/billing:refs/heads/feat/billing"]

    # 3. merge_strategy flags: squash, merge, rebase (no --subject on rebase)
    recorded_cmds.clear()
    adapter.merge_pull_request(
        pr_number=99,
        target_branch="main",
        commit_title="feat: squash title",
        merge_strategy=MergeStrategy.SQUASH,
    )
    squash_cmd = next(cmd for cmd in recorded_cmds if cmd[1:3] == ["pr", "merge"])
    assert "--squash" in squash_cmd
    assert "--subject" in squash_cmd

    recorded_cmds.clear()
    adapter.merge_pull_request(
        pr_number=99,
        target_branch="main",
        commit_title="feat: merge title",
        merge_strategy=MergeStrategy.MERGE,
    )
    merge_cmd = next(cmd for cmd in recorded_cmds if cmd[1:3] == ["pr", "merge"])
    assert "--merge" in merge_cmd
    assert "--subject" in merge_cmd

    recorded_cmds.clear()
    adapter.merge_pull_request(
        pr_number=99,
        target_branch="main",
        commit_title="feat: rebase title",
        merge_strategy=MergeStrategy.REBASE,
    )
    rebase_cmd = next(cmd for cmd in recorded_cmds if cmd[1:3] == ["pr", "merge"])
    assert "--rebase" in rebase_cmd
    assert "--delete-branch" not in rebase_cmd
    assert "--subject" not in rebase_cmd
    assert any(
        cmd[1:4] == ["api", "--method", "DELETE"]
        and "repos/{owner}/{repo}/git/refs/heads/feat/billing" in cmd
        for cmd in recorded_cmds
    )


def test_parse_gh_pr_payload_latest_reviews_approval_fallback(tmp_path: Path) -> None:
    assert "latestReviews" in GH_PR_JSON_FIELDS.split(",")

    base_payload: dict[str, Any] = {
        "number": 12,
        "url": "https://github.com/example/repo/pull/12",
        "headRefName": "fc/FIX-002-bound-prompt",
        "baseRefName": "master",
        "headRefOid": "cafebabe1234",
        "state": "OPEN",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
    }

    # 1. Empty reviewDecision + APPROVED by canonical human actor on head SHA -> approved=True
    pr_approved = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "cafebabe1234"},
                    "author": {"login": "alice", "__typename": "User"},
                }
            ],
        }
    )
    assert pr_approved.approved is True

    # 1b. Anonymous positive review (missing author) fails closed -> approved=False
    pr_anonymous = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "",
            "latestReviews": [{"state": "APPROVED", "commit": {"oid": "cafebabe1234"}}],
        }
    )
    assert pr_anonymous.approved is False

    # 1c. Aggregate APPROVED without actor review evidence fails closed -> approved=False
    pr_aggregate_only = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "APPROVED",
            "latestReviews": [],
        }
    )
    assert pr_aggregate_only.approved is False

    # 2. Empty reviewDecision + APPROVED and CHANGES_REQUESTED -> approved=False
    pr_mixed = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "cafebabe1234"},
                    "author": {"login": "alice", "__typename": "User"},
                },
                {"state": "CHANGES_REQUESTED", "author": {"login": "bob", "__typename": "User"}},
            ],
        }
    )
    assert pr_mixed.approved is False

    # 3. Empty reviewDecision + empty latestReviews -> approved=False
    pr_empty_reviews = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "",
            "latestReviews": [],
        }
    )
    assert pr_empty_reviews.approved is False

    # 4. Empty reviewDecision + absent latestReviews (backward compatibility) -> approved=False
    pr_no_reviews_key = _parse_gh_pr_payload({**base_payload, "reviewDecision": ""})
    assert pr_no_reviews_key.approved is False

    # 5. REVIEW_REQUIRED still rejects approval even if an older review says APPROVED
    pr_review_required = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "REVIEW_REQUIRED",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "cafebabe1234"},
                    "author": {"login": "alice", "__typename": "User"},
                }
            ],
        }
    )
    assert pr_review_required.approved is False

    # 6. CHANGES_REQUESTED rejects approval even if another review says APPROVED
    pr_changes_requested = _parse_gh_pr_payload(
        {
            **base_payload,
            "reviewDecision": "CHANGES_REQUESTED",
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "cafebabe1234"},
                    "author": {"login": "alice", "__typename": "User"},
                }
            ],
        }
    )
    assert pr_changes_requested.approved is False

    # 7. End-to-end get_pull_request passes latestReviews field to gh pr view
    recorded_argvs: list[list[str]] = []

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_argvs.append(list(argv))
        payload = {
            **base_payload,
            "reviewDecision": "",
            "latestReviews": [
                {"state": "COMMENTED", "author": {"login": "bob", "__typename": "User"}},
                {
                    "state": "APPROVED",
                    "commit": {"oid": "cafebabe1234"},
                    "author": {"login": "alice", "__typename": "User"},
                },
            ],
        }
        if argv[1:3] == ["api", "graphql"]:
            # Bob has only commented. Alice's approval is the sole active opinion.
            node = {
                **payload,
                "latestReviews": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [payload["latestReviews"][1]],
                },
            }
            payload = {"data": {"repository": {"pullRequest": node}}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=fake_runner)
    pr_info = adapter.get_pull_request(branch_name="fc/FIX-002-bound-prompt")
    assert pr_info is not None
    assert pr_info.approved is True
    assert recorded_argvs[0][-1] == GH_PR_JSON_FIELDS
    assert recorded_argvs[1][1:3] == ["api", "graphql"]


def test_github_cli_adapter_list_open_prs_and_set_commit_status(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []

    def fake_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        if argv[1:3] == ["pr", "list"]:
            payload = [
                {
                    "number": 21,
                    "url": "https://github.com/example/repo/pull/21",
                    "headRefName": "fc/FEAT-002-second",
                    "baseRefName": "main",
                    "headRefOid": "bbbb2222",
                    "state": "OPEN",
                    "reviewDecision": "",
                    "latestReviews": [],
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": [],
                },
                {
                    "number": 15,
                    "url": "https://github.com/example/repo/pull/15",
                    "headRefName": "feat/human-branch",
                    "baseRefName": "main",
                    "headRefOid": "cccc3333",
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                    "latestReviews": [
                        {
                            "state": "APPROVED",
                            "commit": {"oid": "cccc3333"},
                            "author": {"login": "alice", "__typename": "User"},
                        }
                    ],
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": [],
                },
                {
                    "number": 10,
                    "url": "https://github.com/example/repo/pull/10",
                    "headRefName": "fc/FEAT-001-first",
                    "baseRefName": "main",
                    "headRefOid": "aaaa1111",
                    "state": "OPEN",
                    "reviewDecision": "APPROVED",
                    "latestReviews": [
                        {
                            "state": "APPROVED",
                            "commit": {"oid": "aaaa1111"},
                            "author": {"login": "alice", "__typename": "User"},
                        }
                    ],
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": [],
                },
            ]
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=fake_runner)
    assert isinstance(adapter, GitHostAdapter)

    # 1. Default prefix "fc/" filters out non-fc/ branches and sorts deterministically by number
    fc_prs = adapter.list_open_pull_requests()
    assert [pr.number for pr in fc_prs] == [10, 21]
    assert [pr.branch_name for pr in fc_prs] == ["fc/FEAT-001-first", "fc/FEAT-002-second"]
    list_cmd = recorded_cmds[0]
    assert list_cmd[:5] == [adapter.gh_bin, "pr", "list", "--state", "open"]
    assert "--label" not in list_cmd
    assert "--draft" not in list_cmd

    # 2. Empty prefix returns all open PRs
    all_prs = adapter.list_open_pull_requests(branch_prefix="")
    assert [pr.number for pr in all_prs] == [10, 15, 21]

    # 3. set_commit_status invokes gh api POST repos/{owner}/{repo}/statuses/{sha}
    recorded_cmds.clear()
    long_desc = "x" * 200
    adapter.set_commit_status(
        sha="deadbeef1234",
        state="passed",
        context="forgecruise/converge",
        description=long_desc,
        target_url="https://ci.example.test/runs/1",
    )
    status_cmd = recorded_cmds[0]
    assert status_cmd[:4] == [adapter.gh_bin, "api", "--method", "POST"]
    assert "repos/{owner}/{repo}/statuses/deadbeef1234" in status_cmd
    assert "state=success" in status_cmd
    assert "context=forgecruise/converge" in status_cmd
    assert f"description={'x' * 140}" in status_cmd
    assert "target_url=https://ci.example.test/runs/1" in status_cmd

    # 4. Invalid state and empty sha raise GitHostError
    with pytest.raises(GitHostError, match="Unsupported commit status state"):
        adapter.set_commit_status(sha="deadbeef1234", state="bogus", context="forgecruise/verify")
    with pytest.raises(GitHostError, match="Commit SHA cannot be empty"):
        adapter.set_commit_status(sha="  ", state="success", context="forgecruise/verify")


def test_local_git_adapter_list_open_prs_and_commit_statuses(
    temp_repo: Path, runtime_store: RuntimeStore
) -> None:
    adapter = LocalGitAdapter(temp_repo, runtime_store)
    assert isinstance(adapter, GitHostAdapter)

    spec_a = _sample_spec()
    spec_b = spec_a.model_copy(update={"id": "FEAT-002", "slug": "other", "title": "Other"})
    spec_c = spec_a.model_copy(update={"id": "FEAT-003", "slug": "merged", "title": "Merged"})

    sha_a = adapter.ensure_branch(branch_name="fc/FEAT-001-stream-events", base_branch="main")
    sha_b = adapter.ensure_branch(branch_name="feat/manual-branch", base_branch="main")
    sha_c = adapter.ensure_branch(branch_name="fc/FEAT-003-merged", base_branch="main")

    pr_a = adapter.ensure_pull_request(
        spec=spec_a,
        branch_name="fc/FEAT-001-stream-events",
        target_branch="main",
        head_sha=sha_a,
        body="PR A",
    )
    adapter.ensure_pull_request(
        spec=spec_b,
        branch_name="feat/manual-branch",
        target_branch="main",
        head_sha=sha_b,
        body="PR B",
    )
    pr_c = adapter.ensure_pull_request(
        spec=spec_c,
        branch_name="fc/FEAT-003-merged",
        target_branch="main",
        head_sha=sha_c,
        body="PR C",
    )
    adapter.pr_store.set_local_pr_merged(pr_number=pr_c.number, merge_sha="11112222")

    open_fc = adapter.list_open_pull_requests()
    assert [pr.number for pr in open_fc] == [pr_a.number]
    assert open_fc[0].mergeable is True

    open_all = adapter.list_open_pull_requests(branch_prefix="")
    assert len(open_all) == 2

    adapter.set_commit_status(
        sha=sha_a,
        state="pending",
        context="forgecruise/verify",
        description="Running tests",
    )
    adapter.set_commit_status(
        sha=sha_a,
        state="SUCCESS",
        context="forgecruise/verify",
        description="All green",
        target_url="local://run/run-001",
    )
    adapter.set_commit_status(
        sha=sha_a,
        state="success",
        context="forgecruise/review",
        description="0 blockers",
    )

    statuses = adapter.pr_store.list_local_commit_statuses(sha=sha_a)
    assert [item["context"] for item in statuses] == ["forgecruise/review", "forgecruise/verify"]
    verify_status = next(item for item in statuses if item["context"] == "forgecruise/verify")
    assert verify_status["state"] == "success"
    assert verify_status["description"] == "All green"
    assert verify_status["target_url"] == "local://run/run-001"


def test_github_cli_adapter_get_failed_checks_log_parses_dedups_bounds_and_redacts(
    tmp_path: Path,
) -> None:
    fake_pem = tmp_path / "bot.pem"
    fake_pem.write_text("DUMMY PEM", encoding="utf-8")
    cfg = GitHubAppConfig(
        app_id=100001,
        installation_id=200002,
        private_key_path=str(fake_pem),
    )
    provider = GitHubAppTokenProvider(
        cfg,
        sign_fn=lambda _d, _p: b"sig",
        http_post_fn=lambda _u, _h: {"token": "ghs_live_bot_secret_token_999"},
    )

    run_view_calls: list[tuple[list[str], dict[str, str] | None]] = []
    noisy_prefix = "\n".join(
        f"2026-12-22T10:00:{i % 60:02d}Z pip installing pkg-{i}" for i in range(120)
    )
    log_run_1 = (
        f"{noisy_prefix}\n"
        "=== FAILURES ===\n"
        "Traceback (most recent call last):\n"
        "  File 'tests/test_engine.py', line 42, in test_remote_ci\n"
        "    assert ok is True\n"
        "AssertionError: expected True (token ghs_live_bot_secret_token_999 leaked)\n"
        "FAILED tests/test_engine.py::test_remote_ci - AssertionError\n"
        "##[error]Process completed with exit code 1.\n"
        "Unicode tail marker: 中文日志✅\n"
    )
    log_run_2 = (
        "lint\tstep\t2026-12-22T10:01:00Z ##[error]ruff check failed: F401 unused import\n"
        "lint\tstep\t2026-12-22T10:01:01Z exit status 1\n"
    )

    def fake_runner(
        argv: list[str], *, env: dict[str, str] | None = None, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "view"]:
            assert argv[-1] == "statusCheckRollup,headRefOid"
            assert env is not None and env.get("GH_TOKEN") == "ghs_live_bot_secret_token_999"
            payload = {
                "headRefOid": "deadbeef12345678",
                "statusCheckRollup": [
                    # Passed check must be ignored
                    {
                        "name": "docs",
                        "workflowName": "Docs",
                        "conclusion": "SUCCESS",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/900/job/1",
                    },
                    # Failed CI check from pull_request event
                    {
                        "name": "Backend, Web Console & Repository Hygiene",
                        "workflowName": "CI",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/1001/job/11",
                    },
                    # Same run_id second job -> deduplicated
                    {
                        "name": "Backend, Web Console & Repository Hygiene (matrix 2)",
                        "workflowName": "CI",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/1001/job/12",
                    },
                    # Duplicate push+pull_request run for same (workflowName, name) -> deduplicated
                    {
                        "name": "Backend, Web Console & Repository Hygiene",
                        "workflowName": "CI",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/1002/job/21",
                    },
                    # Second distinct failed workflow run -> included (up to max 2)
                    {
                        "name": "lint",
                        "workflowName": "Lint",
                        "state": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/2001/job/31",
                    },
                    # Third distinct failed workflow run -> capped at 2
                    {
                        "name": "security",
                        "workflowName": "Security",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/3001/job/41",
                    },
                ],
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        if argv[1:3] == ["run", "view"]:
            run_view_calls.append((list(argv), dict(env) if env is not None else None))
            assert "--log-failed" in argv
            assert env is not None and env.get("GH_TOKEN") == "ghs_live_bot_secret_token_999"
            run_id = argv[3]
            if run_id == "1001":
                return subprocess.CompletedProcess(argv, 0, stdout=log_run_1, stderr="")
            if run_id == "2001":
                return subprocess.CompletedProcess(argv, 0, stdout=log_run_2, stderr="")
            raise AssertionError(f"Unexpected run_id fetched: {run_id}")

        raise AssertionError(f"Unexpected command: {argv}")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        token_provider=provider,
        runner_fn=fake_runner,
    )

    excerpt = adapter.get_failed_checks_log(
        pr_number=19,
        head_sha="deadbeef12345678",
        max_bytes=1200,
    )
    # Only runs 1001 and 2001 fetched (1002 deduplicated as duplicate CI check, 3001 capped)
    assert [argv[3] for argv, _env in run_view_calls] == ["1001", "2001"]
    assert len(excerpt.encode("utf-8")) <= 1200
    assert "FAILURES" in excerpt
    assert "FAILED tests/test_engine.py::test_remote_ci" in excerpt
    assert "##[error]ruff check failed" in excerpt
    assert "ghs_live_bot_secret_token_999" not in excerpt
    assert "[REDACTED]" in excerpt


def test_github_cli_adapter_get_failed_checks_log_fails_safe_on_errors(tmp_path: Path) -> None:
    # 1. gh pr view CLI / permission error -> ""
    def pr_view_403(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="HTTP 403: Resource not accessible"
        )

    adapter_403 = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=pr_view_403)
    assert adapter_403.get_failed_checks_log(pr_number=19, head_sha="abc1234") == ""

    # 2. Invalid JSON from gh pr view -> ""
    def bad_json(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="not-json", stderr="")

    adapter_bad_json = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=bad_json)
    assert adapter_bad_json.get_failed_checks_log(pr_number=19, head_sha="abc1234") == ""

    # 3. gh run view --log-failed permission error -> ""
    def run_view_403(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["pr", "view"]:
            payload = {
                "headRefOid": "abc1234",
                "statusCheckRollup": [
                    {
                        "name": "verify",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/555/job/1",
                    }
                ],
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="HTTP 403: Must have actions:read permission"
        )

    adapter_run_403 = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=run_view_403)
    assert adapter_run_403.get_failed_checks_log(pr_number=19, head_sha="abc1234") == ""

    # 4. Stale headRefOid mismatch -> ""
    def stale_head(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {
            "headRefOid": "oldcommit999",
            "statusCheckRollup": [
                {
                    "name": "verify",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/555/job/1",
                }
            ],
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    adapter_stale = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=stale_head)
    assert adapter_stale.get_failed_checks_log(pr_number=19, head_sha="newcommit111") == ""

    # 5. Subprocess raises OSError -> ""
    def exploding_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        _ = argv
        raise OSError("gh binary missing")

    adapter_oserr = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=exploding_runner)
    assert adapter_oserr.get_failed_checks_log(pr_number=19, head_sha="abc1234") == ""


def test_github_cli_adapter_merge_retries_transient_errors_and_fails_fast_on_conflict(
    tmp_path: Path,
) -> None:
    # 1. Transient concurrent-merge error ("Base branch was modified") retries and succeeds
    merge_attempts = 0
    recorded_cmds: list[list[str]] = []

    def transient_then_ok(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal merge_attempts
        recorded_cmds.append(list(argv))
        if argv[1:3] == ["pr", "merge"]:
            merge_attempts += 1
            if merge_attempts == 1:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr="GraphQL: Base branch was modified. Review and try the merge again.",
                )
            if merge_attempts == 2:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    stdout="",
                    stderr="Pull Request is not mergeable",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"state": "MERGED", "mergeCommit": {"oid": "feedface9999"}}),
                stderr="",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter_retry = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        git_bin="git",
        runner_fn=transient_then_ok,
        merge_retry_delays=(0.0, 0.0),
    )
    oid = adapter_retry.merge_pull_request(
        pr_number=55,
        target_branch="main",
        commit_title="feat: retry transient merge",
    )
    assert oid == "feedface9999"
    assert merge_attempts == 3
    fetch_cmds = [cmd for cmd in recorded_cmds if "fetch" in cmd]
    assert len(fetch_cmds) == 1
    assert "gc.auto=0" in fetch_cmds[0]

    # 2. Genuine merge conflict fails immediately with 0 retries (even with 'not mergeable')
    conflict_attempts = 0

    def genuine_conflict(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal conflict_attempts
        if argv[1:3] == ["pr", "merge"]:
            conflict_attempts += 1
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="Pull Request is not mergeable: merge conflict in forgecruise/config.py",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter_conflict = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        git_bin="git",
        runner_fn=genuine_conflict,
        merge_retry_delays=(0.0, 0.0),
    )
    with pytest.raises(GitHostError, match="merge conflict"):
        adapter_conflict.merge_pull_request(
            pr_number=56,
            target_branch="main",
            commit_title="feat: genuine conflict",
        )
    assert conflict_attempts == 1


def test_pr_sync_recovers_after_lost_create_response_and_edit_timeout(tmp_path: Path) -> None:
    calls: list[str] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        action = argv[2]
        calls.append(action)
        if action == "view":
            if "create" not in calls:
                return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
            payload = dict(
                number=42,
                url="https://example.org/pull/42",
                headRefName="feature",
                baseRefName="main",
                headRefOid="abc123",
                state="OPEN",
            )
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        if calls.count(action) == 1:
            return subprocess.CompletedProcess(argv, 1, "", "net/http: TLS handshake timeout")
        if action == "create":
            return subprocess.CompletedProcess(argv, 1, "", "a pull request already exists")
        return subprocess.CompletedProcess(argv, 0, "", "")

    adapter = GitHubCLIAdapter(
        tmp_path, push_branch=False, runner_fn=run, read_retry_base_delay_sec=0
    )
    pr = adapter.ensure_pull_request(
        spec=_sample_spec(),
        branch_name="feature",
        target_branch="main",
        head_sha="abc123",
        body="update",
    )
    assert pr.number == 42
    assert calls == ["view", "create", "create", "view", "edit", "edit", "view"]


def test_status_retries_but_comment_does_not(tmp_path: Path) -> None:
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 1, "", "HTTP 503"),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 1, "", "TLS handshake timeout"),
        ]
    )
    adapter = GitHubCLIAdapter(tmp_path, runner_fn=run, read_retry_base_delay_sec=0)
    adapter.set_commit_status(sha="deadbeef", state="success", context="verify")
    assert run.call_count == 2
    with pytest.raises(GitHostError, match="TLS handshake timeout"):
        adapter.post_comment(pr_number=42, body="review")
    assert run.call_count == 3


@pytest.mark.parametrize(
    "detail",
    ["HTTP 403: bad gateway", "401 Unauthorized: EOF", "validation failed: line 502", "PR #503"],
)
def test_status_deterministic_error_does_not_retry(tmp_path: Path, detail: str) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 1, "", detail))
    adapter = GitHubCLIAdapter(tmp_path, runner_fn=run, read_retry_base_delay_sec=0)
    with pytest.raises(GitHostError):
        adapter.set_commit_status(sha="deadbeef", state="success", context="verify")
    run.assert_called_once()


class _FakeHTTPSocket:
    def close(self) -> None:
        return None


class _FakeTokenHTTPResponse:
    def __init__(
        self,
        status: int = 201,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
        reason: str = "Created",
    ) -> None:
        self.status = status
        self.code = status
        self.reason = reason
        self.msg = reason
        self.url = ""
        msg = http.client.HTTPMessage()
        for key, value in (headers or {}).items():
            msg[key] = value
        self.headers = msg
        self._stream = io.BytesIO(body)

    def info(self) -> http.client.HTTPMessage:
        return self.headers

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return self.url

    def read(self, amt: int | None = None) -> bytes:
        return self._stream.read() if amt is None else self._stream.read(amt)

    def readline(self, amt: int = -1) -> bytes:
        return self._stream.readline(amt)

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakeTokenHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _clear_github_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)


def test_github_app_default_http_post_retries_hop0_connection_refused_below_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_default_http_post retries hop-0 ConnectionRefusedError and recovers on HTTP 201."""
    _clear_github_proxy_env(monkeypatch)
    connect_calls = 0
    post_headers_sent = 0
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPSConnection)
        connect_calls += 1
        if connect_calls <= 2:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        conn.sock = _FakeHTTPSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        nonlocal post_headers_sent
        assert isinstance(conn, _TrackedHTTPSConnection)
        if bytes(data).startswith(b"POST "):
            post_headers_sent += 1

    def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeTokenHTTPResponse:
        return _FakeTokenHTTPResponse(
            status=201,
            body=json.dumps(
                {
                    "token": "ghs_recovered_after_proxy_restart",
                    "expires_at": "2026-12-28T18:00:00Z",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    monkeypatch.setattr("forgecruise.hosts._common.time.sleep", sleeps.append)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

    payload = _default_http_post(
        "https://api.github.com/app/installations/200002/access_tokens",
        {"Authorization": "Bearer jwt-token", "Accept": "application/vnd.github+json"},
    )
    assert payload["token"] == "ghs_recovered_after_proxy_restart"
    assert connect_calls == 3
    assert post_headers_sent == 1
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize(
    ("scenario", "expected_connects", "expected_posts"),
    [
        ("header_send_enetunreach", 1, 1),
        ("getresponse_ehostunreach", 1, 1),
        ("redirect_303_refused", 2, 1),
        ("connect_timeout", 1, 0),
        ("ssl_cert_error", 1, 0),
        ("permanent_dns_eai_noname", 1, 0),
    ],
)
def test_github_app_default_http_post_fails_closed_without_replay(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_connects: int,
    expected_posts: int,
) -> None:
    """_default_http_post fails closed with zero POST replay on post-send/redirect/DNS/SSL."""
    _clear_github_proxy_env(monkeypatch)
    connect_calls = 0
    post_headers_sent = 0
    sleeps: list[float] = []

    def fake_connect(conn: http.client.HTTPSConnection) -> None:
        nonlocal connect_calls
        assert isinstance(conn, _TrackedHTTPSConnection)
        connect_calls += 1
        if scenario == "connect_timeout":
            raise TimeoutError("connect timed out")
        if scenario == "ssl_cert_error":
            raise ssl.SSLCertVerificationError("certificate verify failed")
        if scenario == "permanent_dns_eai_noname":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        if scenario == "redirect_303_refused" and connect_calls == 2:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Redirect target refused")
        conn.sock = _FakeHTTPSocket()  # type: ignore[assignment]

    def fake_send(conn: http.client.HTTPConnection, data: Any) -> None:
        nonlocal post_headers_sent
        assert isinstance(conn, _TrackedHTTPSConnection)
        if bytes(data).startswith(b"POST "):
            post_headers_sent += 1
        if scenario == "header_send_enetunreach":
            raise OSError(errno.ENETUNREACH, "Network is unreachable")

    def fake_getresponse(conn: http.client.HTTPConnection) -> _FakeTokenHTTPResponse:
        if scenario == "getresponse_ehostunreach":
            raise OSError(errno.EHOSTUNREACH, "No route to host")
        if scenario == "redirect_303_refused":
            return _FakeTokenHTTPResponse(
                status=303,
                body=b"",
                headers={"Location": "https://api.github.com/app/installations/200002/status"},
                reason="See Other",
            )
        raise AssertionError(f"Unexpected getresponse in scenario {scenario}")

    monkeypatch.setattr("forgecruise.hosts._common.time.sleep", sleeps.append)
    monkeypatch.setattr(http.client.HTTPSConnection, "connect", fake_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", fake_send)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", fake_getresponse)

    with pytest.raises(GitHostError):
        _default_http_post(
            "https://api.github.com/app/installations/200002/access_tokens",
            {"Authorization": "Bearer jwt-token", "Accept": "application/vnd.github+json"},
        )
    assert connect_calls == expected_connects
    assert post_headers_sent == expected_posts
    assert sleeps == []


def test_github_approval_commit_sha_binding_and_graphql_hydration(tmp_path: Path) -> None:
    """Gate #4 approvals must bind to current headRefOid and hydrate commit OIDs via GraphQL."""
    from forgecruise.hosts.github import (
        _OPEN_PRS_GRAPHQL_QUERY,
        _PR_BY_NUMBER_GRAPHQL_QUERY,
        _needs_typed_review_hydration,
    )

    assert "commit {\n              oid\n            }" in _PR_BY_NUMBER_GRAPHQL_QUERY
    assert "commit {\n              oid\n            }" in _OPEN_PRS_GRAPHQL_QUERY

    base: dict[str, Any] = {
        "number": 51,
        "url": "https://github.com/example/repo/pull/51",
        "headRefName": "fc/FIX-035-sha-binding",
        "baseRefName": "main",
        "headRefOid": "AbCdEf1234567890",
        "state": "OPEN",
        "reviewDecision": "APPROVED",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
    }

    review = {
        "state": "APPROVED",
        "commit": {"oid": "abcdef1234567890"},
        "author": {"login": "alice", "__typename": "User"},
        "submittedAt": "2026-12-20T13:00:00Z",
    }
    dated = _parse_gh_pr_payload({**base, "latestReviews": [review]})
    assert dated.approved and dated.approval_time_floor is not None
    assert dated.approval_time_floor.isoformat() == "2026-12-20T13:00:00+00:00"

    from forgecruise.config import ApprovalPolicyConfig

    other = {
        **review,
        "submittedAt": "2026-12-21T12:00:00Z",
        "author": {"login": "bob", "__typename": "User"},
    }
    mixed = _parse_gh_pr_payload(
        {**base, "latestReviews": [review, other]},
        approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice"]),
    )
    assert mixed.approved and mixed.approval_time_floor == dated.approval_time_floor

    # 1. Matching commit OID (case-insensitive) via commit.oid or commit_id -> approved=True
    assert (
        _parse_gh_pr_payload(
            {
                **base,
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "commit": {"oid": "abcdef1234567890"},
                        "author": {"login": "alice", "__typename": "User"},
                    }
                ],
            }
        ).approved
        is True
    )
    assert (
        _parse_gh_pr_payload(
            {
                **base,
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "commit_id": "abcdef1234567890",
                        "author": {"login": "alice", "__typename": "User"},
                    }
                ],
            }
        ).approved
        is True
    )

    # 2. Stale SHA, missing commit OID, or malformed headRefOid -> fail closed (approved=False)
    for bad_review in (
        {"state": "APPROVED", "author": {"login": "alice", "__typename": "User"}},
        {
            "state": "APPROVED",
            "commit": {"oid": "0000000000000000"},
            "author": {"login": "alice", "__typename": "User"},
        },
        {
            "state": "APPROVED",
            "commit": {"oid": ""},
            "author": {"login": "alice", "__typename": "User"},
        },
        {
            "state": "APPROVED",
            "commit": {"oid": 12345},
            "author": {"login": "alice", "__typename": "User"},
        },
    ):
        assert _parse_gh_pr_payload({**base, "latestReviews": [bad_review]}).approved is False

    for bad_head in (None, "", "   ", 12345):
        payload_bad_head = {
            **base,
            "headRefOid": bad_head,
            "latestReviews": [
                {
                    "state": "APPROVED",
                    "commit": {"oid": "abcdef1234567890"},
                    "author": {"login": "alice", "__typename": "User"},
                }
            ],
        }
        assert _needs_typed_review_hydration(payload_bad_head) is True
        assert _parse_gh_pr_payload(payload_bad_head).approved is False

    # 3. CHANGES_REQUESTED veto still blocks even with stale or missing commit OID
    assert (
        _parse_gh_pr_payload(
            {
                **base,
                "latestReviews": [
                    {
                        "state": "APPROVED",
                        "commit": {"oid": "abcdef1234567890"},
                        "author": {"login": "alice", "__typename": "User"},
                    },
                    {
                        "state": "CHANGES_REQUESTED",
                        "commit": {"oid": "old0000000000000"},
                        "author": {"login": "bob", "__typename": "User"},
                    },
                ],
            }
        ).approved
        is False
    )

    # 4. End-to-end single-PR and list_open_pull_requests hydrate missing commit OID via GraphQL
    graphql_review_oid = "0000stale0000000"
    seen_cmds: list[list[str]] = []

    def fake_gh(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(argv))
        cli_item = {
            **base,
            "latestReviews": [
                {"state": "APPROVED", "author": {"login": "alice", "__typename": "User"}}
            ],
        }
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(cli_item), "")
        if argv[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([cli_item]), "")
        if argv[1:3] == ["api", "graphql"]:
            node = {
                **base,
                "latestReviews": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [
                        {
                            "state": "APPROVED",
                            "commit": {"oid": graphql_review_oid},
                            "author": {"login": "alice", "__typename": "User"},
                        }
                    ],
                },
                "commits": {"nodes": []},
            }
            query_arg = next((arg for arg in argv if arg.startswith("query=")), "")
            if "pullRequest(number:" in query_arg:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({"data": {"repository": {"pullRequest": node}}}), ""
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequests": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [node],
                                }
                            }
                        }
                    }
                ),
                "",
            )
        raise AssertionError(f"Unexpected gh command: {argv}")

    adapter = GitHubCLIAdapter(tmp_path, gh_bin="gh", runner_fn=fake_gh)

    # Stale commit OID from GraphQL -> rejected on BOTH get_pull_request and list_open_pull_requests
    pr_stale = adapter.get_pull_request(branch_name="fc/FIX-035-sha-binding")
    assert pr_stale is not None and pr_stale.approved is False
    listed_stale = adapter.list_open_pull_requests("fc/")
    assert len(listed_stale) == 1 and listed_stale[0].approved is False
    assert sum(cmd[1:3] == ["api", "graphql"] for cmd in seen_cmds) == 2

    # Matching commit OID from GraphQL -> approved on BOTH paths
    graphql_review_oid = "abcdef1234567890"
    seen_cmds.clear()
    pr_fresh = adapter.get_pull_request(branch_name="fc/FIX-035-sha-binding")
    assert pr_fresh is not None and pr_fresh.approved is True
    listed_fresh = adapter.list_open_pull_requests("fc/")
    assert len(listed_fresh) == 1 and listed_fresh[0].approved is True
    assert sum(cmd[1:3] == ["api", "graphql"] for cmd in seen_cmds) == 2


def test_github_cli_adapter_ignores_only_self_status_context_pending(tmp_path: Path) -> None:
    rollup_items: list[dict[str, Any]] = [
        {"__typename": "StatusContext", "context": "forgecruise/verify", "state": "PENDING"}
    ]

    def fake_gh(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        payload = {
            "number": 42,
            "url": "https://github.com/org/repo/pull/42",
            "headRefName": "fc/FIX-077-status",
            "baseRefName": "main",
            "headRefOid": "a" * 40,
            "state": "OPEN",
            "reviewDecision": "",
            "latestReviews": [],
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": rollup_items,
        }
        if argv[1:3] == ["pr", "view"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        if argv[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([payload]), "")
        raise AssertionError(f"Unexpected gh command: {argv}")

    adapter = GitHubCLIAdapter(
        tmp_path,
        gh_bin="gh",
        runner_fn=fake_gh,
        ignored_pending_status_contexts=("forgecruise/verify",),
    )

    # 1. Exact StatusContext pending is ignored on both get_pull_request and list_open_pull_requests
    pr = adapter.get_pull_request(branch_name="fc/FIX-077-status")
    assert pr is not None and pr.checks_status == CheckStatus.PASSED
    listed = adapter.list_open_pull_requests("fc/")
    assert len(listed) == 1 and listed[0].checks_status == CheckStatus.PASSED

    # 2. CheckRun with identical name is NEVER ignored
    rollup_items[:] = [
        {
            "__typename": "CheckRun",
            "name": "forgecruise/verify",
            "status": "IN_PROGRESS",
            "conclusion": "",
        }
    ]
    pr_cr = adapter.get_pull_request(branch_name="fc/FIX-077-status")
    assert pr_cr is not None and pr_cr.checks_status == CheckStatus.PENDING

    # 3. StatusContext FAILURE is NEVER ignored
    rollup_items[:] = [
        {"__typename": "StatusContext", "context": "forgecruise/verify", "state": "FAILURE"}
    ]
    pr_fail = adapter.get_pull_request(branch_name="fc/FIX-077-status")
    assert pr_fail is not None and pr_fail.checks_status == CheckStatus.FAILED
