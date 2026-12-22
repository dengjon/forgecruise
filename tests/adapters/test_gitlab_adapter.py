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

    def fake_http(
        method: str, url: str, _headers: dict[str, str], body: bytes | None, _timeout: int
    ) -> HttpResponse:
        parsed = json.loads(body.decode("utf-8")) if body else None
        calls.append((method, url, parsed))
        if url.endswith("/rebase"):
            return _json_resp({"rebase_in_progress": True}, status=202)
        return _json_resp({"merge_commit_sha": "cafe1234"})

    git_cmds: list[list[str]] = []

    def fake_git(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_cmds.append(list(argv))
        if "rev-parse" in argv and "refs/remotes/origin/feat/collab" in argv:
            # Missing before push, exists after fetch (simulates race-safe creation)
            if any("fetch" in cmd for cmd in git_cmds):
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
    )

    # Atomic race-safe ensure_branch recovers remote SHA when concurrent push wins
    sha = adapter.ensure_branch(branch_name="feat/collab", base_branch="main")
    assert sha == "999aaa111"
    push_cmd = next(cmd for cmd in git_cmds if "push" in cmd)
    assert "111bbb222:refs/heads/feat/collab" in push_cmd
    assert "--force" not in push_cmd and "--force-with-lease" not in push_cmd

    # Rebase strategy invokes /rebase then /merge with squash=False
    rebase_sha = adapter.merge_pull_request(
        pr_number=5,
        target_branch="main",
        commit_title="feat: Rebase merge",
        merge_strategy=MergeStrategy.REBASE,
    )
    assert rebase_sha == "cafe1234"
    assert calls[0][0] == "PUT" and calls[0][1].endswith("/merge_requests/5/rebase")
    assert calls[1][0] == "PUT" and calls[1][1].endswith("/merge_requests/5/merge")
    assert calls[1][2]["squash"] is False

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
