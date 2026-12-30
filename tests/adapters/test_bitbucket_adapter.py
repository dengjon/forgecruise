"""Offline HTTP and subprocess tests for `BitbucketAdapter` (Server/DC and Cloud)."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from forgecruise.config import (
    HostAuthConfig,
    HostKind,
    ProjectConfig,
    WorkspaceContext,
    WorkspaceMode,
)
from forgecruise.hosts.bitbucket import BitbucketAdapter
from forgecruise.hosts.github import GitHostError
from forgecruise.hosts.gitlab import HttpResponse
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    SpecContract,
    SpecKind,
    SpecStatus,
)
from forgecruise.ports import GitHostAdapter
from forgecruise.repos import RepoManager
from forgecruise.workspace import WorkspaceError


def _sample_spec() -> SpecContract:
    return SpecContract(
        id="FEAT-005",
        slug="bitbucket-adapter",
        title="Add Bitbucket host adapter",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        body_markdown="## Goal\nSupport Bitbucket Server and Cloud.\n",
    )


def _json_resp(data: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(data).encode("utf-8"))


# ----------------------------------------------------------------------
# Bitbucket Server / Data Center (`flavor: "server"`)
# ----------------------------------------------------------------------


def test_bitbucket_server_lifecycle_version_concurrency_and_human_approval(
    tmp_path: Path,
) -> None:
    bot_secret = "BBDC-bot-server-token-11111"
    human_secret = "BBDC-human-approver-22222"
    env = {
        "BB_BOT_TOKEN": bot_secret,
        "BB_HUMAN_TOKEN": human_secret,
    }
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.corp.internal",
        project_key="ENG",
        repo_slug="payments",
        bot_name="forgecruise-bot",
        token_env="BB_BOT_TOKEN",
        human_token_env="BB_HUMAN_TOKEN",
    )

    state: dict[str, Any] = {
        "exists": False,
        "version": 0,
        "approved": False,
        "conflicted": False,
        "builds": [{"state": "SUCCESSFUL", "key": "ci/test", "name": "CI Tests"}],
        "stale_put_once": True,
        "stale_merge_once": True,
    }
    http_calls: list[tuple[str, str, dict[str, str], Any]] = []
    git_calls: list[tuple[list[str], dict[str, str]]] = []

    def _pr_payload() -> dict[str, Any]:
        return {
            "id": 23,
            "version": state["version"],
            "title": "FEAT-005: Add Bitbucket host adapter",
            "state": "OPEN",
            "fromRef": {
                "id": "refs/heads/fc/FEAT-005-bitbucket-adapter",
                "displayId": "fc/FEAT-005-bitbucket-adapter",
                "latestCommit": "1234abcd5678",
            },
            "toRef": {
                "id": "refs/heads/main",
                "displayId": "main",
            },
            "reviewers": [
                {
                    "user": {"name": "alice"},
                    "approved": state["approved"],
                    "status": "APPROVED" if state["approved"] else "UNAPPROVED",
                    **({"lastReviewedCommit": "1234abcd5678"} if state["approved"] else {}),
                }
            ],
            "links": {
                "self": [
                    {
                        "href": "https://bitbucket.corp.internal/projects/ENG/repos/payments/pull-requests/23"
                    }
                ]
            },
        }

    def fake_http(
        method: str, url: str, headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed = json.loads(body.decode("utf-8")) if body else None
        http_calls.append((method, url, dict(headers), parsed))

        repo_prs = "/rest/api/1.0/projects/ENG/repos/payments/pull-requests"
        branch_q = "direction=OUTGOING&at=refs%2Fheads%2Ffc%2FFEAT-005-bitbucket-adapter&limit=100"
        if f"{repo_prs}?state=OPEN&{branch_q}" in url or f"{repo_prs}?state=ALL&{branch_q}" in url:
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            return _json_resp(
                {"values": [_pr_payload()] if state["exists"] else [], "isLastPage": True}
            )

        if url.endswith(f"{repo_prs}?state=OPEN&limit=100"):
            return _json_resp(
                {"values": [_pr_payload()] if state["exists"] else [], "isLastPage": True}
            )

        if url.endswith(repo_prs) and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            state["exists"] = True
            state["version"] = 1
            return _json_resp(_pr_payload(), status=201)

        if url.endswith(f"{repo_prs}/23") and method == "GET":
            return _json_resp(_pr_payload())

        if url.endswith(f"{repo_prs}/23") and method == "PUT":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            # Verify existing reviewers are preserved on update
            assert parsed["reviewers"][0]["user"]["name"] == "alice"
            if state["stale_put_once"]:
                state["stale_put_once"] = False
                state["version"] = 2
                return _json_resp({"errors": [{"message": "Outdated version"}]}, status=409)
            assert parsed["version"] == 2
            state["version"] = 3
            return _json_resp(_pr_payload())

        if url.endswith("/pull-requests/23/merge") and method == "GET":
            return _json_resp(
                {
                    "canMerge": not state["conflicted"],
                    "conflicted": state["conflicted"],
                    "outcome": "CONFLICTED" if state["conflicted"] else "CLEAN",
                }
            )

        if "/pull-requests/23/merge?version=" in url and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            if state["stale_merge_once"]:
                state["stale_merge_once"] = False
                state["version"] = 4
                return _json_resp({"errors": [{"message": "Version conflict"}]}, status=409)
            assert parsed["version"] == 4
            assert parsed["strategyId"] == "squash"
            return _json_resp(
                {
                    "id": 23,
                    "state": "MERGED",
                    "properties": {"mergeCommit": {"id": "feedface9999"}},
                }
            )

        if url.endswith("/pull-requests/23/comments") and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            return _json_resp({"id": 500, "text": parsed["text"]}, status=201)

        if url.endswith("/pull-requests/23/approve") and method == "POST":
            # Strictly human token!
            assert headers["Authorization"] == f"Bearer {human_secret}"
            state["approved"] = True
            return _json_resp({"approved": True})

        if url.endswith("/rest/build-status/1.0/commits/1234abcd5678") and method == "GET":
            return _json_resp({"values": state["builds"]})

        if url.endswith("/rest/build-status/1.0/commits/1234abcd5678") and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            assert parsed["state"] == "SUCCESSFUL"
            assert parsed["url"].startswith("https://bitbucket.corp.internal/")
            return _json_resp({}, status=204)

        if url.endswith("/rest/branch-utils/1.0/projects/ENG/repos/payments/branches") and (
            method == "DELETE"
        ):
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            assert parsed["name"] == "refs/heads/fc/FEAT-005-bitbucket-adapter"
            return _json_resp({}, status=204)

        raise AssertionError(f"Unexpected Bitbucket Server HTTP call: {method} {url}")

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        git_calls.append((list(argv), dict(env)))
        assert "core.hooksPath=/dev/null" in argv
        assert env.get("GIT_TERMINAL_PROMPT") == "0"
        assert bot_secret not in " ".join(argv)
        assert human_secret not in " ".join(argv)
        assert "BB_HUMAN_TOKEN" not in env
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="https://bitbucket.corp.internal/scm/ENG/payments.git",
        http_fn=fake_http,
        runner_fn=fake_git,
        env=env,
    )
    assert isinstance(adapter, GitHostAdapter)
    assert adapter.flavor == "server"

    spec = _sample_spec()
    # 1. Create PR
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-005-bitbucket-adapter",
        target_branch="main",
        head_sha="1234abcd5678",
        body="Server PR body",
    )
    assert pr.number == 23
    assert pr.url == "https://bitbucket.corp.internal/projects/ENG/repos/payments/pull-requests/23"
    assert "/rest/api/" not in pr.url
    assert pr.approved is False
    assert pr.checks_status == CheckStatus.PASSED
    assert pr.mergeable is True

    # 2. Update PR triggers automatic 409 stale-version retry cleanly
    state["conflicted"] = True
    state["builds"] = [{"state": "INPROGRESS", "key": "ci/test", "name": "CI Tests"}]
    updated = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-005-bitbucket-adapter",
        target_branch="main",
        head_sha="1234abcd5678",
        body="Updated Server PR body",
        force_push=False,
    )
    assert updated.mergeable is False
    assert updated.checks_status == CheckStatus.PENDING

    # 3. Comment, build status, list open, human approval, and versioned merge (409 retry)
    adapter.post_comment(pr_number=23, body="Review summary")
    adapter.set_commit_status(
        sha="1234abcd5678",
        state="success",
        context="forgecruise/verify",
        description="All checks passed",
    )
    assert [p.number for p in adapter.list_open_pull_requests("fc/")] == [23]

    state["conflicted"] = False
    state["builds"] = [{"state": "SUCCESSFUL", "key": "ci/test", "name": "CI Tests"}]
    approved = adapter.approve_pull_request(pr_number=23)
    assert approved.approved is True

    merge_sha = adapter.merge_pull_request(
        pr_number=23,
        target_branch="main",
        commit_title="feat: Add Bitbucket host adapter (FEAT-005)",
        merge_strategy=MergeStrategy.SQUASH,
    )
    assert merge_sha == "feedface9999"


# ----------------------------------------------------------------------
# Bitbucket Cloud (`flavor: "cloud"`)
# ----------------------------------------------------------------------


def test_bitbucket_cloud_lifecycle_checks_approval_and_merge(tmp_path: Path) -> None:
    bot_secret = "ATBBcloudBotToken12345"
    human_secret = "alice:humanAppPass67890"
    expected_human_basic = base64.b64encode(human_secret.encode("utf-8")).decode("ascii")
    env = {
        "BB_CLOUD_BOT": bot_secret,
        "BB_CLOUD_HUMAN": human_secret,
    }
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="cloud",
        namespace="acme-team",
        repo_slug="core-api",
        token_env="BB_CLOUD_BOT",
        human_token_env="BB_CLOUD_HUMAN",
    )

    state: dict[str, Any] = {
        "exists": False,
        "approved": False,
        "changes_requested": False,
        "builds": [
            {
                "state": "FAILED",
                "key": "pipelines",
                "name": "Bitbucket Pipelines",
                "description": f"Pytest failed with {bot_secret}",
                "url": "https://bitbucket.org/acme-team/core-api/pipelines/results/7",
            }
        ],
    }
    http_calls: list[tuple[str, str, dict[str, str], Any]] = []

    def _cloud_pr() -> dict[str, Any]:
        participants: list[dict[str, Any]] = []
        if state["changes_requested"]:
            participants.append(
                {
                    "approved": False,
                    "state": "changes_requested",
                    "user": {"uuid": "{bob-uuid}", "nickname": "bob"},
                }
            )
        elif state["approved"]:
            participants.append(
                {
                    "approved": True,
                    "state": "approved",
                    "user": {
                        "uuid": "{alice-uuid}",
                        "account_id": "557058:alice",
                        "nickname": "alice",
                        "display_name": "Alice Engineer",
                    },
                }
            )
        return {
            "id": 88,
            "state": "OPEN",
            "title": "FEAT-005: Add Bitbucket host adapter",
            "source": {
                "branch": {"name": "fc/FEAT-005-bitbucket-adapter"},
                "commit": {"hash": "998877665544"},
            },
            "destination": {"branch": {"name": "main"}},
            "participants": participants,
            "links": {
                "self": {
                    "href": "https://api.bitbucket.org/2.0/repositories/acme-team/core-api/pullrequests/88"
                },
                "html": {"href": "https://bitbucket.org/acme-team/core-api/pull-requests/88"},
            },
        }

    def fake_http(
        method: str, url: str, headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed = json.loads(body.decode("utf-8")) if body else None
        http_calls.append((method, url, dict(headers), parsed))
        assert url.startswith("https://api.bitbucket.org/2.0/repositories/acme-team/core-api/")

        if "/pullrequests?state=OPEN&q=" in url and method == "GET":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            return _json_resp({"values": [_cloud_pr()] if state["exists"] else []})

        if "/pullrequests?state=MERGED" in url and method == "GET":
            return _json_resp({"values": []})

        if url.endswith("/pullrequests") and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            assert parsed["close_source_branch"] is True
            state["exists"] = True
            return _json_resp(_cloud_pr(), status=201)

        if url.endswith("/pullrequests/88") and method == "GET":
            return _json_resp(_cloud_pr())

        if url.endswith("/pullrequests/88") and method == "PUT":
            return _json_resp(_cloud_pr())

        if url.endswith("/pullrequests/88/comments") and method == "POST":
            assert parsed["content"]["raw"] == "Cloud comment"
            return _json_resp({"id": 321}, status=201)

        if url.endswith("/pullrequests/88/approve") and method == "POST":
            assert headers["Authorization"] == f"Basic {expected_human_basic}"
            state["approved"] = True
            return _json_resp({"approved": True})

        if url.endswith("/pullrequests/88/merge") and method == "POST":
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            assert parsed["merge_strategy"] == "merge_commit"
            assert parsed["close_source_branch"] is True
            return _json_resp({"state": "MERGED", "merge_commit": {"hash": "11223344aabb"}})

        if url.endswith("/pullrequests/88/diffstat") and method == "GET":
            return _json_resp({"values": [{"status": "modified"}]})

        if url.endswith("/commit/998877665544"):
            return _json_resp({"hash": "998877665544" + "0" * 28})
        if (
            url.endswith("/commit/998877665544/statuses")
            or url.endswith("/commit/998877665544" + "0" * 28 + "/statuses")
            and method == "GET"
        ):
            return _json_resp({"values": state["builds"]})

        if url.endswith("/commit/998877665544/statuses/build") and method == "POST":
            assert parsed["state"] == "FAILED"
            return _json_resp({}, status=201)

        raise AssertionError(f"Unexpected Bitbucket Cloud HTTP call: {method} {url}")

    adapter = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        push_branch=False,
        http_fn=fake_http,
        env=env,
    )
    assert isinstance(adapter, GitHostAdapter)
    assert adapter.flavor == "cloud"

    spec = _sample_spec()
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-005-bitbucket-adapter",
        target_branch="main",
        head_sha="998877665544",
        body="Cloud PR body",
    )
    assert pr.number == 88
    # Must return canonical browsable html URL, NEVER links.self API endpoint URL
    assert pr.url == "https://bitbucket.org/acme-team/core-api/pull-requests/88"
    assert "/2.0/repositories/" not in pr.url
    assert pr.checks_status == CheckStatus.FAILED
    assert pr.approved is False

    # Failed checks log must be bounded, concise, and scrub tokens
    log = adapter.get_failed_checks_log(pr_number=88, head_sha="998877665544", max_bytes=200)
    assert len(log.encode("utf-8")) <= 200
    assert "Bitbucket Pipelines" in log
    assert bot_secret not in log

    # changes_requested blocks approval
    state["changes_requested"] = True
    cr_pr = adapter.get_pull_request(branch_name="", pr_number=88)
    assert cr_pr is not None and cr_pr.approved is False
    state["changes_requested"] = False

    # Comment, commit status, human approve (Basic auth), merge with MergeStrategy.MERGE
    adapter.post_comment(pr_number=88, body="Cloud comment")
    adapter.set_commit_status(sha="998877665544", state="failure", context="ci/lint")
    approved = adapter.approve_pull_request(pr_number=88)
    assert approved.approved is True

    merge_sha = adapter.merge_pull_request(
        pr_number=88,
        target_branch="main",
        commit_title="feat: Merge Cloud PR",
        merge_strategy=MergeStrategy.MERGE,
    )
    assert merge_sha == "11223344aabb"


def test_bitbucket_adapter_human_approval_guards_and_secret_scrubbing(tmp_path: Path) -> None:
    bot_secret = "botuser:superSecretPass999"
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="cloud",
        namespace="acme",
        repo_slug="repo",
        token_env="BB_BOT",
        human_token_env="BB_HUMAN",
    )
    # Unset human token rejected
    adapter_unset = BitbucketAdapter(tmp_path, host_auth=host_auth, env={"BB_BOT": bot_secret})
    with pytest.raises(GitHostError, match="BB_HUMAN"):
        adapter_unset.approve_pull_request(pr_number=1)

    # Reused Bot token rejected
    adapter_reused = BitbucketAdapter(
        tmp_path, host_auth=host_auth, env={"BB_BOT": bot_secret, "BB_HUMAN": bot_secret}
    )
    with pytest.raises(GitHostError, match="distinct from the Bot token"):
        adapter_reused.approve_pull_request(pr_number=1)

    # HTTP error scrubs raw token, password, and base64 basic auth
    b64_secret = base64.b64encode(bot_secret.encode("utf-8")).decode("ascii")
    adapter_err = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=lambda *_args: HttpResponse(
            status=401,
            body=f"Bad auth Basic {b64_secret} pass=superSecretPass999".encode(),
        ),
        env={"BB_BOT": bot_secret},
    )
    with pytest.raises(GitHostError) as exc_info:
        adapter_err.post_comment(pr_number=1, body="hi")
    msg = str(exc_info.value)
    assert "superSecretPass999" not in msg
    assert b64_secret not in msg
    assert "[REDACTED]" in msg

    # get_failed_checks_log is fail-safe on API error
    assert adapter_err.get_failed_checks_log(pr_number=1, head_sha="deadbeef") == ""


def test_repo_manager_bitbucket_https_auth_and_error_scrubbing(tmp_path: Path) -> None:
    bot_secret = "svc-bot:bbSecretPass777"
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.corp.internal",
        project_key="ENG",
        repo_slug="core",
        token_env="BB_SYNC_TOKEN",
    )
    ctx = WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=tmp_path,
        control_root=tmp_path / "projects" / "core",
        project_id="core",
        config=ProjectConfig(
            project_name="core",
            repo_url="https://bitbucket.corp.internal/scm/ENG/core.git",
            host=HostKind.BITBUCKET,
            host_auth=host_auth,
        ),
        specs_root=tmp_path / "projects" / "core" / "specs",
        lessons_dir=tmp_path / "projects" / "core" / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        managed_repo_dir=tmp_path / "repos" / "core",
        target_repo=tmp_path / "repos" / "core",
        is_managed_checkout=True,
    )

    seen_env: list[dict[str, str]] = []

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        seen_env.append(dict(env))
        assert "core.hooksPath=/dev/null" in argv
        assert "credential.helper=" in argv
        assert env.get("GIT_TERMINAL_PROMPT") == "0"
        assert env.get("FC_GIT_USERNAME") == "svc-bot"
        assert env.get("FC_GIT_PASSWORD") == "bbSecretPass777"
        assert "bbSecretPass777" not in " ".join(argv)
        return subprocess.CompletedProcess(
            argv,
            128,
            stdout="",
            stderr="fatal: auth error with bbSecretPass777 at https://svc-bot:bbSecretPass777@bitbucket.corp.internal",
        )

    mgr = RepoManager(
        host_auth=host_auth,
        runner_fn=fake_git,
        env={"BB_SYNC_TOKEN": bot_secret},
    )
    with pytest.raises(WorkspaceError) as exc_info:
        mgr.ensure_ready(ctx, fetch=True, run_setup=False)

    assert "bbSecretPass777" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert not Path(seen_env[-1]["GIT_ASKPASS"]).exists()


def test_bitbucket_flavor_autodetects_self_hosted_server_remote(tmp_path: Path) -> None:
    bot_secret = "BBDC-self-hosted-token-333"
    host_auth = HostAuthConfig(
        provider="bitbucket",
        token_env="BB_BOT",
    )
    seen_urls: list[str] = []

    def fake_http(
        method: str, url: str, headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        seen_urls.append(url)
        assert url.startswith(
            "https://bitbucket.corp.internal/rest/api/1.0/projects/ENG/repos/payments/"
        )
        assert "api.bitbucket.org" not in url
        assert headers["Authorization"] == f"Bearer {bot_secret}"
        return _json_resp({"values": [], "isLastPage": True})

    # Self-hosted HTTPS remote without explicit flavor/project_key/api_base_url -> server
    server_https = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="https://bitbucket.corp.internal/scm/ENG/payments.git",
        http_fn=fake_http,
        env={"BB_BOT": bot_secret},
    )
    assert server_https.flavor == "server"
    assert server_https.get_pull_request(branch_name="fc/FEAT-005") is None
    assert len(seen_urls) >= 1

    # Self-hosted SCP SSH remote -> server
    server_ssh = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="git@bitbucket.corp.internal:ENG/payments.git",
        env={"BB_BOT": bot_secret},
    )
    assert server_ssh.flavor == "server"

    # Public Bitbucket Cloud remote -> cloud
    cloud_https = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="https://bitbucket.org/acme-team/core-api.git",
        env={"BB_BOT": bot_secret},
    )
    assert cloud_https.flavor == "cloud"


def test_bitbucket_server_pr_lookup_filters_outgoing_branch_and_paginates(tmp_path: Path) -> None:
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.corp.internal",
        project_key="ENG",
        repo_slug="payments",
        token_env="BB_BOT",
    )
    requested_urls: list[str] = []
    target_branch = "fc/FEAT-005-paged"

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        requested_urls.append(url)
        assert method == "GET"
        if "direction=OUTGOING&at=refs%2Fheads%2Ffc%2FFEAT-005-paged" in url:
            if "state=OPEN" in url and "&start=100" not in url:
                return _json_resp(
                    {
                        "values": [
                            {
                                "id": 10,
                                "state": "OPEN",
                                "fromRef": {
                                    "id": "refs/heads/fc/other",
                                    "displayId": "fc/other",
                                    "latestCommit": "aaa111",
                                },
                                "toRef": {"id": "refs/heads/main", "displayId": "main"},
                            }
                        ],
                        "isLastPage": False,
                        "nextPageStart": 100,
                    }
                )
            if "state=OPEN" in url and "&start=100" in url:
                return _json_resp(
                    {
                        "values": [
                            {
                                "id": 142,
                                "state": "OPEN",
                                "fromRef": {
                                    "id": f"refs/heads/{target_branch}",
                                    "displayId": target_branch,
                                    "latestCommit": "bbb222",
                                },
                                "toRef": {"id": "refs/heads/main", "displayId": "main"},
                                "reviewers": [],
                            }
                        ],
                        "isLastPage": True,
                    }
                )
        if url.endswith("/pull-requests/142/merge"):
            return _json_resp({"conflicted": False, "outcome": "CLEAN"})
        if url.endswith("/rest/build-status/1.0/commits/bbb222"):
            return _json_resp({"values": []})
        raise AssertionError(f"Unexpected URL: {url}")

    adapter = BitbucketAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=fake_http,
        env={"BB_BOT": "BBDC-token-123"},
    )
    pr = adapter.get_pull_request(branch_name=target_branch)
    assert pr is not None
    assert pr.number == 142
    assert pr.branch_name == target_branch
    # Found on page 2 of state=OPEN without ever needing state=ALL
    assert any("state=OPEN&direction=OUTGOING" in u and "&start=100" in u for u in requested_urls)
    assert not any("state=ALL" in u for u in requested_urls)


def test_repo_manager_bitbucket_host_auth_not_overridden_by_github_token_provider(
    tmp_path: Path,
) -> None:
    bot_secret = "svc-bot:bbSharedPass888"
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.corp.internal",
        project_key="ENG",
        repo_slug="core",
        token_env="BB_SYNC_TOKEN",
    )

    class _ExplodingGitHubProvider:
        def get_token(self) -> str:
            raise AssertionError("GitHubAppTokenProvider must not be called for Bitbucket projects")

    ctx = WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=tmp_path,
        control_root=tmp_path / "projects" / "core",
        project_id="core",
        config=ProjectConfig(
            project_name="core",
            repo_url="https://bitbucket.corp.internal/scm/ENG/core.git",
            host=HostKind.BITBUCKET,
            host_auth=host_auth,
        ),
        specs_root=tmp_path / "projects" / "core" / "specs",
        lessons_dir=tmp_path / "projects" / "core" / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        managed_repo_dir=tmp_path / "repos" / "core",
        target_repo=tmp_path / "repos" / "core",
        is_managed_checkout=True,
    )

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert "GH_TOKEN" not in env
        assert not any("gh auth git-credential" in part for part in argv)
        assert env.get("FC_GIT_USERNAME") == "svc-bot"
        assert env.get("FC_GIT_PASSWORD") == "bbSharedPass888"
        assert Path(env["GIT_ASKPASS"]).is_file()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    mgr = RepoManager(
        token_provider=_ExplodingGitHubProvider(),  # type: ignore[arg-type]
        host_auth=host_auth,
        runner_fn=fake_git,
        env={"BB_SYNC_TOKEN": bot_secret},
    )
    res = mgr.ensure_ready(ctx, fetch=True, run_setup=False)
    assert res.action == "cloned"


def test_bitbucket_server_approval_commit_sha_binding_and_veto_preservation(
    tmp_path: Path,
) -> None:
    """Bitbucket Server approvals must match fromRef.latestCommit while NEEDS_WORK still vetoes."""
    from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter, _is_server_pr_approved

    head_sha = "AbCd1234567890ef"
    base_pr: dict[str, Any] = {
        "fromRef": {"displayId": "fc/FIX-035", "latestCommit": head_sha},
        "participants": [],
    }

    # Matching lastReviewedCommit (case-insensitive) -> approved=True
    assert (
        _is_server_pr_approved(
            {
                **base_pr,
                "reviewers": [
                    {
                        "user": {"name": "alice", "type": "NORMAL"},
                        "approved": True,
                        "status": "APPROVED",
                        "lastReviewedCommit": head_sha.lower(),
                    }
                ],
            }
        )
        is True
    )

    # Stale, missing, empty, or malformed lastReviewedCommit -> approved=False
    for bad_review_commit in ("0000000000000000", "", "   ", None, 12345, ["abc"]):
        reviewer: dict[str, Any] = {
            "user": {"name": "alice", "type": "NORMAL"},
            "approved": True,
            "status": "APPROVED",
        }
        if bad_review_commit is not None:
            reviewer["lastReviewedCommit"] = bad_review_commit
        assert _is_server_pr_approved({**base_pr, "reviewers": [reviewer]}) is False

    # Missing, empty, or malformed fromRef / latestCommit -> fail closed
    matching_reviewers = [
        {
            "user": {"name": "alice", "type": "NORMAL"},
            "approved": True,
            "status": "APPROVED",
            "lastReviewedCommit": head_sha,
        }
    ]
    for bad_pr in (
        {"reviewers": matching_reviewers},
        {"fromRef": None, "reviewers": matching_reviewers},
        {"fromRef": "not-a-dict", "reviewers": matching_reviewers},
        {"fromRef": {}, "reviewers": matching_reviewers},
        {"fromRef": {"latestCommit": ""}, "reviewers": matching_reviewers},
        {"fromRef": {"latestCommit": "   "}, "reviewers": matching_reviewers},
        {"fromRef": {"latestCommit": 999}, "reviewers": matching_reviewers},
    ):
        assert _is_server_pr_approved(bad_pr) is False

    # NEEDS_WORK veto blocks even when its lastReviewedCommit is stale or absent
    assert (
        _is_server_pr_approved(
            {
                **base_pr,
                "reviewers": [
                    *matching_reviewers,
                    {
                        "user": {"name": "bob", "type": "NORMAL"},
                        "approved": False,
                        "status": "NEEDS_WORK",
                        "lastReviewedCommit": "old0000000000000",
                    },
                ],
            }
        )
        is False
    )

    # End-to-end BitbucketServerAdapter rejects stale approval via get_pull_request
    host_auth = HostAuthConfig(
        provider="bitbucket",
        flavor="server",
        api_base_url="https://bitbucket.corp.internal",
        project_key="ENG",
        repo_slug="core",
        token_env="BB_BOT",
    )

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        if url.endswith("/pull-requests/99") and method == "GET":
            return _json_resp(
                {
                    "id": 99,
                    "state": "OPEN",
                    "fromRef": {"displayId": "fc/FIX-035", "latestCommit": head_sha},
                    "toRef": {"displayId": "main"},
                    "reviewers": [
                        {
                            "user": {"name": "alice", "type": "NORMAL"},
                            "approved": True,
                            "status": "APPROVED",
                            "lastReviewedCommit": "stale1111111111",
                        }
                    ],
                }
            )
        if url.endswith("/pull-requests/99/merge"):
            return _json_resp({"conflicted": False, "outcome": "CLEAN"})
        if "/rest/build-status/1.0/commits/" in url:
            return _json_resp({"values": []})
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    adapter = BitbucketServerAdapter(
        tmp_path,
        host_auth=host_auth,
        push_branch=False,
        http_fn=fake_http,
        env={"BB_BOT": "BBDC-token"},
    )
    pr = adapter.get_pull_request(branch_name="fc/FIX-035", pr_number=99)
    assert pr is not None
    assert pr.approved is False


def test_server_approval_activity_requires_current_qualifying_reviewer(tmp_path: Path) -> None:
    from forgecruise.config import ApprovalPolicyConfig
    from forgecruise.hosts.bitbucket_server import BitbucketServerAdapter

    def fake_http(method: str, url: str, *args: Any) -> HttpResponse:
        if "/pull-requests/7/activities" in url:
            return _json_resp(
                {
                    "values": [
                        {"action": "APPROVED", "user": {"id": 1}, "createdDate": 3000},
                        {"action": "COMMENTED", "user": {"id": 1}, "createdDate": 4000},
                        {"action": "APPROVED", "user": {"id": 2}, "createdDate": 5000},
                        {"action": "APPROVED", "user": {"id": 3}, "createdDate": 6000},
                    ]
                }
            )
        return _json_resp({"values": []})

    adapter = BitbucketServerAdapter(
        tmp_path,
        repo_url="https://bitbucket.example.org/scm/ENG/app.git",
        host_auth=HostAuthConfig(provider="bitbucket", flavor="server", token_env="BB"),
        env={"BB": "test"},
        approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice", "bob"]),
        http_fn=fake_http,
    )
    data = {
        "id": 7,
        "state": "OPEN",
        "createdDate": 1000,
        "fromRef": {"latestCommit": "abc1234"},
        "reviewers": [
            {"user": {"id": i, "name": name}, "approved": True, "lastReviewedCommit": sha}
            for i, name, sha in [(1, "alice", "abc1234"), (2, "bob", "old"), (3, "eve", "abc1234")]
        ],
    }
    pr = adapter._hydrate_pr(data)
    assert pr.approved and pr.approval_time_floor is not None
    assert pr.approval_time_floor.timestamp() == 3


@pytest.mark.parametrize("dated", [True, False])
def test_cloud_latest_qualifying_approval(tmp_path: Path, dated: bool) -> None:
    from forgecruise.config import ApprovalPolicyConfig
    from forgecruise.hosts.bitbucket_cloud import BitbucketCloudAdapter

    old = "2026-12-19T00:00:00+00:00"
    fresh = "2026-12-20T00:00:00+00:00"
    later = "2026-12-21T00:00:00+00:00"

    def fake_http(method: str, url: str, *args: Any) -> HttpResponse:
        if url.endswith("/activity"):
            return _json_resp({"values": [{"approval": {"user": {"uuid": "bob"}, "date": fresh}}]})
        return _json_resp({"values": []})

    adapter = BitbucketCloudAdapter(
        tmp_path,
        repo_url="https://bitbucket.org/org/app.git",
        host_auth=HostAuthConfig(provider="bitbucket", flavor="cloud", token_env="BB"),
        env={"BB": "test"},
        approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice", "bob"]),
        http_fn=fake_http,
    )
    pr = adapter._hydrate_pr(
        {
            "id": 7,
            "state": "OPEN",
            "created_on": old,
            "participants": [
                {"user": {"uuid": name}, "approved": True, "participated_on": stamp}
                for name, stamp in [
                    ("alice", old),
                    ("bob", fresh if dated else None),
                    ("eve", later),
                ]
            ],
        }
    )
    assert pr.approved and pr.approval_time_floor is not None
    assert pr.approval_time_floor.isoformat() == fresh


def test_bitbucket_server_and_cloud_adapters_ignore_only_exact_key_inprogress(
    tmp_path: Path,
) -> None:
    # Bitbucket Server via BitbucketAdapter facade
    def fake_server_http(_m: str, url: str, *_args: Any) -> HttpResponse:
        if "/rest/build-status/1.0/commits/" in url:
            return _json_resp(
                {
                    "isLastPage": True,
                    "values": [
                        {
                            "key": "forgecruise/verify",
                            "name": "ForgeCruise Verify",
                            "state": "INPROGRESS",
                        }
                    ],
                }
            )
        if url.endswith("/merge"):
            return _json_resp({"conflicted": False, "outcome": "CLEAN"})
        return _json_resp({"values": []})

    bb_server = BitbucketAdapter(
        tmp_path,
        host_auth=HostAuthConfig(
            provider="bitbucket",
            flavor="server",
            api_base_url="https://bb.example.com",
            project_key="ENG",
            repo_slug="app",
            token_env="BB",
        ),
        env={"BB": "tok"},
        http_fn=fake_server_http,
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    pr_srv = bb_server.delegate._hydrate_pr(
        {
            "id": 11,
            "state": "OPEN",
            "fromRef": {"displayId": "fc/FIX-1", "latestCommit": "a" * 40},
            "toRef": {"displayId": "main"},
            "reviewers": [],
        }
    )
    assert pr_srv.checks_status == CheckStatus.PASSED

    # Bitbucket Cloud via BitbucketAdapter facade: display name mismatch must NOT be ignored
    def fake_cloud_http(_m: str, url: str, *_args: Any) -> HttpResponse:
        if "/statuses" in url:
            return _json_resp(
                {
                    "values": [
                        {
                            "key": "external/build",
                            "name": "forgecruise/verify",
                            "state": "INPROGRESS",
                        }
                    ]
                }
            )
        if "/diffstat" in url:
            return _json_resp({"values": []})
        return _json_resp({"values": []})

    bb_cloud = BitbucketAdapter(
        tmp_path,
        repo_url="https://bitbucket.org/org/app.git",
        host_auth=HostAuthConfig(provider="bitbucket", flavor="cloud", token_env="BB"),
        env={"BB": "tok"},
        http_fn=fake_cloud_http,
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    pr_cld = bb_cloud.delegate._hydrate_pr(
        {
            "id": 12,
            "state": "OPEN",
            "source": {"branch": {"name": "fc/FIX-2"}, "commit": {"hash": "b" * 40}},
            "destination": {"branch": {"name": "main"}},
            "participants": [],
        }
    )
    assert pr_cld.checks_status == CheckStatus.PENDING
