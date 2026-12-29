"""Offline HTTP and subprocess tests for `GitLabAdapter` and GitLab `RepoManager` auth."""

from __future__ import annotations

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
from forgecruise.hosts.github import GitHostError
from forgecruise.hosts.gitlab import GitLabAdapter, HttpResponse
from forgecruise.models import (
    CheckStatus,
    MergeStrategy,
    PullRequestState,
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
        slug="gitlab-adapter",
        title="Add GitLab host adapter",
        kind=SpecKind.FEAT,
        status=SpecStatus.ACTIVE,
        target_branch="main",
        body_markdown="## Goal\nSupport GitLab MRs.\n",
    )


def _json_resp(data: Any, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(data).encode("utf-8"))


def test_gitlab_adapter_full_mr_lifecycle_approvals_checks_and_merge(tmp_path: Path) -> None:
    bot_secret = "glpat-bot-secret-999999"
    human_secret = "glpat-human-approver-888888"
    env = {
        "GITLAB_BOT_TOKEN": bot_secret,
        "GITLAB_HUMAN_TOKEN": human_secret,
    }
    host_auth = HostAuthConfig(
        provider="gitlab",
        api_base_url="https://gitlab.corp.example.com",
        namespace="platform/core",
        repo_slug="engine",
        bot_name="forgecruise-bot",
        token_env="GITLAB_BOT_TOKEN",
        human_token_env="GITLAB_HUMAN_TOKEN",
    )

    http_calls: list[tuple[str, str, dict[str, str], Any]] = []
    git_calls: list[tuple[list[str], dict[str, str]]] = []
    mr_state: dict[str, Any] = {
        "exists": False,
        "approved": False,
        "has_conflicts": False,
        "pipeline_status": "success",
        "commit_statuses": [{"id": 10, "name": "forgecruise/verify", "status": "success"}],
        "title": "",
        "description": "",
    }

    def fake_http(
        method: str, url: str, headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed_body = json.loads(body.decode("utf-8")) if body else None
        http_calls.append((method, url, dict(headers), parsed_body))
        assert "/api/v4/projects/platform%2Fcore%2Fengine/" in url

        if url.endswith("/merge_requests") and method == "POST":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            assert parsed_body["remove_source_branch"] is True
            assert "labels" not in parsed_body
            mr_state["exists"] = True
            mr_state["title"] = parsed_body["title"]
            mr_state["description"] = parsed_body["description"]
            return _json_resp(
                {
                    "iid": 17,
                    "state": "opened",
                    "source_branch": parsed_body["source_branch"],
                    "target_branch": parsed_body["target_branch"],
                    "sha": "abc1234567890",
                    "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17",
                    "has_conflicts": mr_state["has_conflicts"],
                    "merge_status": "can_be_merged",
                    "head_pipeline": {"id": 501, "status": mr_state["pipeline_status"]},
                },
                status=201,
            )

        if "/merge_requests?source_branch=" in url and method == "GET":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            if not mr_state["exists"]:
                return _json_resp([])
            return _json_resp(
                [
                    {
                        "iid": 17,
                        "state": "opened",
                        "source_branch": "fc/FEAT-005-gitlab-adapter",
                        "target_branch": "main",
                        "sha": "abc1234567890",
                        "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17",
                        "has_conflicts": mr_state["has_conflicts"],
                        "merge_status": (
                            "cannot_be_merged" if mr_state["has_conflicts"] else "can_be_merged"
                        ),
                        "head_pipeline": {"id": 501, "status": mr_state["pipeline_status"]},
                    }
                ]
            )

        if url.endswith("/merge_requests?state=opened&per_page=100") and method == "GET":
            return _json_resp(
                [
                    {
                        "iid": 17,
                        "state": "opened",
                        "source_branch": "fc/FEAT-005-gitlab-adapter",
                        "target_branch": "main",
                        "sha": "abc1234567890",
                        "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17",
                        "has_conflicts": False,
                        "head_pipeline": {"id": 501, "status": "success"},
                    },
                    {
                        "iid": 99,
                        "state": "opened",
                        "source_branch": "feature/human-branch",
                        "target_branch": "main",
                        "sha": "def0000",
                        "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/99",
                        "has_conflicts": False,
                    },
                ]
            )

        if url.endswith("/merge_requests/17") and method == "GET":
            return _json_resp(
                {
                    "iid": 17,
                    "state": "opened",
                    "source_branch": "fc/FEAT-005-gitlab-adapter",
                    "target_branch": "main",
                    "sha": "abc1234567890",
                    "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17",
                    "has_conflicts": mr_state["has_conflicts"],
                    "merge_status": (
                        "cannot_be_merged" if mr_state["has_conflicts"] else "can_be_merged"
                    ),
                    "head_pipeline": {"id": 501, "status": mr_state["pipeline_status"]},
                }
            )

        if url.endswith("/merge_requests/17") and method == "PUT":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            mr_state["title"] = parsed_body["title"]
            mr_state["description"] = parsed_body["description"]
            return _json_resp(
                {
                    "iid": 17,
                    "state": "opened",
                    "source_branch": "fc/FEAT-005-gitlab-adapter",
                    "target_branch": parsed_body["target_branch"],
                    "sha": "abc1234567890",
                    "web_url": "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17",
                    "has_conflicts": mr_state["has_conflicts"],
                    "merge_status": "can_be_merged",
                    "head_pipeline": {"id": 501, "status": mr_state["pipeline_status"]},
                }
            )

        if url.endswith("/merge_requests/17/approvals") and method == "GET":
            if mr_state["approved"]:
                return _json_resp(
                    {
                        "approved": True,
                        "approved_by": [{"user": {"username": "senior-eng"}}],
                        "approvals_left": 0,
                    }
                )
            # Even when approvals_required=0 GitLab can return approved=True with empty approved_by
            return _json_resp({"approved": True, "approved_by": [], "approvals_left": 0})

        if "/repository/commits/abc1234567890/statuses" in url and method == "GET":
            return _json_resp(mr_state["commit_statuses"])

        if url.endswith("/merge_requests/17/notes") and method == "POST":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            return _json_resp({"id": 701, "body": parsed_body["body"]}, status=201)

        if url.endswith("/merge_requests/17/approve") and method == "POST":
            # Human approval MUST use human token, never bot token!
            assert headers["PRIVATE-TOKEN"] == human_secret
            mr_state["approved"] = True
            return _json_resp({"approved": True}, status=201)

        if url.endswith("/merge_requests/17/merge") and method == "PUT":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            assert parsed_body["squash"] is True
            assert parsed_body["should_remove_source_branch"] is True
            return _json_resp({"iid": 17, "state": "merged", "squash_commit_sha": "deadbeef7777"})

        if "/statuses/abc1234567890" in url and method == "POST":
            assert headers["PRIVATE-TOKEN"] == bot_secret
            return _json_resp({"id": 801, "status": parsed_body["state"]}, status=201)

        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        git_calls.append((list(argv), dict(env)))
        assert "-c" in argv and "core.hooksPath=/dev/null" in argv
        assert env.get("GIT_TERMINAL_PROMPT") == "0"
        assert bot_secret not in " ".join(argv)
        assert human_secret not in " ".join(argv)
        assert "GITLAB_HUMAN_TOKEN" not in env
        assert env.get("FC_GIT_USERNAME") == "oauth2"
        assert env.get("FC_GIT_PASSWORD") == bot_secret
        assert Path(env["GIT_ASKPASS"]).is_file()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        repo_url="https://gitlab.corp.example.com/platform/core/engine.git",
        http_fn=fake_http,
        runner_fn=fake_git,
        env=env,
    )
    assert isinstance(adapter, GitHostAdapter)

    spec = _sample_spec()
    # 1. Create MR (force_push=True)
    pr = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-005-gitlab-adapter",
        target_branch="main",
        head_sha="abc1234567890",
        body="Initial MR body",
        force_push=True,
    )
    assert pr.number == 17
    assert pr.url == "https://gitlab.corp.example.com/platform/core/engine/-/merge_requests/17"
    assert "/api/v4/" not in pr.url
    assert pr.state == PullRequestState.OPEN
    assert pr.approved is False
    assert pr.checks_status == CheckStatus.PASSED
    assert pr.mergeable is True
    assert any("--force-with-lease" in cmd for cmd, _ in git_calls)
    # Ephemeral askpass script must be cleaned up after subprocess exits
    assert not Path(git_calls[-1][1]["GIT_ASKPASS"]).exists()

    # 2. Update MR (force_push=False) + detect conflicts & failing pipeline
    mr_state["has_conflicts"] = True
    mr_state["pipeline_status"] = "failed"
    updated = adapter.ensure_pull_request(
        spec=spec,
        branch_name="fc/FEAT-005-gitlab-adapter",
        target_branch="main",
        head_sha="abc1234567890",
        body="Updated MR body",
        force_push=False,
    )
    assert updated.mergeable is False
    assert updated.checks_status == CheckStatus.FAILED
    assert any(m == "PUT" and u.endswith("/merge_requests/17") for m, u, _, _ in http_calls)

    # 3. List open MRs filters by branch prefix
    open_prs = adapter.list_open_pull_requests(branch_prefix="fc/")
    assert [p.number for p in open_prs] == [17]

    # 4. Comment, set commit status, approve with human token, squash-merge
    adapter.post_comment(pr_number=17, body="Independent review clean")
    adapter.set_commit_status(
        sha="abc1234567890",
        state="error",
        context="forgecruise/review",
        description="Needs attention",
    )
    status_calls = [body for m, u, _, body in http_calls if m == "POST" and "/statuses/" in u]
    assert status_calls[-1]["state"] == "failed"

    mr_state["has_conflicts"] = False
    mr_state["pipeline_status"] = "success"
    approved_pr = adapter.approve_pull_request(pr_number=17, approver="senior-eng")
    assert approved_pr.approved is True

    merge_sha = adapter.merge_pull_request(
        pr_number=17,
        target_branch="main",
        commit_title="feat: Add GitLab host adapter (FEAT-005)",
        merge_strategy=MergeStrategy.SQUASH,
    )
    assert merge_sha == "deadbeef7777"


