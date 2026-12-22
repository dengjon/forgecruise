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
        if url.endswith(f"{repo_prs}?state=ALL&limit=100"):
            assert headers["Authorization"] == f"Bearer {bot_secret}"
            return _json_resp({"values": [_pr_payload()] if state["exists"] else []})

        if url.endswith(f"{repo_prs}?state=OPEN&limit=100"):
            return _json_resp({"values": [_pr_payload()] if state["exists"] else []})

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
            participants.append({"approved": False, "state": "changes_requested"})
        elif state["approved"]:
            participants.append({"approved": True, "state": "approved"})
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

        if url.endswith("/commit/998877665544/statuses") and method == "GET":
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