def test_gitlab_adapter_merge_strategies_and_atomic_ensure_branch(tmp_path: Path) -> None:
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="team",
        repo_slug="app",
        token_env="GL_TOKEN",
    )
    calls: list[tuple[str, str, Any]] = []
    rebase_polls = {"count": 0}

    def fake_http(
        method: str, url: str, _headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed = json.loads(body.decode("utf-8")) if body else None
        calls.append((method, url, parsed))
        if url.endswith("/rebase"):
            return _json_resp({"rebase_in_progress": True}, status=202)
        if "include_rebase_in_progress=true" in url and method == "GET":
            rebase_polls["count"] += 1
            if rebase_polls["count"] == 1:
                return _json_resp({"iid": 5, "rebase_in_progress": True, "merge_error": None})
            return _json_resp(
                {"iid": 5, "rebase_in_progress": False, "merge_error": None, "has_conflicts": False}
            )
        return _json_resp({"state": "merged", "merge_commit_sha": "cafe1234"})

    git_cmds: list[list[str]] = []

    def fake_git(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_cmds.append(list(argv))
        if "rev-parse" in argv and "refs/remotes/origin/feat/collab" in argv:
            # Missing on initial fetch+check before push; exists after concurrent push fails
            if any("push" in cmd for cmd in git_cmds):
                return subprocess.CompletedProcess(argv, 0, stdout="999aaa111\n", stderr="")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not found")
        if "rev-parse" in argv and "refs/remotes/origin/main" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="111bbb222\n", stderr="")
        if "push" in argv:
            # Simulate another worker pushing first (non-fast-forward reject)
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="rejected")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=fake_http,
        runner_fn=fake_git,
        env={"GL_TOKEN": "glpat-bot-token-123456"},
        rebase_poll_interval_sec=0.1,
        rebase_timeout_sec=1.0,
        sleep_fn=lambda _sec: None,
    )

    # Atomic race-safe ensure_branch recovers remote SHA when concurrent push wins
    sha = adapter.ensure_branch(branch_name="feat/collab", base_branch="main")
    assert sha == "999aaa111"
    push_cmd = next(cmd for cmd in git_cmds if "push" in cmd)
    assert "111bbb222:refs/heads/feat/collab" in push_cmd
    assert "--force" not in push_cmd and "--force-with-lease" not in push_cmd

    # Rebase strategy invokes /rebase, polls until rebase_in_progress=False, then calls /merge
    rebase_sha = adapter.merge_pull_request(
        pr_number=5,
        target_branch="main",
        commit_title="feat: Rebase merge",
        merge_strategy=MergeStrategy.REBASE,
    )
    assert rebase_sha == "cafe1234"
    assert calls[0][0] == "PUT" and calls[0][1].endswith("/merge_requests/5/rebase")
    assert calls[1][0] == "GET" and calls[1][1].endswith(
        "/merge_requests/5?include_rebase_in_progress=true"
    )
    assert calls[2][0] == "GET" and calls[2][1].endswith(
        "/merge_requests/5?include_rebase_in_progress=true"
    )
    assert calls[3][0] == "PUT" and calls[3][1].endswith("/merge_requests/5/merge")
    assert calls[3][2]["squash"] is False

    # Merge strategy sends merge_commit_message and squash=False
    calls.clear()
    adapter.merge_pull_request(
        pr_number=6,
        target_branch="main",
        commit_title="Promote feat/collab",
        merge_strategy=MergeStrategy.MERGE,
    )
    assert calls[0][2]["squash"] is False
    assert calls[0][2]["merge_commit_message"] == "Promote feat/collab"


def test_gitlab_adapter_human_approval_guards_and_secret_scrubbing(tmp_path: Path) -> None:
    token_file = tmp_path / "gl_bot.token"
    bot_secret = "glpat-super-secret-bot-token-xyz"
    token_file.write_text(f"{bot_secret}\n", encoding="utf-8")

    # 1. Missing human_token_env rejects human approval
    auth_no_human = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="repo",
        token_file=str(token_file),
    )
    adapter_no_human = GitLabAdapter(tmp_path, host_auth=auth_no_human, env={})
    with pytest.raises(GitHostError, match="human_token_env"):
        adapter_no_human.approve_pull_request(pr_number=3)

    # 2. Human token identical to Bot token is rejected
    auth_same = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="repo",
        token_file=str(token_file),
        human_token_env="GL_HUMAN",
    )
    adapter_same = GitLabAdapter(tmp_path, host_auth=auth_same, env={"GL_HUMAN": bot_secret})
    with pytest.raises(GitHostError, match="distinct from the Bot token"):
        adapter_same.approve_pull_request(pr_number=3)

    # 3. HTTP error and Git subprocess error scrub secrets completely
    def leaky_http(*_args: Any) -> HttpResponse:
        return HttpResponse(
            status=401,
            body=f"Unauthorized: PRIVATE-TOKEN: {bot_secret} https://oauth2:{bot_secret}@gitlab.com".encode(),
        )

    adapter_leaky = GitLabAdapter(
        tmp_path,
        host_auth=auth_no_human,
        http_fn=leaky_http,
        runner_fn=lambda argv, **_kw: subprocess.CompletedProcess(
            argv,
            128,
            stdout="",
            stderr=f"fatal: could not read https://oauth2:{bot_secret}@gitlab.com/org/repo.git",
        ),
        env={},
    )
    with pytest.raises(GitHostError) as http_exc:
        adapter_leaky.post_comment(pr_number=3, body="hello")
    assert bot_secret not in str(http_exc.value)
    assert "[REDACTED]" in str(http_exc.value)

    with pytest.raises(GitHostError) as git_exc:
        adapter_leaky.ensure_branch(branch_name="fc/FEAT-1", base_branch="main")
    assert bot_secret not in str(git_exc.value)


def test_gitlab_adapter_failed_checks_log_bounded_and_failsafe(tmp_path: Path) -> None:
    bot_secret = "glpat-trace-secret-token-777"
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="svc",
        token_env="GL_BOT",
    )

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        if url.endswith("/merge_requests/12"):
            return _json_resp(
                {
                    "iid": 12,
                    "sha": "aaaa1111bbbb2222",
                    "head_pipeline": {"id": 900, "status": "failed"},
                }
            )
        if "/pipelines/900/jobs" in url:
            return _json_resp([{"id": 44, "name": "pytest", "stage": "test", "status": "failed"}])
        if url.endswith("/jobs/44/trace"):
            trace = (
                "setup output\n"
                + ("noise line\n" * 100)
                + "=== FAILURES ===\n"
                + f"AssertionError with leaked token {bot_secret} and Bearer secretBearer9999\n"
                + "FAILED tests/test_core.py::test_math - assert 1 == 2\n"
            )
            return HttpResponse(status=200, body=trace.encode("utf-8"))
        return _json_resp({})

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=fake_http,
        env={"GL_BOT": bot_secret},
    )

    log = adapter.get_failed_checks_log(pr_number=12, head_sha="aaaa1111", max_bytes=512)
    assert len(log.encode("utf-8")) <= 512
    assert "pytest (#44)" in log
    assert "FAILED tests/test_core.py::test_math" in log
    assert bot_secret not in log
    assert "secretBearer9999" not in log

    # SHA mismatch returns empty string safely
    assert adapter.get_failed_checks_log(pr_number=12, head_sha="ffff9999", max_bytes=512) == ""

    # API failure is fail-safe and returns ""
    failing_adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=lambda *_args: (_ for _ in ()).throw(RuntimeError("network down")),
        env={"GL_BOT": bot_secret},
    )
    assert failing_adapter.get_failed_checks_log(pr_number=12, head_sha="aaaa1111") == ""


def test_repo_manager_gitlab_https_auth_and_error_scrubbing(tmp_path: Path) -> None:
    bot_secret = "glpat-clone-secret-12345"
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="app",
        token_env="GL_CLONE_TOKEN",
    )
    ctx = WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=tmp_path,
        control_root=tmp_path / "projects" / "app",
        project_id="app",
        config=ProjectConfig(
            project_name="app",
            repo_url="https://gitlab.example.com/org/app.git",
            host=HostKind.GITLAB,
            host_auth=host_auth,
        ),
        specs_root=tmp_path / "projects" / "app" / "specs",
        lessons_dir=tmp_path / "projects" / "app" / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        managed_repo_dir=tmp_path / "repos" / "app",
        target_repo=tmp_path / "repos" / "app",
        is_managed_checkout=True,
    )

    seen_calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        seen_calls.append((list(argv), dict(env)))
        assert "core.hooksPath=/dev/null" in argv
        assert "credential.helper=" in argv
        assert env.get("GIT_TERMINAL_PROMPT") == "0"
        assert env.get("FC_GIT_USERNAME") == "oauth2"
        assert env.get("FC_GIT_PASSWORD") == bot_secret
        assert bot_secret not in " ".join(argv)
        assert Path(env["GIT_ASKPASS"]).is_file()
        return subprocess.CompletedProcess(
            argv,
            128,
            stdout="",
            stderr=f"fatal: auth failed for https://oauth2:{bot_secret}@gitlab.example.com/org/app.git",
        )

    mgr = RepoManager(
        host_auth=host_auth,
        runner_fn=fake_git,
        env={"GL_CLONE_TOKEN": bot_secret},
    )
    with pytest.raises(WorkspaceError) as exc_info:
        mgr.ensure_ready(ctx, fetch=True, run_setup=False)

    assert bot_secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert not Path(seen_calls[-1][1]["GIT_ASKPASS"]).exists()


def test_gitlab_adapter_hydrates_missing_head_pipeline_on_list_payloads(tmp_path: Path) -> None:
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="team",
        repo_slug="svc",
        token_env="GL_TOKEN",
    )
    detail_fetches: list[str] = []

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        assert method == "GET"
        # Real GitLab list responses include `has_conflicts` while omitting `head_pipeline`
        if "/merge_requests?source_branch=" in url or "/merge_requests?state=opened" in url:
            return _json_resp(
                [
                    {
                        "iid": 31,
                        "state": "opened",
                        "source_branch": "fc/FEAT-005-gl",
                        "target_branch": "main",
                        "sha": "deadbeef1234",
                        "web_url": "https://gitlab.com/team/svc/-/merge_requests/31",
                        "has_conflicts": False,
                        "merge_status": "can_be_merged",
                    }
                ]
            )
        if url.endswith("/merge_requests/31"):
            detail_fetches.append(url)
            return _json_resp(
                {
                    "iid": 31,
                    "state": "opened",
                    "source_branch": "fc/FEAT-005-gl",
                    "target_branch": "main",
                    "sha": "deadbeef1234",
                    "web_url": "https://gitlab.com/team/svc/-/merge_requests/31",
                    "has_conflicts": False,
                    "merge_status": "can_be_merged",
                    "head_pipeline": {"id": 808, "status": "failed"},
                }
            )
        if url.endswith("/merge_requests/31/approvals"):
            return _json_resp({"approved": False, "approved_by": []})
        if "/repository/commits/deadbeef1234/statuses" in url:
            return _json_resp([])
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=fake_http,
        env={"GL_TOKEN": "glpat-bot-token-123456"},
    )

    pr = adapter.get_pull_request(branch_name="fc/FEAT-005-gl")
    assert pr is not None
    assert pr.checks_status == CheckStatus.FAILED
    assert "pipeline #808" in pr.checks_summary
    assert len(detail_fetches) == 1

    open_prs = adapter.list_open_pull_requests(branch_prefix="fc/")
    assert len(open_prs) == 1
    assert open_prs[0].checks_status == CheckStatus.FAILED
    assert "pipeline #808" in open_prs[0].checks_summary
    assert len(detail_fetches) == 2


def test_gitlab_adapter_rebase_merge_error_and_timeout(tmp_path: Path) -> None:
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="team",
        repo_slug="svc",
        token_env="GL_TOKEN",
    )

    # 1. merge_error reported during polling raises GitHostError and never calls /merge
    err_calls: list[str] = []

    def err_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        err_calls.append(f"{method} {url}")
        if url.endswith("/rebase"):
            return _json_resp({"rebase_in_progress": True}, status=202)
        if "include_rebase_in_progress=true" in url:
            return _json_resp(
                {
                    "iid": 9,
                    "rebase_in_progress": False,
                    "merge_error": "Rebase failed. Please rebase locally",
                }
            )
        raise AssertionError(f"Unexpected call after merge_error: {method} {url}")

    adapter_err = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=err_http,
        env={"GL_TOKEN": "glpat-bot-token-123456"},
        rebase_poll_interval_sec=0.1,
        rebase_timeout_sec=1.0,
        sleep_fn=lambda _sec: None,
    )
    with pytest.raises(GitHostError, match="Rebase failed"):
        adapter_err.merge_pull_request(
            pr_number=9,
            target_branch="main",
            commit_title="feat: Rebase",
            merge_strategy=MergeStrategy.REBASE,
        )
    assert not any(call.endswith("/merge") for call in err_calls)

    # 2. Timeout while rebase_in_progress stays True raises GitHostError and never calls /merge
    timeout_calls: list[str] = []

    def stuck_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        timeout_calls.append(f"{method} {url}")
        if url.endswith("/rebase"):
            return _json_resp({"rebase_in_progress": True}, status=202)
        if "include_rebase_in_progress=true" in url:
            return _json_resp({"iid": 10, "rebase_in_progress": True, "merge_error": None})
        raise AssertionError(f"Unexpected call after timeout: {method} {url}")

    adapter_timeout = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=stuck_http,
        env={"GL_TOKEN": "glpat-bot-token-123456"},
        rebase_poll_interval_sec=0.25,
        rebase_timeout_sec=0.5,
        sleep_fn=lambda _sec: None,
    )
    with pytest.raises(GitHostError, match="Timed out waiting for GitLab MR !10 rebase"):
        adapter_timeout.merge_pull_request(
            pr_number=10,
            target_branch="main",
            commit_title="feat: Rebase",
            merge_strategy=MergeStrategy.REBASE,
        )
    assert not any(call.endswith("/merge") for call in timeout_calls)


def test_repo_manager_gitlab_host_auth_not_overridden_by_github_token_provider(
    tmp_path: Path,
) -> None:
    bot_secret = "glpat-shared-ws-secret-42"
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="app",
        token_env="GL_CLONE_TOKEN",
    )

    class _ExplodingGitHubProvider:
        def get_token(self) -> str:
            raise AssertionError("GitHubAppTokenProvider must not be called for GitLab projects")

    ctx = WorkspaceContext(
        mode=WorkspaceMode.MULTI_PROJECT,
        workspace_root=tmp_path,
        control_root=tmp_path / "projects" / "app",
        project_id="app",
        config=ProjectConfig(
            project_name="app",
            repo_url="https://gitlab.example.com/org/app.git",
            host=HostKind.GITLAB,
            host_auth=host_auth,
        ),
        specs_root=tmp_path / "projects" / "app" / "specs",
        lessons_dir=tmp_path / "projects" / "app" / "specs" / "lessons",
        state_dir=tmp_path / "state",
        runtime_db=tmp_path / "state" / "runtime.db",
        worktrees_dir=tmp_path / "state" / "worktrees",
        managed_repo_dir=tmp_path / "repos" / "app",
        target_repo=tmp_path / "repos" / "app",
        is_managed_checkout=True,
    )

    def fake_git(
        argv: list[str], *, env: dict[str, str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert "GH_TOKEN" not in env
        assert not any("gh auth git-credential" in part for part in argv)
        assert env.get("FC_GIT_USERNAME") == "oauth2"
        assert env.get("FC_GIT_PASSWORD") == bot_secret
        assert Path(env["GIT_ASKPASS"]).is_file()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    mgr = RepoManager(
        token_provider=_ExplodingGitHubProvider(),  # type: ignore[arg-type]
        host_auth=host_auth,
        runner_fn=fake_git,
        env={"GL_CLONE_TOKEN": bot_secret},
    )
    res = mgr.ensure_ready(ctx, fetch=True, run_setup=False)
    assert res.action == "cloned"


def test_gitlab_mr_author_self_approval_rejected(tmp_path: Path) -> None:
    """GitLab MR author self-approvals are rejected by id and username while peers pass."""
    from forgecruise.hosts.gitlab import _is_gitlab_mr_approved

    # 1. Self-approval rejected by matching user id (even if username differs)
    assert (
        _is_gitlab_mr_approved(
            {
                "approved": True,
                "approvals_left": 0,
                "approved_by": [{"user": {"id": 42, "username": "alice-new", "bot": False}}],
            },
            {"author": {"id": 42, "username": "alice"}},
        )
        is False
    )

    # 2. Self-approval rejected by matching lowercased username (even without ids)
    assert (
        _is_gitlab_mr_approved(
            {
                "approved": True,
                "approvals_left": 0,
                "approved_by": [{"user": {"username": "Alice", "bot": False}}],
            },
            {"author": {"username": "alice"}},
        )
        is False
    )

    # 3. Author + independent peer reviewer -> peer approval passes
    assert (
        _is_gitlab_mr_approved(
            {
                "approved": True,
                "approvals_left": 0,
                "approved_by": [
                    {"user": {"id": 42, "username": "alice", "bot": False}},
                    {"user": {"id": 99, "username": "bob", "bot": False}},
                ],
            },
            {"author": {"id": 42, "username": "alice"}},
        )
        is True
    )

    # 4. End-to-end GitLabAdapter.get_pull_request rejects author self-approval
    host_auth = HostAuthConfig(
        provider="gitlab",
        namespace="org",
        repo_slug="app",
        token_env="GL_TOKEN",
    )
    approver_user: dict[str, Any] = {"id": 42, "username": "alice", "bot": False}

    def fake_http(
        method: str, url: str, _headers: dict[str, str], _body: bytes | None, _timeout: int
    ) -> HttpResponse:
        if url.endswith("/merge_requests/11") and method == "GET":
            return _json_resp(
                {
                    "iid": 11,
                    "state": "opened",
                    "source_branch": "fc/FIX-035",
                    "target_branch": "main",
                    "sha": "abcd1234",
                    "author": {"id": 42, "username": "alice"},
                    "has_conflicts": False,
                    "head_pipeline": {"id": 1, "status": "success"},
                }
            )
        if url.endswith("/merge_requests/11/approvals") and method == "GET":
            return _json_resp(
                {
                    "approved": True,
                    "approvals_left": 0,
                    "approved_by": [{"user": approver_user}],
                }
            )
        if "/repository/commits/abcd1234/statuses" in url:
            return _json_resp([])
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=host_auth,
        http_fn=fake_http,
        env={"GL_TOKEN": "glpat-123"},
    )
    pr_self = adapter.get_pull_request(branch_name="fc/FIX-035", pr_number=11)
    assert pr_self is not None and pr_self.approved is False

    approver_user = {"id": 99, "username": "bob", "bot": False}
    pr_peer = adapter.get_pull_request(branch_name="fc/FIX-035", pr_number=11)
    assert pr_peer is not None and pr_peer.approved is True


@pytest.mark.parametrize("dated", [True, False])
def test_gitlab_approval_freshness_uses_only_qualifying_reviews(
    tmp_path: Path, dated: bool
) -> None:
    from forgecruise.config import ApprovalPolicyConfig

    old = "2026-12-19T00:00:00+00:00"
    fresh = "2026-12-20T00:00:00+00:00"
    later = "2026-12-21T00:00:00+00:00"
    votes = [
        {"user": {"id": 1, "username": "alice"}, "approved_at": old},
        {"user": {"id": 2, "username": "bob"}, "approved_at": fresh if dated else None},
        {"user": {"id": 3, "username": "eve"}, "approved_at": later},
        {"user": {"id": 4, "username": "author"}, "approved_at": later},
    ]

    def fake_http(method: str, url: str, *args: Any) -> HttpResponse:
        if url.endswith("/approvals"):
            return _json_resp({"approved_by": votes})
        if "/notes?" in url:
            note = {"body": "approved this merge request", "system": True, "author": {"id": 2}}
            return _json_resp(
                [
                    {**note, "created_at": fresh},
                    {**note, "created_at": later, "system": False},
                    {**note, "created_at": later, "author": {"id": 3}},
                ]
            )
        return _json_resp([])

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=HostAuthConfig(
            provider="gitlab", namespace="org", repo_slug="app", token_env="GL"
        ),
        env={"GL": "test"},
        approval_policy=ApprovalPolicyConfig(authorized_approvers=["alice", "bob", "author"]),
        http_fn=fake_http,
    )
    mr = {"iid": 7, "state": "opened", "sha": "abcd1234", "author": {"id": 4}, "created_at": old}
    pr = adapter._hydrate_mr(mr)
    assert pr.approved and pr.approval_time_floor is not None
    assert pr.approval_time_floor.isoformat() == fresh
    votes.pop(1)
    stale = adapter._hydrate_mr(mr)
    assert stale.approved and stale.approval_time_floor is not None
    assert stale.approval_time_floor.isoformat() == old


def test_gitlab_adapter_deduplicates_statuses_then_ignores_only_self_pending(
    tmp_path: Path,
) -> None:
    statuses_payload: list[dict[str, Any]] = [
        {"id": 1, "name": "forgecruise/verify", "status": "failed"},
        {"id": 2, "name": "forgecruise/verify", "status": "pending"},
    ]

    def fake_http(_method: str, url: str, *_args: Any) -> HttpResponse:
        if url.endswith("/approvals"):
            return _json_resp({"approved_by": []})
        if "/statuses" in url:
            return _json_resp(statuses_payload)
        return _json_resp([])

    adapter = GitLabAdapter(
        tmp_path,
        host_auth=HostAuthConfig(
            provider="gitlab", namespace="org", repo_slug="app", token_env="GL"
        ),
        env={"GL": "test"},
        http_fn=fake_http,
        ignored_pending_status_contexts=("forgecruise/verify",),
    )
    mr = {"iid": 9, "state": "opened", "sha": "abcd1234", "head_pipeline": None}

    # Latest id=2 is self-context pending -> ignored (PASSED)
    pr_ok = adapter._hydrate_mr(mr)
    assert pr_ok.checks_status == CheckStatus.PASSED

    # Latest id=3 is self-context failed -> NEVER ignored (FAILED)
    statuses_payload.append({"id": 3, "name": "forgecruise/verify", "status": "failed"})
    pr_fail = adapter._hydrate_mr(mr)
    assert pr_fail.checks_status == CheckStatus.FAILED

    # Independent head_pipeline in running state -> NEVER ignored (PENDING)
    statuses_payload[:] = [{"id": 4, "name": "forgecruise/verify", "status": "pending"}]
    pr_pipe = adapter._hydrate_mr({**mr, "head_pipeline": {"id": 55, "status": "running"}})
    assert pr_pipe.checks_status == CheckStatus.PENDING
